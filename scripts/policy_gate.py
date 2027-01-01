#!/usr/bin/env python3
"""Declarative Policy-as-Code Governance Gate — stdlib only.

Evaluates allow/deny/require_approval rules from a JSON policy file before
wave or tool execution.  Optionally delegates to OPA (Open Policy Agent) CLI
when available.

Policy file format (policy.json):
    {
      "version": 1,
      "rules": [
        {"id": "no-prod-push", "action": "deny",
         "match": {"wave_tags": ["prod"], "tool": "git-push"},
         "reason": "Production pushes require human approval"},
        {"id": "approve-deploy", "action": "require_approval",
         "match": {"wave_tags": ["deploy"]},
         "reason": "Deployments must be approved before execution"},
        {"id": "allow-tests", "action": "allow",
         "match": {"tool_prefix": "pytest"}}
      ],
      "default_action": "allow",
      "opa_bundle": "optional/path/to/bundle"
    }

Rule evaluation order: deny > require_approval > allow > default_action.
"require_approval" routes to the Decision Parking Lot (SQLite decisions table)
and triggers a human alert sound.

Usage:
    from policy_gate import PolicyGate, PolicyDecision

    gate = PolicyGate.from_file("policy.json", db_path="queue.db")
    decision = gate.evaluate(wave_id="W-01", wave_tags=["deploy"], tool="kubectl-apply")

    if decision.action == "deny":
        raise RuntimeError(decision.reason)
    elif decision.action == "require_approval":
        # parked — wait for human
        gate.park_decision(decision)
    # else: allow → proceed
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


# ─── Data structures ──────────────────────────────────────────────────────────

@dataclass
class PolicyDecision:
    action: str  # "allow" | "deny" | "require_approval"
    rule_id: Optional[str]
    reason: str
    wave_id: str
    tool: Optional[str]
    context: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_allowed(self) -> bool:
        return self.action == "allow"

    @property
    def is_denied(self) -> bool:
        return self.action == "deny"

    @property
    def requires_approval(self) -> bool:
        return self.action == "require_approval"


@dataclass
class PolicyRule:
    id: str
    action: str  # "allow" | "deny" | "require_approval"
    match: Dict[str, Any]
    reason: str = ""

    def matches(self, ctx: Dict[str, Any]) -> bool:
        """Return True if all match criteria are satisfied by ctx."""
        for key, expected in self.match.items():
            if key == "wave_tags":
                tags = ctx.get("wave_tags", [])
                if isinstance(expected, list):
                    if not any(t in tags for t in expected):
                        return False
                else:
                    if expected not in tags:
                        return False
            elif key == "tool":
                if ctx.get("tool") != expected:
                    return False
            elif key == "tool_prefix":
                tool = ctx.get("tool", "")
                if not tool.startswith(expected):
                    return False
            elif key == "wave_id":
                if ctx.get("wave_id") != expected:
                    return False
            elif key == "wave_id_prefix":
                if not ctx.get("wave_id", "").startswith(expected):
                    return False
            else:
                if ctx.get(key) != expected:
                    return False
        return True


class PolicyGate:
    """Evaluates policy rules before wave/tool execution."""

    def __init__(
        self,
        rules: List[PolicyRule],
        default_action: str = "allow",
        opa_bundle: Optional[str] = None,
        db_path: Optional[str] = None,
    ) -> None:
        self._rules = rules
        self._default_action = default_action
        self._opa_bundle = opa_bundle
        self._db_path = db_path
        if db_path:
            self._ensure_decisions_table()

    # ── Factory ───────────────────────────────────────────────────────────────

    @classmethod
    def from_file(cls, policy_path: str, db_path: Optional[str] = None) -> "PolicyGate":
        """Load policy from a JSON file."""
        path = Path(policy_path)
        if not path.exists():
            return cls(rules=[], default_action="allow", db_path=db_path)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rules = [
            PolicyRule(
                id=r.get("id", f"rule-{i}"),
                action=r.get("action", "allow"),
                match=r.get("match", {}),
                reason=r.get("reason", ""),
            )
            for i, r in enumerate(data.get("rules", []))
        ]
        return cls(
            rules=rules,
            default_action=data.get("default_action", "allow"),
            opa_bundle=data.get("opa_bundle"),
            db_path=db_path,
        )

    @classmethod
    def disabled(cls) -> "PolicyGate":
        """No-op gate that always allows."""
        return cls(rules=[], default_action="allow")

    # ── Evaluation ────────────────────────────────────────────────────────────

    def evaluate(
        self,
        wave_id: str,
        wave_tags: Optional[List[str]] = None,
        tool: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> PolicyDecision:
        """Evaluate policy for a given wave/tool execution context."""
        ctx: Dict[str, Any] = {
            "wave_id": wave_id,
            "wave_tags": wave_tags or [],
            "tool": tool or "",
        }
        if extra:
            ctx.update(extra)

        # OPA takes precedence when bundle is configured
        if self._opa_bundle:
            opa_decision = self._evaluate_opa(ctx)
            if opa_decision is not None:
                return opa_decision

        return self._evaluate_rules(ctx)

    def _evaluate_rules(self, ctx: Dict[str, Any]) -> PolicyDecision:
        """Evaluate rules in priority order: deny > require_approval > allow > default."""
        wave_id = ctx.get("wave_id", "")
        tool = ctx.get("tool", "") or None

        deny_rules = [r for r in self._rules if r.action == "deny" and r.matches(ctx)]
        if deny_rules:
            r = deny_rules[0]
            return PolicyDecision(action="deny", rule_id=r.id, reason=r.reason or f"Rule {r.id} denied", wave_id=wave_id, tool=tool, context=ctx)

        approval_rules = [r for r in self._rules if r.action == "require_approval" and r.matches(ctx)]
        if approval_rules:
            r = approval_rules[0]
            return PolicyDecision(action="require_approval", rule_id=r.id, reason=r.reason or f"Rule {r.id} requires approval", wave_id=wave_id, tool=tool, context=ctx)

        allow_rules = [r for r in self._rules if r.action == "allow" and r.matches(ctx)]
        if allow_rules:
            r = allow_rules[0]
            return PolicyDecision(action="allow", rule_id=r.id, reason=r.reason or "Policy allowed", wave_id=wave_id, tool=tool, context=ctx)

        return PolicyDecision(
            action=self._default_action,
            rule_id=None,
            reason="Default policy",
            wave_id=wave_id,
            tool=tool,
            context=ctx,
        )

    def _evaluate_opa(self, ctx: Dict[str, Any]) -> Optional[PolicyDecision]:
        """Delegate to OPA CLI if available. Returns None on failure."""
        try:
            import tempfile
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False
            ) as tmp:
                json.dump({"input": ctx}, tmp)
                tmp_path = tmp.name
            proc = subprocess.run(
                ["opa", "eval", "--bundle", self._opa_bundle,
                 "--input", tmp_path,
                 "--format", "json",
                 "data.wave_policy.decision"],
                capture_output=True, text=True, timeout=10, check=False,
            )
            os.unlink(tmp_path)
            if proc.returncode != 0:
                return None
            result = json.loads(proc.stdout)
            bindings = result.get("result", [{}])[0].get("bindings", {})
            decision_val = bindings.get("decision") or result.get("result", [{}])[0].get("expressions", [{}])[0].get("value", {})
            if isinstance(decision_val, dict):
                action = decision_val.get("action", "allow")
                reason = decision_val.get("reason", "OPA policy")
                rule_id = decision_val.get("rule_id")
                return PolicyDecision(
                    action=action, rule_id=rule_id, reason=reason,
                    wave_id=ctx.get("wave_id", ""), tool=ctx.get("tool") or None,
                    context=ctx,
                )
        except Exception:
            pass
        return None

    # ── Decision Parking Lot ──────────────────────────────────────────────────

    def park_decision(self, decision: PolicyDecision, question: Optional[str] = None) -> Optional[str]:
        """Insert a require_approval decision into the SQLite decisions table.

        Returns the decision_id, or None if no DB configured.
        Also plays a human-alert sound.
        """
        if not self._db_path:
            return None

        q = question or f"Policy rule {decision.rule_id!r} requires approval: {decision.reason}"
        decision_id = f"policy-{decision.wave_id}-{decision.rule_id or 'default'}-{int(time.time())}"
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                """INSERT OR IGNORE INTO decisions
                   (decision_id, wave_id, question, default_taken, status, created_at)
                   VALUES (?, ?, ?, ?, 'pending', datetime('now'))""",
                (decision_id, decision.wave_id, q, "deny"),
            )
            conn.commit()

        self._alert_human(decision)
        return decision_id

    def check_parking_lot(self, wave_id: str) -> List[Dict]:
        """Return all pending decisions for wave_id."""
        if not self._db_path:
            return []
        with sqlite3.connect(self._db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM decisions WHERE wave_id = ? AND status = 'pending'",
                (wave_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def resolve_decision(self, decision_id: str, approved: bool) -> None:
        """Mark a parked decision as approved or denied."""
        if not self._db_path:
            return
        status = "approved" if approved else "denied"
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                "UPDATE decisions SET status = ?, resolved_at = datetime('now') WHERE decision_id = ?",
                (status, decision_id),
            )
            conn.commit()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _ensure_decisions_table(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS decisions (
                    decision_id  TEXT PRIMARY KEY,
                    wave_id      TEXT NOT NULL,
                    question     TEXT NOT NULL,
                    default_taken TEXT,
                    status       TEXT NOT NULL DEFAULT 'pending',
                    resolved_at  TEXT,
                    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            # Add resolved_at column if missing (schema evolution)
            try:
                conn.execute("ALTER TABLE decisions ADD COLUMN resolved_at TEXT")
            except sqlite3.OperationalError:
                pass
            conn.commit()

    @staticmethod
    def _alert_human(decision: PolicyDecision) -> None:
        """Play an alert sound to notify a human that approval is needed."""
        try:
            import platform
            if platform.system() == "Darwin":
                subprocess.run(
                    ["afplay", "/System/Library/Sounds/Sosumi.aiff"],
                    capture_output=True, timeout=3,
                )
            elif platform.system() == "Linux":
                subprocess.run(["paplay", "/usr/share/sounds/freedesktop/stereo/bell.oga"],
                               capture_output=True, timeout=3)
        except Exception:
            pass
        # Terminal bell fallback
        sys.stderr.write(f"\a\n[POLICY] Approval required: {decision.reason}\n")
        sys.stderr.flush()


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Policy gate evaluation CLI")
    ap.add_argument("--policy-file", default="policy.json")
    ap.add_argument("--wave-id", default="W-test")
    ap.add_argument("--wave-tags", default="", help="Comma-separated tags")
    ap.add_argument("--tool", default="")
    ap.add_argument("--db-path", default="")
    args = ap.parse_args()

    gate = PolicyGate.from_file(args.policy_file, db_path=args.db_path or None)
    tags = [t.strip() for t in args.wave_tags.split(",") if t.strip()]
    decision = gate.evaluate(
        wave_id=args.wave_id,
        wave_tags=tags,
        tool=args.tool or None,
    )

    print(json.dumps({
        "action": decision.action,
        "rule_id": decision.rule_id,
        "reason": decision.reason,
    }, indent=2))

    if decision.requires_approval and args.db_path:
        did = gate.park_decision(decision)
        print(f"Parked decision_id: {did}")

    sys.exit(0 if decision.is_allowed else (2 if decision.requires_approval else 1))
