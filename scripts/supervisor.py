#!/usr/bin/env python3
"""Durable SQLite wave state machine supervisor — stdlib only.

Runs waves strictly in wave_order from SQLite, SHA-256 locks gate files,
verifies non-LLM contracts before marking DONE, switches providers on quota
or outage, and is immune to SIGHUP/PTY teardown.

Usage:
    python3 supervisor.py               # Run the supervisor loop
    python3 supervisor.py --init-only   # Seed waves from WAVES constant, then exit
    python3 supervisor.py --status      # Print current wave statuses and exit
    python3 supervisor.py --trajectory  # Print trajectory telemetry summary
    python3 supervisor.py --scorecard   # Print pass^k consistency scorecard
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import resource
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from process_guard import check_backpressure, kill_orphaned_browsers

# ─── SIGHUP immunity ────────────────────────────────────────────────────────
signal.signal(signal.SIGHUP, signal.SIG_IGN)

# ─── Configuration (customize for your project) ────────────────────────────
WORK_DIR = Path.home() / ".autonomous-loop"
DB_PATH = WORK_DIR / "queue.db"
LOG_PATH = WORK_DIR / "logs" / "supervisor.log"
WAVE_TIMEOUT_SEC = 2700   # 45 min per wave
MAX_ATTEMPTS = 3
MAX_TIMEOUT_RESCUES = 2

# Provider command chains — customize these for your LLM CLI.
# Each entry: {"id": str, "cmd": list[str]}
# The router appends the prompt string as the last argument.
PROVIDERS_WORKER: list[dict] = [
    {
        "id": "primary",
        "cmd": [
            "claude",
            "--dangerously-skip-permissions",
            "--model", "claude-opus-4-8",
            "-p",
        ],
    },
    # Add secondary provider here:
    # {"id": "secondary", "cmd": ["opencode", "run", "-m", "some-model"]},
]

# Optional independent critic/reviewer CLI for cross-model review gate
# before mark_done (e.g. [{"id": "critic", "cmd": ["codex", "exec"]}]).
# Must output "VERDICT: PASS" to approve; "VERDICT: REJECT" blocks DONE (rc=98).
PROVIDERS_REVIEWER: list[dict] = []

# Files whose SHA-256 must not change during any wave.
# If modified, the file is reverted and rc=99 (TAMPER) is recorded.
LOCKED_GATE_FILES: list[Path] = []
# Example: LOCKED_GATE_FILES = [Path("./verification/gate_check.py")]

# Waves — define your project's waves here.
# Each tuple: (wave_id, title, prompt, wave_order)
# Prompt may contain {wave_id}, {title}, {retry_hint} placeholders.
WAVES: list[tuple[str, str, str, int]] = [
    # ("W1", "Example wave", "Perform task X and write HANDOFF_W1.md", 1),
]


# ─── Logging ────────────────────────────────────────────────────────────────

def log(msg: str) -> None:
    line = f"[{dt.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


# ─── SHA-256 gate utilities ─────────────────────────────────────────────────

def compute_sha256(path: Path) -> str:
    if not path.exists():
        return "MISSING"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_gate_file(path: Path, expected_sha256: str) -> tuple[bool, str]:
    """Return (ok, actual_sha256). ok=True iff file matches expected hash."""
    actual = compute_sha256(path)
    return actual == expected_sha256, actual


def snapshot_gate_hashes() -> dict[str, str]:
    """Return {path_str: sha256} for all locked gate files."""
    return {str(p): compute_sha256(p) for p in LOCKED_GATE_FILES}


def check_gate_tamper(before: dict[str, str]) -> tuple[bool, str]:
    """Compare current hashes against snapshot. Returns (tampered, detail)."""
    for path_str, before_hash in before.items():
        if before_hash == "MISSING":
            continue
        after_hash = compute_sha256(Path(path_str))
        if after_hash != before_hash:
            return True, f"TAMPER: {Path(path_str).name} changed ({before_hash[:12]}→{after_hash[:12]})"
    return False, ""


def revert_gate_file(path: Path) -> None:
    """Revert a gate file to its last committed version."""
    subprocess.run(
        ["git", "checkout", "--", str(path)],
        cwd=str(path.parent),
        check=False,
        timeout=15,
    )


# ─── Three-Tier Execution-First Gate Contract ──────────────────────────────


class GateResult:
    """Result of a single gate tier evaluation."""

    def __init__(self, passed: bool, tier: int, checks: list, elapsed_sec: float = 0.0):
        self.passed = passed
        self.tier = tier
        self.checks = checks  # list of {"name": str, "passed": bool, "detail": str}
        self.elapsed_sec = elapsed_sec

    def __repr__(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        return f"GateResult(tier={self.tier}, {status}, checks={len(self.checks)}, {self.elapsed_sec:.2f}s)"

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "tier": self.tier,
            "checks": self.checks,
            "elapsed_sec": self.elapsed_sec,
        }


class ThreeTierGate:
    """Three-tier execution-first gate contract.

    Tier 1 (Lint/Compile): Lightweight structural checks -- file exists, valid
        JSON/YAML, lint passes. Fast, deterministic.
    Tier 2 (Real Execution/Live Artifact Check): Actually run the artifact or
        check a live service -- execute test suites, validate API responses,
        check real compilation output. Not just file-size checks.
    Tier 3 (Negative/Mutation Anti-Fake-Green Proof): Verify the test ALSO
        fails on known-bad input (inject a mutation, confirm it is caught).
        Explicitly rejects handoff-size-only gates.

    Supports two APIs:
    - Programmatic: ``add_tier{1,2,3}_check(name, fn)`` then ``run_tier{1,2,3}()``
    - Direct: ``run_tier{1,2,3}(checks=[list_of_callables])``
    - Supervisor integration: ``ThreeTierGate(wave_id, work_dir)`` with default checks
    """

    def __init__(self, wave_id: str, work_dir: Path = None):
        self.wave_id = wave_id
        self.work_dir = Path(work_dir) if work_dir else None
        self._tier1_checks: list[tuple[str, callable]] = []
        self._tier2_checks: list[tuple[str, callable]] = []
        self._tier3_checks: list[tuple[str, callable]] = []

    def add_tier1_check(self, name: str, fn) -> None:
        """Register a Tier 1 (lint/compile) check."""
        self._tier1_checks.append((name, fn))

    def add_tier2_check(self, name: str, fn) -> None:
        """Register a Tier 2 (real execution) check."""
        self._tier2_checks.append((name, fn))

    def add_tier3_check(self, name: str, fn) -> None:
        """Register a Tier 3 (negative/mutation) check."""
        self._tier3_checks.append((name, fn))

    def _run_checks_list(self, tier: int, checks: list) -> dict:
        """Run a list of (name, fn) checks and return a result dict.

        Each fn must return (bool, str) -- (passed, detail).
        Returns dict with 'passed' and 'checks' keys.
        """
        results: list[dict] = []
        t0 = time.monotonic()
        all_passed = True
        for name, check_fn in checks:
            try:
                passed, detail = check_fn()
            except Exception as exc:
                passed, detail = False, f"Exception: {exc}"
            results.append({"name": name, "passed": passed, "detail": detail})
            if not passed:
                all_passed = False
        elapsed = time.monotonic() - t0
        return {"passed": all_passed, "tier": tier, "checks": results, "elapsed_sec": elapsed}

    def _run_callables(self, tier: int, checks: list) -> GateResult:
        """Run a list of bare callables (each returning (bool, str)) and return GateResult."""
        results: list[dict] = []
        t0 = time.monotonic()
        all_passed = True
        for check_fn in (checks or []):
            name = getattr(check_fn, "__name__", str(check_fn))
            try:
                passed, detail = check_fn()
            except Exception as exc:
                passed, detail = False, f"Exception: {exc}"
            results.append({"name": name, "passed": passed, "detail": detail})
            if not passed:
                all_passed = False
        elapsed = time.monotonic() - t0
        return GateResult(passed=all_passed, tier=tier, checks=results, elapsed_sec=elapsed)

    def run_tier1(self, checks: list = None):
        """Tier 1: Lint/compile/structural checks.

        If named checks were added via add_tier1_check, runs those and returns dict.
        If 'checks' list of callables is passed, runs those and returns GateResult.
        If neither, runs default structural checks and returns GateResult.
        """
        if self._tier1_checks:
            return self._run_checks_list(1, self._tier1_checks)
        if checks is not None:
            return self._run_callables(1, checks)
        if self.work_dir:
            return self._run_callables(1, [self._default_tier1_handoff_check])
        return {"passed": True, "tier": 1, "checks": [], "elapsed_sec": 0.0}

    def run_tier2(self, checks: list = None):
        """Tier 2: Real execution checks -- actually run commands and verify output."""
        if self._tier2_checks:
            return self._run_checks_list(2, self._tier2_checks)
        if checks is not None:
            return self._run_callables(2, checks)
        if self.work_dir:
            return self._run_callables(2, [self._default_tier2_exec_check])
        return {"passed": True, "tier": 2, "checks": [], "elapsed_sec": 0.0}

    def run_tier3(self, checks: list = None):
        """Tier 3: Negative/mutation proof -- verify tests catch known-bad input."""
        if self._tier3_checks:
            return self._run_checks_list(3, self._tier3_checks)
        if checks is not None:
            return self._run_callables(3, checks)
        if self.work_dir:
            return self._run_callables(3, [self._default_tier3_mutation_check])
        return {"passed": True, "tier": 3, "checks": [], "elapsed_sec": 0.0}

    def run_all(self, tier1_checks: list = None, tier2_checks: list = None, tier3_checks: list = None):
        """Run all tiers sequentially; stop on first failure.

        When using the add_tier*_check API, returns a dict with 'passed',
        'failed_tier', and per-tier details.
        When using callables or defaults, returns a list of GateResult.
        """
        use_named = bool(self._tier1_checks or self._tier2_checks or self._tier3_checks)

        if use_named:
            # Named-check API -- return aggregated dict
            tiers_run = []
            for tier_num, runner in [(1, self.run_tier1), (2, self.run_tier2), (3, self.run_tier3)]:
                result = runner()
                tiers_run.append((tier_num, result))
                if not result["passed"]:
                    return {
                        "passed": False,
                        "failed_tier": tier_num,
                        "tiers_run": [t for t, _ in tiers_run],
                        "details": {str(t): r for t, r in tiers_run},
                    }
            return {
                "passed": True,
                "failed_tier": None,
                "tiers_run": [t for t, _ in tiers_run],
                "details": {str(t): r for t, r in tiers_run},
            }

        # Callable/default API -- return list of GateResult
        results = []
        for tier_num, checks_arg in [(1, tier1_checks), (2, tier2_checks), (3, tier3_checks)]:
            runner = {1: self.run_tier1, 2: self.run_tier2, 3: self.run_tier3}[tier_num]
            result = runner(checks_arg)
            results.append(result)
            if not result.passed:
                break
        return results

    # ── Default checks (require work_dir) ──

    def _default_tier1_handoff_check(self) -> tuple:
        """Default tier 1: verify handoff file exists and has substance."""
        handoff = self.work_dir / f"HANDOFF_{self.wave_id}.md"
        if not handoff.exists():
            return False, f"HANDOFF_{self.wave_id}.md missing"
        size = handoff.stat().st_size
        if size < 50:
            return False, f"HANDOFF_{self.wave_id}.md too short ({size} bytes)"
        return True, f"HANDOFF_{self.wave_id}.md present ({size} bytes)"

    def _default_tier2_exec_check(self) -> tuple:
        """Default tier 2: look for and run a wave-specific test script."""
        test_script = self.work_dir / f"test_{self.wave_id}.sh"
        if not test_script.exists():
            return True, f"No test_{self.wave_id}.sh found; tier 2 vacuously passed"
        try:
            proc = subprocess.run(
                ["bash", str(test_script)],
                capture_output=True, text=True, timeout=120,
                cwd=str(self.work_dir), stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                return True, f"test_{self.wave_id}.sh passed (rc=0)"
            return False, f"test_{self.wave_id}.sh failed rc={proc.returncode}: {(proc.stderr or proc.stdout or '')[:200]}"
        except subprocess.TimeoutExpired:
            return False, f"test_{self.wave_id}.sh timed out (>120s)"
        except Exception as exc:
            return False, f"test_{self.wave_id}.sh error: {exc}"

    def _default_tier3_mutation_check(self) -> tuple:
        """Default tier 3: mutation/negative test script."""
        mut_script = self.work_dir / f"mutation_test_{self.wave_id}.sh"
        if not mut_script.exists():
            return True, f"No mutation_test_{self.wave_id}.sh found; tier 3 vacuously passed"
        try:
            proc = subprocess.run(
                ["bash", str(mut_script)],
                capture_output=True, text=True, timeout=120,
                cwd=str(self.work_dir), stdin=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                return True, f"mutation_test_{self.wave_id}.sh confirmed mutation detected (rc=0)"
            return False, f"mutation_test_{self.wave_id}.sh failed rc={proc.returncode}: mutation NOT caught"
        except subprocess.TimeoutExpired:
            return False, f"mutation_test_{self.wave_id}.sh timed out (>120s)"
        except Exception as exc:
            return False, f"mutation_test_{self.wave_id}.sh error: {exc}"


# ─── Expectation-to-Gate Contract ──────────────────────────────────────────


class ExpectationContract:
    """Binds user-defined acceptance criteria to gate checks.

    Supports two APIs:
    - Lightweight (test-friendly): ``ExpectationContract(wave_id=...)`` with
      ``add(label, check_fn)`` and ``check()`` returning a result dict.
    - SQLite-backed (supervisor integration): ``ExpectationContract(db_path=...)``
      with ``add_expectation(wave_id, criterion, ...)`` and ``check_expectations(...)``.
    """

    def __init__(self, wave_id: str = None, db_path: Path = None):
        self.wave_id = wave_id
        self._expectations: list[dict] = []  # lightweight in-memory store
        self.db_path = Path(db_path) if db_path else None
        if self.db_path:
            self._init_table()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_table(self) -> None:
        conn = self._connect()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS expectations (
                expectation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                wave_id TEXT NOT NULL,
                criterion TEXT NOT NULL,
                gate_tier INTEGER NOT NULL DEFAULT 1,
                check_cmd TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                result TEXT DEFAULT '',
                checked_at TEXT DEFAULT ''
            )"""
        )
        conn.commit()
        conn.close()

    # ── Lightweight API (in-memory, test-friendly) ──

    def add(self, label: str, check_fn) -> None:
        """Add an expectation with a label and check callable (returns bool)."""
        self._expectations.append({"label": label, "check_fn": check_fn})

    def list_expectations(self, wave_id: str = None) -> list:
        """List expectations. In lightweight mode, returns in-memory list.
        In SQLite mode, queries the DB.
        """
        if not self.db_path:
            return [{"label": e["label"]} for e in self._expectations]
        conn = self._connect()
        if wave_id:
            rows = conn.execute(
                """SELECT expectation_id, wave_id, criterion, gate_tier, check_cmd, status, result, checked_at
                   FROM expectations WHERE wave_id=? ORDER BY expectation_id ASC""",
                (wave_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT expectation_id, wave_id, criterion, gate_tier, check_cmd, status, result, checked_at
                   FROM expectations ORDER BY wave_id ASC, expectation_id ASC"""
            ).fetchall()
        conn.close()
        return [
            {
                "expectation_id": r[0], "wave_id": r[1], "criterion": r[2],
                "gate_tier": r[3], "check_cmd": r[4], "status": r[5],
                "result": r[6], "checked_at": r[7],
            }
            for r in rows
        ]

    def check(self) -> dict:
        """Check all in-memory expectations. Returns a result dict."""
        met = 0
        total = len(self._expectations)
        failed = []
        for e in self._expectations:
            try:
                result = e["check_fn"]()
            except Exception:
                result = False
            if result:
                met += 1
            else:
                failed.append({"label": e["label"]})
        return {
            "passed": met == total,
            "met": met,
            "total": total,
            "wave_id": self.wave_id or "",
            "failed": failed,
        }

    # ── SQLite-backed API (supervisor integration) ──

    def add_expectation(
        self, wave_id: str, criterion: str, gate_tier: int = 1, check_cmd: str = ""
    ) -> int:
        """Register an acceptance criterion for a wave in SQLite."""
        conn = self._connect()
        cur = conn.execute(
            """INSERT INTO expectations(wave_id, criterion, gate_tier, check_cmd, status)
               VALUES (?, ?, ?, ?, 'PENDING')""",
            (wave_id, criterion, gate_tier, check_cmd),
        )
        eid = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return eid

    def check_expectations(
        self, wave_id: str, gate_results: list, critic_cmd: list = None
    ) -> tuple:
        """Verify all SQLite expectations for a wave are met.

        Args:
            wave_id: Wave identifier.
            gate_results: List of GateResult objects from ThreeTierGate.run_all().
            critic_cmd: Optional reviewer command list for cross-model critic check.

        Returns:
            (all_met: bool, details: list[dict])
        """
        conn = self._connect()
        rows = conn.execute(
            """SELECT expectation_id, criterion, gate_tier, check_cmd
               FROM expectations WHERE wave_id=? AND status='PENDING'""",
            (wave_id,),
        ).fetchall()

        now_iso = dt.datetime.now().astimezone().isoformat()
        details = []
        all_met = True

        tier_passed = {}
        for gr in gate_results:
            tier_passed[gr.tier] = gr.passed

        for eid, criterion, gate_tier, check_cmd in rows:
            met = True
            result_detail = ""

            if gate_tier in tier_passed:
                if not tier_passed[gate_tier]:
                    met = False
                    result_detail = f"Gate tier {gate_tier} failed"
            else:
                met = False
                result_detail = f"Gate tier {gate_tier} was not reached"

            if met and check_cmd:
                try:
                    proc = subprocess.run(
                        check_cmd, shell=True,
                        capture_output=True, text=True, timeout=60,
                        stdin=subprocess.DEVNULL,
                    )
                    if proc.returncode != 0:
                        met = False
                        result_detail = f"check_cmd failed rc={proc.returncode}: {(proc.stderr or proc.stdout or '')[:200]}"
                    else:
                        result_detail = f"check_cmd passed: {(proc.stdout or '').strip()[:200]}"
                except subprocess.TimeoutExpired:
                    met = False
                    result_detail = "check_cmd timed out (>60s)"
                except Exception as exc:
                    met = False
                    result_detail = f"check_cmd error: {exc}"

            status = "MET" if met else "FAILED"
            conn.execute(
                """UPDATE expectations SET status=?, result=?, checked_at=? WHERE expectation_id=?""",
                (status, result_detail, now_iso, eid),
            )
            if not met:
                all_met = False
            details.append({
                "expectation_id": eid, "criterion": criterion,
                "gate_tier": gate_tier, "met": met, "detail": result_detail,
            })

        if all_met and critic_cmd:
            try:
                prompt = f"Review wave {wave_id} expectations: " + "; ".join(r[1] for r in rows)
                proc = subprocess.run(
                    list(critic_cmd) + [prompt],
                    capture_output=True, text=True, timeout=180,
                    stdin=subprocess.DEVNULL, start_new_session=True,
                )
                output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
                if re.search(r"VERDICT:\s*PASS\b", output, re.IGNORECASE):
                    details.append({"expectation_id": -1, "criterion": "Critic review", "gate_tier": 0, "met": True, "detail": "Critic VERDICT: PASS"})
                else:
                    all_met = False
                    m = re.search(r"VERDICT:\s*REJECT[^\n]*", output, re.IGNORECASE)
                    reject_detail = m.group(0) if m else output[-160:] if output else f"rc={proc.returncode}"
                    details.append({"expectation_id": -1, "criterion": "Critic review", "gate_tier": 0, "met": False, "detail": f"Critic rejected: {reject_detail}"})
            except Exception as exc:
                all_met = False
                details.append({"expectation_id": -1, "criterion": "Critic review", "gate_tier": 0, "met": False, "detail": f"Critic error: {exc}"})

        conn.commit()
        conn.close()
        return all_met, details


# ─── Pass^k Consistency & Trajectory/Cost Scorecard ────────────────────────


class ConsistencyScorecard:
    """Tracks pass^k consistency and per-wave trajectory metrics.

    pass^k: run the same check k times; all must pass to confirm consistency.
    Trajectory: tool calls, latency, error counts, retry counts, rollback
    counts, token estimates, peak RAM -- stored in SQLite + JSONL.

    Supports two APIs:
    - Test-friendly: ``ConsistencyScorecard(db_path=...)`` with ``pass_k(label, fn, k=3)``,
      ``record_event(wave_id, event_type, data_dict)``, ``summarize(wave_id)``,
      ``render_markdown()``, ``export_jsonl(out_path)``
    - Supervisor integration: ``ConsistencyScorecard(db_path, work_dir)`` with
      ``record_event(wave_id, event_type, tool_name=..., ...)``, ``wave_summary(wave_id)``,
      ``render_scorecard(wave_id)``, ``export_jsonl(wave_id, out_path)``
    """

    def __init__(self, db_path: Path, work_dir: Path = None):
        self.db_path = Path(db_path)
        self.work_dir = Path(work_dir) if work_dir else None
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_table(self) -> None:
        conn = self._connect()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS trajectory_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                wave_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                tool_name TEXT DEFAULT '',
                latency_sec REAL DEFAULT 0.0,
                error INTEGER DEFAULT 0,
                retry INTEGER DEFAULT 0,
                rollback INTEGER DEFAULT 0,
                tokens INTEGER DEFAULT 0,
                tokens_in INTEGER DEFAULT 0,
                tokens_out INTEGER DEFAULT 0,
                cost_usd REAL DEFAULT 0.0,
                peak_ram_mb REAL DEFAULT 0.0,
                detail TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        conn.commit()
        conn.close()

    # ── pass^k ──

    def pass_k(self, label: str, check_fn, k: int = 3) -> dict:
        """Run check_fn k times; return result dict.

        Returns {"passed": bool, "k": int, "pass_count": int, "fail_count": int, "results": list}.
        """
        results = []
        pass_count = 0
        fail_count = 0
        for i in range(k):
            try:
                passed, detail = check_fn()
            except Exception as exc:
                passed, detail = False, f"Exception on run {i+1}: {exc}"
            results.append({"run": i + 1, "passed": passed, "detail": detail})
            if passed:
                pass_count += 1
            else:
                fail_count += 1
        return {
            "passed": pass_count == k,
            "k": k,
            "pass_count": pass_count,
            "fail_count": fail_count,
            "label": label,
            "results": results,
        }

    def run_pass_k(self, check_fn, k: int = 3, label: str = "") -> tuple:
        """Run check_fn k times; return (all_passed, results_list). Supervisor API."""
        res = self.pass_k(label or "check", check_fn, k)
        return res["passed"], res["results"]

    # ── Event recording ──

    def record_event(self, wave_id: str, event_type: str, data: dict = None, **kwargs) -> int:
        """Record a trajectory event in SQLite.

        Accepts either a data dict (test API) or keyword args (supervisor API).
        """
        if data is not None:
            # Test API -- data is a dict of arbitrary fields
            tool_name = str(data.get("tool", data.get("tool_name", "")))
            latency_sec = float(data.get("duration_ms", 0)) / 1000.0 if "duration_ms" in data else float(data.get("latency_sec", 0.0))
            error = 1 if data.get("error", False) or event_type == "error" else 0
            retry = 1 if data.get("retry", False) or event_type == "retry" else 0
            rollback = 1 if data.get("rollback", False) or event_type == "rollback" else 0
            tokens = int(data.get("tokens", 0))
            tokens_in = int(data.get("tokens_in", 0))
            tokens_out = int(data.get("tokens_out", 0))
            cost_usd = float(data.get("cost_usd", 0.0))
            peak_ram_mb = float(data.get("peak_ram_mb", 0.0))
            detail = json.dumps(data)
        else:
            tool_name = str(kwargs.get("tool_name", ""))
            latency_sec = float(kwargs.get("latency_sec", 0.0))
            error = 1 if kwargs.get("error", False) else 0
            retry = 1 if kwargs.get("retry", False) else 0
            rollback = 1 if kwargs.get("rollback", False) else 0
            tokens = int(kwargs.get("tokens", 0))
            tokens_in = int(kwargs.get("tokens_in", 0))
            tokens_out = int(kwargs.get("tokens_out", 0))
            cost_usd = float(kwargs.get("cost_usd", 0.0))
            peak_ram_mb = float(kwargs.get("peak_ram_mb", 0.0))
            detail = str(kwargs.get("detail", ""))

        now_iso = dt.datetime.now().astimezone().isoformat()
        conn = self._connect()
        cur = conn.execute(
            """INSERT INTO trajectory_events(
                wave_id, event_type, tool_name, latency_sec, error, retry,
                rollback, tokens, tokens_in, tokens_out, cost_usd, peak_ram_mb,
                detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                wave_id, event_type, tool_name, latency_sec,
                error, retry, rollback, tokens, tokens_in, tokens_out,
                cost_usd, peak_ram_mb, detail, now_iso,
            ),
        )
        eid = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return eid

    # ── Summarise ──

    def summarize(self, wave_id: str = None) -> dict:
        """Return summary dict for a wave (test API).

        Returns dict with: total_events, event_counts, total_tokens_in,
        total_tokens_out, total_cost_usd, peak_ram_mb.
        """
        conn = self._connect()
        if wave_id:
            where = "WHERE wave_id=?"
            params = (wave_id,)
        else:
            where = ""
            params = ()

        rows = conn.execute(
            f"SELECT event_type, COUNT(*) FROM trajectory_events {where} GROUP BY event_type",
            params,
        ).fetchall()
        event_counts = {r[0]: r[1] for r in rows}

        agg = conn.execute(
            f"""SELECT
                COUNT(*),
                COALESCE(SUM(tokens_in), 0),
                COALESCE(SUM(tokens_out), 0),
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(MAX(peak_ram_mb), 0.0),
                COALESCE(SUM(latency_sec), 0.0),
                COALESCE(SUM(error), 0),
                COALESCE(SUM(retry), 0),
                COALESCE(SUM(rollback), 0),
                COALESCE(SUM(tokens), 0)
            FROM trajectory_events {where}""",
            params,
        ).fetchone()
        conn.close()

        return {
            "wave_id": wave_id or "(all)",
            "total_events": agg[0],
            "event_counts": event_counts,
            "total_tokens_in": agg[1],
            "total_tokens_out": agg[2],
            "total_cost_usd": agg[3],
            "peak_ram_mb": agg[4],
            "total_latency_sec": agg[5],
            "errors": agg[6],
            "retries": agg[7],
            "rollbacks": agg[8],
            "total_tokens": agg[9],
        }

    def wave_summary(self, wave_id: str) -> dict:
        """Return summary dict for a wave (supervisor API)."""
        s = self.summarize(wave_id)
        return {
            "wave_id": wave_id,
            "total_calls": s["total_events"],
            "total_latency_sec": s["total_latency_sec"],
            "errors": s["errors"],
            "retries": s["retries"],
            "rollbacks": s["rollbacks"],
            "total_tokens": s["total_tokens"],
            "est_cost_usd": s["total_cost_usd"],
            "peak_ram_mb": s["peak_ram_mb"],
        }

    # ── Rendering ──

    def render_markdown(self) -> str:
        """Render markdown table of all events grouped by wave."""
        conn = self._connect()
        wave_ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT wave_id FROM trajectory_events ORDER BY wave_id"
        ).fetchall()]

        lines = ["# Trajectory & Consistency Scorecard", ""]
        lines.append("| Wave | Event | Count |")
        lines.append("| :--- | :--- | ---: |")

        for wid in wave_ids:
            rows = conn.execute(
                "SELECT event_type, COUNT(*) FROM trajectory_events WHERE wave_id=? GROUP BY event_type",
                (wid,),
            ).fetchall()
            for etype, count in rows:
                lines.append(f"| `{wid}` | {etype} | {count} |")
        conn.close()
        return "\n".join(lines) + "\n"

    def render_scorecard(self, wave_id: str = None) -> str:
        """Render markdown scorecard for one or all waves (supervisor API)."""
        conn = self._connect()
        if wave_id:
            wave_ids = [wave_id]
        else:
            wave_ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT wave_id FROM trajectory_events ORDER BY wave_id"
            ).fetchall()]
        conn.close()

        lines = ["# Trajectory & Consistency Scorecard", ""]
        lines.append("| Wave | Calls | Latency(s) | Errors | Retries | Rollbacks | Tokens | Cost($) | Peak RAM(MB) |")
        lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")

        for wid in wave_ids:
            s = self.wave_summary(wid)
            lines.append(
                f"| `{wid}` | {s['total_calls']} | {s['total_latency_sec']:.1f} | "
                f"{s['errors']} | {s['retries']} | {s['rollbacks']} | "
                f"{s['total_tokens']} | {s['est_cost_usd']:.4f} | {s['peak_ram_mb']:.1f} |"
            )
        return "\n".join(lines) + "\n"

    # ── Export ──

    def export_jsonl(self, out_path_or_wave_id, out_path: Path = None) -> int:
        """Export trajectory events as JSONL.

        Supports two calling conventions:
        - export_jsonl(out_path) -- export ALL events (test API)
        - export_jsonl(wave_id, out_path) -- export events for a wave (supervisor API)
        """
        conn = self._connect()
        if out_path is not None:
            # Supervisor API: first arg is wave_id
            wave_id = str(out_path_or_wave_id)
            rows = conn.execute(
                """SELECT event_id, wave_id, event_type, tool_name, latency_sec,
                          error, retry, rollback, tokens, cost_usd, peak_ram_mb,
                          detail, created_at
                   FROM trajectory_events WHERE wave_id=? ORDER BY event_id ASC""",
                (wave_id,),
            ).fetchall()
            final_path = Path(out_path)
        else:
            # Test API: first arg is out_path
            rows = conn.execute(
                """SELECT event_id, wave_id, event_type, tool_name, latency_sec,
                          error, retry, rollback, tokens, cost_usd, peak_ram_mb,
                          detail, created_at
                   FROM trajectory_events ORDER BY event_id ASC"""
            ).fetchall()
            final_path = Path(out_path_or_wave_id)
        conn.close()

        final_path.parent.mkdir(parents=True, exist_ok=True)
        with final_path.open("w", encoding="utf-8") as fh:
            for r in rows:
                record = {
                    "event_id": r[0], "wave_id": r[1], "event_type": r[2],
                    "tool_name": r[3], "latency_sec": r[4], "error": bool(r[5]),
                    "retry": bool(r[6]), "rollback": bool(r[7]),
                    "tokens": r[8], "cost_usd": r[9], "peak_ram_mb": r[10],
                    "detail": r[11], "created_at": r[12],
                }
                fh.write(json.dumps(record) + "\n")
        return len(rows)


# ─── Golden-PR Regression Harness Template ─────────────────────────────────


class GoldenPRHarness:
    """Template for testing that a PR does not regress known-good behavior.

    Stores golden artifacts (expected outputs) with SHA-256 checksums and
    compares current artifacts against them for snapshot-based regression testing.

    Supports two APIs:
    - File-based (test-friendly): ``GoldenPRHarness(golden_dir=...)`` with
      ``register(name, path)``, ``check(name, path)``, ``update(name, path)``, ``list()``
    - SQLite-backed (supervisor): ``GoldenPRHarness(db_path=..., work_dir=...)``
      with ``register_golden(...)``, ``check_regression(...)``, etc.
    """

    def __init__(self, golden_dir: Path = None, db_path: Path = None, work_dir: Path = None):
        self.golden_dir = Path(golden_dir) if golden_dir else None
        self.db_path = Path(db_path) if db_path else None
        self.work_dir = Path(work_dir) if work_dir else None
        self._goldens: dict[str, dict] = {}  # in-memory store for file-based API
        if self.db_path:
            self._init_table()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_table(self) -> None:
        conn = self._connect()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS golden_artifacts (
                name TEXT PRIMARY KEY,
                artifact_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        conn.commit()
        conn.close()

    # ── File-based API (test-friendly) ──

    def register(self, name: str, artifact_path: Path) -> None:
        """Register a golden artifact by computing and storing its SHA-256."""
        artifact_path = Path(artifact_path)
        sha = compute_sha256(artifact_path)
        self._goldens[name] = {
            "name": name,
            "artifact_path": str(artifact_path),
            "sha256": sha,
        }
        # Also save a copy in golden_dir if available
        if self.golden_dir:
            import shutil
            dest = self.golden_dir / f"{name}.golden"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(artifact_path), str(dest))

    def check(self, name: str, current_path: Path) -> dict:
        """Check current artifact against golden. Returns dict."""
        current_path = Path(current_path)
        if name not in self._goldens:
            return {"passed": False, "name": name, "detail": f"No golden registered for '{name}'"}
        golden = self._goldens[name]
        if not current_path.exists():
            return {"passed": False, "name": name, "detail": f"Current artifact not found: {current_path}"}
        current_sha = compute_sha256(current_path)
        if current_sha == golden["sha256"]:
            return {"passed": True, "name": name, "detail": f"Matches golden (SHA-256={current_sha[:16]}...)"}
        return {
            "passed": False,
            "name": name,
            "detail": f"REGRESSION: differs from golden. Golden={golden['sha256'][:16]}... Current={current_sha[:16]}...",
            "reason": f"REGRESSION: content differs from golden",
        }

    def update(self, name: str, artifact_path: Path) -> None:
        """Update golden artifact after intentional change."""
        self.register(name, artifact_path)

    def list(self) -> list:
        """List all registered golden artifacts."""
        return [
            {"name": g["name"], "sha256": g["sha256"], "artifact_path": g["artifact_path"]}
            for g in sorted(self._goldens.values(), key=lambda x: x["name"])
        ]

    # ── SQLite-backed API (supervisor integration) ──

    def register_golden(self, name: str, artifact_path: str, sha256: str = None) -> None:
        """Register a golden artifact in SQLite."""
        full_path = Path(artifact_path)
        if self.work_dir and not full_path.is_absolute():
            full_path = self.work_dir / full_path
        if sha256 is None:
            sha256 = compute_sha256(full_path)
        now_iso = dt.datetime.now().astimezone().isoformat()
        conn = self._connect()
        conn.execute(
            """INSERT OR REPLACE INTO golden_artifacts(name, artifact_path, sha256, registered_at, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (name, str(artifact_path), sha256, now_iso, now_iso),
        )
        conn.commit()
        conn.close()

    def check_regression(self, name: str, current_path: str) -> tuple:
        """Compare current artifact against golden in SQLite. Returns (passed, detail)."""
        conn = self._connect()
        row = conn.execute(
            "SELECT artifact_path, sha256 FROM golden_artifacts WHERE name=?", (name,),
        ).fetchone()
        conn.close()
        if row is None:
            return False, f"No golden artifact registered with name '{name}'"
        _, golden_sha = row
        full_path = Path(current_path)
        if self.work_dir and not full_path.is_absolute():
            full_path = self.work_dir / full_path
        if not full_path.exists():
            return False, f"Current artifact not found: {full_path}"
        current_sha = compute_sha256(full_path)
        if current_sha == golden_sha:
            return True, f"Artifact '{name}' matches golden (SHA-256={current_sha[:16]}...)"
        return False, (
            f"REGRESSION: artifact '{name}' differs from golden. "
            f"Golden SHA-256={golden_sha[:16]}... Current={current_sha[:16]}..."
        )

    def list_goldens(self) -> list:
        """List all registered golden artifacts from SQLite."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT name, artifact_path, sha256, registered_at, updated_at FROM golden_artifacts ORDER BY name"
        ).fetchall()
        conn.close()
        return [{"name": r[0], "artifact_path": r[1], "sha256": r[2], "registered_at": r[3], "updated_at": r[4]} for r in rows]

    def update_golden(self, name: str, new_path: str) -> None:
        """Update golden artifact in SQLite after an intentional change."""
        full_path = Path(new_path)
        if self.work_dir and not full_path.is_absolute():
            full_path = self.work_dir / full_path
        new_sha = compute_sha256(full_path)
        now_iso = dt.datetime.now().astimezone().isoformat()
        conn = self._connect()
        conn.execute(
            "UPDATE golden_artifacts SET artifact_path=?, sha256=?, updated_at=? WHERE name=?",
            (str(new_path), new_sha, now_iso, name),
        )
        conn.commit()
        conn.close()


# ─── Hidden-Gates Runner ─────────────────────────────────────────────────────


class HiddenGateRunner:
    """Loads and executes held-out verification scripts from a hidden directory.

    Key isolation property: the directory path is NEVER included in any worker
    prompt, so workers cannot see or infer the gate assertions at runtime.
    Scripts are executed by the supervisor after the worker exits rc=0,
    before the wave is marked DONE.

    Script conventions:
    - ``.sh`` scripts: called with wave_id as $1, work_dir as $2
    - ``.py`` scripts: called with ``--wave-id WAVE_ID --work-dir WORK_DIR``
    - Exit 0 = PASS; any non-zero = FAIL
    - stdout/stderr on failure is returned as actionable feedback to the retry hint

    Files whose names start with ``_`` are skipped (use as helpers/fixtures).
    """

    def __init__(self, gates_dir: Path, timeout_sec: float = 60.0):
        self.gates_dir = Path(gates_dir)
        self.timeout_sec = timeout_sec

    def _discover_scripts(self) -> list:
        if not self.gates_dir.is_dir():
            return []
        return sorted(
            p for p in self.gates_dir.iterdir()
            if p.is_file() and p.suffix in {".py", ".sh"} and not p.name.startswith("_")
        )

    def _run_one(self, script: Path, wave_id: str, work_dir: Path) -> tuple:
        """Execute one gate script. Returns (passed, detail)."""
        if script.suffix == ".py":
            cmd = [sys.executable, str(script), "--wave-id", wave_id, "--work-dir", str(work_dir)]
        else:
            cmd = ["bash", str(script), wave_id, str(work_dir)]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                stdin=subprocess.DEVNULL,
            )
            output = ((proc.stdout or "") + (proc.stderr or "")).strip()
            if proc.returncode == 0:
                return True, output[:200] if output else "ok"
            return False, output[:400] if output else f"exit rc={proc.returncode}"
        except subprocess.TimeoutExpired:
            return False, f"timed out after {self.timeout_sec:.0f}s"
        except Exception as exc:
            return False, f"error launching script: {exc}"

    def run(self, wave_id: str, work_dir: Path) -> tuple:
        """Run all hidden gate scripts. Returns (all_passed: bool, feedback: str)."""
        scripts = self._discover_scripts()
        if not scripts:
            return True, f"hidden-gates: no scripts in {self.gates_dir.name!r} (vacuous PASS)"
        results = []
        all_passed = True
        for script in scripts:
            passed, detail = self._run_one(script, wave_id, work_dir)
            results.append(f"[{script.name}] {'PASS' if passed else 'FAIL'}: {detail}")
            if not passed:
                all_passed = False
        feedback = "; ".join(results)
        return all_passed, f"hidden-gates({len(scripts)} scripts): {feedback}"


# ─── Adversarial Blind Critic Gate ───────────────────────────────────────────


class AdversarialBlindCritic:
    """Independent critic gate that evaluates wave output without seeing worker internals.

    'Blind' isolation: the critic receives ONLY the wave task description and
    final output artifacts — never the full internal prompt, provider chain
    context, retry hints, guardrails, or worker intermediate reasoning.
    This prevents the critic from being captured by the same reasoning path
    as the worker.

    The critic must output exactly one of::

        VERDICT: APPROVE
        VERDICT: REJECT: <exact gap or missing proof>

    A REJECT response forces RETRY with the actionable gap as the retry hint.
    Fail-open: if all reviewer commands fail (binary error or timeout), the
    verdict defaults to APPROVE so the wave is not blocked indefinitely.
    """

    def __init__(self, reviewer_cmds: list, timeout_sec: float = 180.0):
        self.reviewer_cmds = reviewer_cmds
        self.timeout_sec = timeout_sec

    def evaluate(
        self,
        wave_id: str,
        task_title: str,
        task_summary: str,
        evidence_text: str,
    ) -> tuple:
        """Evaluate wave completion evidence.

        Returns ``(approved: bool, reason: str, binary_error: bool)``.

        - ``approved=True``  → wave may proceed to DONE
        - ``approved=False, binary_error=False`` → explicit REJECT (retry with reason)
        - ``approved=False, binary_error=True``  → all critics unavailable (fail-open)
        """
        critic_prompt = (
            "You are an Independent Adversarial Blind Critic. "
            "You have NOT seen the worker's internal reasoning, plan, or provider context. "
            "Your ONLY job is to compare the wave task requirements against "
            "the actual evidence and determine if ALL deliverables are complete "
            "with real proof (commits, file paths, measured numbers, test results "
            "— not placeholders or future promises).\n\n"
            "## RULES\n"
            "- Default to REJECT unless every deliverable has concrete evidence.\n"
            "- Do NOT accept 'will do later', 'planned', 'TODO', or vague claims.\n"
            "- Your final line MUST be exactly one of:\n"
            "  VERDICT: APPROVE\n"
            "  VERDICT: REJECT: <exact missing proof or gap>\n\n"
            f"## TASK ({wave_id}): {task_title}\n{task_summary[:2000]}\n\n"
            f"## EVIDENCE\n{evidence_text[:6000]}\n"
        )
        for cmd in self.reviewer_cmds:
            try:
                proc = subprocess.run(
                    list(cmd) + [critic_prompt],
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_sec,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                    check=False,
                )
                output = ((proc.stdout or "") + (proc.stderr or "")).strip()
            except subprocess.TimeoutExpired:
                continue
            except Exception:
                continue

            if proc.returncode != 0 and "VERDICT:" not in output.upper():
                continue
            if re.search(r"VERDICT:\s*APPROVE\b", output, re.IGNORECASE):
                return True, "Blind Critic APPROVE", False
            m = re.search(r"VERDICT:\s*REJECT[:\s]*(.*)", output, re.IGNORECASE)
            if m:
                reason = m.group(1).strip()[:500]
                return False, f"Blind Critic REJECT: {reason}", False

        return True, "Blind Critic unavailable (all engines failed — fail-open)", True


# ─── SQLite wave state machine ──────────────────────────────────────────────

class WaveStateMachine:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS waves (
                wave_id     TEXT PRIMARY KEY,
                title       TEXT NOT NULL DEFAULT '',
                prompt      TEXT NOT NULL DEFAULT '',
                status      TEXT NOT NULL DEFAULT 'PENDING',
                wave_order  INTEGER NOT NULL DEFAULT 99,
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_engine TEXT DEFAULT '',
                last_exit   INTEGER,
                last_note   TEXT DEFAULT '',
                updated_at  TEXT
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS decisions (
                decision_id   INTEGER PRIMARY KEY AUTOINCREMENT,
                wave_id       TEXT NOT NULL DEFAULT '',
                question      TEXT NOT NULL,
                default_taken TEXT NOT NULL,
                impact        TEXT NOT NULL DEFAULT '',
                status        TEXT NOT NULL DEFAULT 'OPEN',
                resolution    TEXT NOT NULL DEFAULT '',
                created_at    TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS facts (
                fact_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                topic      TEXT NOT NULL,
                fact       TEXT NOT NULL,
                wave_id    TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS expectations (
                expectation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                wave_id TEXT NOT NULL,
                criterion TEXT NOT NULL,
                gate_tier INTEGER NOT NULL DEFAULT 1,
                check_cmd TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                result TEXT DEFAULT '',
                checked_at TEXT DEFAULT ''
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS trajectory_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                wave_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                tool_name TEXT DEFAULT '',
                latency_sec REAL DEFAULT 0.0,
                error INTEGER DEFAULT 0,
                retry INTEGER DEFAULT 0,
                rollback INTEGER DEFAULT 0,
                tokens INTEGER DEFAULT 0,
                cost_usd REAL DEFAULT 0.0,
                peak_ram_mb REAL DEFAULT 0.0,
                detail TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS golden_artifacts (
                name TEXT PRIMARY KEY,
                artifact_path TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                registered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        conn.commit()
        conn.close()

    def add_wave(self, wave_id: str, title: str, prompt: str, wave_order: int = 99) -> None:
        """Insert a wave if it does not already exist."""
        conn = self._connect()
        conn.execute(
            """INSERT OR IGNORE INTO waves(wave_id,title,prompt,status,wave_order,attempts,updated_at)
               VALUES (?,?,?,'PENDING',?,0,?)""",
            (wave_id, title, prompt, wave_order, dt.datetime.now().astimezone().isoformat()),
        )
        conn.commit()
        conn.close()

    def seed_waves(self, waves: list[tuple[str, str, str, int]]) -> None:
        """Add waves from a list of (wave_id, title, prompt, wave_order) tuples."""
        for wave_id, title, prompt, wave_order in waves:
            self.add_wave(wave_id, title, prompt, wave_order)

    def upsert_waves(self, waves: list[tuple[str, str, str, int]]) -> None:
        """Refresh PENDING/RETRY wave definitions while preserving terminal/active states.

        Strictly never resets DONE, FAILED, SUPERSEDED, or RUNNING waves on restart.
        """
        protected = ("DONE", "FAILED", "SUPERSEDED", "RUNNING")
        now_iso = dt.datetime.now().astimezone().isoformat()
        conn = self._connect()
        for wave_id, title, prompt, wave_order in waves:
            row = conn.execute(
                "SELECT status FROM waves WHERE wave_id=?", (wave_id,)
            ).fetchone()
            if row is None:
                conn.execute(
                    """INSERT INTO waves(wave_id,title,prompt,status,wave_order,attempts,updated_at)
                       VALUES (?,?,?,'PENDING',?,0,?)""",
                    (wave_id, title, prompt, wave_order, now_iso),
                )
            elif row[0] not in protected:
                conn.execute(
                    """UPDATE waves
                       SET title=?, prompt=?, wave_order=?, updated_at=?
                       WHERE wave_id=?""",
                    (title, prompt, wave_order, now_iso, wave_id),
                )
        conn.commit()
        conn.close()

    def recover_orphaned_running(self) -> int:
        """Move any orphaned RUNNING rows left by a hard crash back to RETRY on startup."""
        conn = self._connect()
        cur = conn.execute(
            """UPDATE waves
               SET status='RETRY', last_note='Recovered orphaned RUNNING row after restart', updated_at=?
               WHERE status='RUNNING'""",
            (dt.datetime.now().astimezone().isoformat(),),
        )
        conn.commit()
        conn.close()
        return cur.rowcount

    def get_next_pending(self) -> Optional[dict]:
        conn = self._connect()
        row = conn.execute(
            """SELECT wave_id, title, prompt, attempts, last_note
               FROM waves
               WHERE status IN ('PENDING','RETRY')
               ORDER BY wave_order ASC, rowid ASC
               LIMIT 1"""
        ).fetchone()
        conn.close()
        if row is None:
            return None
        return {
            "wave_id": row[0],
            "title": row[1],
            "prompt": row[2],
            "attempts": row[3],
            "last_note": row[4] or "",
        }

    def mark_running(self, wave_id: str) -> None:
        conn = self._connect()
        conn.execute(
            "UPDATE waves SET status='RUNNING', updated_at=? WHERE wave_id=?",
            (dt.datetime.now().astimezone().isoformat(), wave_id),
        )
        conn.commit()
        conn.close()

    def mark_done(self, wave_id: str, engine: str = "", note: str = "") -> None:
        conn = self._connect()
        conn.execute(
            """UPDATE waves
               SET status='DONE', last_engine=?, last_exit=0, last_note=?, updated_at=?
               WHERE wave_id=?""",
            (engine, note, dt.datetime.now().astimezone().isoformat(), wave_id),
        )
        conn.commit()
        conn.close()

    def mark_retry(
        self,
        wave_id: str,
        attempts: int,
        exit_code: int,
        engine: str = "",
        note: str = "",
    ) -> None:
        conn = self._connect()
        conn.execute(
            """UPDATE waves
               SET status='RETRY', attempts=?, last_engine=?, last_exit=?, last_note=?, updated_at=?
               WHERE wave_id=?""",
            (attempts, engine, exit_code, note, dt.datetime.now().astimezone().isoformat(), wave_id),
        )
        conn.commit()
        conn.close()

    def mark_failed(
        self,
        wave_id: str,
        attempts: int,
        exit_code: int,
        engine: str = "",
        note: str = "",
    ) -> None:
        conn = self._connect()
        conn.execute(
            """UPDATE waves
               SET status='FAILED', attempts=?, last_engine=?, last_exit=?, last_note=?, updated_at=?
               WHERE wave_id=?""",
            (attempts, engine, exit_code, note, dt.datetime.now().astimezone().isoformat(), wave_id),
        )
        conn.commit()
        conn.close()

    def all_done(self) -> bool:
        conn = self._connect()
        rem = conn.execute(
            "SELECT COUNT(*) FROM waves WHERE status IN ('PENDING','RETRY','PAUSED_GATE','RUNNING')"
        ).fetchone()[0]
        conn.close()
        return rem == 0

    def get_rescue_count(self, wave_id: str) -> int:
        conn = self._connect()
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (f"rescues:{wave_id}",)
        ).fetchone()
        conn.close()
        return int(row[0]) if row else 0

    def increment_rescue(self, wave_id: str) -> int:
        n = self.get_rescue_count(wave_id) + 1
        conn = self._connect()
        conn.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (f"rescues:{wave_id}", str(n)),
        )
        conn.commit()
        conn.close()
        return n

    def status_summary(self) -> list[tuple]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT wave_order, wave_id, status, attempts, last_note FROM waves ORDER BY wave_order"
        ).fetchall()
        conn.close()
        return rows

    # ─── Decision Parking Lot (non-blocking 3 AM escalation queue) ──────────

    def park_decision(
        self,
        wave_id: str,
        question: str,
        default_taken: str,
        impact: str = "",
        export_path: Optional[Path] = None,
    ) -> int:
        now_iso = dt.datetime.now().astimezone().isoformat()
        conn = self._connect()
        cur = conn.execute(
            """INSERT INTO decisions(wave_id, question, default_taken, impact, status, created_at)
               VALUES (?, ?, ?, ?, 'OPEN', ?)""",
            (wave_id, question, default_taken, impact, now_iso),
        )
        decision_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        if export_path is not None:
            self.export_decision_parking_lot(export_path)
        return decision_id

    def list_open_decisions(self) -> list[dict]:
        conn = self._connect()
        rows = conn.execute(
            """SELECT decision_id, wave_id, question, default_taken, impact, status, created_at
               FROM decisions WHERE status='OPEN' ORDER BY decision_id ASC"""
        ).fetchall()
        conn.close()
        return [
            {
                "decision_id": r[0],
                "wave_id": r[1],
                "question": r[2],
                "default_taken": r[3],
                "impact": r[4],
                "status": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]

    def resolve_decision(self, decision_id: int, resolution_note: str = "") -> None:
        conn = self._connect()
        conn.execute(
            "UPDATE decisions SET status='RESOLVED', resolution=? WHERE decision_id=?",
            (resolution_note, decision_id),
        )
        conn.commit()
        conn.close()

    def export_decision_parking_lot(self, out_path: Path) -> None:
        items = self.list_open_decisions()
        lines = [
            "# Decision Parking Lot",
            "",
            f"**Open Decisions:** {len(items)}",
            "",
            "| ID | Wave | Question | Safe Default Taken | Impact | Created |",
            "| ---: | :--- | :--- | :--- | :--- | :--- |",
        ]
        for it in items:
            q = it["question"].replace("|", "\\|").replace("\n", " ")
            d = it["default_taken"].replace("|", "\\|").replace("\n", " ")
            imp = it["impact"].replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {it['decision_id']} | `{it['wave_id']}` | {q} | {d} | {imp} | {it['created_at'][:19]} |")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ─── Atomic SQLite Fact Memory (race-free alternative to loose notes) ───

    def remember_fact(self, topic: str, fact: str, wave_id: str = "") -> int:
        now_iso = dt.datetime.now().astimezone().isoformat()
        conn = self._connect()
        cur = conn.execute(
            "INSERT INTO facts(topic, fact, wave_id, created_at) VALUES (?, ?, ?, ?)",
            (topic, fact, wave_id, now_iso),
        )
        fact_id = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return fact_id

    def recall_facts(self, topic: Optional[str] = None) -> list[dict]:
        conn = self._connect()
        if topic:
            rows = conn.execute(
                "SELECT fact_id, topic, fact, wave_id, created_at FROM facts WHERE topic=? ORDER BY fact_id ASC",
                (topic,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT fact_id, topic, fact, wave_id, created_at FROM facts ORDER BY topic ASC, fact_id ASC"
            ).fetchall()
        conn.close()
        return [
            {
                "fact_id": r[0],
                "topic": r[1],
                "fact": r[2],
                "wave_id": r[3],
                "created_at": r[4],
            }
            for r in rows
        ]

    def render_facts_markdown(self) -> str:
        facts = self.recall_facts()
        lines = ["# Atomic Fact Memory", ""]
        current_topic = None
        for f in facts:
            if f["topic"] != current_topic:
                current_topic = f["topic"]
                lines.append(f"## {current_topic}")
            tag = f" (`{f['wave_id']}`)" if f["wave_id"] else ""
            lines.append(f"- {f['fact']}{tag}")
        return "\n".join(lines) + "\n"

    def list_ratchets(self) -> dict[str, float]:
        conn = self._connect()
        rows = conn.execute(
            "SELECT key, value FROM meta WHERE key LIKE 'ratchet:%' ORDER BY key ASC"
        ).fetchall()
        conn.close()
        out: dict[str, float] = {}
        for k, v in rows:
            try:
                out[k[len("ratchet:"):]] = float(v)
            except ValueError:
                continue
        return out


# ─── Quantitative monotonic metric ratchet ──────────────────────────────────

class MetricRatchet:
    """Enforces non-regression against the stored best value in SQLite meta."""

    def __init__(self, db_path: Path) -> None:
        self.sm = WaveStateMachine(db_path)

    def evaluate(
        self,
        metric_name: str,
        value: float,
        direction: str = "higher",
        target: Optional[float] = None,
        tolerance: float = 0.0,
    ) -> tuple[bool, str]:
        if direction not in ("higher", "lower"):
            raise ValueError(f"direction must be 'higher' or 'lower', got {direction!r}")
        key = f"ratchet:{metric_name}"
        conn = self.sm._connect()
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        best = float(row[0]) if row is not None else None

        if target is not None:
            if direction == "higher" and value + tolerance < target:
                conn.close()
                return False, f"RATCHET FAIL {metric_name}: {value} < target {target}"
            if direction == "lower" and value - tolerance > target:
                conn.close()
                return False, f"RATCHET FAIL {metric_name}: {value} > target {target}"

        if best is not None:
            if direction == "higher" and value + tolerance < best:
                conn.close()
                return False, f"RATCHET REGRESSION {metric_name}: {value} < best {best}"
            if direction == "lower" and value - tolerance > best:
                conn.close()
                return False, f"RATCHET REGRESSION {metric_name}: {value} > best {best}"

        improved = (
            best is None
            or (direction == "higher" and value > best)
            or (direction == "lower" and value < best)
        )
        if improved:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, repr(float(value))))
            conn.commit()
        conn.close()
        prev_str = "none" if best is None else str(best)
        return True, f"RATCHET PASS {metric_name}: {value} (prev_best={prev_str}, dir={direction})"


# ─── Cross-model adversarial review gate ────────────────────────────────────

def run_cross_model_review_gate(
    wave_id: str,
    handoff_path: Path,
    reviewer_cmd: list[str],
    diff_text: str = "",
    timeout_sec: float = 180.0,
) -> tuple[bool, str]:
    """Run an independent critic CLI before DONE. Requires 'VERDICT: PASS'."""
    handoff_text = handoff_path.read_text(encoding="utf-8", errors="replace")[:8000] if handoff_path.exists() else "(missing)"
    prompt = (
        f"You are an independent read-only adversarial reviewer for wave {wave_id}.\n"
        f"Verify claims are backed by evidence, no gates were weakened, and no shortcuts exist.\n"
        f"End with exactly one line: 'VERDICT: PASS' or 'VERDICT: REJECT <reason>'.\n\n"
        f"## HANDOFF ({handoff_path.name})\n{handoff_text}\n"
    )
    if diff_text:
        prompt += f"\n## DIFF EXCERPT\n{diff_text[:8000]}\n"
    try:
        proc = subprocess.run(
            list(reviewer_cmd) + [prompt],
            capture_output=True, text=True, timeout=timeout_sec,
            stdin=subprocess.DEVNULL, start_new_session=True, check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"Cross-model reviewer timed out after {timeout_sec:.0f}s"
    except Exception as exc:
        return False, f"Cross-model reviewer failed to launch: {exc}"

    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if re.search(r"VERDICT:\s*PASS\b", out, re.IGNORECASE):
        return True, "Cross-model review VERDICT: PASS"
    m = re.search(r"VERDICT:\s*REJECT[^\n]*", out, re.IGNORECASE)
    detail = m.group(0) if m else (out.splitlines()[-1][:160] if out else f"rc={proc.returncode}")
    return False, f"Cross-model review rejected: {detail}"


# ─── Live ASCII Dashboard ───────────────────────────────────────────────────

def render_dashboard(sm: WaveStateMachine, work_dir: Optional[Path] = None) -> str:
    rows = sm.status_summary()
    total = len(rows)
    counts: dict[str, int] = {}
    for _, _, status, _, _ in rows:
        counts[status] = counts.get(status, 0) + 1
    done = counts.get("DONE", 0)
    bar_w = 24
    filled = int(round(bar_w * done / total)) if total else 0
    bar = "#" * filled + "-" * (bar_w - filled)
    lines = [
        f"=== Autonomous Wave Loop Dashboard ({done}/{total} DONE) ===",
        f"[{bar}] {((done / total * 100.0) if total else 0.0):.1f}%",
        "Statuses: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) if counts else "Statuses: (empty)",
        f"Open Parked Decisions: {len(sm.list_open_decisions())} | Atomic Facts: {len(sm.recall_facts())}",
    ]
    ratchets = sm.list_ratchets()
    if ratchets:
        lines.append("Ratchets: " + ", ".join(f"{k}={v}" for k, v in sorted(ratchets.items())))
    if work_dir is not None:
        lines.append(f"Work Dir: {work_dir}")
    lines.append("")
    for order, wid, status, attempts, note in rows:
        lines.append(f"  {order:>2}. {wid:<12} {status:<11} att={attempts}  {(note or '')[:60]}")
    return "\n".join(lines) + "\n"


# ─── Non-LLM contract verification ─────────────────────────────────────────

def count_artifacts_recursive(dir_path: Path) -> int:
    """Count real non-hidden files recursively so nested subdirs never undercount."""
    if not dir_path.is_dir():
        return 0
    return sum(
        1 for entry in dir_path.rglob("*")
        if entry.is_file() and not entry.name.startswith(".")
    )


def verify_wave_contract(
    wave_id: str,
    work_dir: Path,
    tier1_checks: list = None,
    tier2_checks: list = None,
    tier3_checks: list = None,
    use_three_tier: bool = True,
) -> tuple[bool, str]:
    """Verify wave acceptance contract using the three-tier gate system.

    When use_three_tier is True (default), runs the ThreeTierGate with any
    custom checks provided. Falls back to simple handoff check if disabled.

    Returns (ok, note).
    """
    if use_three_tier:
        gate = ThreeTierGate(wave_id, work_dir)
        results = gate.run_all(tier1_checks, tier2_checks, tier3_checks)
        all_passed = all(r.passed for r in results)
        notes = []
        for r in results:
            status = "PASS" if r.passed else "FAIL"
            check_summary = ", ".join(
                f"{c['name']}={'OK' if c['passed'] else 'FAIL'}" for c in r.checks
            )
            notes.append(f"T{r.tier}:{status}({r.elapsed_sec:.2f}s)[{check_summary}]")
        note = "; ".join(notes)
        return all_passed, note

    # Legacy fallback
    handoff = work_dir / f"HANDOFF_{wave_id}.md"
    if not handoff.exists():
        return False, f"HANDOFF_{wave_id}.md missing"
    if handoff.stat().st_size < 50:
        return False, f"HANDOFF_{wave_id}.md too short ({handoff.stat().st_size} bytes)"
    return True, f"HANDOFF_{wave_id}.md present ({handoff.stat().st_size} bytes)"


# ─── Worker runner ──────────────────────────────────────────────────────────

def run_worker(
    wave_id: str,
    full_prompt: str,
    providers: list[dict],
    work_dir: Path,
    timeout_sec: float,
) -> tuple[int, str, str]:
    """Run a wave prompt via the first non-cooldown provider. Returns (rc, engine, tail)."""
    # Simple provider iteration (no cooldown tracking here — extend with router for production)
    for provider in providers:
        engine_label = f"{provider['id']}:{provider['cmd'][0]}"
        log(f"[{wave_id}] Starting with {engine_label} (timeout={timeout_sec}s)")

        prompt_file = work_dir / f"prompt_{wave_id}.txt"
        prompt_file.write_text(full_prompt, encoding="utf-8")
        log_file = work_dir / f"logs" / f"worker_{wave_id}.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)

        cmd = list(provider["cmd"]) + [full_prompt]
        env = os.environ.copy()
        env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = "0"

        with log_file.open("w", encoding="utf-8") as fh:
            proc = subprocess.Popen(
                cmd,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(work_dir),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
            )
            try:
                proc.communicate(timeout=timeout_sec)
                rc = proc.returncode
            except subprocess.TimeoutExpired:
                # Kill entire process group, not just the parent
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGTERM)
                    time.sleep(3)
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.communicate()
                rc = 124
                fh.write(f"\n[SUPERVISOR] Timed out after {timeout_sec}s\n")

        tail = log_file.read_text(encoding="utf-8", errors="replace")[-4000:] if log_file.exists() else ""

        # Check for plan limit without counting it as a failure attempt
        if "session limit" in tail.lower() or "usage limit" in tail.lower() or "plan limit" in tail.lower():
            log(f"[{wave_id}] Provider {provider['id']} hit quota — switching to next")
            continue

        return rc, engine_label, tail

    return 1, "all_providers_exhausted", "No providers available"


# ─── Supervisor main loop ───────────────────────────────────────────────────

def _get_peak_ram_mb() -> float:
    """Return peak RSS in MB for the current process (stdlib only)."""
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF)
        # On macOS ru_maxrss is in bytes; on Linux it is in kilobytes
        if sys.platform == "darwin":
            return usage.ru_maxrss / (1024 * 1024)
        return usage.ru_maxrss / 1024
    except Exception:
        return 0.0


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--init-only", action="store_true", help="Seed waves and exit")
    parser.add_argument("--status", action="store_true", help="Print wave statuses and exit")
    parser.add_argument("--dashboard", action="store_true", help="Print live ASCII dashboard and exit")
    parser.add_argument("--remember", nargs=2, metavar=("TOPIC", "FACT"), help="Store an atomic fact in SQLite")
    parser.add_argument("--wave", default="", help="Optional wave_id tag for --remember")
    parser.add_argument("--recall", nargs="?", const="", metavar="TOPIC", help="Recall atomic facts from SQLite")
    parser.add_argument("--park-decision", nargs=3, metavar=("WAVE_ID", "QUESTION", "DEFAULT_TAKEN"), help="Park a non-blocking decision")
    parser.add_argument("--trajectory", nargs="?", const="", metavar="WAVE_ID", help="Print trajectory telemetry summary (optionally for a single wave)")
    parser.add_argument("--scorecard", nargs="?", const="", metavar="WAVE_ID", help="Print pass^k consistency scorecard (optionally for a single wave)")
    parser.add_argument("--export-trajectory", nargs=2, metavar=("WAVE_ID", "OUT_PATH"), help="Export trajectory events for a wave as JSONL")
    parser.add_argument("--hidden-gates-dir", default="", metavar="PATH", help="Directory of held-out verification scripts (never shown to workers)")
    args = parser.parse_args()

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    sm = WaveStateMachine(DB_PATH)

    hidden_gate_runner: Optional[HiddenGateRunner] = None
    if args.hidden_gates_dir:
        hidden_gate_runner = HiddenGateRunner(Path(args.hidden_gates_dir))
        log(f"Hidden gates dir: {args.hidden_gates_dir}")

    if args.remember:
        fid = sm.remember_fact(args.remember[0], args.remember[1], wave_id=args.wave)
        print(f"stored fact #{fid} under topic '{args.remember[0]}'")
        return 0

    if args.recall is not None:
        topic = args.recall or None
        for f in sm.recall_facts(topic):
            print(f"[{f['fact_id']}] ({f['topic']}) {f['fact']}")
        return 0

    if args.park_decision:
        did = sm.park_decision(
            args.park_decision[0],
            args.park_decision[1],
            args.park_decision[2],
            export_path=WORK_DIR / "DECISION_PARKING_LOT.md",
        )
        print(f"parked decision #{did} -> {WORK_DIR / 'DECISION_PARKING_LOT.md'}")
        return 0

    if args.trajectory is not None:
        sc = ConsistencyScorecard(DB_PATH, WORK_DIR)
        wave_filter = args.trajectory or None
        if wave_filter:
            s = sc.wave_summary(wave_filter)
            print(f"Wave: {s['wave_id']}")
            print(f"  Total calls:   {s['total_calls']}")
            print(f"  Total latency: {s['total_latency_sec']:.1f}s")
            print(f"  Errors:        {s['errors']}")
            print(f"  Retries:       {s['retries']}")
            print(f"  Rollbacks:     {s['rollbacks']}")
            print(f"  Tokens:        {s['total_tokens']}")
            print(f"  Est. cost:     ${s['est_cost_usd']:.4f}")
            print(f"  Peak RAM:      {s['peak_ram_mb']:.1f} MB")
        else:
            print(sc.render_scorecard(), end="")
        return 0

    if args.scorecard is not None:
        sc = ConsistencyScorecard(DB_PATH, WORK_DIR)
        wave_filter = args.scorecard or None
        print(sc.render_scorecard(wave_filter), end="")
        return 0

    if args.export_trajectory:
        sc = ConsistencyScorecard(DB_PATH, WORK_DIR)
        count = sc.export_jsonl(args.export_trajectory[0], Path(args.export_trajectory[1]))
        print(f"Exported {count} events to {args.export_trajectory[1]}")
        return 0

    if WAVES:
        sm.upsert_waves(WAVES)
    recovered = sm.recover_orphaned_running()
    if recovered:
        log(f"Recovered {recovered} orphaned RUNNING wave(s) → RETRY")

    if args.init_only:
        log("Waves seeded. Exiting (--init-only).")
        return 0

    if args.dashboard:
        print(render_dashboard(sm, WORK_DIR), end="")
        return 0

    if args.status:
        for row in sm.status_summary():
            print(row)
        return 0

    # Initialise trajectory/scorecard and expectation contract
    scorecard = ConsistencyScorecard(DB_PATH, WORK_DIR)
    expectation_contract = ExpectationContract(db_path=DB_PATH)

    log("=== Supervisor STARTED ===")
    log(f"DB: {DB_PATH} | Timeout: {WAVE_TIMEOUT_SEC}s | MaxAttempts: {MAX_ATTEMPTS}")
    for gf in LOCKED_GATE_FILES:
        log(f"Gate lock: {gf} SHA-256={compute_sha256(gf)}")

    while True:
        wave = sm.get_next_pending()
        if wave is None:
            if sm.all_done():
                log("=== ALL WAVES FINISHED — Supervisor exiting cleanly ===")
                return 0
            time.sleep(30)
            continue

        wave_id = wave["wave_id"]
        attempts = wave["attempts"]
        last_note = wave["last_note"]

        retry_hint = ""
        if attempts > 0 and last_note:
            checkpoint = WORK_DIR / f"OBSERVER_CHECKPOINT_{wave_id}.md"
            ckpt_text = f"\nRead {checkpoint} if it exists to resume from where you left off.\n"
            retry_hint = (
                f"\n## CONTINUATION AFTER PREVIOUS FAILURE\n"
                f"Previous attempt failed: {last_note}\n"
                f"{ckpt_text}"
                f"Read HANDOFF files from completed waves. Skip already-done work.\n"
            )

        full_prompt = (
            f"# WAVE {wave_id}: {wave['title']}\n"
            f"{retry_hint}\n"
            f"## EXECUTION DISCIPLINE\n"
            f"- Chunk any batch loop into <= 8-10 items (<= 300s per shell command) and persist JSON checkpoints after every chunk.\n"
            f"- Run a 1-item smoke check within the first 10 minutes before scaling to a full batch.\n\n"
            f"## TASK\n{wave['prompt']}\n\n"
            f"Write HANDOFF_{wave_id}.md when complete.\n"
        )

        # Backpressure check before spawning worker
        ok_to_spawn, bp_reason = check_backpressure()
        if not ok_to_spawn:
            kill_orphaned_browsers()
            log(f"[{wave_id}] BACKPRESSURE: {bp_reason} — pausing 60s")
            time.sleep(60)
            continue

        sm.mark_running(wave_id)
        gate_before = snapshot_gate_hashes()
        t0 = time.monotonic()

        # Record trajectory event for wave start
        scorecard.record_event(wave_id, "wave_start", detail=f"attempt={attempts+1}")

        rc, engine, tail = run_worker(wave_id, full_prompt, PROVIDERS_WORKER, WORK_DIR, WAVE_TIMEOUT_SEC)
        elapsed = (time.monotonic() - t0) / 60.0
        elapsed_sec = elapsed * 60.0
        peak_ram = _get_peak_ram_mb()

        # Record trajectory event for wave execution
        scorecard.record_event(
            wave_id, "wave_exec",
            tool_name=engine,
            latency_sec=elapsed_sec,
            error=(rc != 0),
            retry=(attempts > 0),
            peak_ram_mb=peak_ram,
            detail=f"rc={rc}",
        )

        # Anti-tamper check
        tampered, tamper_detail = check_gate_tamper(gate_before)
        note = ""
        if tampered:
            log(f"[{wave_id}] SECURITY ALERT: {tamper_detail}")
            for path_str in gate_before:
                revert_gate_file(Path(path_str))
            rc = 99
            note = tamper_detail

        attempts += 1

        if rc in (98, 99):
            # Gate/tamper fail — never rescue
            status = "FAILED" if attempts >= MAX_ATTEMPTS else "RETRY"
            note = note or f"Gate/tamper failure rc={rc} ({elapsed:.1f}m)"
            scorecard.record_event(wave_id, "gate_tamper", error=True, detail=note)
            sm.mark_failed(wave_id, attempts, rc, engine, note) if status == "FAILED" else sm.mark_retry(wave_id, attempts, rc, engine, note)
        elif rc == 0:
            ok, vnote = verify_wave_contract(wave_id, WORK_DIR)

            # Check expectations if any are registered for this wave
            expectations = expectation_contract.list_expectations(wave_id)
            if ok and expectations:
                gate = ThreeTierGate(wave_id, WORK_DIR)
                gate_results = gate.run_all()
                exp_ok, exp_details = expectation_contract.check_expectations(
                    wave_id, gate_results,
                    critic_cmd=PROVIDERS_REVIEWER[0]["cmd"] if PROVIDERS_REVIEWER else None,
                )
                if not exp_ok:
                    failed_criteria = [d for d in exp_details if not d["met"]]
                    vnote += "; EXPECTATIONS FAILED: " + ", ".join(
                        d["criterion"][:60] for d in failed_criteria
                    )
                    ok = False
                else:
                    vnote += "; all expectations met"
                scorecard.record_event(
                    wave_id, "expectation_check",
                    detail=f"ok={exp_ok}, checked={len(exp_details)}",
                )

            # Hidden gate scripts — workers never see this directory
            if ok and hidden_gate_runner is not None:
                hg_ok, hg_note = hidden_gate_runner.run(wave_id, WORK_DIR)
                scorecard.record_event(wave_id, "hidden_gate", detail=hg_note[:200], error=not hg_ok)
                if not hg_ok:
                    vnote = f"{vnote}; HIDDEN GATE FAIL: {hg_note}"
                    ok = False
                else:
                    vnote = f"{vnote}; {hg_note}"

            # Adversarial Blind Critic — sees only task + evidence, never worker internals
            if ok and PROVIDERS_REVIEWER:
                critic = AdversarialBlindCritic(
                    reviewer_cmds=[PROVIDERS_REVIEWER[0]["cmd"]],
                )
                handoff_path = WORK_DIR / f"HANDOFF_{wave_id}.md"
                evidence = (
                    handoff_path.read_text(encoding="utf-8", errors="replace")[:8000]
                    if handoff_path.exists()
                    else "(no handoff file found)"
                )
                blind_ok, blind_reason, blind_err = critic.evaluate(
                    wave_id,
                    wave.get("title", wave_id),
                    wave.get("prompt", "")[:2000],
                    evidence,
                )
                scorecard.record_event(
                    wave_id, "blind_critic", detail=blind_reason[:200], error=not blind_ok
                )
                if not blind_ok and not blind_err:
                    vnote = f"{vnote}; {blind_reason}"
                    ok = False
                else:
                    vnote = f"{vnote}; {blind_reason}"
            if ok:
                sm.mark_done(wave_id, engine, f"{vnote} ({elapsed:.1f}m)")
                scorecard.record_event(wave_id, "wave_done", detail=vnote)
                log(f"[{wave_id}] DONE — {vnote} in {elapsed:.1f}m")
            else:
                note = f"Contract check failed: {vnote}"
                log(f"[{wave_id}] Contract FAILED: {vnote}")
                scorecard.record_event(wave_id, "contract_fail", error=True, detail=vnote)
                rc = 98
                if attempts >= MAX_ATTEMPTS:
                    sm.mark_failed(wave_id, attempts, rc, engine, note)
                else:
                    sm.mark_retry(wave_id, attempts, rc, engine, note)
        elif rc == 124:
            # Healthy timeout — rescue logic is in observer; mark retry here
            note = f"Worker timed out ({elapsed:.1f}m) — observer may rescue"
            scorecard.record_event(wave_id, "timeout", error=True, detail=note)
            if attempts >= MAX_ATTEMPTS:
                sm.mark_failed(wave_id, attempts, rc, engine, note)
            else:
                sm.mark_retry(wave_id, attempts, rc, engine, note)
            log(f"[{wave_id}] TIMEOUT rc=124 attempts={attempts}/{MAX_ATTEMPTS}")
        else:
            note = f"Worker exited rc={rc} ({elapsed:.1f}m)"
            scorecard.record_event(wave_id, "worker_error", error=True, detail=note)
            if attempts >= MAX_ATTEMPTS:
                sm.mark_failed(wave_id, attempts, rc, engine, note)
            else:
                sm.mark_retry(wave_id, attempts, rc, engine, note)

        log(
            f"[{wave_id}] rc={rc} attempts={attempts}/{MAX_ATTEMPTS} "
            f"engine={engine} elapsed={elapsed:.1f}m"
        )
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
