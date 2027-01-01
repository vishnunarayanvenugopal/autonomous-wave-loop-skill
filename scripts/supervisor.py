#!/usr/bin/env python3
"""Durable SQLite wave state machine supervisor — stdlib only.

Runs waves strictly in wave_order from SQLite, SHA-256 locks gate files,
verifies non-LLM contracts before marking DONE, switches providers on quota
or outage, and is immune to SIGHUP/PTY teardown.

Usage:
    python3 supervisor.py               # Run the supervisor loop
    python3 supervisor.py --init-only   # Seed waves from WAVES constant, then exit
    python3 supervisor.py --status      # Print current wave statuses and exit
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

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


def verify_wave_contract(wave_id: str, work_dir: Path) -> tuple[bool, str]:
    """Override this function in your project to add per-wave acceptance checks.

    The default implementation looks for HANDOFF_<wave_id>.md in work_dir.
    A real project would add domain-specific non-LLM checks here
    (e.g., check benchmark JSON exists, verify artifact counts, validate file formats).

    Returns (ok, note).
    """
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
    args = parser.parse_args()

    WORK_DIR.mkdir(parents=True, exist_ok=True)
    sm = WaveStateMachine(DB_PATH)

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

        sm.mark_running(wave_id)
        gate_before = snapshot_gate_hashes()
        t0 = time.monotonic()
        rc, engine, tail = run_worker(wave_id, full_prompt, PROVIDERS_WORKER, WORK_DIR, WAVE_TIMEOUT_SEC)
        elapsed = (time.monotonic() - t0) / 60.0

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
            sm.mark_failed(wave_id, attempts, rc, engine, note) if status == "FAILED" else sm.mark_retry(wave_id, attempts, rc, engine, note)
        elif rc == 0:
            ok, vnote = verify_wave_contract(wave_id, WORK_DIR)
            if ok and PROVIDERS_REVIEWER:
                rev_ok, rev_note = run_cross_model_review_gate(
                    wave_id,
                    WORK_DIR / f"HANDOFF_{wave_id}.md",
                    PROVIDERS_REVIEWER[0]["cmd"],
                )
                ok = rev_ok
                vnote = f"{vnote}; {rev_note}"
            if ok:
                sm.mark_done(wave_id, engine, f"{vnote} ({elapsed:.1f}m)")
                log(f"[{wave_id}] DONE — {vnote} in {elapsed:.1f}m")
            else:
                note = f"Contract check failed: {vnote}"
                log(f"[{wave_id}] Contract FAILED: {vnote}")
                rc = 98
                if attempts >= MAX_ATTEMPTS:
                    sm.mark_failed(wave_id, attempts, rc, engine, note)
                else:
                    sm.mark_retry(wave_id, attempts, rc, engine, note)
        elif rc == 124:
            # Healthy timeout — rescue logic is in observer; mark retry here
            note = f"Worker timed out ({elapsed:.1f}m) — observer may rescue"
            if attempts >= MAX_ATTEMPTS:
                sm.mark_failed(wave_id, attempts, rc, engine, note)
            else:
                sm.mark_retry(wave_id, attempts, rc, engine, note)
            log(f"[{wave_id}] TIMEOUT rc=124 attempts={attempts}/{MAX_ATTEMPTS}")
        else:
            note = f"Worker exited rc={rc} ({elapsed:.1f}m)"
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
