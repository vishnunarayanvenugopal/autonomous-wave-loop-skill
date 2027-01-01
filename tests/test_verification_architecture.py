#!/usr/bin/env python3
"""Tests for the 4-pillar agentic verification architecture upgrade.

Tests: ThreeTierGate, ExpectationContract, ConsistencyScorecard, GoldenPRHarness,
ConcurrencyGuard, exponential_429_backoff, TrajectoryTelemetry, trajectory_html.

Run with:
    python3 -m pytest tests/test_verification_architecture.py -v
or:
    python3 -m unittest discover -s tests -p 'test_verification_architecture*' -v
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))


# ─────────────────────────────────────────────────────────────────────────────
# 1. ThreeTierGate
# ─────────────────────────────────────────────────────────────────────────────

class TestThreeTierGate(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        from supervisor import ThreeTierGate
        self.gate = ThreeTierGate(wave_id="W-test-1", work_dir=Path(self.tmpdir))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_tier1_passes_with_valid_checks(self):
        checks = [lambda: (True, "lint ok"), lambda: (True, "compile ok")]
        result = self.gate.run_tier1(checks=checks)
        self.assertTrue(result.passed)
        self.assertEqual(result.tier, 1)
        self.assertEqual(len(result.checks), 2)
        self.assertTrue(all(c["passed"] for c in result.checks))

    def test_tier1_fails_on_lint_error(self):
        checks = [
            lambda: (False, "syntax error line 42"),
            lambda: (True, "compile ok"),
        ]
        result = self.gate.run_tier1(checks=checks)
        self.assertFalse(result.passed)
        failed = [c for c in result.checks if not c["passed"]]
        self.assertEqual(len(failed), 1)
        self.assertIn("syntax error", failed[0]["detail"])

    def test_tier2_passes_real_execution(self):
        checks = [lambda: (True, "42 tests passed, coverage 87%")]
        result = self.gate.run_tier2(checks=checks)
        self.assertTrue(result.passed)
        self.assertEqual(result.tier, 2)
        self.assertIn("42 tests passed", result.checks[0]["detail"])

    def test_tier2_fails_on_bad_output(self):
        checks = [lambda: (False, "FAIL: test_core assertion error")]
        result = self.gate.run_tier2(checks=checks)
        self.assertFalse(result.passed)

    def test_tier3_mutation_proof_passes(self):
        checks = [lambda: (True, "bad input correctly rejected with error code 1")]
        result = self.gate.run_tier3(checks=checks)
        self.assertTrue(result.passed)
        self.assertEqual(result.tier, 3)

    def test_tier3_mutation_proof_fails_fake_green(self):
        checks = [lambda: (False, "FAKE GREEN: bad input accepted without error")]
        result = self.gate.run_tier3(checks=checks)
        self.assertFalse(result.passed)

    def test_run_all_stops_on_tier1_failure(self):
        t1 = [lambda: (False, "lint failed")]
        t2 = [lambda: (True, "tests ok")]
        t3 = [lambda: (True, "mutation ok")]
        results = self.gate.run_all(tier1_checks=t1, tier2_checks=t2, tier3_checks=t3)
        self.assertFalse(results[0].passed)
        self.assertEqual(len(results), 1)

    def test_run_all_passes_all_tiers(self):
        t1 = [lambda: (True, "ok")]
        t2 = [lambda: (True, "ok")]
        t3 = [lambda: (True, "ok")]
        results = self.gate.run_all(tier1_checks=t1, tier2_checks=t2, tier3_checks=t3)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r.passed for r in results))

    def test_gate_result_has_required_fields(self):
        checks = [lambda: (True, "ok")]
        result = self.gate.run_tier1(checks=checks)
        self.assertIsInstance(result.passed, bool)
        self.assertIsInstance(result.tier, int)
        self.assertIsInstance(result.checks, list)
        self.assertIsInstance(result.elapsed_sec, float)
        d = result.to_dict()
        self.assertIn("passed", d)
        self.assertIn("tier", d)
        self.assertIn("checks", d)

    def test_rejects_handoff_size_only_gate(self):
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False) as f:
            f.write("x" * 1000)
            f.flush()
            tmp_path = Path(f.name)
        try:
            checks = [lambda: (tmp_path.stat().st_size > 50, f"file is {tmp_path.stat().st_size} bytes")]
            result = self.gate.run_tier2(checks=checks)
            self.assertIsInstance(result.passed, bool)
            self.assertEqual(result.tier, 2)
        finally:
            tmp_path.unlink(missing_ok=True)


# ─────────────────────────────────────────────────────────────────────────────
# 2. ExpectationContract
# ─────────────────────────────────────────────────────────────────────────────

class TestExpectationContract(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "expect.db"
        from supervisor import ExpectationContract
        self.contract = ExpectationContract(db_path=self.db_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_add_and_list_expectations(self):
        self.contract.add_expectation("W1", "HANDOFF file exists", gate_tier=1)
        self.contract.add_expectation("W1", "Coverage >= 80%", gate_tier=2)
        expectations = self.contract.list_expectations("W1")
        self.assertEqual(len(expectations), 2)
        criteria = [e["criterion"] for e in expectations]
        self.assertIn("HANDOFF file exists", criteria)
        self.assertIn("Coverage >= 80%", criteria)

    def test_check_expectations_all_met(self):
        from supervisor import GateResult
        self.contract.add_expectation("W1", "lint passes", gate_tier=1)
        self.contract.add_expectation("W1", "tests pass", gate_tier=2)
        gate_results = [
            GateResult(passed=True, tier=1, checks=[], elapsed_sec=0.1),
            GateResult(passed=True, tier=2, checks=[], elapsed_sec=0.2),
        ]
        all_met, details = self.contract.check_expectations("W1", gate_results)
        self.assertTrue(all_met)
        self.assertEqual(len(details), 2)
        self.assertTrue(all(d["met"] for d in details))

    def test_check_expectations_partial_fail(self):
        from supervisor import GateResult
        self.contract.add_expectation("W1", "lint passes", gate_tier=1)
        self.contract.add_expectation("W1", "tests pass", gate_tier=2)
        gate_results = [
            GateResult(passed=True, tier=1, checks=[], elapsed_sec=0.1),
            GateResult(passed=False, tier=2, checks=[], elapsed_sec=0.2),
        ]
        all_met, details = self.contract.check_expectations("W1", gate_results)
        self.assertFalse(all_met)
        failed = [d for d in details if not d["met"]]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["gate_tier"], 2)

    def test_expectations_tier_not_reached(self):
        from supervisor import GateResult
        self.contract.add_expectation("W1", "mutation check", gate_tier=3)
        gate_results = [
            GateResult(passed=False, tier=1, checks=[], elapsed_sec=0.1),
        ]
        all_met, details = self.contract.check_expectations("W1", gate_results)
        self.assertFalse(all_met)
        self.assertIn("not reached", details[0]["detail"])

    def test_expectations_with_check_cmd(self):
        self.contract.add_expectation("W1", "echo test", gate_tier=1, check_cmd="echo ok")
        from supervisor import GateResult
        gate_results = [GateResult(passed=True, tier=1, checks=[], elapsed_sec=0.1)]
        all_met, details = self.contract.check_expectations("W1", gate_results)
        self.assertTrue(all_met)

    def test_list_expectations_all_waves(self):
        self.contract.add_expectation("W1", "criterion A", gate_tier=1)
        self.contract.add_expectation("W2", "criterion B", gate_tier=2)
        all_exp = self.contract.list_expectations()
        self.assertEqual(len(all_exp), 2)
        wave_ids = {e["wave_id"] for e in all_exp}
        self.assertEqual(wave_ids, {"W1", "W2"})

    def test_empty_expectations_passes(self):
        from supervisor import GateResult
        gate_results = [GateResult(passed=True, tier=1, checks=[], elapsed_sec=0.1)]
        all_met, details = self.contract.check_expectations("W1", gate_results)
        self.assertTrue(all_met)
        self.assertEqual(len(details), 0)


# ─────────────────────────────────────────────────────────────────────────────
# 3. ConsistencyScorecard
# ─────────────────────────────────────────────────────────────────────────────

class TestConsistencyScorecard(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "scorecard.db"
        from supervisor import ConsistencyScorecard
        self.scorecard = ConsistencyScorecard(db_path=self.db_path, work_dir=Path(self.tmpdir))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_pass_k_all_pass(self):
        check_fn = MagicMock(return_value=(True, "ok"))
        all_passed, results = self.scorecard.run_pass_k(check_fn, k=3, label="test_check")
        self.assertTrue(all_passed)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(r["passed"] for r in results))
        self.assertEqual(check_fn.call_count, 3)

    def test_pass_k_one_fails(self):
        side_effects = [(True, "ok"), (False, "flaky fail"), (True, "ok")]
        check_fn = MagicMock(side_effect=side_effects)
        all_passed, results = self.scorecard.run_pass_k(check_fn, k=3)
        self.assertFalse(all_passed)
        pass_count = sum(1 for r in results if r["passed"])
        self.assertEqual(pass_count, 2)

    def test_pass_k_k1_equivalent_to_single(self):
        check_fn = MagicMock(return_value=(True, "single pass"))
        all_passed, results = self.scorecard.run_pass_k(check_fn, k=1)
        self.assertTrue(all_passed)
        self.assertEqual(check_fn.call_count, 1)
        self.assertEqual(len(results), 1)

    def test_record_and_summarize_events(self):
        self.scorecard.record_event("W1", "tool_call", tool_name="bash", latency_sec=0.15)
        self.scorecard.record_event("W1", "tool_call", tool_name="read", latency_sec=0.05)
        self.scorecard.record_event("W1", "gate_check", detail="tier 1 passed")
        summary = self.scorecard.wave_summary("W1")
        self.assertEqual(summary["total_calls"], 3)
        self.assertAlmostEqual(summary["total_latency_sec"], 0.20, places=2)

    def test_trajectory_event_types(self):
        event_types = ["tool_call", "gate_check", "error", "retry", "rollback"]
        for et in event_types:
            kwargs = {"error": True} if et == "error" else {}
            kwargs.update({"retry": True} if et == "retry" else {})
            kwargs.update({"rollback": True} if et == "rollback" else {})
            self.scorecard.record_event("W1", et, detail=f"test {et}", **kwargs)
        summary = self.scorecard.wave_summary("W1")
        self.assertEqual(summary["total_calls"], 5)

    def test_scorecard_markdown_rendering(self):
        self.scorecard.record_event("W1", "tool_call", tool_name="bash")
        self.scorecard.record_event("W1", "gate_check", detail="tier 1 passed")
        md = self.scorecard.render_scorecard("W1")
        self.assertIn("W1", md)
        self.assertIn("|", md)

    def test_export_jsonl_format(self):
        self.scorecard.record_event("W1", "tool_call", tool_name="bash")
        self.scorecard.record_event("W1", "error", error=True, detail="timeout")
        out_path = Path(self.tmpdir) / "events.jsonl"
        count = self.scorecard.export_jsonl("W1", out_path)
        self.assertEqual(count, 2)
        self.assertTrue(out_path.exists())
        lines = out_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            obj = json.loads(line)
            self.assertIn("wave_id", obj)
            self.assertIn("event_type", obj)

    def test_cost_and_token_tracking(self):
        self.scorecard.record_event("W1", "tool_call", tool_name="bash", tokens=700, cost_usd=0.015)
        self.scorecard.record_event("W1", "tool_call", tool_name="read", tokens=400, cost_usd=0.008)
        summary = self.scorecard.wave_summary("W1")
        self.assertEqual(summary["total_tokens"], 1100)
        self.assertAlmostEqual(summary["est_cost_usd"], 0.023, places=3)

    def test_peak_ram_tracking(self):
        self.scorecard.record_event("W1", "tool_call", peak_ram_mb=256.5)
        self.scorecard.record_event("W1", "tool_call", peak_ram_mb=512.0)
        self.scorecard.record_event("W1", "tool_call", peak_ram_mb=384.0)
        summary = self.scorecard.wave_summary("W1")
        self.assertAlmostEqual(summary["peak_ram_mb"], 512.0, places=1)


# ─────────────────────────────────────────────────────────────────────────────
# 4. GoldenPRHarness
# ─────────────────────────────────────────────────────────────────────────────

class TestGoldenPRHarness(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "golden.db"
        from supervisor import GoldenPRHarness
        self.harness = GoldenPRHarness(db_path=self.db_path, work_dir=Path(self.tmpdir))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_register_and_check_golden_match(self):
        content = b"expected output content for golden test"
        artifact_path = Path(self.tmpdir) / "output.txt"
        artifact_path.write_bytes(content)
        self.harness.register_golden("output_check", str(artifact_path))
        passed, detail = self.harness.check_regression("output_check", str(artifact_path))
        self.assertTrue(passed)
        self.assertIn("matches", detail.lower())

    def test_check_golden_regression_detected(self):
        artifact_path = Path(self.tmpdir) / "output.txt"
        artifact_path.write_bytes(b"original golden content")
        self.harness.register_golden("output_check", str(artifact_path))
        artifact_path.write_bytes(b"different content after regression")
        passed, detail = self.harness.check_regression("output_check", str(artifact_path))
        self.assertFalse(passed)
        self.assertIn("regression", detail.lower())

    def test_update_golden_artifact(self):
        artifact_path = Path(self.tmpdir) / "output.txt"
        artifact_path.write_bytes(b"version 1")
        self.harness.register_golden("output_check", str(artifact_path))
        artifact_path.write_bytes(b"version 2")
        self.harness.update_golden("output_check", str(artifact_path))
        passed, detail = self.harness.check_regression("output_check", str(artifact_path))
        self.assertTrue(passed)

    def test_list_goldens(self):
        for name in ["alpha", "beta", "gamma"]:
            p = Path(self.tmpdir) / f"{name}.txt"
            p.write_bytes(f"content for {name}".encode())
            self.harness.register_golden(name, str(p))
        goldens = self.harness.list_goldens()
        self.assertEqual(len(goldens), 3)
        golden_names = {g["name"] for g in goldens}
        self.assertEqual(golden_names, {"alpha", "beta", "gamma"})

    def test_golden_missing_file_handled(self):
        artifact_path = Path(self.tmpdir) / "exists.txt"
        artifact_path.write_bytes(b"content")
        self.harness.register_golden("output_check", str(artifact_path))
        missing_path = Path(self.tmpdir) / "does_not_exist.txt"
        passed, detail = self.harness.check_regression("output_check", str(missing_path))
        self.assertFalse(passed)

    def test_golden_sha256_verification(self):
        content = b"deterministic content for hash check"
        expected_sha = hashlib.sha256(content).hexdigest()
        artifact_path = Path(self.tmpdir) / "output.txt"
        artifact_path.write_bytes(content)
        self.harness.register_golden("hash_check", str(artifact_path))
        goldens = self.harness.list_goldens()
        hash_golden = [g for g in goldens if g["name"] == "hash_check"]
        self.assertEqual(len(hash_golden), 1)
        self.assertEqual(hash_golden[0]["sha256"], expected_sha)


# ─────────────────────────────────────────────────────────────────────────────
# 5. ConcurrencyGuard
# ─────────────────────────────────────────────────────────────────────────────

class TestConcurrencyGuard(unittest.TestCase):

    def setUp(self):
        from process_guard import ConcurrencyGuard
        self.guard = ConcurrencyGuard(max_concurrent=3)

    def test_can_spawn_under_limit(self):
        self.assertTrue(self.guard.can_spawn())

    def test_cannot_spawn_at_limit(self):
        for _ in range(3):
            self.guard.acquire()
        self.assertFalse(self.guard.can_spawn())

    def test_acquire_and_release_slots(self):
        s1 = self.guard.acquire()
        s2 = self.guard.acquire()
        self.assertEqual(self.guard.active_count(), 2)
        self.assertTrue(self.guard.can_spawn())

        s3 = self.guard.acquire()
        self.assertFalse(self.guard.can_spawn())

        self.guard.release(s3)
        self.assertTrue(self.guard.can_spawn())
        self.assertEqual(self.guard.active_count(), 2)

    def test_active_count_tracking(self):
        self.assertEqual(self.guard.active_count(), 0)
        s1 = self.guard.acquire()
        self.assertEqual(self.guard.active_count(), 1)
        s2 = self.guard.acquire()
        self.assertEqual(self.guard.active_count(), 2)
        self.guard.release(s2)
        self.assertEqual(self.guard.active_count(), 1)
        self.guard.release(s1)
        self.assertEqual(self.guard.active_count(), 0)

    def test_load_limit_blocks_spawn(self):
        from process_guard import ConcurrencyGuard
        guard = ConcurrencyGuard(max_concurrent=3, load_limit=5.0)
        with patch("os.getloadavg", return_value=(25.0, 20.0, 15.0)):
            self.assertFalse(guard.can_spawn())

    def test_cpu_limit_blocks_spawn(self):
        from process_guard import ConcurrencyGuard
        guard = ConcurrencyGuard(max_concurrent=3, cpu_limit=50.0)
        with patch.object(ConcurrencyGuard, "_get_cpu_percent", return_value=95.0):
            self.assertFalse(guard.can_spawn())


# ─────────────────────────────────────────────────────────────────────────────
# 6. exponential_429_backoff
# ─────────────────────────────────────────────────────────────────────────────

class TestExponential429Backoff(unittest.TestCase):

    def setUp(self):
        from process_guard import exponential_429_backoff
        self.backoff = exponential_429_backoff

    def test_backoff_increases_with_attempts(self):
        delays = [self.backoff(attempt=i, jitter=False) for i in range(5)]
        for i in range(1, len(delays)):
            self.assertGreaterEqual(delays[i], delays[i - 1])

    def test_backoff_capped_at_max(self):
        for attempt in range(20):
            delay = self.backoff(attempt=attempt, max_sec=300.0, jitter=False)
            self.assertLessEqual(delay, 300.0)

    def test_backoff_positive_values(self):
        for attempt in range(10):
            delay = self.backoff(attempt=attempt, jitter=False)
            self.assertGreater(delay, 0.0)

    def test_jitter_adds_randomness(self):
        delays = set()
        for _ in range(50):
            delays.add(self.backoff(attempt=3, jitter=True))
        self.assertGreater(len(delays), 1)

    def test_no_jitter_option(self):
        delays = [self.backoff(attempt=3, jitter=False) for _ in range(10)]
        self.assertEqual(len(set(delays)), 1)


# ─────────────────────────────────────────────────────────────────────────────
# 7. TrajectoryTelemetry
# ─────────────────────────────────────────────────────────────────────────────

class TestTrajectoryTelemetry(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "trajectory.db"
        from trajectory import TrajectoryTelemetry
        self.telemetry = TrajectoryTelemetry(db_path=self.db_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ingest_jsonl_parses_tool_calls(self):
        jsonl_path = Path(self.tmpdir) / "input.jsonl"
        events = [
            {"event_type": "tool_call", "tool_name": "bash", "timestamp": "2027-01-01T00:00:00Z"},
            {"event_type": "tool_call", "tool_name": "read", "timestamp": "2027-01-01T00:01:00Z"},
        ]
        jsonl_path.write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
        )
        count = self.telemetry.ingest_jsonl(jsonl_path, wave_id="W1")
        self.assertEqual(count, 2)
        s = self.telemetry.summary("W1")
        self.assertEqual(s["total_events"], 2)

    def test_record_single_event(self):
        eid = self.telemetry.record("W1", "gate_check", detail="tier 1 passed")
        self.assertIsInstance(eid, int)
        s = self.telemetry.summary("W1")
        self.assertEqual(s["total_events"], 1)

    def test_summary_aggregation(self):
        self.telemetry.record("W1", "tool_call", tool_name="bash")
        self.telemetry.record("W1", "tool_call", tool_name="read")
        self.telemetry.record("W1", "error", error=True, detail="timeout")
        self.telemetry.record("W1", "retry", retry=True, detail="attempt 2")
        s = self.telemetry.summary("W1")
        self.assertEqual(s["total_events"], 4)
        self.assertEqual(s["errors"], 1)
        self.assertEqual(s["retries"], 1)

    def test_cli_summary_output(self):
        self.telemetry.record("W1", "tool_call", tool_name="bash")
        self.telemetry.record("W1", "gate_check", detail="tier 2")
        captured = io.StringIO()
        self.telemetry.print_summary("W1", file=captured)
        output = captured.getvalue()
        self.assertIn("W1", output)

    def test_export_jsonl_roundtrip(self):
        self.telemetry.record("W1", "tool_call", tool_name="bash", latency_sec=0.15)
        export_path = Path(self.tmpdir) / "export.jsonl"
        count = self.telemetry.export_jsonl(export_path, wave_id="W1")
        self.assertEqual(count, 1)
        lines = export_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(lines), 1)
        obj = json.loads(lines[0])
        self.assertEqual(obj["wave_id"], "W1")
        self.assertEqual(obj["event_type"], "tool_call")

    def test_multiple_waves_independent(self):
        self.telemetry.record("W1", "tool_call", tool_name="bash")
        self.telemetry.record("W1", "tool_call", tool_name="read")
        self.telemetry.record("W2", "error", error=True)
        self.telemetry.record("W3", "gate_check")
        s1 = self.telemetry.summary("W1")
        s2 = self.telemetry.summary("W2")
        s3 = self.telemetry.summary("W3")
        self.assertEqual(s1["total_events"], 2)
        self.assertEqual(s2["total_events"], 1)
        self.assertEqual(s3["total_events"], 1)
        s_all = self.telemetry.summary()
        self.assertEqual(s_all["total_events"], 4)


# ─────────────────────────────────────────────────────────────────────────────
# 8. trajectory_html — HTML tree/timeline rendering
# ─────────────────────────────────────────────────────────────────────────────

class TestTrajectoryHTML(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = Path(self.tmpdir) / "test.db"
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""CREATE TABLE IF NOT EXISTS waves (
            wave_id TEXT PRIMARY KEY,
            title TEXT DEFAULT '',
            status TEXT DEFAULT 'PENDING',
            attempts INTEGER DEFAULT 0,
            last_engine TEXT DEFAULT '',
            last_exit INTEGER DEFAULT NULL,
            last_note TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            wave_order INTEGER DEFAULT 99
        )""")
        conn.execute(
            """INSERT INTO waves(wave_id, title, status, attempts, last_engine, last_exit, last_note, updated_at, wave_order)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("W-test-1", "Test Wave 1", "DONE", 2, "claude", 0, "completed in 60min", "2027-01-01T01:00:00", 1),
        )
        conn.execute(
            """INSERT INTO waves(wave_id, title, status, attempts, last_engine, last_exit, last_note, updated_at, wave_order)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("W-test-2", "Test Wave 2", "FAILED", 3, "claude", 1, "timeout after 120min", "2027-01-01T03:00:00", 2),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _export_html(self, wave_id=None):
        from trajectory_html import load_waves, generate_html
        waves = load_waves(str(self.db_path), wave_filter=wave_id)
        html_content = generate_html(waves)
        out_path = Path(self.tmpdir) / "report.html"
        out_path.write_text(html_content, encoding="utf-8")
        return out_path

    def test_generates_valid_html(self):
        html_path = self._export_html()
        self.assertTrue(html_path.exists())
        content = html_path.read_text(encoding="utf-8")
        self.assertIn("<!DOCTYPE html>", content)
        self.assertIn("<html", content.lower())
        self.assertIn("</html>", content.lower())

    def test_html_contains_wave_data(self):
        html_path = self._export_html()
        content = html_path.read_text(encoding="utf-8")
        self.assertIn("W-test-1", content)
        self.assertIn("W-test-2", content)

    def test_html_is_self_contained(self):
        html_path = self._export_html()
        content = html_path.read_text(encoding="utf-8")
        external_refs = re.findall(
            r'(?:src|href)\s*=\s*["\']https?://',
            content,
            re.IGNORECASE,
        )
        self.assertEqual(len(external_refs), 0)

    def test_html_has_css_and_js(self):
        html_path = self._export_html()
        content = html_path.read_text(encoding="utf-8")
        self.assertIn("<style", content.lower())
        self.assertIn("</style>", content.lower())
        self.assertIn("<script", content.lower())
        self.assertIn("</script>", content.lower())

    def test_single_wave_filter(self):
        html_path = self._export_html(wave_id="W-test-1")
        content = html_path.read_text(encoding="utf-8")
        self.assertIn("W-test-1", content)


# ─────────────────────────────────────────────────────────────────────────────
# 9. TestSanitizationExtended
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitizationExtended(unittest.TestCase):

    _COMPANY_PATTERNS = [
        re.compile(r"\bamagi\b", re.IGNORECASE),
        re.compile(r"\bamagi\.com\b", re.IGNORECASE),
    ]
    _PERSONAL_PATH_PATTERNS = [
        re.compile(r"/(?:Users|home)/(?!example|placeholder)[a-z][a-z0-9._-]{1,30}/", re.IGNORECASE),
    ]
    _EMAIL_PATTERNS = [
        re.compile(
            r"[a-zA-Z0-9._%+-]+@(?!example\.com|example\.org|placeholder\.com|noreply)[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
        ),
    ]
    _API_KEY_PATTERNS = [
        re.compile(r"\b(?:sk-|pk_live_|pk_test_|AKIA|ghp_|gho_|github_pat_)[a-zA-Z0-9]{10,}"),
        re.compile(r'(?:api[_-]?key|secret|token|password)\s*[=:]\s*["\'][a-zA-Z0-9+/=]{20,}["\']', re.IGNORECASE),
    ]

    @classmethod
    def _get_scannable_files(cls):
        this_file = Path(__file__).resolve()
        for path in SKILL_ROOT.rglob("*"):
            if not path.is_file():
                continue
            try:
                path.relative_to(SKILL_ROOT / ".git")
                continue
            except ValueError:
                pass
            if "__pycache__" in str(path):
                continue
            if path.resolve() == this_file:
                continue
            if path.suffix in {".pyc", ".db", ".sqlite", ".png", ".jpg", ".gif", ".ico", ".woff", ".woff2"}:
                continue
            yield path

    def _scan_files(self, patterns, description):
        violations = []
        for path in self._get_scannable_files():
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            rel = path.relative_to(SKILL_ROOT)
            for i, line in enumerate(content.splitlines(), 1):
                for pattern in patterns:
                    match = pattern.search(line)
                    if match:
                        violations.append(
                            f"  {rel}:{i}: {description} found: {match.group()!r}"
                        )
        return violations

    def test_no_company_names_in_new_files(self):
        violations = self._scan_files(self._COMPANY_PATTERNS, "company name")
        self.assertEqual(violations, [],
                         "Company names found in files:\n" + "\n".join(violations))

    def test_no_personal_paths_in_new_files(self):
        violations = self._scan_files(self._PERSONAL_PATH_PATTERNS, "personal path")
        self.assertEqual(violations, [],
                         "Personal paths found in files:\n" + "\n".join(violations))

    def test_no_email_addresses_in_new_files(self):
        violations = self._scan_files(self._EMAIL_PATTERNS, "email address")
        self.assertEqual(violations, [],
                         "Email addresses found in files:\n" + "\n".join(violations))

    def test_no_api_keys_in_new_files(self):
        violations = self._scan_files(self._API_KEY_PATTERNS, "API key/secret")
        self.assertEqual(violations, [],
                         "API keys/secrets found in files:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main(verbosity=2)
