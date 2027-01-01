#!/usr/bin/env python3
"""Tests for adaptive_scaler.py — AdaptiveWorkerScaler, ResourceLockScheduler, OOMReaper.

Run with:
    python3 -m unittest discover -s tests -p 'test_adaptive_scaler*' -v
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from adaptive_scaler import (
    AdaptiveWorkerScaler,
    ResourceLockScheduler,
    OOMReaper,
    get_load_avg,
    get_swap_used_gb,
    get_process_rss_mb,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. ResourceLockScheduler
# ─────────────────────────────────────────────────────────────────────────────

class TestResourceLockScheduler(unittest.TestCase):

    def setUp(self):
        self.sched = ResourceLockScheduler()

    def test_can_acquire_when_free(self):
        self.assertTrue(self.sched.can_acquire("repo-a"))

    def test_acquire_returns_true_when_free(self):
        self.assertTrue(self.sched.acquire("repo-a", pid=100))

    def test_acquire_returns_false_when_held(self):
        self.sched.acquire("repo-a", pid=100)
        self.assertFalse(self.sched.acquire("repo-a", pid=200))

    def test_can_acquire_false_when_held(self):
        self.sched.acquire("repo-a", pid=100)
        self.assertFalse(self.sched.can_acquire("repo-a"))

    def test_release_frees_lock(self):
        self.sched.acquire("repo-a", pid=100)
        self.sched.release(pid=100)
        self.assertTrue(self.sched.can_acquire("repo-a"))

    def test_different_repos_independent(self):
        self.sched.acquire("repo-a", pid=100)
        self.assertTrue(self.sched.can_acquire("repo-b"))
        self.assertTrue(self.sched.acquire("repo-b", pid=200))

    def test_release_unknown_pid_noop(self):
        self.sched.release(pid=9999)  # Should not raise

    def test_active_locks_returns_dict(self):
        self.sched.acquire("repo-x", pid=42)
        locks = self.sched.active_locks()
        self.assertIn("repo-x", locks)
        self.assertEqual(locks["repo-x"], 42)

    def test_release_removes_from_active_locks(self):
        self.sched.acquire("repo-y", pid=55)
        self.sched.release(pid=55)
        self.assertNotIn("repo-y", self.sched.active_locks())

    def test_thread_safety(self):
        errors = []
        def acquire_release(repo, pid):
            try:
                self.sched.acquire(repo, pid)
                time.sleep(0.01)
                self.sched.release(pid)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=acquire_release, args=(f"repo-{i}", 1000+i)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])


# ─────────────────────────────────────────────────────────────────────────────
# 2. OOMReaper
# ─────────────────────────────────────────────────────────────────────────────

class TestOOMReaper(unittest.TestCase):

    def test_register_unregister_noop(self):
        reaper = OOMReaper(max_rss_mb=1024, poll_interval=999)
        reaper.register(pid=12345)
        reaper.unregister(pid=12345)
        reaper.stop()

    @patch("adaptive_scaler.get_process_rss_mb", return_value=3000.0)
    @patch("adaptive_scaler.os.kill")
    def test_kills_process_exceeding_limit(self, mock_kill, mock_rss):
        reaper = OOMReaper(max_rss_mb=1024, poll_interval=0.05)
        reaper.register(pid=99999)
        time.sleep(0.2)  # Let the reaper poll
        reaper.stop()
        mock_kill.assert_called_with(99999, signal.SIGKILL)

    @patch("adaptive_scaler.get_process_rss_mb", return_value=100.0)
    @patch("adaptive_scaler.os.kill")
    def test_does_not_kill_within_limit(self, mock_kill, mock_rss):
        reaper = OOMReaper(max_rss_mb=1024, poll_interval=0.05)
        reaper.register(pid=88888)
        time.sleep(0.2)
        reaper.stop()
        mock_kill.assert_not_called()

    @patch("adaptive_scaler.get_process_rss_mb", return_value=3000.0)
    @patch("adaptive_scaler.os.kill", side_effect=ProcessLookupError())
    def test_handles_process_already_gone(self, mock_kill, mock_rss):
        reaper = OOMReaper(max_rss_mb=1024, poll_interval=0.05)
        reaper.register(pid=77777)
        time.sleep(0.2)
        reaper.stop()
        # Should not raise


# ─────────────────────────────────────────────────────────────────────────────
# 3. AdaptiveWorkerScaler — pressure checks
# ─────────────────────────────────────────────────────────────────────────────

class TestAdaptiveWorkerScalerPressure(unittest.TestCase):

    def _make_scaler(self, max_workers=4, load_limit=8.0, swap_limit_gb=4.0):
        s = AdaptiveWorkerScaler(
            max_workers=max_workers,
            load_limit=load_limit,
            swap_limit_gb=swap_limit_gb,
            poll_interval=999,
        )
        return s

    @patch("adaptive_scaler.get_load_avg", return_value=2.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=1.0)
    def test_can_spawn_when_no_pressure(self, mock_swap, mock_load):
        s = self._make_scaler()
        ok, reason = s.can_spawn(resource_lock="repo-a")
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=15.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=1.0)
    def test_cannot_spawn_high_load(self, mock_swap, mock_load):
        s = self._make_scaler(load_limit=8.0)
        ok, reason = s.can_spawn()
        self.assertFalse(ok)
        self.assertIn("load", reason)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=2.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=8.0)
    def test_cannot_spawn_high_swap(self, mock_swap, mock_load):
        s = self._make_scaler(swap_limit_gb=4.0)
        ok, reason = s.can_spawn()
        self.assertFalse(ok)
        self.assertIn("swap", reason)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_cannot_spawn_at_max_workers(self, mock_swap, mock_load):
        s = self._make_scaler(max_workers=2)
        s.register_worker(pid=100, resource_lock="repo-a")
        s.register_worker(pid=101, resource_lock="repo-b")
        ok, reason = s.can_spawn(resource_lock="repo-c")
        self.assertFalse(ok)
        self.assertIn("max_workers", reason)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_cannot_spawn_same_resource_lock(self, mock_swap, mock_load):
        s = self._make_scaler(max_workers=4)
        s.register_worker(pid=200, resource_lock="repo-shared")
        ok, reason = s.can_spawn(resource_lock="repo-shared")
        self.assertFalse(ok)
        self.assertIn("resource_lock", reason)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_can_spawn_after_release(self, mock_swap, mock_load):
        s = self._make_scaler(max_workers=1)
        s.register_worker(pid=300, resource_lock="repo-solo")
        ok, _ = s.can_spawn(resource_lock="repo-solo")
        self.assertFalse(ok)
        s.release_worker(pid=300)
        ok, reason = s.can_spawn(resource_lock="repo-solo")
        self.assertTrue(ok)
        s.stop()


# ─────────────────────────────────────────────────────────────────────────────
# 4. AdaptiveWorkerScaler — register/release
# ─────────────────────────────────────────────────────────────────────────────

class TestAdaptiveWorkerScalerWorkerTracking(unittest.TestCase):

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_current_concurrency_tracks_workers(self, *_):
        s = AdaptiveWorkerScaler(max_workers=4, poll_interval=999)
        self.assertEqual(s.current_concurrency(), 0)
        s.register_worker(pid=1, resource_lock="r1")
        self.assertEqual(s.current_concurrency(), 1)
        s.register_worker(pid=2, resource_lock="r2")
        self.assertEqual(s.current_concurrency(), 2)
        s.release_worker(pid=1)
        self.assertEqual(s.current_concurrency(), 1)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_release_unknown_pid_noop(self, *_):
        s = AdaptiveWorkerScaler(max_workers=4, poll_interval=999)
        s.release_worker(pid=99999)  # Should not raise
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_max_workers_1_is_honored(self, *_):
        s = AdaptiveWorkerScaler(max_workers=1, poll_interval=999)
        s.register_worker(pid=500, resource_lock="repo-x")
        ok, _ = s.can_spawn(resource_lock="repo-y")
        self.assertFalse(ok)
        s.stop()


# ─────────────────────────────────────────────────────────────────────────────
# 5. AdaptiveWorkerScaler — target_concurrency
# ─────────────────────────────────────────────────────────────────────────────

class TestTargetConcurrency(unittest.TestCase):

    @patch("adaptive_scaler.get_load_avg", return_value=15.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_target_is_1_under_pressure(self, *_):
        s = AdaptiveWorkerScaler(max_workers=4, load_limit=8.0, poll_interval=999)
        self.assertEqual(s.target_concurrency(), 1)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_target_scales_up_after_delay(self, *_):
        s = AdaptiveWorkerScaler(
            max_workers=4, load_limit=8.0,
            scale_up_delay_sec=0.0,  # No delay for test
            poll_interval=999,
        )
        s._pressure_clear_since = time.monotonic() - 1.0  # Simulate cleared
        t = s.target_concurrency()
        self.assertEqual(t, 4)
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=1.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=0.5)
    def test_target_is_half_max_before_delay_expires(self, *_):
        s = AdaptiveWorkerScaler(
            max_workers=4, load_limit=8.0,
            scale_up_delay_sec=3600.0,  # Long delay — won't expire
            poll_interval=999,
        )
        s._pressure_clear_since = time.monotonic()
        t = s.target_concurrency()
        self.assertLessEqual(t, 2)
        s.stop()


# ─────────────────────────────────────────────────────────────────────────────
# 6. AdaptiveWorkerScaler — status()
# ─────────────────────────────────────────────────────────────────────────────

class TestAdaptiveWorkerScalerStatus(unittest.TestCase):

    @patch("adaptive_scaler.get_load_avg", return_value=3.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=1.0)
    def test_status_has_required_keys(self, *_):
        s = AdaptiveWorkerScaler(max_workers=4, poll_interval=999)
        st = s.status()
        for key in ("active_workers", "max_workers", "target_concurrency",
                    "under_pressure", "pressure_reason", "load_avg",
                    "swap_used_gb", "active_locks"):
            self.assertIn(key, st, f"Missing key: {key}")
        s.stop()

    @patch("adaptive_scaler.get_load_avg", return_value=3.0)
    @patch("adaptive_scaler.get_swap_used_gb", return_value=1.0)
    def test_status_reflects_registered_workers(self, *_):
        s = AdaptiveWorkerScaler(max_workers=4, poll_interval=999)
        s.register_worker(pid=700, resource_lock="repo-status")
        st = s.status()
        self.assertEqual(st["active_workers"], 1)
        self.assertIn("repo-status", st["active_locks"])
        s.stop()


# ─────────────────────────────────────────────────────────────────────────────
# 7. System metric helpers (smoke tests)
# ─────────────────────────────────────────────────────────────────────────────

class TestSystemMetrics(unittest.TestCase):

    def test_get_load_avg_returns_float(self):
        val = get_load_avg()
        self.assertIsInstance(val, float)
        self.assertGreaterEqual(val, 0.0)

    def test_get_swap_used_gb_returns_float(self):
        val = get_swap_used_gb()
        self.assertIsInstance(val, float)
        self.assertGreaterEqual(val, 0.0)

    def test_get_process_rss_mb_own_process(self):
        rss = get_process_rss_mb(os.getpid())
        # Our own process must use at least 1MB
        self.assertGreater(rss, 0.0)

    def test_get_process_rss_mb_dead_pid(self):
        rss = get_process_rss_mb(pid=999999999)
        self.assertEqual(rss, 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
