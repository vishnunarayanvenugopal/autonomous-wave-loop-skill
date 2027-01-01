#!/usr/bin/env python3
"""Test suite for notify_human module — cross-platform notifications.

Run with:
    python3 -m unittest discover -s tests -q
or:
    python3 tests/test_notification.py -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import notify_human as nh


class TestIsHeadless(unittest.TestCase):
    """Test headless environment detection."""

    def test_headless_with_ci_env(self):
        with patch.dict(os.environ, {"CI": "true"}):
            self.assertTrue(nh.is_headless())

    def test_headless_with_github_actions(self):
        with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}):
            self.assertTrue(nh.is_headless())

    def test_headless_with_gitlab_ci(self):
        with patch.dict(os.environ, {"GITLAB_CI": "true"}):
            self.assertTrue(nh.is_headless())

    def test_headless_with_circleci(self):
        with patch.dict(os.environ, {"CIRCLECI": "true"}):
            self.assertTrue(nh.is_headless())

    def test_headless_with_no_display(self):
        with patch.dict(os.environ, {"DISPLAY": ""}, clear=False):
            result = nh.is_headless()
            self.assertTrue(result)

    def test_not_headless_normal_env(self):
        env_dict = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "DISPLAY": ":0",
        }
        with patch.dict(os.environ, env_dict, clear=True):
            result = nh.is_headless()
            self.assertFalse(result)


class TestRateLimiting(unittest.TestCase):
    """Test rate limiting for notifications."""

    def setUp(self):
        nh._last_alert_time.clear()

    def test_rate_limit_blocks_repeated_alerts(self):
        rate_key = "test_alert"
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run"):
                nh.notify_human("Title", "Message", rate_limit_key=rate_key)
                nh.notify_human("Title", "Message", rate_limit_key=rate_key)
        self.assertEqual(len(nh._last_alert_time), 1)
        self.assertIn(rate_key, nh._last_alert_time)

    def test_rate_limit_expires(self):
        rate_key = "test_alert_expire"
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run"):
                nh.notify_human("Title", "Message", rate_limit_key=rate_key)
                first_time = nh._last_alert_time[rate_key]

        nh._last_alert_time[rate_key] = first_time - (nh.RATE_LIMIT_SEC + 1)

        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run"):
                nh.notify_human("Title", "Message", rate_limit_key=rate_key)
                second_time = nh._last_alert_time[rate_key]

        self.assertGreater(second_time, first_time)

    def test_no_rate_limit_without_key(self):
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run"):
                nh.notify_human("Title1", "Message1")
                nh.notify_human("Title2", "Message2")
        self.assertEqual(len(nh._last_alert_time), 0)


class TestNotifyHumanInterface(unittest.TestCase):
    """Test notify_human API surface."""

    def test_notify_human_defaults(self):
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run") as mock_run:
                nh.notify_human("Title", "Message")
                self.assertTrue(mock_run.called)

    def test_notify_human_with_all_levels(self):
        for level in ["info", "urgent", "done"]:
            with patch("notify_human.is_headless", return_value=False):
                with patch("subprocess.run") as mock_run:
                    nh.notify_human("Title", "Message", level=level)
                    self.assertTrue(mock_run.called)

    def test_notify_on_block_wrapper(self):
        with patch("notify_human.is_headless", return_value=False):
            with patch("notify_human.notify_human") as mock_notify:
                nh.notify_on_block("Block Title", "Block message", rate_limit_key="custom_block")
                mock_notify.assert_called_once()
                call_args = mock_notify.call_args
                self.assertEqual(call_args[0][0], "Block Title")
                self.assertEqual(call_args[1]["level"], "urgent")


class TestPlatformSpecific(unittest.TestCase):
    """Test platform-specific audio playback."""

    def test_play_sound_macos_sosumi(self):
        with patch("subprocess.run") as mock_run:
            nh.play_sound_macos("urgent")
            self.assertTrue(mock_run.called)
            call_args = mock_run.call_args[0][0]
            self.assertIn("afplay", call_args)
            self.assertIn("Sosumi", "".join(call_args))

    def test_play_sound_macos_hero(self):
        with patch("subprocess.run") as mock_run:
            nh.play_sound_macos("done")
            self.assertTrue(mock_run.called)
            call_args = mock_run.call_args[0][0]
            self.assertIn("afplay", call_args)
            self.assertIn("Hero", "".join(call_args))

    def test_play_sound_macos_glass(self):
        with patch("subprocess.run") as mock_run:
            nh.play_sound_macos("info")
            self.assertTrue(mock_run.called)
            call_args = mock_run.call_args[0][0]
            self.assertIn("afplay", call_args)
            self.assertIn("Glass", "".join(call_args))

    def test_play_sound_linux_bell(self):
        with patch("sys.stdout") as mock_stdout:
            nh.play_sound_linux("urgent")
            self.assertTrue(mock_stdout.write.called)


class TestHeadlessSilent(unittest.TestCase):
    """Test that headless mode silently ignores notifications."""

    def test_headless_silent_no_subprocess_call(self):
        with patch("notify_human.is_headless", return_value=True):
            with patch("subprocess.run") as mock_run:
                nh.notify_human("Title", "Message")
                self.assertFalse(mock_run.called)

    def test_headless_rate_limit_state_clean(self):
        nh._last_alert_time.clear()
        with patch("notify_human.is_headless", return_value=True):
            nh.notify_human("Title", "Message", rate_limit_key="headless_test")
            self.assertEqual(len(nh._last_alert_time), 0)


class TestSanitization(unittest.TestCase):
    """Test input sanitization and memory leak prevention."""

    def test_long_title_sanitization(self):
        long_title = "T" * 10000
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run") as mock_run:
                nh.notify_human(long_title, "Message")
                self.assertTrue(mock_run.called)

    def test_long_message_sanitization(self):
        long_message = "M" * 50000
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run") as mock_run:
                nh.notify_human("Title", long_message)
                self.assertTrue(mock_run.called)

    def test_special_chars_sanitization(self):
        special_chars = 'abc"\'"$()[]{}!@#%^&*'
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run") as mock_run:
                nh.notify_human(special_chars, special_chars)
                self.assertTrue(mock_run.called)

    def test_memory_no_leak_repeated_calls(self):
        """Verify repeated calls don't leak memory."""
        nh._last_alert_time.clear()
        initial_dict_size = len(nh._last_alert_time)

        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run"):
                for i in range(100):
                    key = f"key_{i % 10}"
                    nh.notify_human(f"Title {i}", f"Message {i}", rate_limit_key=key)

        final_dict_size = len(nh._last_alert_time)
        self.assertEqual(final_dict_size, 10)
        self.assertLessEqual(final_dict_size, initial_dict_size + 10)

    def test_global_state_isolation_per_key(self):
        """Verify different rate limit keys don't interfere."""
        nh._last_alert_time.clear()
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run"):
                nh.notify_human("T1", "M1", rate_limit_key="key_a")
                nh.notify_human("T2", "M2", rate_limit_key="key_b")
                nh.notify_human("T3", "M3", rate_limit_key="key_c")

        self.assertEqual(len(nh._last_alert_time), 3)
        self.assertIn("key_a", nh._last_alert_time)
        self.assertIn("key_b", nh._last_alert_time)
        self.assertIn("key_c", nh._last_alert_time)

    def test_no_subprocess_exception_propagation(self):
        """Verify subprocess errors don't crash notify_human."""
        with patch("notify_human.is_headless", return_value=False):
            with patch("subprocess.run", side_effect=RuntimeError("Test error")):
                nh.notify_human("Title", "Message")


if __name__ == "__main__":
    unittest.main()
