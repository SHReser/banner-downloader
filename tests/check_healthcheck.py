import json
import os
from pathlib import Path
import time
import tempfile
import unittest
from unittest.mock import patch

import healthcheck


class HealthcheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "health.json"
        self.env = patch.dict(os.environ, {"BANNER_BOT_HEALTH_PATH": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.ticks = 12345
        self.pid = os.getpid()
        self.write()

    def write(self, **updates):
        data = {"pid": self.pid, "start_ticks": self.ticks, "poll": __import__("time").time(), "version": "test"}
        data.update(updates)
        self.path.write_text(json.dumps(data))

    def test_recent_marker_matches_process_start_ticks(self):
        with patch.object(healthcheck, "_start_ticks", return_value=self.ticks):
            self.assertEqual(healthcheck.main(), 0)

    def test_stale_future_and_nonfinite_timestamps_fail(self):
        now = __import__("time").time()
        for poll in (now - 181, now + 6, float("nan"), float("inf"), "1", True):
            with self.subTest(poll=poll):
                self.write(poll=poll)
                with patch.object(healthcheck, "_start_ticks", return_value=self.ticks):
                    self.assertEqual(healthcheck.main(), 1)

    def test_exact_age_and_future_skew_boundaries(self):
        for poll in (1000.0 - healthcheck.MAX_AGE, 1000.0 + healthcheck.MAX_FUTURE_SKEW):
            self.write(poll=poll)
            with patch.object(healthcheck.time, "time", return_value=1000.0), \
                 patch.object(healthcheck, "_start_ticks", return_value=self.ticks):
                self.assertEqual(healthcheck.main(), 0)
        for poll in (1000.0 - healthcheck.MAX_AGE - 0.001,
                     1000.0 + healthcheck.MAX_FUTURE_SKEW + 0.001):
            self.write(poll=poll)
            with patch.object(healthcheck.time, "time", return_value=1000.0), \
                 patch.object(healthcheck, "_start_ticks", return_value=self.ticks):
                self.assertEqual(healthcheck.main(), 1)

    def test_pid_reuse_and_missing_process_fail(self):
        self.write()
        with patch.object(healthcheck, "_start_ticks", return_value=self.ticks + 1):
            self.assertEqual(healthcheck.main(), 1)
        with patch.object(healthcheck, "_start_ticks", return_value=None):
            self.assertEqual(healthcheck.main(), 1)

    def test_bad_shapes_pids_and_oversized_file_fail(self):
        for value in ([], None, {"pid": True, "start_ticks": 1, "poll": 1},
                      {"pid": 0, "start_ticks": 1, "poll": 1},
                      {"pid": 999999999999999999999, "start_ticks": 1, "poll": 1},
                      {"pid": self.pid, "start_ticks": 1, "poll": 1e999}):
            self.path.write_text(json.dumps(value))
            self.assertEqual(healthcheck.main(), 1)
        self.path.write_bytes(b" " * (healthcheck.MAX_MARKER_BYTES + 1))
        self.assertEqual(healthcheck.main(), 1)

    def test_pid_and_start_ticks_bounds_are_strict(self):
        self.write(pid=healthcheck.MAX_PID)
        with patch.object(healthcheck, "_start_ticks", return_value=self.ticks):
            self.assertEqual(healthcheck.main(), 0)
        for pid in (healthcheck.MAX_PID + 1, -1, 1.5):
            self.write(pid=pid)
            self.assertEqual(healthcheck.main(), 1)
        for ticks in (None, True, 0, -1, "12345"):
            self.write(start_ticks=ticks)
            self.assertEqual(healthcheck.main(), 1)

    def test_exact_size_and_invalid_utf8(self):
        payload = json.dumps({"pid": self.pid, "start_ticks": self.ticks,
                              "poll": time.time(), "version": "x"}).encode()
        self.assertLessEqual(len(payload), healthcheck.MAX_MARKER_BYTES)
        self.path.write_bytes(payload + b" " * (healthcheck.MAX_MARKER_BYTES - len(payload)))
        with patch.object(healthcheck, "_start_ticks", return_value=self.ticks):
            self.assertEqual(healthcheck.main(), 0)
        self.path.write_bytes(b"\xff")
        self.assertEqual(healthcheck.main(), 1)

    def test_fifo_fails_without_blocking(self):
        self.path.unlink(missing_ok=True)
        os.mkfifo(self.path)
        started = time.monotonic()
        self.assertEqual(healthcheck.main(), 1)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_proc_stat_start_ticks_parsing(self):
        fields = ["S", *(["1"] * 18), "9876"]
        proc_stat = "42 (worker with ) paren) " + " ".join(fields)
        with patch.object(Path, "read_text", return_value=proc_stat):
            self.assertEqual(healthcheck._start_ticks(42), 9876)
        for malformed in ("42 (worker) Z", "42 (worker) S", "42 (worker) S " + " ".join(["1"] * 18 + ["bad"])):
            with patch.object(Path, "read_text", return_value=malformed):
                self.assertIsNone(healthcheck._start_ticks(42))
        with patch.object(Path, "read_text", side_effect=OSError):
            self.assertIsNone(healthcheck._start_ticks(42))

    def test_missing_and_corrupt_files_fail(self):
        self.path.write_text("not json")
        self.assertEqual(healthcheck.main(), 1)
        self.path.unlink()
        self.assertEqual(healthcheck.main(), 1)

if __name__ == "__main__":
    unittest.main()
