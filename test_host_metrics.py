"""Host telemetry calculations and sensor-scope regression tests; no hardware writes."""
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from host_metrics import HostMonitor, cpu_counters, cpu_percent, memory_stats


class HostMetricTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.proc, self.sys = self.root / 'proc', self.root / 'sys'
        self.write('proc/stat', 'cpu 100 0 100 700 100 0 0 0 50 0\ncpu0 100 0 100 700 100 0 0 0 50 0')
        self.write('proc/meminfo', 'MemTotal: 1000 kB\nMemAvailable: 400 kB\nMemFree: 20 kB\nSwapTotal: 500 kB\nSwapFree: 300 kB')
        self.write('proc/uptime', '12345.00 0')
        self.write('proc/net/dev', 'eth0: 1000 0 0 0 0 0 0 0 2000 0 0 0 0 0 0 0\nveth0: 99999 0 0 0 0 0 0 0 99999 0 0 0 0 0 0 0')
        (self.sys / 'class/net/eth0/device').mkdir(parents=True)
        self.monitor = HostMonitor(self.proc, self.sys, self.root)

    def write(self, path, value):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(str(value))
        return file

    def sample(self, monotonic, timestamp):
        with patch('host_metrics.time.monotonic', return_value=monotonic), patch('host_metrics.time.time', return_value=timestamp), patch('host_metrics.shutil.disk_usage', return_value=SimpleNamespace(total=1000, used=250, free=750)):
            return self.monitor.snapshot()

    def test_cpu_excludes_guest_double_counting_and_measures_deltas(self):
        counters = cpu_counters('cpu 100 10 20 200 5 2 3 0 60 5')
        self.assertEqual(counters['cpu'], (340, 205))
        self.assertIsNone(cpu_percent((100, 50), None))
        self.assertEqual(cpu_percent((120, 60), (100, 50)), 50)
        self.assertIsNone(cpu_percent((100, 50), (100, 50)))

    def test_memory_uses_available_ram_and_counts_swap(self):
        memory, swap = memory_stats((self.proc / 'meminfo').read_text())
        self.assertEqual(memory['used_bytes'], 600 * 1024)
        self.assertEqual(memory['percent'], 60)
        self.assertEqual(swap['used_bytes'], 200 * 1024)
        self.assertEqual(swap['percent'], 40)

    def test_cache_does_not_fabricate_samples_or_share_mutable_data(self):
        first = self.sample(100, 1000)
        first['cpu']['percent'] = 99
        again = self.sample(100.5, 1000.5)
        self.assertIsNone(again['cpu']['percent'])
        self.assertEqual(len(again['history']), 1)

    def test_cpu_and_network_rates_use_elapsed_time_and_physical_adapters(self):
        first = self.sample(100, 1000)
        self.assertIsNone(first['network']['rx_bytes_per_second'])
        self.write('proc/stat', 'cpu 150 0 150 750 150 0 0 0 75 0\ncpu0 150 0 150 750 150 0 0 0 75 0')
        self.write('proc/net/dev', 'eth0: 5000 0 0 0 0 0 0 0 4000 0 0 0 0 0 0 0\nveth0: 999999 0 0 0 0 0 0 0 999999 0 0 0 0 0 0 0')
        result = self.sample(102, 1002)
        self.assertEqual(result['cpu']['percent'], 50)
        self.assertEqual(result['network']['interfaces'], ['eth0'])
        self.assertEqual(result['network']['rx_bytes_per_second'], 2000)
        self.assertEqual(result['network']['tx_bytes_per_second'], 1000)

    def test_old_history_expires_and_long_gaps_require_new_baselines(self):
        self.sample(100, 1000)
        result = self.sample(230, 1130)
        self.assertEqual(len(result['history']), 1)
        self.assertIsNone(result['cpu']['percent'])
        self.assertIsNone(result['network']['rx_bytes_per_second'])

    def test_temperature_uses_cpu_package_not_storage_or_core_max(self):
        self.write('sys/class/hwmon/hwmon0/name', 'coretemp')
        self.write('sys/class/hwmon/hwmon0/temp1_label', 'Package id 0')
        self.write('sys/class/hwmon/hwmon0/temp1_input', 65000)
        self.write('sys/class/hwmon/hwmon0/temp2_label', 'Core 0')
        self.write('sys/class/hwmon/hwmon0/temp2_input', 80000)
        self.write('sys/class/hwmon/hwmon1/name', 'nvme')
        self.write('sys/class/hwmon/hwmon1/temp1_input', 99000)
        self.assertEqual(self.monitor._temperature()['celsius'], 65)

    def test_rapl_does_not_add_core_domains_or_duplicate_package_drivers(self):
        for zone, name in [('intel-rapl:0', 'package-0'), ('intel-rapl-mmio:0', 'package-0'), ('intel-rapl:0:0', 'core')]:
            self.write(f'sys/class/powercap/{zone}/name', name)
            self.write(f'sys/class/powercap/{zone}/energy_uj', 1_000_000)
        self.assertEqual(self.monitor._power(100)['cpu']['status'], 'warming_up')
        for zone in ['intel-rapl:0', 'intel-rapl-mmio:0', 'intel-rapl:0:0']:
            self.write(f'sys/class/powercap/{zone}/energy_uj', 5_000_000)
        self.assertEqual(self.monitor._power(102)['cpu']['watts'], 2)

    def test_rapl_counter_wrap_and_permission_denied(self):
        base = 'sys/class/powercap/intel-rapl:0'
        self.write(f'{base}/name', 'package-0')
        self.write(f'{base}/energy_uj', 9_000_000)
        self.write(f'{base}/max_energy_range_uj', 10_000_000)
        self.monitor._power(100)
        self.write(f'{base}/energy_uj', 1_000_000)
        self.assertEqual(self.monitor._power(102)['cpu']['watts'], 1)
        original = Path.read_text
        def guarded(path, *args, **kwargs):
            if path.name == 'energy_uj':
                raise PermissionError('restricted by kernel')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', guarded):
            result = self.monitor._power(104)
        self.assertIsNone(result['cpu']['watts'])
        self.assertEqual(result['cpu']['status'], 'permission_denied')

    def test_battery_zero_is_not_reported_as_psu_power(self):
        self.write('sys/class/power_supply/BAT0/type', 'Battery')
        self.write('sys/class/power_supply/BAT0/status', 'Full')
        self.write('sys/class/power_supply/BAT0/power_now', 0)
        self.write('sys/class/power_supply/AC/type', 'Mains')
        self.write('sys/class/power_supply/AC/online', 1)
        result = self.monitor._power(100)
        self.assertEqual(result['meters'], [])
        self.assertEqual(result['batteries'][0]['watts'], 0)
        self.assertTrue(result['ac_connected'])

    def test_battery_current_voltage_conversion_and_psu_units(self):
        self.write('sys/class/power_supply/BAT0/type', 'Battery')
        self.write('sys/class/power_supply/BAT0/current_now', 1_000_000)
        self.write('sys/class/power_supply/BAT0/voltage_now', 12_000_000)
        self.write('sys/class/hwmon/hwmon0/name', 'corsairpsu')
        self.write('sys/class/hwmon/hwmon0/power1_input', 200_000_000)
        result = self.monitor._power(100)
        self.assertEqual(result['batteries'][0]['watts'], 12)
        self.assertEqual(result['meters'][0]['watts'], 200)
        self.assertNotIn('AC input', result['meters'][0]['label'])

    def test_missing_hardware_is_unavailable_not_estimated(self):
        missing = HostMonitor(self.root / 'missing-proc', self.root / 'missing-sys')
        result = missing.snapshot()
        self.assertIsNone(result['cpu']['percent'])
        self.assertIsNone(result['memory']['percent'])
        self.assertIsNone(result['temperature']['celsius'])
        self.assertEqual(result['power']['meters'], [])
        self.assertIsNone(result['uptime_seconds'])


if __name__ == '__main__':
    unittest.main()
