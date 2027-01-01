#!/usr/bin/env python3
"""Tests for policy_gate.py — Declarative Policy-as-Code Governance Gate.

Run with:
    python3 -m unittest discover -s tests -p 'test_policy_gate*' -v
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from policy_gate import PolicyGate, PolicyDecision, PolicyRule


# ─────────────────────────────────────────────────────────────────────────────
# 1. PolicyRule matching
# ─────────────────────────────────────────────────────────────────────────────

class TestPolicyRuleMatching(unittest.TestCase):

    def test_match_wave_tags_single(self):
        rule = PolicyRule(id="r1", action="deny", match={"wave_tags": ["prod"]})
        self.assertTrue(rule.matches({"wave_id": "W-1", "wave_tags": ["prod", "deploy"], "tool": ""}))

    def test_no_match_wave_tags(self):
        rule = PolicyRule(id="r1", action="deny", match={"wave_tags": ["prod"]})
        self.assertFalse(rule.matches({"wave_tags": ["dev"], "tool": ""}))

    def test_match_tool_exact(self):
        rule = PolicyRule(id="r2", action="deny", match={"tool": "git-push"})
        self.assertTrue(rule.matches({"wave_tags": [], "tool": "git-push"}))
        self.assertFalse(rule.matches({"wave_tags": [], "tool": "git-pull"}))

    def test_match_tool_prefix(self):
        rule = PolicyRule(id="r3", action="allow", match={"tool_prefix": "pytest"})
        self.assertTrue(rule.matches({"wave_tags": [], "tool": "pytest-myapp"}))
        self.assertFalse(rule.matches({"wave_tags": [], "tool": "bash"}))

    def test_match_wave_id(self):
        rule = PolicyRule(id="r4", action="deny", match={"wave_id": "W-99"})
        self.assertTrue(rule.matches({"wave_id": "W-99", "wave_tags": [], "tool": ""}))
        self.assertFalse(rule.matches({"wave_id": "W-01", "wave_tags": [], "tool": ""}))

    def test_match_wave_id_prefix(self):
        rule = PolicyRule(id="r5", action="deny", match={"wave_id_prefix": "HOTFIX"})
        self.assertTrue(rule.matches({"wave_id": "HOTFIX-001", "wave_tags": [], "tool": ""}))
        self.assertFalse(rule.matches({"wave_id": "FEAT-001", "wave_tags": [], "tool": ""}))

    def test_match_multiple_criteria_all_must_match(self):
        rule = PolicyRule(id="r6", action="deny", match={"wave_tags": ["prod"], "tool": "kubectl-apply"})
        self.assertTrue(rule.matches({"wave_tags": ["prod"], "tool": "kubectl-apply"}))
        self.assertFalse(rule.matches({"wave_tags": ["prod"], "tool": "kubectl-get"}))
        self.assertFalse(rule.matches({"wave_tags": ["dev"], "tool": "kubectl-apply"}))

    def test_empty_match_always_matches(self):
        rule = PolicyRule(id="r7", action="allow", match={})
        self.assertTrue(rule.matches({"wave_tags": [], "tool": "anything"}))

    def test_wave_tags_list_expected(self):
        rule = PolicyRule(id="r8", action="deny", match={"wave_tags": ["prod", "critical"]})
        # Any tag in the expected list matches
        self.assertTrue(rule.matches({"wave_tags": ["critical"], "tool": ""}))
        self.assertTrue(rule.matches({"wave_tags": ["prod"], "tool": ""}))
        self.assertFalse(rule.matches({"wave_tags": ["dev"], "tool": ""}))


# ─────────────────────────────────────────────────────────────────────────────
# 2. PolicyGate.evaluate — rule priority
# ─────────────────────────────────────────────────────────────────────────────

class TestPolicyGateEvaluate(unittest.TestCase):

    def _gate(self, rules, default="allow"):
        return PolicyGate(rules=rules, default_action=default)

    def test_deny_takes_priority_over_allow(self):
        rules = [
            PolicyRule("allow-all", "allow", {}),
            PolicyRule("deny-prod", "deny", {"wave_tags": ["prod"]}),
        ]
        gate = self._gate(rules)
        d = gate.evaluate("W-1", wave_tags=["prod"])
        self.assertEqual(d.action, "deny")

    def test_deny_takes_priority_over_require_approval(self):
        rules = [
            PolicyRule("req-prod", "require_approval", {"wave_tags": ["prod"]}),
            PolicyRule("deny-deploy", "deny", {"tool": "kubectl-apply"}),
        ]
        gate = self._gate(rules)
        d = gate.evaluate("W-1", wave_tags=["prod"], tool="kubectl-apply")
        self.assertEqual(d.action, "deny")

    def test_require_approval_over_allow(self):
        rules = [
            PolicyRule("allow-tests", "allow", {"tool_prefix": "pytest"}),
            PolicyRule("req-deploy", "require_approval", {"wave_tags": ["deploy"]}),
        ]
        gate = self._gate(rules)
        d = gate.evaluate("W-1", wave_tags=["deploy"], tool="kubectl-apply")
        self.assertEqual(d.action, "require_approval")

    def test_allow_when_matching_allow_rule(self):
        rules = [
            PolicyRule("allow-tests", "allow", {"tool_prefix": "pytest"}),
        ]
        gate = self._gate(rules)
        d = gate.evaluate("W-1", tool="pytest-unit")
        self.assertEqual(d.action, "allow")

    def test_default_allow(self):
        gate = self._gate([], default="allow")
        d = gate.evaluate("W-1", wave_tags=[], tool="")
        self.assertEqual(d.action, "allow")
        self.assertIsNone(d.rule_id)

    def test_default_deny(self):
        gate = self._gate([], default="deny")
        d = gate.evaluate("W-1")
        self.assertEqual(d.action, "deny")

    def test_no_matching_rule_uses_default(self):
        rules = [PolicyRule("deny-prod", "deny", {"wave_tags": ["prod"]})]
        gate = self._gate(rules, default="allow")
        d = gate.evaluate("W-1", wave_tags=["dev"])
        self.assertEqual(d.action, "allow")

    def test_decision_carries_wave_id(self):
        gate = self._gate([])
        d = gate.evaluate("W-99", wave_tags=["x"])
        self.assertEqual(d.wave_id, "W-99")

    def test_decision_carries_tool(self):
        gate = self._gate([])
        d = gate.evaluate("W-1", tool="my-tool")
        self.assertEqual(d.tool, "my-tool")

    def test_is_allowed_property(self):
        d = PolicyDecision(action="allow", rule_id=None, reason="", wave_id="W-1", tool=None)
        self.assertTrue(d.is_allowed)
        self.assertFalse(d.is_denied)
        self.assertFalse(d.requires_approval)

    def test_is_denied_property(self):
        d = PolicyDecision(action="deny", rule_id="r1", reason="no", wave_id="W-1", tool=None)
        self.assertTrue(d.is_denied)
        self.assertFalse(d.is_allowed)

    def test_requires_approval_property(self):
        d = PolicyDecision(action="require_approval", rule_id="r2", reason="approve", wave_id="W-1", tool=None)
        self.assertTrue(d.requires_approval)


# ─────────────────────────────────────────────────────────────────────────────
# 3. PolicyGate.from_file
# ─────────────────────────────────────────────────────────────────────────────

class TestPolicyGateFromFile(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_policy(self, data):
        path = os.path.join(self.tmpdir, "policy.json")
        with open(path, "w") as f:
            json.dump(data, f)
        return path

    def test_loads_deny_rule_from_file(self):
        path = self._write_policy({
            "version": 1,
            "rules": [{"id": "no-prod", "action": "deny", "match": {"wave_tags": ["prod"]}, "reason": "no prod"}],
            "default_action": "allow",
        })
        gate = PolicyGate.from_file(path)
        d = gate.evaluate("W-1", wave_tags=["prod"])
        self.assertEqual(d.action, "deny")
        self.assertEqual(d.rule_id, "no-prod")
        self.assertEqual(d.reason, "no prod")

    def test_missing_file_returns_allow_all_gate(self):
        gate = PolicyGate.from_file("/nonexistent/policy.json")
        d = gate.evaluate("W-1", wave_tags=["prod"])
        self.assertEqual(d.action, "allow")

    def test_loads_require_approval_rule(self):
        path = self._write_policy({
            "rules": [{"id": "approve-deploy", "action": "require_approval",
                       "match": {"wave_tags": ["deploy"]}, "reason": "needs approval"}],
            "default_action": "allow",
        })
        gate = PolicyGate.from_file(path)
        d = gate.evaluate("W-1", wave_tags=["deploy"])
        self.assertEqual(d.action, "require_approval")

    def test_loads_default_action_from_file(self):
        path = self._write_policy({"rules": [], "default_action": "deny"})
        gate = PolicyGate.from_file(path)
        d = gate.evaluate("W-1")
        self.assertEqual(d.action, "deny")

    def test_disabled_gate_always_allows(self):
        gate = PolicyGate.disabled()
        d = gate.evaluate("W-1", wave_tags=["prod", "critical"], tool="rm-rf")
        self.assertEqual(d.action, "allow")


# ─────────────────────────────────────────────────────────────────────────────
# 4. Decision Parking Lot (SQLite)
# ─────────────────────────────────────────────────────────────────────────────

class TestDecisionParkingLot(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "queue.db")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_gate(self):
        return PolicyGate(
            rules=[PolicyRule("req", "require_approval", {"wave_tags": ["deploy"]}, "Deploy needs approval")],
            db_path=self.db_path,
        )

    @patch("policy_gate.PolicyGate._alert_human")
    def test_park_decision_creates_db_row(self, mock_alert):
        gate = self._make_gate()
        d = gate.evaluate("W-10", wave_tags=["deploy"])
        self.assertEqual(d.action, "require_approval")
        did = gate.park_decision(d)
        self.assertIsNotNone(did)

        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM decisions WHERE decision_id=?", (did,)).fetchone()
        self.assertIsNotNone(row)

    @patch("policy_gate.PolicyGate._alert_human")
    def test_check_parking_lot_returns_pending(self, mock_alert):
        gate = self._make_gate()
        d = gate.evaluate("W-11", wave_tags=["deploy"])
        gate.park_decision(d)
        pending = gate.check_parking_lot("W-11")
        self.assertGreater(len(pending), 0)
        self.assertEqual(pending[0]["status"], "pending")

    @patch("policy_gate.PolicyGate._alert_human")
    def test_resolve_decision_approved(self, mock_alert):
        gate = self._make_gate()
        d = gate.evaluate("W-12", wave_tags=["deploy"])
        did = gate.park_decision(d)
        gate.resolve_decision(did, approved=True)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT status FROM decisions WHERE decision_id=?", (did,)).fetchone()
        self.assertEqual(row[0], "approved")

    @patch("policy_gate.PolicyGate._alert_human")
    def test_resolve_decision_denied(self, mock_alert):
        gate = self._make_gate()
        d = gate.evaluate("W-13", wave_tags=["deploy"])
        did = gate.park_decision(d)
        gate.resolve_decision(did, approved=False)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT status FROM decisions WHERE decision_id=?", (did,)).fetchone()
        self.assertEqual(row[0], "denied")

    @patch("policy_gate.PolicyGate._alert_human")
    def test_check_parking_lot_empty_after_resolve(self, mock_alert):
        gate = self._make_gate()
        d = gate.evaluate("W-14", wave_tags=["deploy"])
        did = gate.park_decision(d)
        gate.resolve_decision(did, approved=True)
        pending = gate.check_parking_lot("W-14")
        self.assertEqual(len(pending), 0)

    def test_no_db_park_returns_none(self):
        gate = PolicyGate(
            rules=[PolicyRule("req", "require_approval", {})],
        )
        d = gate.evaluate("W-nodb")
        result = gate.park_decision(d)
        self.assertIsNone(result)

    @patch("policy_gate.PolicyGate._alert_human")
    def test_alert_human_called_on_park(self, mock_alert):
        gate = self._make_gate()
        d = gate.evaluate("W-15", wave_tags=["deploy"])
        gate.park_decision(d)
        mock_alert.assert_called_once()


# ─────────────────────────────────────────────────────────────────────────────
# 5. OPA integration (mocked)
# ─────────────────────────────────────────────────────────────────────────────

class TestOPAIntegration(unittest.TestCase):

    @patch("policy_gate.subprocess.run")
    @patch("policy_gate.os.unlink")
    def test_opa_allow(self, mock_unlink, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "result": [{"expressions": [{"value": {"action": "allow", "reason": "OPA allowed"}}]}]
            }),
        )
        gate = PolicyGate(rules=[], opa_bundle="./bundle")
        d = gate.evaluate("W-opa", wave_tags=["prod"])
        self.assertEqual(d.action, "allow")
        self.assertEqual(d.reason, "OPA allowed")

    @patch("policy_gate.subprocess.run")
    @patch("policy_gate.os.unlink")
    def test_opa_deny(self, mock_unlink, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=json.dumps({
                "result": [{"expressions": [{"value": {"action": "deny", "reason": "OPA denied", "rule_id": "opa-r1"}}]}]
            }),
        )
        gate = PolicyGate(rules=[], opa_bundle="./bundle")
        d = gate.evaluate("W-opa-deny", wave_tags=["prod"])
        self.assertEqual(d.action, "deny")
        self.assertEqual(d.rule_id, "opa-r1")

    @patch("policy_gate.subprocess.run", side_effect=FileNotFoundError("opa not found"))
    def test_opa_missing_falls_back_to_rules(self, mock_run):
        rules = [PolicyRule("local-deny", "deny", {"wave_tags": ["prod"]})]
        gate = PolicyGate(rules=rules, opa_bundle="./bundle")
        d = gate.evaluate("W-fallback", wave_tags=["prod"])
        # Should fall back to local rules
        self.assertEqual(d.action, "deny")
        self.assertEqual(d.rule_id, "local-deny")

    @patch("policy_gate.subprocess.run")
    @patch("policy_gate.os.unlink")
    def test_opa_nonzero_rc_falls_back(self, mock_unlink, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        rules = [PolicyRule("local-allow", "allow", {})]
        gate = PolicyGate(rules=rules, opa_bundle="./bundle")
        d = gate.evaluate("W-opa-err")
        self.assertEqual(d.action, "allow")


if __name__ == "__main__":
    unittest.main(verbosity=2)
