#!/usr/bin/env python3
"""Tests for HiddenGateRunner and AdversarialBlindCritic.

Run with:
    python3 -m pytest tests/test_hidden_gates.py -v
or:
    python3 -m unittest discover -s tests -p 'test_hidden_gates*' -v
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from supervisor import HiddenGateRunner, AdversarialBlindCritic


# ─────────────────────────────────────────────────────────────────────────────
# 1. HiddenGateRunner
# ─────────────────────────────────────────────────────────────────────────────

class TestHiddenGateRunner(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.gates_dir = self.tmpdir / "hidden_gates"
        self.gates_dir.mkdir()
        self.work_dir = self.tmpdir / "work"
        self.work_dir.mkdir()

    def tearDown(self):
        shutil.rmtree(str(self.tmpdir), ignore_errors=True)

    # ── vacuous pass ──────────────────────────────────────────────────────────

    def test_vacuous_pass_when_dir_missing(self):
        runner = HiddenGateRunner(self.tmpdir / "nonexistent")
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("vacuous PASS", detail)

    def test_vacuous_pass_when_dir_empty(self):
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("vacuous PASS", detail)

    def test_skips_underscore_prefixed_files(self):
        (self.gates_dir / "_helper.sh").write_text("#!/bin/bash\nexit 1\n")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("vacuous PASS", detail)

    def test_skips_non_script_files(self):
        (self.gates_dir / "notes.txt").write_text("these are notes, not a gate")
        (self.gates_dir / "data.json").write_text("{}")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)

    # ── shell script gates ────────────────────────────────────────────────────

    def test_single_passing_sh_script(self):
        script = self.gates_dir / "gate_check.sh"
        script.write_text("#!/bin/bash\necho 'GATE: PASS: all checks ok'\nexit 0\n")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("gate_check.sh", detail)
        self.assertIn("PASS", detail)

    def test_single_failing_sh_script(self):
        script = self.gates_dir / "gate_fail.sh"
        script.write_text("#!/bin/bash\necho 'missing artifact: HANDOFF_W1.md'\nexit 1\n")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertFalse(passed)
        self.assertIn("FAIL", detail)
        self.assertIn("missing artifact", detail)

    def test_sh_script_receives_wave_id_arg(self):
        script = self.gates_dir / "check_wave.sh"
        script.write_text(
            '#!/bin/bash\n'
            'if [ "$1" = "W42" ]; then echo "wave ok"; exit 0; fi\n'
            'echo "wrong wave: $1"; exit 1\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W42", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("wave ok", detail)

    def test_sh_script_receives_work_dir_arg(self):
        sentinel = self.work_dir / "sentinel.txt"
        sentinel.write_text("present")
        script = self.gates_dir / "check_dir.sh"
        script.write_text(
            '#!/bin/bash\n'
            'if [ -f "$2/sentinel.txt" ]; then echo "found"; exit 0; fi\n'
            'echo "sentinel missing"; exit 1\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)

    # ── python script gates ───────────────────────────────────────────────────

    def test_single_passing_py_script(self):
        script = self.gates_dir / "gate_py.py"
        script.write_text(
            'import sys\n'
            'print("python gate ok")\n'
            'sys.exit(0)\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("python gate ok", detail)

    def test_single_failing_py_script(self):
        script = self.gates_dir / "gate_fail.py"
        script.write_text(
            'import sys\n'
            'print("proof missing: no commit SHA found")\n'
            'sys.exit(2)\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertFalse(passed)
        self.assertIn("proof missing", detail)

    def test_py_script_receives_wave_id_arg(self):
        script = self.gates_dir / "check_wave.py"
        script.write_text(
            'import sys\n'
            'args = sys.argv\n'
            'if "--wave-id" in args:\n'
            '    idx = args.index("--wave-id")\n'
            '    print(f"wave={args[idx+1]}")\n'
            '    sys.exit(0)\n'
            'sys.exit(1)\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W99", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("W99", detail)

    def test_py_script_receives_work_dir_arg(self):
        script = self.gates_dir / "check_work_dir.py"
        script.write_text(
            'import sys, pathlib\n'
            'args = sys.argv\n'
            'if "--work-dir" in args:\n'
            '    idx = args.index("--work-dir")\n'
            '    d = pathlib.Path(args[idx+1])\n'
            '    if d.is_dir():\n'
            '        print(f"dir ok: {d.name}")\n'
            '        sys.exit(0)\n'
            'sys.exit(1)\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)

    # ── multiple scripts ──────────────────────────────────────────────────────

    def test_all_pass_multiple_scripts(self):
        for name in ("a_check.sh", "b_check.sh", "c_check.sh"):
            s = self.gates_dir / name
            s.write_text("#!/bin/bash\nexit 0\n")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertTrue(passed)
        self.assertIn("3 scripts", detail)

    def test_one_fail_stops_all_pass(self):
        (self.gates_dir / "a_ok.sh").write_text("#!/bin/bash\nexit 0\n")
        (self.gates_dir / "b_fail.sh").write_text("#!/bin/bash\necho 'b failed'\nexit 1\n")
        (self.gates_dir / "c_ok.sh").write_text("#!/bin/bash\nexit 0\n")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertFalse(passed)
        self.assertIn("b_fail.sh", detail)
        self.assertIn("b failed", detail)

    def test_scripts_run_in_sorted_order(self):
        results = []
        for name in ("c_gate.sh", "a_gate.sh", "b_gate.sh"):
            (self.gates_dir / name).write_text("#!/bin/bash\nexit 0\n")
        runner = HiddenGateRunner(self.gates_dir)
        scripts = runner._discover_scripts()
        names = [s.name for s in scripts]
        self.assertEqual(names, sorted(names))

    def test_feedback_contains_per_script_results(self):
        (self.gates_dir / "gate1.sh").write_text("#!/bin/bash\necho 'g1 ok'\nexit 0\n")
        (self.gates_dir / "gate2.sh").write_text("#!/bin/bash\necho 'g2 fail reason'\nexit 1\n")
        runner = HiddenGateRunner(self.gates_dir)
        passed, feedback = runner.run("W1", self.work_dir)
        self.assertFalse(passed)
        self.assertIn("gate1.sh", feedback)
        self.assertIn("gate2.sh", feedback)

    # ── timeout and error handling ────────────────────────────────────────────

    def test_script_timeout_returns_fail(self):
        script = self.gates_dir / "slow.sh"
        script.write_text("#!/bin/bash\nsleep 999\nexit 0\n")
        runner = HiddenGateRunner(self.gates_dir, timeout_sec=0.5)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertFalse(passed)
        self.assertIn("timed out", detail)

    def test_invalid_script_returns_fail(self):
        script = self.gates_dir / "bad.py"
        script.write_text("this is not valid python @@@@")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W1", self.work_dir)
        self.assertFalse(passed)

    # ── isolation property: scripts sorted, not from prompt ──────────────────

    def test_discover_returns_empty_for_missing_dir(self):
        runner = HiddenGateRunner(self.tmpdir / "missing")
        scripts = runner._discover_scripts()
        self.assertEqual(scripts, [])

    def test_discover_returns_only_py_and_sh(self):
        (self.gates_dir / "gate.sh").write_text("#!/bin/bash\nexit 0\n")
        (self.gates_dir / "gate.py").write_text("import sys; sys.exit(0)\n")
        (self.gates_dir / "notes.md").write_text("# notes")
        (self.gates_dir / "data.json").write_text("{}")
        runner = HiddenGateRunner(self.gates_dir)
        scripts = runner._discover_scripts()
        suffixes = {s.suffix for s in scripts}
        self.assertEqual(suffixes, {".sh", ".py"})
        self.assertEqual(len(scripts), 2)


# ─────────────────────────────────────────────────────────────────────────────
# 2. AdversarialBlindCritic
# ─────────────────────────────────────────────────────────────────────────────

class TestAdversarialBlindCritic(unittest.TestCase):

    def _make_critic(self, cmds=None):
        return AdversarialBlindCritic(
            reviewer_cmds=cmds or [],
            timeout_sec=30.0,
        )

    def _mock_cmd_approve(self):
        return [["echo", "VERDICT: APPROVE"]]

    def _mock_cmd_reject(self, reason="missing commit SHA"):
        return [["echo", f"VERDICT: REJECT: {reason}"]]

    # ── fail-open: no reviewer commands ──────────────────────────────────────

    def test_no_reviewer_cmds_fail_open(self):
        critic = self._make_critic(cmds=[])
        approved, reason, binary_err = critic.evaluate(
            "W1", "Test wave", "do something", "evidence here"
        )
        self.assertTrue(approved)
        self.assertTrue(binary_err)

    # ── subprocess mocking for reviewer responses ─────────────────────────────

    def test_approve_verdict_returns_approved(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="Analysis complete.\nVERDICT: APPROVE\n",
                stderr="",
            )
            approved, reason, binary_err = critic.evaluate(
                "W1", "Title", "prompt", "evidence"
            )
        self.assertTrue(approved)
        self.assertFalse(binary_err)
        self.assertIn("APPROVE", reason)

    def test_reject_verdict_returns_not_approved(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="Analysis.\nVERDICT: REJECT: no commit SHA in evidence\n",
                stderr="",
            )
            approved, reason, binary_err = critic.evaluate(
                "W1", "Title", "prompt", "evidence"
            )
        self.assertFalse(approved)
        self.assertFalse(binary_err)
        self.assertIn("REJECT", reason)
        self.assertIn("no commit SHA", reason)

    def test_reject_reason_included_in_return(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="VERDICT: REJECT: deliverable X has no proof\n",
                stderr="",
            )
            approved, reason, binary_err = critic.evaluate(
                "W2", "Title", "prompt", "evidence"
            )
        self.assertIn("deliverable X has no proof", reason)

    def test_no_verdict_in_output_falls_through(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout="I looked at the code and it seems fine.",
                stderr="",
            )
            approved, reason, binary_err = critic.evaluate(
                "W1", "Title", "prompt", "evidence"
            )
        # No VERDICT line → treated as binary error → fail-open
        self.assertTrue(approved)
        self.assertTrue(binary_err)

    def test_reviewer_timeout_falls_through_to_fail_open(self):
        import subprocess as sp
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run", side_effect=sp.TimeoutExpired(cmd="echo", timeout=10)):
            approved, reason, binary_err = critic.evaluate(
                "W1", "Title", "prompt", "evidence"
            )
        self.assertTrue(approved)
        self.assertTrue(binary_err)
        self.assertIn("fail-open", reason)

    def test_reviewer_exception_falls_through_to_fail_open(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run", side_effect=FileNotFoundError("binary not found")):
            approved, reason, binary_err = critic.evaluate(
                "W1", "Title", "prompt", "evidence"
            )
        self.assertTrue(approved)
        self.assertTrue(binary_err)

    def test_first_engine_fail_second_engine_approve(self):
        critic = AdversarialBlindCritic(
            reviewer_cmds=[["engine1"], ["engine2"]], timeout_sec=10.0
        )
        call_count = [0]
        def side_effect(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                return MagicMock(returncode=1, stdout="", stderr="")
            return MagicMock(returncode=0, stdout="VERDICT: APPROVE\n", stderr="")
        with patch("subprocess.run", side_effect=side_effect):
            approved, reason, binary_err = critic.evaluate(
                "W1", "Title", "prompt", "evidence"
            )
        self.assertTrue(approved)
        self.assertFalse(binary_err)

    def test_prompt_does_not_include_internal_context(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        captured_prompt = []
        def capture(*args, **kwargs):
            captured_prompt.extend(args[0][-1:])
            return MagicMock(returncode=0, stdout="VERDICT: APPROVE\n", stderr="")
        with patch("subprocess.run", side_effect=capture):
            critic.evaluate(
                "W1",
                "My Task Title",
                "task summary here",
                "evidence text here",
            )
        self.assertTrue(len(captured_prompt) > 0)
        prompt_text = captured_prompt[0]
        self.assertIn("My Task Title", prompt_text)
        self.assertIn("evidence text here", prompt_text)
        self.assertIn("Adversarial Blind Critic", prompt_text)

    def test_verdict_case_insensitive(self):
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        for verdict_line in ("verdict: approve", "VERDICT: APPROVE", "Verdict: Approve"):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(
                    returncode=0, stdout=verdict_line + "\n", stderr=""
                )
                approved, reason, binary_err = critic.evaluate(
                    "W1", "T", "p", "e"
                )
            self.assertTrue(approved, f"Should approve for: {verdict_line!r}")

    def test_reject_reason_truncated_to_500_chars(self):
        long_reason = "x" * 1000
        critic = AdversarialBlindCritic(reviewer_cmds=[["echo"]], timeout_sec=10.0)
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(
                returncode=0,
                stdout=f"VERDICT: REJECT: {long_reason}\n",
                stderr="",
            )
            approved, reason, binary_err = critic.evaluate("W1", "T", "p", "e")
        self.assertFalse(approved)
        reject_part = reason.replace("Blind Critic REJECT: ", "")
        self.assertLessEqual(len(reject_part), 500)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Integration: HiddenGateRunner + main() CLI arg
# ─────────────────────────────────────────────────────────────────────────────

class TestHiddenGatesIntegration(unittest.TestCase):

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.gates_dir = self.tmpdir / "hidden"
        self.gates_dir.mkdir()

    def tearDown(self):
        shutil.rmtree(str(self.tmpdir), ignore_errors=True)

    def test_main_accepts_hidden_gates_dir_arg(self):
        """supervisor.py --help should include --hidden-gates-dir."""
        result = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts" / "supervisor.py"), "--help"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertIn("hidden-gates-dir", result.stdout + result.stderr)

    def test_gate_runner_all_pass_returns_true_summary(self):
        (self.gates_dir / "check.sh").write_text("#!/bin/bash\nexit 0\n")
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W-test", self.tmpdir)
        self.assertTrue(passed)
        self.assertIn("check.sh", detail)

    def test_gate_runner_fail_summary_has_actionable_message(self):
        script = self.gates_dir / "check_handoff.sh"
        script.write_text(
            '#!/bin/bash\n'
            'handoff="$2/HANDOFF_$1.md"\n'
            'if [ -f "$handoff" ]; then exit 0; fi\n'
            'echo "HANDOFF_$1.md is missing from $2"\n'
            'exit 1\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W-missing", self.tmpdir)
        self.assertFalse(passed)
        self.assertIn("HANDOFF_W-missing.md", detail)

    def test_gate_runner_pass_when_handoff_present(self):
        (self.tmpdir / "HANDOFF_W-present.md").write_text("# Handoff\nDone.\n")
        script = self.gates_dir / "check_handoff.sh"
        script.write_text(
            '#!/bin/bash\n'
            'handoff="$2/HANDOFF_$1.md"\n'
            'if [ -f "$handoff" ]; then exit 0; fi\n'
            'echo "missing: $handoff"; exit 1\n'
        )
        runner = HiddenGateRunner(self.gates_dir)
        passed, detail = runner.run("W-present", self.tmpdir)
        self.assertTrue(passed)

    def test_blind_critic_dataclass_fields(self):
        critic = AdversarialBlindCritic(
            reviewer_cmds=[["dummy_cmd"]], timeout_sec=45.0
        )
        self.assertEqual(len(critic.reviewer_cmds), 1)
        self.assertEqual(critic.timeout_sec, 45.0)

    def test_hidden_gate_runner_timeout_configurable(self):
        runner = HiddenGateRunner(self.gates_dir, timeout_sec=120.0)
        self.assertEqual(runner.timeout_sec, 120.0)

    def test_hidden_gate_runner_gates_dir_stored_as_path(self):
        runner = HiddenGateRunner("/some/path")
        self.assertIsInstance(runner.gates_dir, Path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
