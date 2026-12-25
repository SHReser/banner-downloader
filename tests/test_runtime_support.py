import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import runtime_support


class RuntimeSupportTests(unittest.TestCase):
    def test_limits_validate_integer_bounds(self):
        self.assertEqual(runtime_support.limits({}), (3, 15))
        self.assertEqual(runtime_support.limits({'download_concurrency': 2, 'download_queue_limit': 2}), (2, 2))
        for cfg in ({'download_concurrency': 0}, {'download_concurrency': 4, 'download_queue_limit': 3}, {'download_queue_limit': True}, {'download_concurrency': 1.0}):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                runtime_support.limits(cfg)

    def test_size_policies_boundaries(self):
        self.assertEqual(runtime_support.interval(0), 1.0)
        self.assertEqual(runtime_support.interval(runtime_support.MIB), 1.5)
        self.assertEqual(runtime_support.interval(10 * runtime_support.MIB), 2.0)
        self.assertEqual(runtime_support.interval(100 * runtime_support.MIB), 2.5)
        self.assertEqual(runtime_support.parallel_limit(None), 2)
        self.assertEqual(runtime_support.parallel_limit(10 * runtime_support.MIB - 1), 3)
        self.assertEqual(runtime_support.parallel_limit(10 * runtime_support.MIB), 2)
        self.assertEqual(runtime_support.parallel_limit(50 * runtime_support.MIB), 1)

    def test_reap_work_removes_only_old_job_directories(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / f'banner-bot-jobs-{os.getuid()}'
            root.mkdir(mode=0o700)
            old = root / 'job-old'; old.mkdir(); (old / 'payload').write_text('x')
            fresh = root / 'job-fresh'; fresh.mkdir(); (fresh / 'payload').write_text('y')
            os.utime(old, (10, 10))
            now = 10 + runtime_support.DAY + 1
            with patch('runtime_support.tempfile.gettempdir', return_value=temp):
                runtime_support.reap_work(now=now)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())

    def test_reap_work_ignores_symlink_jobs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / f'banner-bot-jobs-{os.getuid()}'; root.mkdir(mode=0o700)
            target = Path(temp) / 'target'; target.mkdir(); (target / 'keep').write_text('x')
            link = root / 'job-link'; link.symlink_to(target, target_is_directory=True)
            os.utime(link, (10, 10), follow_symlinks=False)
            with patch('runtime_support.tempfile.gettempdir', return_value=temp):
                runtime_support.reap_work(now=10 + runtime_support.DAY + 1)
            self.assertTrue(link.is_symlink())
            self.assertTrue((target / 'keep').exists())


if __name__ == '__main__':
    unittest.main()
