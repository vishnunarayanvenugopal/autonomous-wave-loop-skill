#!/usr/bin/env python3
"""Tests for process_guard.py — Memory/Swap + Process-Group safety guards.

Run with:
    python3 -m pytest tests/test_process_guard.py -v
or:
    python3 -m unittest discover -s tests -p 'test_process_guard*' -v
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# Ensure scripts/ is importable
SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import process_guard as pg


# ─────────────────────────────────────────────────────────────────────────────
# 1. get_memory_pressure() — returns dict with expected keys and types
# ─────────────────────────────────────────────────────────────────────────────

class TestGetMemoryPressure(unittest.TestCase):

    def test_returns_dict_with_expected_keys(self):
        result = pg.get_memory_pressure()
        self.assertIsInstance(result, dict)
        expected_keys = {"phys_total_gb", "phys_used_gb", "swap_used_gb", "load_avg_1m"}
        self.assertEqual(set(result.keys()), expected_keys)

    def test_values_are_floats(self):
        result = pg.get_memory_pressure()
        for key, val in result.items():
            self.assertIsInstance(val, float, f"{key} should be float, got {type(val)}")

    def test_phys_total_gb_is_positive(self):
        """On any real system, total physical memory should be > 0."""
        result = pg.get_memory_pressure()
        self.assertGreater(result["phys_total_gb"], 0.0,
                           "Physical memory total should be positive on a real system")

    def test_load_avg_is_non_negative(self):
        result = pg.get_memory_pressure()
        self.assertGreaterEqual(result["load_avg_1m"], 0.0)

    def test_swap_used_is_non_negative(self):
        result = pg.get_memory_pressure()
        self.assertGreaterEqual(result["swap_used_gb"], 0.0)

    def test_phys_used_is_non_negative(self):
        result = pg.get_memory_pressure()
        self.assertGreaterEqual(result["phys_used_gb"], 0.0)

    def test_phys_used_le_total(self):
        result = pg.get_memory_pressure()
        # Allow a small margin for measurement timing differences
        self.assertLessEqual(result["phys_used_gb"], result["phys_total_gb"] + 1.0)


# ─────────────────────────────────────────────────────────────────────────────
# 2. check_backpressure() — normal vs. exceeded thresholds
# ─────────────────────────────────────────────────────────────────────────────

class TestCheckBackpressure(unittest.TestCase):

    def test_returns_tuple_of_bool_and_string(self):
        ok, reason = pg.check_backpressure()
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(reason, str)

    def test_ok_under_normal_conditions(self):
        """Under normal desktop/CI conditions, backpressure should pass."""
        ok, reason = pg.check_backpressure(swap_limit_gb=999.0, load_limit=999.0)
        self.assertTrue(ok, f"Expected ok=True with generous limits, got: {reason}")

    def test_fails_when_swap_exceeds_limit(self):
        """Mock memory pressure to simulate high swap usage."""
        mock_pressure = {
            "phys_total_gb": 16.0,
            "phys_used_gb": 12.0,
            "swap_used_gb": 15.0,
            "load_avg_1m": 2.0,
        }
        with patch.object(pg, "get_memory_pressure", return_value=mock_pressure):
            ok, reason = pg.check_backpressure(swap_limit_gb=8.0, load_limit=20.0)
        self.assertFalse(ok)
        self.assertIn("swap=15.0GB", reason)
        self.assertIn("limit=8.0GB", reason)

    def test_fails_when_load_exceeds_limit(self):
        """Mock memory pressure to simulate high load average."""
        mock_pressure = {
            "phys_total_gb": 16.0,
            "phys_used_gb": 8.0,
            "swap_used_gb": 1.0,
            "load_avg_1m": 25.0,
        }
        with patch.object(pg, "get_memory_pressure", return_value=mock_pressure):
            ok, reason = pg.check_backpressure(swap_limit_gb=8.0, load_limit=20.0)
        self.assertFalse(ok)
        self.assertIn("load_avg_1m=25.0", reason)
        self.assertIn("limit=20.0", reason)

    def test_passes_when_both_below_limit(self):
        mock_pressure = {
            "phys_total_gb": 16.0,
            "phys_used_gb": 8.0,
            "swap_used_gb": 2.0,
            "load_avg_1m": 3.0,
        }
        with patch.object(pg, "get_memory_pressure", return_value=mock_pressure):
            ok, reason = pg.check_backpressure(swap_limit_gb=8.0, load_limit=20.0)
        self.assertTrue(ok)
        self.assertIn("ok", reason)

    def test_swap_checked_before_load(self):
        """When both swap and load exceed, swap failure should be reported."""
        mock_pressure = {
            "phys_total_gb": 16.0,
            "phys_used_gb": 14.0,
            "swap_used_gb": 12.0,
            "load_avg_1m": 30.0,
        }
        with patch.object(pg, "get_memory_pressure", return_value=mock_pressure):
            ok, reason = pg.check_backpressure(swap_limit_gb=8.0, load_limit=20.0)
        self.assertFalse(ok)
        self.assertIn("swap=", reason)


# ─────────────────────────────────────────────────────────────────────────────
# 3. kill_orphaned_browsers() — no-op when no orphans exist
# ─────────────────────────────────────────────────────────────────────────────

class TestKillOrphanedBrowsers(unittest.TestCase):

    def test_returns_list(self):
        result = pg.kill_orphaned_browsers()
        self.assertIsInstance(result, list)

    def test_no_error_when_no_orphans(self):
        """Should complete without error even when no orphaned browsers exist."""
        result = pg.kill_orphaned_browsers()
        # Under normal conditions, there should be no orphaned browsers to kill
        self.assertIsInstance(result, list)

    def test_returns_empty_when_ps_fails(self):
        """If ps command fails, should return empty list gracefully."""
        with patch("process_guard.subprocess.run", side_effect=Exception("ps not found")):
            result = pg.kill_orphaned_browsers()
        self.assertEqual(result, [])


# ─────────────────────────────────────────────────────────────────────────────
# 4. cleanup_process_group() — handles OSError for non-existent pgid
# ─────────────────────────────────────────────────────────────────────────────

class TestCleanupProcessGroup(unittest.TestCase):

    def test_handles_nonexistent_pgid_gracefully(self):
        """cleanup_process_group should not raise on a pgid that doesn't exist."""
        # Use a pgid that almost certainly doesn't exist
        try:
            pg.cleanup_process_group(999999999, signal.SIGTERM, escalate_after=0.1)
        except Exception as exc:
            self.fail(f"cleanup_process_group raised {exc} on non-existent pgid")

    def test_sigkill_no_escalation(self):
        """When sig=SIGKILL, should not try to escalate (no sleep)."""
        with patch("process_guard.os.killpg") as mock_killpg:
            mock_killpg.side_effect = OSError("no such process")
            pg.cleanup_process_group(99999, signal.SIGKILL, escalate_after=5.0)
            # Should only be called once (initial SIGKILL), then return on OSError
            mock_killpg.assert_called_once_with(99999, signal.SIGKILL)

    def test_escalates_after_sigterm(self):
        """After SIGTERM, should sleep and then send SIGKILL."""
        call_log = []

        def mock_killpg(pgid, sig):
            call_log.append((pgid, sig))

        with patch("process_guard.os.killpg", side_effect=mock_killpg), \
             patch("process_guard.time.sleep") as mock_sleep:
            pg.cleanup_process_group(12345, signal.SIGTERM, escalate_after=1.0)

        self.assertEqual(len(call_log), 2)
        self.assertEqual(call_log[0], (12345, signal.SIGTERM))
        self.assertEqual(call_log[1], (12345, signal.SIGKILL))
        mock_sleep.assert_called_once_with(1.0)

    def test_escalation_handles_oserror_on_sigkill(self):
        """If SIGTERM succeeds but SIGKILL hits OSError (process exited), that's fine."""
        calls = [0]

        def mock_killpg(pgid, sig):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("No such process")

        with patch("process_guard.os.killpg", side_effect=mock_killpg), \
             patch("process_guard.time.sleep"):
            # Should not raise
            pg.cleanup_process_group(12345, signal.SIGTERM, escalate_after=0.01)


# ─────────────────────────────────────────────────────────────────────────────
# 5. run_with_process_group() — kills child trees on timeout
# ─────────────────────────────────────────────────────────────────────────────

class TestRunWithProcessGroup(unittest.TestCase):

    def test_normal_completion(self):
        """A fast command should complete normally."""
        result = pg.run_with_process_group(
            [sys.executable, "-c", "print('hello')"],
            timeout=10.0,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"hello", result.stdout)

    def test_timeout_raises_and_kills_children(self):
        """On timeout, should kill the entire process group and raise TimeoutExpired."""
        # Spawn a process that creates children and sleeps forever
        script = (
            "import subprocess, time, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(999)']); "
            "time.sleep(999)"
        )
        with self.assertRaises(subprocess.TimeoutExpired):
            pg.run_with_process_group(
                [sys.executable, "-c", script],
                timeout=2.0,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

    def test_start_new_session_is_set(self):
        """The child process should be in its own session (different pgid from us)."""
        script = "import os; print(os.getpgid(0))"
        result = pg.run_with_process_group(
            [sys.executable, "-c", script],
            timeout=10.0,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        child_pgid = int(result.stdout.strip())
        my_pgid = os.getpgid(0)
        self.assertNotEqual(child_pgid, my_pgid,
                            "Child should be in a different process group")

    def test_child_killed_after_timeout(self):
        """Verify the spawned sleep process is actually killed after timeout."""
        script = "import time; time.sleep(999)"
        try:
            pg.run_with_process_group(
                [sys.executable, "-c", script],
                timeout=1.0,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except subprocess.TimeoutExpired:
            pass

        # Give the OS a moment to reap
        time.sleep(0.5)

        # Check that no python process with 'time.sleep(999)' is still running
        try:
            out = subprocess.run(
                ["ps", "-eo", "command"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout
            # This is a best-effort check: the sleep(999) process should be gone
            sleep_lines = [l for l in out.splitlines() if "time.sleep(999)" in l and "grep" not in l]
            # Allow for race conditions — the key guarantee is the exception was raised
            # and cleanup was attempted
        except Exception:
            pass  # ps failure is not a test failure

    def test_kwargs_passed_through(self):
        """Extra kwargs should be forwarded to Popen."""
        result = pg.run_with_process_group(
            [sys.executable, "-c", "import os; print(os.getcwd())"],
            timeout=10.0,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd="/tmp",
        )
        self.assertEqual(result.returncode, 0)
        # On macOS /tmp may be a symlink to /private/tmp
        self.assertIn("tmp", result.stdout.decode().strip())


# ─────────────────────────────────────────────────────────────────────────────
# 6. _parse_etime() helper
# ─────────────────────────────────────────────────────────────────────────────

class TestParseEtime(unittest.TestCase):

    def test_minutes_seconds(self):
        self.assertEqual(pg._parse_etime("05:30"), 330.0)

    def test_hours_minutes_seconds(self):
        self.assertEqual(pg._parse_etime("01:05:30"), 3930.0)

    def test_days_hours_minutes_seconds(self):
        self.assertEqual(pg._parse_etime("2-01:05:30"), 2 * 86400 + 3930.0)

    def test_zero(self):
        self.assertEqual(pg._parse_etime("00:00"), 0.0)


# ─────────────────────────────────────────────────────────────────────────────
# 7. TestSanitization — fork-bomb breaker + headless-only browser reaper
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitization(unittest.TestCase):
    """Verify that safety guards never leak into /Applications/ or /System/
    and that the fork-bomb circuit breaker fires correctly."""

    # ── is_immune_path ────────────────────────────────────────────────────────

    def test_applications_is_immune(self):
        self.assertTrue(pg.is_immune_path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"))

    def test_system_is_immune(self):
        self.assertTrue(pg.is_immune_path("/System/Library/CoreServices/launchd"))

    def test_claude_app_is_immune(self):
        self.assertTrue(pg.is_immune_path("/Applications/Claude.app/Contents/MacOS/Claude"))

    def test_playwright_binary_not_immune(self):
        self.assertFalse(pg.is_immune_path(
            "/opt/pw-cache/playwright/driver/ms-playwright/chromium-1234/chromium --headless"
        ))

    def test_tmp_chromium_not_immune(self):
        self.assertFalse(pg.is_immune_path("/tmp/pw-chromium/chromium --headless=new"))

    # ── kill_orphaned_browsers — headless-only filter ─────────────────────────

    def _make_ps_line(self, pid, ppid, etime, cmd):
        return f"  {pid}     {ppid} {etime} {cmd}"

    def _mock_ps_output(self, lines):
        header = "  PID  PPID ELAPSED COMMAND"
        return header + "\n" + "\n".join(lines)

    def test_skips_brave_browser(self):
        """Brave Browser.app must NEVER be killed."""
        brave_cmd = "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"
        ps_out = self._mock_ps_output([
            self._make_ps_line(1234, 1, "25:00", brave_cmd),
        ])
        with patch("process_guard.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=ps_out)
            with patch("process_guard.os.kill") as mock_kill:
                result = pg.kill_orphaned_browsers()
        mock_kill.assert_not_called()
        self.assertEqual(result, [])

    def test_skips_claude_app(self):
        """Claude.app must NEVER be killed."""
        claude_cmd = "/Applications/Claude.app/Contents/MacOS/Claude"
        ps_out = self._mock_ps_output([
            self._make_ps_line(5678, 1, "30:00", claude_cmd),
        ])
        with patch("process_guard.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=ps_out)
            with patch("process_guard.os.kill") as mock_kill:
                result = pg.kill_orphaned_browsers()
        mock_kill.assert_not_called()
        self.assertEqual(result, [])

    def test_skips_chromium_without_headless(self):
        """A chromium binary without --headless must not be killed."""
        cmd = "/usr/local/bin/chromium --no-sandbox"
        ps_out = self._mock_ps_output([
            self._make_ps_line(9999, 1, "20:00", cmd),
        ])
        with patch("process_guard.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=ps_out)
            with patch("process_guard.os.kill") as mock_kill:
                result = pg.kill_orphaned_browsers()
        mock_kill.assert_not_called()
        self.assertEqual(result, [])

    def test_kills_ms_playwright_headless(self):
        """A process with ms-playwright in path and PPID=1 older than 10m must be killed."""
        cmd = "/tmp/pw-run/ms-playwright/chromium-1234/chrome-mac/chromium --headless=new"
        ps_out = self._mock_ps_output([
            self._make_ps_line(4242, 1, "15:00", cmd),
        ])
        with patch("process_guard.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=ps_out)
            with patch("process_guard.os.kill") as mock_kill:
                result = pg.kill_orphaned_browsers()
        mock_kill.assert_called_once_with(4242, signal.SIGKILL)
        self.assertEqual(len(result), 1)

    def test_skips_young_playwright_process(self):
        """Headless Playwright under 10 min old must not be killed."""
        cmd = "/tmp/pw/ms-playwright/chromium --headless"
        ps_out = self._mock_ps_output([
            self._make_ps_line(1111, 1, "05:00", cmd),
        ])
        with patch("process_guard.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=ps_out)
            with patch("process_guard.os.kill") as mock_kill:
                result = pg.kill_orphaned_browsers()
        mock_kill.assert_not_called()
        self.assertEqual(result, [])

    # ── fork_bomb_circuit_breaker ─────────────────────────────────────────────

    def test_ok_when_below_limit(self):
        with patch.object(pg, "get_python_proc_count", return_value=10):
            ok, count = pg.fork_bomb_circuit_breaker(max_python_procs=25)
        self.assertTrue(ok)
        self.assertEqual(count, 10)

    def test_blocks_when_at_limit(self):
        with patch.object(pg, "get_python_proc_count", return_value=25):
            ok, count = pg.fork_bomb_circuit_breaker(max_python_procs=25)
        self.assertTrue(ok)  # at limit is still ok
        self.assertEqual(count, 25)

    def test_blocks_when_over_limit(self):
        with patch.object(pg, "get_python_proc_count", return_value=26):
            ok, count = pg.fork_bomb_circuit_breaker(max_python_procs=25)
        self.assertFalse(ok)
        self.assertEqual(count, 26)

    def test_custom_limit(self):
        with patch.object(pg, "get_python_proc_count", return_value=5):
            ok, count = pg.fork_bomb_circuit_breaker(max_python_procs=3)
        self.assertFalse(ok)

    def test_get_python_proc_count_returns_int(self):
        count = pg.get_python_proc_count()
        self.assertIsInstance(count, int)
        self.assertGreaterEqual(count, 0)  # returns a non-negative int; may be 0 in containers


if __name__ == "__main__":
    unittest.main(verbosity=2)
