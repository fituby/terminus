import tempfile
import unittest
from pathlib import Path

from terminus.cpu import cgroup_cpu_quota, physical_cores, thread_limit


class CpuQuotaTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp_dir.name)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_v2(self):
        (self.root / 'cpu.max').write_text('400000 100000\n')
        self.assertEqual(cgroup_cpu_quota(self.root), 4)
        (self.root / 'cpu.max').write_text('150000 100000\n')
        self.assertEqual(cgroup_cpu_quota(self.root), 1)
        (self.root / 'cpu.max').write_text('50000 100000\n')
        self.assertEqual(cgroup_cpu_quota(self.root), 1)

    def test_v2_unlimited(self):
        (self.root / 'cpu.max').write_text('max 100000\n')
        self.assertIsNone(cgroup_cpu_quota(self.root))

    def test_v1(self):
        (self.root / 'cpu').mkdir()
        (self.root / 'cpu' / 'cpu.cfs_quota_us').write_text('600000\n')
        (self.root / 'cpu' / 'cpu.cfs_period_us').write_text('100000\n')
        self.assertEqual(cgroup_cpu_quota(self.root), 6)
        (self.root / 'cpu' / 'cpu.cfs_quota_us').write_text('-1\n')
        self.assertIsNone(cgroup_cpu_quota(self.root))

    def test_no_cgroup(self):
        self.assertIsNone(cgroup_cpu_quota(self.root))


class PhysicalCoresTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self.cgroup = self.tmp / 'cgroup'
        self.cpus = self.tmp / 'cpu'
        self.cgroup.mkdir()
        self.cpus.mkdir()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def add_cpus(self, cores, smt=2, name='core_cpus_list'):
        for core in range(cores):
            siblings = ','.join(str(core + i * cores) for i in range(smt))
            for i in range(smt):
                topology = self.cpus / f'cpu{core + i * cores}' / 'topology'
                topology.mkdir(parents=True)
                (topology / name).write_text(siblings + '\n')
        (self.cpus / 'cpufreq').mkdir()

    def test_counts_cores_not_threads(self):
        self.add_cpus(6)
        self.assertEqual(physical_cores(self.cpus), 6)
        self.assertEqual(physical_cores(self.cpus, allowed={0, 6, 1}), 2)

    def test_older_kernels(self):
        self.add_cpus(4, name='thread_siblings_list')
        self.assertEqual(physical_cores(self.cpus), 4)

    def test_unknown(self):
        self.assertIsNone(physical_cores(self.cpus))
        self.assertIsNone(physical_cores(self.tmp / 'missing'))

    def test_limit_is_capped_at_physical_cores(self):
        self.add_cpus(6)
        (self.cgroup / 'cpu.max').write_text('1200000 100000\n')
        self.assertEqual(thread_limit(self.cgroup, self.cpus, set(range(12))), 6)
        (self.cgroup / 'cpu.max').write_text('400000 100000\n')
        self.assertEqual(thread_limit(self.cgroup, self.cpus, set(range(12))), 4)

    def test_no_limit_leaves_choice_to_llama(self):
        self.add_cpus(6)
        self.assertIsNone(thread_limit(self.cgroup, self.cpus, set(range(12))))

    def test_limit_without_topology(self):
        (self.cgroup / 'cpu.max').write_text('1200000 100000\n')
        self.assertEqual(thread_limit(self.cgroup, self.cpus, set(range(12))), 12)


if __name__ == '__main__':
    unittest.main()
