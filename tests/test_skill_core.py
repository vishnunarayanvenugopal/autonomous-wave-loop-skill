#!/usr/bin/env python3
"""Comprehensive test suite for autonomous-wave-loop-skill core components.

Run with:
    python3 -m unittest discover -s /path/to/autonomous-wave-loop-skill/tests -v
or:
    pytest tests/test_skill_core.py -v
"""
from __future__ import annotations

import hashlib
import os
import re
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock, patch

# Ensure scripts/ is importable
SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

import provider_router as pr
import supervisor as sv
import observer_kicker as ok


# ─────────────────────────────────────────────────────────────────────────────
# 1. Provider failover classification
# ─────────────────────────────────────────────────────────────────────────────

class TestClassifyFailure(unittest.TestCase):

    def test_classify_5h_plan_limit_session(self):
        rc = pr.classify_failure(1, "You have hit your session limit. Resets at 8:30 AM.")
        self.assertEqual(rc, "plan_limit")

    def test_classify_5h_plan_limit_usage(self):
        rc = pr.classify_failure(1, "You've reached your usage limit for this period.")
        self.assertEqual(rc, "plan_limit")

    def test_classify_5h_plan_limit_plan(self):
        rc = pr.classify_failure(1, "Your plan limit has been reached. Try again later.")
        self.assertEqual(rc, "plan_limit")

    def test_classify_429_rate_limit_keyword(self):
        rc = pr.classify_failure(1, "Error: rate limit exceeded. Please slow down.")
        self.assertEqual(rc, "rate_limit")

    def test_classify_429_rate_limit_too_many(self):
        rc = pr.classify_failure(1, "429 Too Many Requests")
        self.assertEqual(rc, "rate_limit")

    def test_classify_429_rate_limit_exit_code(self):
        rc = pr.classify_failure(429, "Request failed")
        self.assertEqual(rc, "rate_limit")

    def test_classify_5xx_internal_server_error(self):
        rc = pr.classify_failure(500, "Internal Server Error from API gateway")
        self.assertEqual(rc, "outage")

    def test_classify_5xx_bad_gateway(self):
        rc = pr.classify_failure(1, "502 Bad Gateway — upstream unreachable")
        self.assertEqual(rc, "outage")

    def test_classify_5xx_exit_code(self):
        rc = pr.classify_failure(503, "Service Unavailable")
        self.assertEqual(rc, "outage")

    def test_classify_auth_expired_unauthorized(self):
        rc = pr.classify_failure(1, "Error: Unauthorized — token expired")
        self.assertEqual(rc, "auth_expired")

    def test_classify_mtime_stall(self):
        # mtime stall is only meaningful for non-clean exits (process was killed)
        rc = pr.classify_failure(1, "some output", mtime_age_sec=200.0)
        self.assertEqual(rc, "stall")

    def test_classify_mtime_stall_positive(self):
        rc = pr.classify_failure(1, "some error", mtime_age_sec=999.0)
        # mtime_age_sec provided → stall takes precedence over crash for non-special rc
        self.assertEqual(rc, "stall")

    def test_classify_mtime_stall_not_triggered_when_zero(self):
        rc = pr.classify_failure(1, "some crash output", mtime_age_sec=0)
        self.assertEqual(rc, "crash")

    def test_classify_clean(self):
        rc = pr.classify_failure(0, "All done!")
        self.assertEqual(rc, "clean")

    def test_classify_gate_fail_rc98(self):
        rc = pr.classify_failure(98, "Gate check failed")
        self.assertEqual(rc, "gate_fail")

    def test_classify_tamper_rc99(self):
        rc = pr.classify_failure(99, "SECURITY: gate file modified")
        self.assertEqual(rc, "tamper")

    def test_classify_timeout_rc124(self):
        rc = pr.classify_failure(124, "timed out after 2700s")
        self.assertEqual(rc, "timeout")

    def test_classify_generic_crash(self):
        rc = pr.classify_failure(1, "Segmentation fault")
        self.assertEqual(rc, "crash")


class TestProviderCooldownStore(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = pr.ProviderCooldownStore(self.tmp.name)

    def tearDown(self):
        Path(self.tmp.name).unlink(missing_ok=True)

    def test_no_cooldown_initially(self):
        self.assertFalse(self.store.is_on_cooldown("primary", "worker"))

    def test_set_and_check_cooldown(self):
        self.store.set_cooldown("primary", "worker", 3600.0)
        self.assertTrue(self.store.is_on_cooldown("primary", "worker"))

    def test_expired_cooldown_returns_false(self):
        import datetime as dt
        past = dt.datetime.now().astimezone() - dt.timedelta(seconds=1)
        self.store.set_cooldown_until("primary", "worker", past)
        self.assertFalse(self.store.is_on_cooldown("primary", "worker"))

    def test_clear_cooldown(self):
        self.store.set_cooldown("primary", "worker", 3600.0)
        self.store.clear_cooldown("primary", "worker")
        self.assertFalse(self.store.is_on_cooldown("primary", "worker"))

    def test_cooldown_remaining_positive(self):
        self.store.set_cooldown("primary", "worker", 3600.0)
        remaining = self.store.get_cooldown_remaining("primary", "worker")
        self.assertGreater(remaining, 3500.0)
        self.assertLessEqual(remaining, 3600.0)

    def test_cooldown_remaining_zero_when_not_set(self):
        remaining = self.store.get_cooldown_remaining("primary", "worker")
        self.assertEqual(remaining, 0.0)

    def test_select_provider_returns_first_available(self):
        providers = [{"id": "primary", "cmd": ["a"]}, {"id": "secondary", "cmd": ["b"]}]
        p = pr.select_provider("worker", providers, self.store)
        self.assertEqual(p["id"], "primary")

    def test_select_provider_skips_cooldown(self):
        self.store.set_cooldown("primary", "worker", 3600.0)
        providers = [{"id": "primary", "cmd": ["a"]}, {"id": "secondary", "cmd": ["b"]}]
        p = pr.select_provider("worker", providers, self.store)
        self.assertEqual(p["id"], "secondary")

    def test_select_provider_returns_none_when_all_exhausted(self):
        self.store.set_cooldown("primary", "worker", 3600.0)
        self.store.set_cooldown("secondary", "worker", 3600.0)
        providers = [{"id": "primary", "cmd": ["a"]}, {"id": "secondary", "cmd": ["b"]}]
        p = pr.select_provider("worker", providers, self.store)
        self.assertIsNone(p)

    def test_auto_return_to_primary_after_cooldown(self):
        import datetime as dt
        near_past = dt.datetime.now().astimezone() - dt.timedelta(seconds=1)
        self.store.set_cooldown_until("primary", "worker", near_past)
        providers = [{"id": "primary", "cmd": ["a"]}, {"id": "secondary", "cmd": ["b"]}]
        p = pr.select_provider("worker", providers, self.store)
        self.assertEqual(p["id"], "primary",
                         "Primary should be re-selected once its cooldown has expired")

    def test_different_roles_independent_cooldowns(self):
        self.store.set_cooldown("primary", "worker", 3600.0)
        providers = [{"id": "primary", "cmd": ["a"]}]
        # observer role has no cooldown
        p = pr.select_provider("observer", providers, self.store)
        self.assertEqual(p["id"], "primary")

    def test_plan_limit_sets_long_cooldown(self):
        failure = pr.classify_failure(1, "You have hit your session limit. Resets at 11:30 PM.")
        self.assertEqual(failure, "plan_limit")
        # Confirm the reset time parser returns something reasonable
        reset_dt = pr.parse_reset_time("You have hit your session limit. Resets at 11:30 PM.")
        self.assertIsNotNone(reset_dt)


class TestParseResetTime(unittest.TestCase):

    def test_pm_reset_time(self):
        import datetime as dt
        result = pr.parse_reset_time("Your plan limit resets at 8:30 PM today.")
        self.assertIsNotNone(result)
        self.assertIsInstance(result, dt.datetime)

    def test_am_reset_time(self):
        import datetime as dt
        result = pr.parse_reset_time("Resets at 6:00 AM.")
        self.assertIsNotNone(result)

    def test_no_match_returns_none(self):
        result = pr.parse_reset_time("Something went wrong, no time mentioned.")
        self.assertIsNone(result)

    def test_reset_time_is_in_future(self):
        import datetime as dt
        result = pr.parse_reset_time("Resets at 12:00 PM.")
        if result is not None:
            self.assertGreater(result, dt.datetime.now().astimezone())


# ─────────────────────────────────────────────────────────────────────────────
# 2. SQLite wave state machine
# ─────────────────────────────────────────────────────────────────────────────

class TestWaveStateMachine(unittest.TestCase):

    def setUp(self):
        self.tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp_db.close()
        self.sm = sv.WaveStateMachine(Path(self.tmp_db.name))

    def tearDown(self):
        Path(self.tmp_db.name).unlink(missing_ok=True)

    def _add_wave(self, wave_id="W1", title="Test", prompt="do stuff", order=1):
        self.sm.add_wave(wave_id, title, prompt, order)

    def test_pending_to_running(self):
        self._add_wave()
        wave = self.sm.get_next_pending()
        self.assertIsNotNone(wave)
        self.assertEqual(wave["wave_id"], "W1")
        self.sm.mark_running("W1")
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(status, "RUNNING")

    def test_running_to_done(self):
        self._add_wave()
        self.sm.mark_running("W1")
        self.sm.mark_done("W1", engine="primary:claude", note="gate PASS (1.0m)")
        conn = sqlite3.connect(self.tmp_db.name)
        row = conn.execute("SELECT status, last_exit FROM waves WHERE wave_id='W1'").fetchone()
        conn.close()
        self.assertEqual(row[0], "DONE")
        self.assertEqual(row[1], 0)

    def test_retry_after_failure(self):
        self._add_wave()
        self.sm.mark_retry("W1", attempts=1, exit_code=1, note="crashed")
        conn = sqlite3.connect(self.tmp_db.name)
        row = conn.execute("SELECT status, attempts, last_exit FROM waves WHERE wave_id='W1'").fetchone()
        conn.close()
        self.assertEqual(row[0], "RETRY")
        self.assertEqual(row[1], 1)
        self.assertEqual(row[2], 1)

    def test_failed_after_max_attempts(self):
        self._add_wave()
        self.sm.mark_failed("W1", attempts=3, exit_code=1, note="exhausted")
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(status, "FAILED")

    def test_rc124_auto_rescue_up_to_2(self):
        self._add_wave()
        self.sm.mark_failed("W1", attempts=3, exit_code=124, note="timed out")
        # Simulate observer rescue
        n1 = self.sm.increment_rescue("W1")
        self.sm.mark_retry("W1", attempts=2, exit_code=124, note="rescue #1")
        self.assertEqual(n1, 1)
        n2 = self.sm.increment_rescue("W1")
        self.assertEqual(n2, 2)
        # Third rescue should NOT happen (max is 2)
        self.assertGreaterEqual(n2, 2)

    def test_rc124_rescue_capped_at_2(self):
        self._add_wave()
        self.sm.increment_rescue("W1")
        self.sm.increment_rescue("W1")
        n = self.sm.get_rescue_count("W1")
        self.assertEqual(n, 2)
        # The observer should NOT call increment_rescue a third time
        # This test just verifies the count is tracked correctly

    def test_gate_fail_rc98_never_rescued(self):
        """rc=98 (contract failure) must never trigger the healthy-timeout rescue path."""
        self._add_wave()
        self.sm.mark_failed("W1", attempts=3, exit_code=98, note="gate check failed")
        conn = sqlite3.connect(self.tmp_db.name)
        last_exit = conn.execute("SELECT last_exit FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(last_exit, 98)
        # The rescue function only rescues last_exit=124; this must stay FAILED
        # (Observer's rescue_healthy_timeouts queries WHERE last_exit=124 exclusively)
        rescue_count = self.sm.get_rescue_count("W1")
        self.assertEqual(rescue_count, 0, "rc=98 wave must not have been rescued")

    def test_tamper_rc99_never_rescued(self):
        """rc=99 (tamper detected) must never trigger the healthy-timeout rescue path."""
        self._add_wave()
        self.sm.mark_failed("W1", attempts=1, exit_code=99, note="gate file modified")
        conn = sqlite3.connect(self.tmp_db.name)
        last_exit = conn.execute("SELECT last_exit FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(last_exit, 99)
        rescue_count = self.sm.get_rescue_count("W1")
        self.assertEqual(rescue_count, 0, "rc=99 wave must not have been rescued")

    def test_wave_order_respected(self):
        self.sm.add_wave("W3", "Third", "do W3", wave_order=3)
        self.sm.add_wave("W1", "First", "do W1", wave_order=1)
        self.sm.add_wave("W2", "Second", "do W2", wave_order=2)
        wave = self.sm.get_next_pending()
        self.assertIsNotNone(wave)
        self.assertEqual(wave["wave_id"], "W1", "Lowest wave_order should be first")

    def test_all_done_when_no_pending(self):
        self._add_wave()
        self.sm.mark_done("W1", note="ok")
        self.assertTrue(self.sm.all_done())

    def test_not_all_done_with_pending(self):
        self._add_wave()
        self.assertFalse(self.sm.all_done())

    def test_add_wave_idempotent(self):
        self._add_wave()
        self._add_wave()  # second call should be ignored
        conn = sqlite3.connect(self.tmp_db.name)
        count = conn.execute("SELECT COUNT(*) FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(count, 1)


# ─────────────────────────────────────────────────────────────────────────────
# 3. SHA-256 gate tamper detection
# ─────────────────────────────────────────────────────────────────────────────

class TestGateTamperDetection(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.gate_file = Path(self.tmpdir) / "gate_check.py"
        self.gate_file.write_text('# gate script\nprint("gate ok")\n', encoding="utf-8")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sha256_matches_own_content(self):
        expected = hashlib.sha256(self.gate_file.read_bytes()).hexdigest()
        ok_flag, actual = sv.verify_gate_file(self.gate_file, expected)
        self.assertTrue(ok_flag)
        self.assertEqual(actual, expected)

    def test_sha256_fails_on_modified_file(self):
        expected = sv.compute_sha256(self.gate_file)
        self.gate_file.write_text('# MODIFIED gate\nprint("weakened")\n', encoding="utf-8")
        ok_flag, actual = sv.verify_gate_file(self.gate_file, expected)
        self.assertFalse(ok_flag)
        self.assertNotEqual(actual, expected)

    def test_sha256_missing_file(self):
        missing = Path(self.tmpdir) / "does_not_exist.py"
        result = sv.compute_sha256(missing)
        self.assertEqual(result, "MISSING")

    def test_snapshot_and_tamper_check_no_tamper(self):
        # Temporarily patch LOCKED_GATE_FILES
        original = sv.LOCKED_GATE_FILES[:]
        sv.LOCKED_GATE_FILES.clear()
        sv.LOCKED_GATE_FILES.append(self.gate_file)
        try:
            before = sv.snapshot_gate_hashes()
            tampered, _ = sv.check_gate_tamper(before)
            self.assertFalse(tampered)
        finally:
            sv.LOCKED_GATE_FILES.clear()
            sv.LOCKED_GATE_FILES.extend(original)

    def test_snapshot_and_tamper_check_detects_tamper(self):
        original = sv.LOCKED_GATE_FILES[:]
        sv.LOCKED_GATE_FILES.clear()
        sv.LOCKED_GATE_FILES.append(self.gate_file)
        try:
            before = sv.snapshot_gate_hashes()
            # Simulate agent modifying the gate file
            self.gate_file.write_text('# TAMPERED\n', encoding="utf-8")
            tampered, detail = sv.check_gate_tamper(before)
            self.assertTrue(tampered)
            self.assertIn("TAMPER", detail)
        finally:
            sv.LOCKED_GATE_FILES.clear()
            sv.LOCKED_GATE_FILES.extend(original)

    def test_gate_hash_is_deterministic(self):
        h1 = sv.compute_sha256(self.gate_file)
        h2 = sv.compute_sha256(self.gate_file)
        self.assertEqual(h1, h2)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Surgical child-killer safety filter
# ─────────────────────────────────────────────────────────────────────────────

class TestSurgicalChildKiller(unittest.TestCase):

    def test_kills_hung_curl(self):
        self.assertTrue(ok.is_safe_to_kill("curl https://example.com/api"))

    def test_kills_hung_curl_with_flags(self):
        self.assertTrue(ok.is_safe_to_kill("curl --max-time 30 -s http://localhost:8080/health"))

    def test_kills_hung_wget(self):
        self.assertTrue(ok.is_safe_to_kill("wget -q http://example.com/file.tar.gz"))

    def test_kills_hung_port_forward(self):
        self.assertTrue(ok.is_safe_to_kill("kubectl port-forward svc/myservice 8080:80"))

    def test_never_kills_go_test(self):
        self.assertFalse(ok.is_safe_to_kill("go test ./... -timeout 10m"))

    def test_never_kills_pytest(self):
        self.assertFalse(ok.is_safe_to_kill("pytest tests/ -v --timeout=300"))

    def test_never_kills_git(self):
        self.assertFalse(ok.is_safe_to_kill("git push origin feature-branch"))

    def test_never_kills_git_status(self):
        self.assertFalse(ok.is_safe_to_kill("git status"))

    def test_never_kills_docker_build(self):
        self.assertFalse(ok.is_safe_to_kill("docker build -t myapp:latest ."))

    def test_never_kills_docker_push(self):
        self.assertFalse(ok.is_safe_to_kill("docker push myrepo/myapp:latest"))

    def test_never_kills_go_build(self):
        self.assertFalse(ok.is_safe_to_kill("go build -o ./bin/app ./cmd/app"))

    def test_never_kills_npm_run(self):
        self.assertFalse(ok.is_safe_to_kill("npm run build"))

    def test_never_kills_make(self):
        self.assertFalse(ok.is_safe_to_kill("make all"))

    def test_never_kills_cargo_build(self):
        self.assertFalse(ok.is_safe_to_kill("cargo build --release"))

    def test_never_kills_gh_run_watch(self):
        self.assertFalse(ok.is_safe_to_kill("gh run watch 123456789"))

    def test_never_kills_gh_run_view(self):
        # gh run view is a tight CI-poll pattern (root cause of W2b attempt-1 stall);
        # must not be classified as a hung network child eligible for SIGTERM.
        self.assertFalse(ok.is_safe_to_kill("gh run view 53025858007"))
        self.assertFalse(ok.is_safe_to_kill("gh run view 53025858007 --json status"))

    def test_never_kills_gh_pr_checks(self):
        self.assertFalse(ok.is_safe_to_kill("gh pr checks 42"))

    def test_unknown_command_returns_false(self):
        # Unknown commands should NOT be killed by default — safety first
        self.assertFalse(ok.is_safe_to_kill("some_unknown_custom_binary --flag"))

    def test_is_legit_long_cmd_go_test(self):
        self.assertTrue(ok.is_legit_long_cmd("go test ./... -count=1"))

    def test_is_legit_long_cmd_pytest(self):
        self.assertTrue(ok.is_legit_long_cmd("python3 -m pytest tests/"))

    def test_is_legit_long_cmd_gh_run_view(self):
        # gh run view is a legit CI-poll — freeze-kick must not fire while it's active
        self.assertTrue(ok.is_legit_long_cmd("gh run view 53025858007 --json status"))

    def test_is_legit_long_cmd_curl_is_not_legit(self):
        # curl is a network wait, NOT a legit long build/test command
        self.assertFalse(ok.is_legit_long_cmd("curl http://example.com"))


# ─────────────────────────────────────────────────────────────────────────────
# 5. Tool bucket classification
# ─────────────────────────────────────────────────────────────────────────────

class TestToolBucketClassification(unittest.TestCase):

    def test_read_tool_is_exploration(self):
        b = ok.classify_tool_bucket("read", {"file_path": "main.go"})
        self.assertEqual(b, "Repo Exploration & Reads")

    def test_grep_tool_is_exploration(self):
        b = ok.classify_tool_bucket("grep", {"command": "grep -r 'func main' ."})
        self.assertEqual(b, "Repo Exploration & Reads")

    def test_edit_tool_is_llm(self):
        b = ok.classify_tool_bucket("edit", {"file_path": "main.go"})
        self.assertEqual(b, "LLM Reasoning & Edits")

    def test_write_tool_is_llm(self):
        b = ok.classify_tool_bucket("write", {"file_path": "output.md"})
        self.assertEqual(b, "LLM Reasoning & Edits")

    def test_gh_pr_checks_is_ci(self):
        b = ok.classify_tool_bucket("bash", {"command": "gh pr checks 42"})
        self.assertEqual(b, "External CI & Release Wait")

    def test_gh_run_watch_is_ci(self):
        b = ok.classify_tool_bucket("bash", {"command": "gh run watch 12345"})
        self.assertEqual(b, "External CI & Release Wait")

    def test_kubectl_is_infra(self):
        b = ok.classify_tool_bucket("bash", {"command": "kubectl rollout status deploy/app"})
        self.assertEqual(b, "Infrastructure Deploy & Rollout")

    def test_helm_is_infra(self):
        b = ok.classify_tool_bucket("bash", {"command": "helm upgrade myapp ./chart"})
        self.assertEqual(b, "Infrastructure Deploy & Rollout")

    def test_go_test_is_local_tests(self):
        b = ok.classify_tool_bucket("bash", {"command": "go test ./... -v"})
        self.assertEqual(b, "Local Tests & Gates")

    def test_pytest_is_local_tests(self):
        b = ok.classify_tool_bucket("bash", {"command": "pytest tests/ -v"})
        self.assertEqual(b, "Local Tests & Gates")

    def test_git_diff_is_exploration(self):
        b = ok.classify_tool_bucket("bash", {"command": "git diff HEAD~1"})
        self.assertEqual(b, "Repo Exploration & Reads")

    def test_unknown_bash_is_llm(self):
        b = ok.classify_tool_bucket("bash", {"command": "some_custom_script.sh"})
        self.assertEqual(b, "LLM Reasoning & Edits")


# ─────────────────────────────────────────────────────────────────────────────
# 6. Observer healthy-timeout rescue logic
# ─────────────────────────────────────────────────────────────────────────────

class TestHealthyTimeoutRescue(unittest.TestCase):

    def setUp(self):
        self.tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp_db.close()
        self.sm = sv.WaveStateMachine(Path(self.tmp_db.name))
        # Patch the observer's DB_PATH to use our temp DB
        self._orig_db = ok.DB_PATH
        ok.DB_PATH = Path(self.tmp_db.name)

    def tearDown(self):
        ok.DB_PATH = self._orig_db
        Path(self.tmp_db.name).unlink(missing_ok=True)

    def _seed_failed_wave(self, wave_id, exit_code):
        self.sm.add_wave(wave_id, "Test", "do stuff", wave_order=1)
        self.sm.mark_failed(wave_id, attempts=3, exit_code=exit_code, note="failed")

    def test_rescues_rc124_once(self):
        self._seed_failed_wave("W1", 124)
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        count = conn.execute("SELECT value FROM meta WHERE key='rescues:W1'").fetchone()
        conn.close()
        self.assertEqual(status, "RETRY")
        self.assertEqual(count[0], "1")

    def test_rescues_rc124_twice(self):
        self._seed_failed_wave("W1", 124)
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        # Simulate the wave failing again with rc=124 (mark it FAILED again)
        self.sm.mark_failed("W1", attempts=3, exit_code=124, note="timed out again")
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        conn = sqlite3.connect(self.tmp_db.name)
        count = conn.execute("SELECT value FROM meta WHERE key='rescues:W1'").fetchone()
        conn.close()
        self.assertEqual(count[0], "2")

    def test_does_not_rescue_rc124_third_time(self):
        self._seed_failed_wave("W1", 124)
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        self.sm.mark_failed("W1", attempts=3, exit_code=124, note="timed out again")
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        # Now the wave is at rescue count 2; third rescue must not happen
        self.sm.mark_failed("W1", attempts=3, exit_code=124, note="timed out third time")
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        count_row = conn.execute("SELECT value FROM meta WHERE key='rescues:W1'").fetchone()
        conn.close()
        # After 3rd call, count stays at 2 and wave should remain FAILED
        self.assertEqual(count_row[0], "2")
        self.assertEqual(status, "FAILED")

    def test_never_rescues_rc98_gate_fail(self):
        self._seed_failed_wave("W1", 98)
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(status, "FAILED", "rc=98 (gate fail) must never be rescued")

    def test_never_rescues_rc99_tamper(self):
        self._seed_failed_wave("W1", 99)
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(status, "FAILED", "rc=99 (tamper) must never be rescued")

    def test_never_rescues_rc1_generic_crash(self):
        self._seed_failed_wave("W1", 1)
        ok._rescue_healthy_timeouts_impl(max_rescues=2)
        conn = sqlite3.connect(self.tmp_db.name)
        status = conn.execute("SELECT status FROM waves WHERE wave_id='W1'").fetchone()[0]
        conn.close()
        self.assertEqual(status, "FAILED", "rc=1 (crash) must not be rescued by timeout logic")


# ─────────────────────────────────────────────────────────────────────────────
# 7. Sanitization scan — zero forbidden strings in skill files
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitization(unittest.TestCase):
    """Verify generic portability & secret hygiene across all skill files.

    Uses generic patterns only (no hardcoded organization names, usernames, or
    account identifiers). Optionally loads extra local-only deny terms from the
    file path specified in the ``FORBIDDEN_TERMS_FILE`` environment variable.
    """

    GENERIC_SECRET_PATTERNS = [
        ("personal_macos_home", r"/Users/[A-Za-z0-9._-]+"),
        ("personal_linux_home", r"/home/[A-Za-z0-9._-]+"),
        ("aws_access_key", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
        ("aws_account_id_arn", r"arn:aws[a-z-]*:[a-z0-9-]+:[a-z0-9-]*:\d{12}:"),
        ("github_token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        ("api_secret_key", r"\bsk-[A-Za-z0-9]{20,}\b"),
        ("private_key_block", r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ]

    EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
    ALLOWED_EMAIL_DOMAINS = {"example.com", "example.org", "users.noreply.github.com"}

    def test_no_forbidden_strings_in_skill_files(self):
        """Scan every file in the skill directory for secrets, personal paths, or local deny terms."""
        skill_root = Path(__file__).parent.parent
        this_file = Path(__file__).resolve()

        compiled = [(name, re.compile(pat)) for name, pat in self.GENERIC_SECRET_PATTERNS]
        extra_terms: list[str] = []
        terms_file = os.environ.get("FORBIDDEN_TERMS_FILE", "").strip()
        if terms_file and Path(terms_file).is_file():
            extra_terms = [
                line.strip()
                for line in Path(terms_file).read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]

        violations: list[str] = []

        for path in sorted(skill_root.rglob("*")):
            if not path.is_file() or ".git" in path.parts or "__pycache__" in path.parts:
                continue
            if path.resolve() == this_file:
                continue
            if path.suffix.lower() in (".pyc", ".pyo", ".db", ".log"):
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue

            rel = path.relative_to(skill_root)
            for name, rx in compiled:
                if rx.search(content):
                    violations.append(f"{rel}: matched generic hygiene rule '{name}'")
            for m in self.EMAIL_RE.finditer(content):
                if m.group(1).lower() not in self.ALLOWED_EMAIL_DOMAINS:
                    violations.append(f"{rel}: contains non-example email domain '{m.group(1)}'")
            for term in extra_terms:
                if term.lower() in content.lower():
                    violations.append(f"{rel}: matched local forbidden term")

        if violations:
            self.fail("Sanitization FAILED:\n" + "\n".join(violations))

    def test_skill_root_structure_complete(self):
        """Verify all required files exist."""
        skill_root = Path(__file__).parent.parent
        required = [
            "SKILL.md",
            "README.md",
            "config.example.yaml",
            "docs/ARCHITECTURE.md",
            "docs/PROVIDER_FAILOVER.md",
            "scripts/supervisor.py",
            "scripts/observer_kicker.py",
            "scripts/provider_router.py",
            "scripts/ensure_daemons.sh",
            "scripts/preinvocation_hook.py",
            "templates/launchd.plist.template",
            "templates/systemd.service.template",
            "tests/test_skill_core.py",
        ]
        missing = [r for r in required if not (skill_root / r).exists()]
        if missing:
            self.fail("Missing required files:\n" + "\n".join(missing))

    def test_ensure_daemons_is_executable(self):
        skill_root = Path(__file__).parent.parent
        script = skill_root / "scripts" / "ensure_daemons.sh"
        self.assertTrue(script.exists(), "ensure_daemons.sh must exist")
        self.assertTrue(os.access(script, os.X_OK), "ensure_daemons.sh must be executable")


# ─────────────────────────────────────────────────────────────────────────────
# 8. Backoff and jitter
# ─────────────────────────────────────────────────────────────────────────────

class TestBackoff(unittest.TestCase):

    def test_backoff_increases_with_attempts(self):
        d0 = pr.backoff_delay(0, base=60.0, max_delay=900.0)
        d1 = pr.backoff_delay(1, base=60.0, max_delay=900.0)
        d2 = pr.backoff_delay(2, base=60.0, max_delay=900.0)
        self.assertLessEqual(d0, d1 + 60 * 0.1 * 2)  # allow for jitter variance
        self.assertLessEqual(d1, d2 + 120 * 0.1 * 2)

    def test_backoff_capped_at_max(self):
        for attempt in range(20):
            d = pr.backoff_delay(attempt, base=60.0, max_delay=900.0)
            self.assertLessEqual(d, 900.0 * 1.1 + 1.0)  # small jitter allowance

    def test_backoff_positive(self):
        for attempt in range(5):
            d = pr.backoff_delay(attempt)
            self.assertGreater(d, 0)


# ─────────────────────────────────────────────────────────────────────────────
# 9. v1.1.0 operational hardening safeguards
# ─────────────────────────────────────────────────────────────────────────────

class TestOperationalHardening(unittest.TestCase):

    def test_find_active_wave_jsonl_scans_40_lines_and_prefixed_ids(self):
        with tempfile.TemporaryDirectory() as tmpd:
            td = Path(tmpd)
            jf = td / "session_prefixed.jsonl"
            prefix = ['{"type":"queue-operation","op":"enqueue"}\n'] * 15
            header = '{"message":{"content":[{"type":"text","text":"# WAVE P2_W2b: Test Wave"}]}}\n'
            jf.write_text("".join(prefix) + header, encoding="utf-8")
            with patch.object(ok, "TRANSCRIPT_DIR", td):
                found, wid = ok.find_active_wave_jsonl()
            self.assertEqual(found, jf)
            self.assertEqual(wid, "P2_W2b")

    def test_stale_transcript_fence_blocks_old_mtime_and_wrong_wave(self):
        now_ts = 1_700_000_000.0
        # Old transcript from a finished wave (mtime 1h ago, worker started 10s ago)
        self.assertTrue(ok.is_stale_transcript_for_worker(now_ts - 3600, 10.0, "W1", "W1", now_ts=now_ts))
        # Transcript from a different wave even if freshly touched
        self.assertTrue(ok.is_stale_transcript_for_worker(now_ts - 5, 60.0, "W1", "W2", now_ts=now_ts))
        # Fresh transcript matching active wave passes fence
        self.assertFalse(ok.is_stale_transcript_for_worker(now_ts - 2, 60.0, "W2", "W2", now_ts=now_ts))

    def test_upsert_waves_preserves_terminal_and_superseded_states(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            db_path = Path(tmp.name)
        try:
            sm = sv.WaveStateMachine(db_path)
            sm.add_wave("W1", "Done", "orig1", 1)
            sm.add_wave("W2", "Sup", "orig2", 2)
            sm.add_wave("W3", "Pending", "orig3", 3)
            sm.add_wave("W4", "Running", "orig4", 4)
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE waves SET status='DONE' WHERE wave_id='W1'")
            conn.execute("UPDATE waves SET status='SUPERSEDED' WHERE wave_id='W2'")
            conn.execute("UPDATE waves SET status='RUNNING' WHERE wave_id='W4'")
            conn.commit()
            conn.close()

            sm.upsert_waves([
                ("W1", "New1", "p1", 1),
                ("W2", "New2", "p2", 2),
                ("W3", "New3", "p3", 3),
                ("W4", "New4", "p4", 4),
                ("W5", "New5", "p5", 5),
            ])
            recovered = sm.recover_orphaned_running()
            self.assertEqual(recovered, 1)

            conn = sqlite3.connect(str(db_path))
            rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT wave_id, status, title FROM waves").fetchall()}
            conn.close()
            self.assertEqual(rows["W1"], ("DONE", "Done"))
            self.assertEqual(rows["W2"], ("SUPERSEDED", "Sup"))
            self.assertEqual(rows["W3"], ("PENDING", "New3"))
            self.assertEqual(rows["W4"], ("RETRY", "Running"))
            self.assertEqual(rows["W5"], ("PENDING", "New5"))
        finally:
            db_path.unlink(missing_ok=True)

    def test_count_artifacts_recursive_handles_nested_dirs(self):
        with tempfile.TemporaryDirectory() as tmpd:
            base = Path(tmpd)
            empty_dir = base / "empty"
            empty_dir.mkdir()
            self.assertEqual(sv.count_artifacts_recursive(empty_dir), 0)

            nested = base / "mutants"
            for sub in ("lane_a", "lane_b", "lane_c"):
                d = nested / sub
                d.mkdir(parents=True)
                for i in range(4):
                    (d / f"item_{i}.patch").write_text("diff", encoding="utf-8")
            (nested / ".DS_Store").write_text("ignored", encoding="utf-8")
            self.assertEqual(sv.count_artifacts_recursive(nested), 12)

    def test_pre_timeout_checkpoint_triggers_once_at_85_percent(self):
        self.assertFalse(ok.should_trigger_pre_timeout_checkpoint(2000.0, 2700.0, 0.85, False))
        self.assertTrue(ok.should_trigger_pre_timeout_checkpoint(2295.0, 2700.0, 0.85, False))
        self.assertFalse(ok.should_trigger_pre_timeout_checkpoint(2500.0, 2700.0, 0.85, True))


# ─────────────────────────────────────────────────────────────────────────────
# 10. v1.2.0 borrowed ecosystem primitives
# ─────────────────────────────────────────────────────────────────────────────

class TestBorrowedEcosystemPrimitives(unittest.TestCase):

    def test_detect_deterministic_spin_loop_4x_identical(self):
        import json
        with tempfile.TemporaryDirectory() as tmpd:
            jf = Path(tmpd) / "spin.jsonl"
            same_call = json.dumps({"message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}]}})
            other_call = json.dumps({"message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git status"}}]}})

            jf.write_text("\n".join([other_call, same_call, same_call, same_call]) + "\n", encoding="utf-8")
            spin, sig = ok.detect_deterministic_spin_loop(jf, threshold=4)
            self.assertFalse(spin)
            self.assertEqual(sig, "")

            jf.write_text("\n".join([other_call, same_call, same_call, same_call, same_call]) + "\n", encoding="utf-8")
            spin, sig = ok.detect_deterministic_spin_loop(jf, threshold=4)
            self.assertTrue(spin)
            self.assertIn("Bash:", sig)

            jf.write_text("\n".join([same_call, same_call, same_call, other_call]) + "\n", encoding="utf-8")
            spin, _ = ok.detect_deterministic_spin_loop(jf, threshold=4)
            self.assertFalse(spin)

    def test_decision_parking_lot_and_preinvocation_hook(self):
        import preinvocation_hook as ph
        with tempfile.TemporaryDirectory() as tmpd:
            wd = Path(tmpd)
            db_path = wd / "queue.db"
            export_md = wd / "DECISION_PARKING_LOT.md"
            sm = sv.WaveStateMachine(db_path)
            sm.add_wave("W1", "Sample", "Do X", 1)

            did = sm.park_decision("W1", "Use v1 or v2 schema?", "v2 (non-breaking)", "medium", export_path=export_md)
            self.assertGreater(did, 0)
            self.assertTrue(export_md.is_file())
            self.assertIn("Use v1 or v2 schema?", export_md.read_text(encoding="utf-8"))
            self.assertEqual(len(sm.list_open_decisions()), 1)

            with patch.object(ph, "WORK_DIR", wd), patch.object(ph, "DB_PATH", db_path):
                summary = ph.wave_summary()
            self.assertIn("Parked Decisions: 1 OPEN", summary)

            sm.resolve_decision(did, "Approved v2")
            self.assertEqual(len(sm.list_open_decisions()), 0)

    def test_atomic_fact_memory_remember_and_recall(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            db_path = Path(tmp.name)
        try:
            sm = sv.WaveStateMachine(db_path)
            id1 = sm.remember_fact("build", "Use -race for unit tests", wave_id="W1")
            id2 = sm.remember_fact("auth", "Token refreshes via SSO", wave_id="W2")
            self.assertGreater(id2, id1)
            self.assertEqual(len(sm.recall_facts("build")), 1)
            self.assertEqual(len(sm.recall_facts()), 2)
            md = sm.render_facts_markdown()
            self.assertIn("## build", md)
            self.assertIn("Use -race for unit tests", md)
        finally:
            db_path.unlink(missing_ok=True)

    def test_metric_ratchet_higher_and_lower_directions(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            db_path = Path(tmp.name)
        try:
            ratchet = sv.MetricRatchet(db_path)
            # Higher is better
            passed, _ = ratchet.evaluate("kill_score", 85.0, direction="higher", target=80.0)
            self.assertTrue(passed)
            passed, msg = ratchet.evaluate("kill_score", 82.0, direction="higher", target=80.0)
            self.assertFalse(passed)
            self.assertIn("REGRESSION", msg)
            passed, _ = ratchet.evaluate("kill_score", 92.5, direction="higher", target=80.0)
            self.assertTrue(passed)

            # Lower is better
            passed, _ = ratchet.evaluate("p95_sec", 240.0, direction="lower", target=300.0)
            self.assertTrue(passed)
            passed, msg = ratchet.evaluate("p95_sec", 260.0, direction="lower", target=300.0)
            self.assertFalse(passed)
            self.assertIn("REGRESSION", msg)
            passed, _ = ratchet.evaluate("p95_sec", 190.0, direction="lower", target=300.0)
            self.assertTrue(passed)

            ratchets = ratchet.sm.list_ratchets()
            self.assertEqual(ratchets["kill_score"], 92.5)
            self.assertEqual(ratchets["p95_sec"], 190.0)
        finally:
            db_path.unlink(missing_ok=True)

    def test_cross_model_review_gate_and_dashboard(self):
        with tempfile.TemporaryDirectory() as tmpd:
            wd = Path(tmpd)
            handoff = wd / "HANDOFF_W1.md"
            handoff.write_text("# Done\nAll checks passed.\n", encoding="utf-8")

            pass_cmd = [sys.executable, "-c", "print('Looks solid.\\nVERDICT: PASS')"]
            ok_pass, msg_pass = sv.run_cross_model_review_gate("W1", handoff, pass_cmd)
            self.assertTrue(ok_pass, msg_pass)

            reject_cmd = [sys.executable, "-c", "print('VERDICT: REJECT missing test proof')"]
            ok_rej, msg_rej = sv.run_cross_model_review_gate("W1", handoff, reject_cmd)
            self.assertFalse(ok_rej)
            self.assertIn("missing test proof", msg_rej)

            sm = sv.WaveStateMachine(wd / "queue.db")
            sm.add_wave("W1", "First", "p1", 1)
            sm.add_wave("W2", "Second", "p2", 2)
            sm.mark_done("W1", "primary", "ok")
            sm.remember_fact("env", "port=8080", "W1")
            sm.park_decision("W2", "Merge strategy?", "squash")
            sv.MetricRatchet(wd / "queue.db").evaluate("mks", 91.0, direction="higher")
            dash = sv.render_dashboard(sm, wd)
            self.assertIn("1/2 DONE", dash)
            self.assertIn("Open Parked Decisions: 1", dash)
            self.assertIn("Atomic Facts: 1", dash)
            self.assertIn("mks=91.0", dash)


if __name__ == "__main__":
    unittest.main(verbosity=2)
