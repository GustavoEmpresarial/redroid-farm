"""Read-only Linux host telemetry. Missing sensors are reported, never estimated."""

from __future__ import annotations

import copy
import re
import shutil
import threading
import time
from collections import deque
from pathlib import Path


def read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def read_number(path: Path) -> float | None:
    value = read_text(path)
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def cpu_counters(text: str) -> dict[str, tuple[int, int]]:
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts or not re.fullmatch(r"cpu\d*", parts[0]) or len(parts) < 5:
            continue
        try:
            values = [int(value) for value in parts[1:9]]
        except ValueError:
            continue
        # guest/guest_nice are already included in user/nice; do not count them twice.
        result[parts[0]] = (sum(values), values[3] + (values[4] if len(values) > 4 else 0))
    return result


def cpu_percent(current: tuple[int, int], previous: tuple[int, int] | None) -> float | None:
    if previous is None:
        return None
    total, idle = current[0] - previous[0], current[1] - previous[1]
    if total <= 0 or idle < 0:
        return None
    return round(max(0, min(100, 100 * (total - idle) / total)), 1)


def memory_stats(text: str) -> tuple[dict, dict]:
    values = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                values[parts[0].rstrip(":")] = int(parts[1]) * 1024
            except ValueError:
                continue
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable")
    if available is None:
        available = sum(values.get(key, 0) for key in ("MemFree", "Buffers", "Cached", "SReclaimable")) - values.get("Shmem", 0)
    available = max(0, min(total, available))
    used = total - available
    swap_total = values.get("SwapTotal", 0)
    swap_used = max(0, swap_total - values.get("SwapFree", 0))
    return (
        {"total_bytes": total, "used_bytes": used, "available_bytes": available, "percent": round(100 * used / total, 1) if total else None},
        {"total_bytes": swap_total, "used_bytes": swap_used, "percent": round(100 * swap_used / swap_total, 1) if swap_total else 0},
    )


class HostMonitor:
    def __init__(self, proc: Path = Path("/proc"), sys: Path = Path("/sys"), disk: Path = Path("/")):
        self.proc, self.sys, self.disk = proc, sys, disk
        self.lock = threading.Lock()
        self.last_time: float | None = None
        self.previous_cpu = {}
        self.previous_network = {}
        self.previous_energy = {}
        self.history = deque(maxlen=61)
        self.cached = None
        cpu_info = read_text(proc / "cpuinfo") or ""
        self.cpu_model = next((line.split(":", 1)[1].strip() for line in cpu_info.splitlines() if line.startswith("model name")), None)

    def _network_counters(self) -> dict[str, tuple[int, int]]:
        result = {}
        for line in (read_text(self.proc / "net/dev") or "").splitlines():
            if ":" not in line:
                continue
            name, fields = line.split(":", 1)
            name, fields = name.strip(), fields.split()
            # Physical adapters avoid counting the same traffic again on Docker/veth bridges.
            if not (self.sys / "class/net" / name / "device").exists() or len(fields) < 9:
                continue
            try:
                result[name] = (int(fields[0]), int(fields[8]))
            except ValueError:
                continue
        return result

    def _temperature(self) -> dict:
        sensors = []
        for chip in sorted((self.sys / "class/hwmon").glob("hwmon*")):
            driver = read_text(chip / "name") or ""
            if driver not in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
                continue
            for sensor in sorted(chip.glob("temp*_input")):
                label = read_text(sensor.with_name(sensor.name.replace("_input", "_label"))) or "CPU"
                if driver == "coretemp" and not label.lower().startswith("package"):
                    continue
                value = read_number(sensor)
                if value is not None and -20 <= value / 1000 <= 150:
                    sensors.append((value / 1000, f"{driver} · {label}"))
        if not sensors:
            return {"celsius": None, "source": None}
        value, label = max(sensors)
        return {"celsius": round(value, 1), "source": label}

    def _power(self, now: float) -> dict:
        # Package domains only: adding package + core/uncore would double-count energy.
        packages = {}
        denied = False
        detected = set()
        for zone in sorted((self.sys / "class/powercap").glob("*:*")):
            name = read_text(zone / "name") or ""
            if not name.startswith("package-") or name in packages:
                continue
            detected.add(name)
            try:
                energy = int((zone / "energy_uj").read_text())
            except PermissionError:
                denied = True
                continue
            except (OSError, ValueError):
                continue
            previous = self.previous_energy.get(str(zone))
            self.previous_energy[str(zone)] = (now, energy)
            watts = None
            if previous and 0 < now - previous[0] <= 10:
                delta = energy - previous[1]
                if delta < 0:
                    maximum = read_number(zone / "max_energy_range_uj")
                    delta = delta + maximum if maximum is not None else -1
                if delta >= 0:
                    watts = round(delta / (now - previous[0]) / 1_000_000, 2)
            packages[name] = watts
        if packages:
            watts = sum(packages.values()) if all(value is not None for value in packages.values()) else None
            cpu = {"watts": round(watts, 2) if watts is not None else None, "status": "available" if watts is not None else "warming_up", "source": "RAPL CPU package domains", "partial": bool(detected - packages.keys())}
        else:
            cpu = {"watts": None, "status": "permission_denied" if denied else "unavailable", "source": "RAPL CPU package domains", "partial": False}

        meters = []
        for chip in sorted((self.sys / "class/hwmon").glob("hwmon*")):
            driver = read_text(chip / "name") or ""
            # Preserve the sensor's scope; a PSU's total output is not wall/AC input.
            if driver in ("corsairpsu", "corsair-psu"):
                value = read_number(chip / "power1_input")
                if value is not None and value >= 0:
                    meters.append({"watts": round(value / 1_000_000, 2), "label": "PSU reported total power", "source": driver})
            elif driver.startswith("power_meter"):
                for sensor in sorted(chip.glob("power*_average")):
                    prefix = sensor.name.replace("_average", "")
                    if read_number(chip / f"{prefix}_is_battery") != 0:
                        continue
                    value = read_number(sensor)
                    if value is not None and value >= 0:
                        meters.append({"watts": round(value / 1_000_000, 2), "label": "ACPI meter power", "source": driver})

        batteries, ac_states = [], []
        for supply in sorted((self.sys / "class/power_supply").glob("*")):
            kind = read_text(supply / "type")
            if kind in ("Mains", "USB", "USB_C", "USB_PD"):
                online = read_number(supply / "online")
                if online is not None:
                    ac_states.append(bool(online))
            elif kind == "Battery":
                power = read_number(supply / "power_now")
                if power is None:
                    current, voltage = read_number(supply / "current_now"), read_number(supply / "voltage_now")
                    if current is not None and voltage is not None:
                        power = current * voltage / 1_000_000
                batteries.append({"name": supply.name, "watts": round(abs(power) / 1_000_000, 2) if power is not None else None, "status": read_text(supply / "status") or "Unknown", "percent": read_number(supply / "capacity")})
        return {"cpu": cpu, "meters": meters, "batteries": batteries, "ac_connected": any(ac_states) if ac_states else None}

    def snapshot(self) -> dict:
        with self.lock:
            now, timestamp = time.monotonic(), time.time()
            elapsed = now - self.last_time if self.last_time is not None else None
            if self.cached is not None and elapsed is not None and elapsed < 1.5:
                return copy.deepcopy(self.cached)
            previous_cpu = self.previous_cpu if elapsed is not None and elapsed <= 10 else {}
            counters = cpu_counters(read_text(self.proc / "stat") or "")
            cpu = {"percent": cpu_percent(counters["cpu"], previous_cpu.get("cpu")) if "cpu" in counters else None, "logical_cpus": max(0, len(counters) - 1), "model": self.cpu_model}
            self.previous_cpu = counters
            memory, swap = memory_stats(read_text(self.proc / "meminfo") or "")
            uptime = read_text(self.proc / "uptime") or ""
            try:
                uptime_seconds = float(uptime.split()[0])
            except (ValueError, IndexError):
                uptime_seconds = None
            try:
                usage = shutil.disk_usage(self.disk)
                storage = {"total_bytes": usage.total, "used_bytes": usage.used, "free_bytes": usage.free, "percent": round(usage.used / usage.total * 100, 1) if usage.total else None, "mount": str(self.disk)}
            except OSError:
                storage = {"total_bytes": None, "used_bytes": None, "free_bytes": None, "percent": None, "mount": str(self.disk)}
            network = self._network_counters()
            shared = network.keys() & self.previous_network.keys()
            rates = None
            if shared and elapsed is not None and 0 < elapsed <= 10:
                rates = [sum(max(0, network[name][direction] - self.previous_network[name][direction]) for name in shared) / elapsed for direction in (0, 1)]
            self.previous_network = network
            self.last_time = now
            self.history.append({"timestamp": timestamp, "cpu": cpu["percent"], "memory": memory["percent"]})
            while self.history and timestamp - self.history[0]["timestamp"] > 120:
                self.history.popleft()
            self.cached = {
                "ok": True, "timestamp": timestamp, "interval_seconds": 2,
                "cpu": cpu, "memory": memory, "swap": swap, "storage": storage,
                "temperature": self._temperature(), "uptime_seconds": uptime_seconds,
                "network": {"interfaces": sorted(network), "rx_bytes_per_second": round(rates[0]) if rates else None, "tx_bytes_per_second": round(rates[1]) if rates else None},
                "power": self._power(now), "history": list(self.history),
            }
            return copy.deepcopy(self.cached)
