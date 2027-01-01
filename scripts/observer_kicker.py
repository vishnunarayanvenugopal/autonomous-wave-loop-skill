#!/usr/bin/env python3
"""Observer, time profiler, auto-kicker & 30-min optimizer daemon — stdlib only.

Runs continuously until all waves in queue.db are finished:

1. Every 90 s (non-LLM, deterministic):
   - Rebuilds the 6-bucket JSONL time profiler → TIME_BREAKDOWN_LIVE.md
   - Kills ONLY hung network children (curl, port-forward) if mtime idle >= 240 s
   - Kicks frozen worker if mtime idle >= 420 s with no legitimate long cmd running
   - Auto-rescues rc=124 (healthy timeout) waves, max 2× per wave

2. Every 8 min (lightweight LLM check-in):
   - Runs a small/fast LLM against the last 35 JSONL lines
   - Writes OBSERVER_CHECKPOINT_<WAVE_ID>.md and OBSERVER_LIVE_STATUS.md
   - Kicks immediately on SPIN_LOOP verdict

3. Every 30 min (first run on startup, non-blocking single-flight):
   - Spawns a frontier optimizer (read-only to all repos)
   - Enriches SHARED_FAST_CONTEXT_CACHE.md with verified recipes/paths
   - Appends non-weakening speedup hints to PENDING waves in SQLite
   - Appends a ≤25-line summary to OPTIMIZER_LOG.md

4. Mutual resurrection:
   - If supervisor is not alive while waves remain → calls ensure_daemons.sh
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from process_guard import check_backpressure, kill_orphaned_browsers, cleanup_process_group

# ─── SIGHUP immunity ────────────────────────────────────────────────────────
signal.signal(signal.SIGHUP, signal.SIG_IGN)

# ─── Configuration (customize for your project) ────────────────────────────
WORK_DIR = Path.home() / ".autonomous-loop"
DB_PATH = WORK_DIR / "queue.db"
LOG_FILE = WORK_DIR / "logs" / "observer.log"
STATUS_FILE = WORK_DIR / "OBSERVER_LIVE_STATUS.md"
TIME_FILE = WORK_DIR / "TIME_BREAKDOWN_LIVE.md"
OPT_LOG_FILE = WORK_DIR / "OPTIMIZER_LOG.md"
FAST_CACHE_FILE = WORK_DIR / "SHARED_FAST_CONTEXT_CACHE.md"
ENSURE_SCRIPT = Path(__file__).parent / "ensure_daemons.sh"

# JSONL transcript directory — set to your LLM CLI's project transcript directory
# e.g. Path.home() / ".claude/projects/my-project-id"
TRANSCRIPT_DIR: Optional[Path] = None

# Observer LLM command — fast/cheap model for 8-min check-ins
OBSERVER_CMD = ["claude", "--model", "claude-haiku-4-5", "-p"]
OBSERVER_FALLBACK_CMD: Optional[list[str]] = None  # secondary provider

# Optimizer command — frontier model for 30-min optimizer runs
OPTIMIZER_CMD = ["claude", "--dangerously-skip-permissions", "--model", "claude-opus-4-8", "-p"]
OPTIMIZER_FALLBACK_CMD: Optional[list[str]] = None  # secondary provider

POLL_INTERVAL_SEC = 90
OBSERVER_CHECKIN_SEC = 480       # 8 min
OPT_INTERVAL_SEC = 1800    # 30 min
OPT_TIMEOUT_SEC = 480      # 8 min max per optimizer run
STUCK_CHILD_IDLE_SEC = 240       # kill hung curl/network child
STUCK_WORKER_IDLE_SEC = 420      # kick frozen worker
MIN_WORKER_GRACE_SEC = 180       # never kick a freshly launched worker in its first 3m
DETERMINISTIC_SPIN_THRESHOLD = 4 # identical consecutive tool calls triggering $0 spin-loop kick
PRE_TIMEOUT_CHECKPOINT_RATIO = 0.85  # force checkpoint at 85% of WAVE_TIMEOUT_SEC
WAVE_TIMEOUT_SEC = 2700          # default slice duration (keep in sync with supervisor.py)
JSONL_HEADER_SCAN_LINES = 40     # CLI runtimes may emit metadata lines before # WAVE header
WAVE_ID_REGEX = re.compile(r"#\s*WAVE\s+([A-Za-z0-9_.-]+)\s*:")
LONG_WAVE_CHECKIN_SEC = 2100     # 35 min — always check in if wave runs this long

# Optional callable returning deterministic pre-flight health facts markdown
# so the 30-min Optimizer never hallucinates broken auth or destructive fixes.
PREFLIGHT_CHECK_FN = None

BUCKETS = [
    "External CI & Release Wait",
    "Infrastructure Deploy & Rollout",
    "External Service / API Wait",
    "Local Tests & Gates",
    "Repo Exploration & Reads",
    "LLM Reasoning & Edits",
]


# ─── Logging ────────────────────────────────────────────────────────────────

def log(msg: str) -> None:
    line = f"[{dt.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')}] {msg}"
    print(line, flush=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


# ─── Tool bucket classification ─────────────────────────────────────────────

def classify_tool_bucket(tool_name: str, tool_input: dict) -> str:
    """Map a JSONL tool call to one of the six time buckets."""
    tn = (tool_name or "").lower()
    cmd = str((tool_input or {}).get("command", "")).lower()

    if tn in ("read", "grep", "glob", "ls"):
        return "Repo Exploration & Reads"
    if tn in ("edit", "write", "multiedit"):
        return "LLM Reasoning & Edits"

    ci_patterns = ("gh pr checks", "gh run watch", "gh run list", "gh run view",
                   "gh pr merge", "release workflow", "actions/runs")
    if any(p in cmd for p in ci_patterns):
        return "External CI & Release Wait"

    infra_patterns = ("kubectl", "helm ", "rollout status", "port-forward",
                      "docker push", "docker build")
    if any(p in cmd for p in infra_patterns):
        return "Infrastructure Deploy & Rollout"

    test_patterns = ("go test", "go build", "pytest", "cargo test",
                     "npm test", "make test", "validate_", "verify_")
    if any(p in cmd for p in test_patterns):
        return "Local Tests & Gates"

    read_patterns = ("git show", "git diff", "git log", "git status",
                     "cat ", "head ", "find ", "grep ")
    if any(p in cmd for p in read_patterns):
        return "Repo Exploration & Reads"

    api_patterns = ("/api/", "sleep ", "poll ")
    if any(p in cmd for p in api_patterns):
        return "External Service / API Wait"

    return "LLM Reasoning & Edits"


def fmt_dur(sec: float) -> str:
    sec = max(0.0, sec)
    m, s = divmod(int(round(sec)), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def parse_ts(raw: str | None) -> Optional[float]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


# ─── 6-bucket JSONL profiler ─────────────────────────────────────────────────

def generate_time_breakdown() -> str:
    """Parse JSONL transcripts and produce 6-bucket time attribution markdown."""
    if TRANSCRIPT_DIR is None or not TRANSCRIPT_DIR.is_dir():
        return ""

    wave_files: list[tuple[str, str, Path]] = []
    for f in sorted(TRANSCRIPT_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime):
        try:
            with f.open("r", encoding="utf-8", errors="replace") as fh:
                head = "".join(fh.readline() for _ in range(JSONL_HEADER_SCAN_LINES))
            m = WAVE_ID_REGEX.search(head)
            if m:
                wave_files.append((m.group(1), f.name[:8], f))
        except Exception:
            continue

    totals = {b: 0.0 for b in BUCKETS}
    per_wave: list[tuple[str, str, float, dict[str, float]]] = []
    slow_calls: list[tuple[float, str, str, str]] = []

    for wid, sid, path in wave_files:
        wb = {b: 0.0 for b in BUCKETS}
        pending_tools: dict[str, tuple[float, str, str]] = {}
        last_ts: Optional[float] = None
        first_ts: Optional[float] = None

        for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(ln)
            except Exception:
                continue
            ts = parse_ts(d.get("timestamp"))
            if ts is None:
                continue
            if first_ts is None:
                first_ts = ts
            content = d.get("message", {}).get("content")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "tool_use":
                        tid = str(part.get("id", ""))
                        tname = str(part.get("name", ""))
                        tinp = part.get("input") if isinstance(part.get("input"), dict) else {}
                        bucket = classify_tool_bucket(tname, tinp)
                        desc = str(tinp.get("command") or tinp.get("file_path") or tname)[:90].replace("\n", " ")
                        if tid:
                            pending_tools[tid] = (ts, bucket, desc)
                    elif ptype == "tool_result":
                        tid = str(part.get("tool_use_id", ""))
                        if tid in pending_tools:
                            t0, bucket, desc = pending_tools.pop(tid)
                            dur = max(0.0, min(ts - t0, 1200.0))
                            wb[bucket] += dur
                            if dur >= 20.0:
                                slow_calls.append((dur, f"{wid}:{sid}", bucket, desc))
            last_ts = ts

        wall = max(0.0, (last_ts - first_ts)) if (first_ts and last_ts) else 0.0
        accounted = sum(wb.values())
        if wall > accounted:
            wb["LLM Reasoning & Edits"] += min(wall - accounted, wall * 0.65)
        for b in BUCKETS:
            totals[b] += wb[b]
        per_wave.append((wid, sid, wall, wb))

    grand_total = sum(totals.values()) or 1.0
    slow_calls.sort(key=lambda x: x[0], reverse=True)

    lines = [
        "# Live Time Breakdown (6-Bucket JSONL Profiler)",
        f"**Updated:** {dt.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')} · "
        f"**Sessions:** {len(per_wave)}",
        "",
        "## Cumulative Time Across All Sessions",
        "| Bucket | Time | Share |",
        "| :--- | ---: | ---: |",
    ]
    for b in sorted(BUCKETS, key=lambda k: totals[k], reverse=True):
        pct = 100.0 * totals[b] / grand_total
        lines.append(f"| {b} | `{fmt_dur(totals[b])}` | **{pct:.1f}%** |")
    lines.append(f"| **Total** | **`{fmt_dur(sum(totals.values()))}`** | **100.0%** |")

    lines.extend([
        "",
        "## Per-Wave Session Breakdown",
        "| Wave:Session | Wall | CI | Infra | Ext API | Tests | Reads | LLM |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for wid, sid, wall, wb in per_wave:
        lines.append(
            f"| `{wid}:{sid}` | {fmt_dur(wall)} | "
            f"{fmt_dur(wb['External CI & Release Wait'])} | "
            f"{fmt_dur(wb['Infrastructure Deploy & Rollout'])} | "
            f"{fmt_dur(wb['External Service / API Wait'])} | "
            f"{fmt_dur(wb['Local Tests & Gates'])} | "
            f"{fmt_dur(wb['Repo Exploration & Reads'])} | "
            f"{fmt_dur(wb['LLM Reasoning & Edits'])} |"
        )

    lines.extend([
        "",
        "## Top 10 Slowest Tool Calls",
        "| Duration | Session | Bucket | Command |",
        "| ---: | :--- | :--- | :--- |",
    ])
    for dur, sess, bkt, desc in slow_calls[:10]:
        lines.append(f"| `{fmt_dur(dur)}` | `{sess}` | {bkt} | `{desc.replace('|', chr(92)+'|')}` |")

    md = "\n".join(lines) + "\n"
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    TIME_FILE.write_text(md, encoding="utf-8")
    return md


# ─── Surgical child killer ───────────────────────────────────────────────────

SAFE_TO_KILL_PATTERNS = ("curl ", "wget ", "port-forward", "nc ", "netcat ")
NEVER_KILL_PATTERNS = (
    "go test", "go build", "pytest", "cargo test", "cargo build",
    "docker build", "docker push", "npm run", "npm test",
    "gh run watch", "gh run view", "gh run list", "gh pr checks",
    "make ", "make\t", "git ", "git\t",
)


def is_safe_to_kill(cmd: str) -> bool:
    """Return True if the command is a network wait safe to kill when idle.

    Explicitly NEVER kills build/test/CI/git commands.
    """
    cl = cmd.lower()
    for p in NEVER_KILL_PATTERNS:
        if p in cl:
            return False
    for p in SAFE_TO_KILL_PATTERNS:
        if p in cl:
            return True
    return False


def get_descendant_pids(root_pid: int) -> list[tuple[int, str, float]]:
    """Return (pid, cmd, age_sec) for all descendants of root_pid."""
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid,ppid,etime,command"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout
    except Exception:
        return []

    children_map: dict[int, list[tuple[int, str]]] = {}
    etime_map: dict[int, float] = {}

    for ln in out.splitlines()[1:]:
        parts = ln.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        etime_str, cmd = parts[2], parts[3]
        age = _parse_etime(etime_str)
        children_map.setdefault(ppid, []).append((pid, cmd))
        etime_map[pid] = age

    result: list[tuple[int, str, float]] = []
    stack = list(children_map.get(root_pid, []))
    seen: set[int] = set()
    while stack:
        pid, cmd = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        result.append((pid, cmd, etime_map.get(pid, 0.0)))
        stack.extend(children_map.get(pid, []))
    return result


def _parse_etime(s: str) -> float:
    """Parse ps etime format (DD-HH:MM:SS or HH:MM:SS or MM:SS) to seconds."""
    days = 0
    if "-" in s:
        d_str, s = s.split("-", 1)
        try:
            days = int(d_str)
        except ValueError:
            pass
    parts = [int(x) for x in s.split(":") if x.isdigit()]
    if len(parts) == 3:
        return days * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
    if len(parts) == 2:
        return days * 86400 + parts[0] * 60 + parts[1]
    return float(days * 86400)


def kill_hung_subcommands(worker_pid: int, idle_sec: float) -> list[str]:
    """Kill only network-wait children that have been running too long."""
    killed: list[str] = []
    if idle_sec < STUCK_CHILD_IDLE_SEC:
        return killed
    for cpid, cmd, age in get_descendant_pids(worker_pid):
        if age >= STUCK_CHILD_IDLE_SEC and is_safe_to_kill(cmd):
            try:
                os.kill(cpid, signal.SIGTERM)
                killed.append(f"pid={cpid} age={age:.0f}s cmd={cmd[:80]}")
            except OSError:
                pass
    return killed


def is_legit_long_cmd(cmd: str) -> bool:
    """Return True if the command is a legitimate long-running build/test/CI command."""
    return any(p in cmd.lower() for p in NEVER_KILL_PATTERNS)


# ─── Process utilities ───────────────────────────────────────────────────────

def find_supervisor_and_worker() -> tuple[Optional[int], Optional[int], str]:
    """Return (supervisor_pid, worker_pid, worker_cmd). None if not found."""
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid,ppid,command"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout
    except Exception:
        return None, None, ""

    sup_pid: Optional[int] = None
    rows: list[tuple[int, int, str]] = []
    for ln in out.splitlines()[1:]:
        parts = ln.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        cmd = parts[2]
        rows.append((pid, ppid, cmd))
        if "supervisor.py" in cmd and "python" in cmd.lower():
            sup_pid = pid

    if sup_pid is None:
        return None, None, ""

    for pid, ppid, cmd in rows:
        if ppid == sup_pid and ("claude" in cmd or "opencode" in cmd):
            return sup_pid, pid, cmd
    return sup_pid, None, ""


def find_active_wave_jsonl() -> tuple[Optional[Path], str]:
    """Return (jsonl_path, wave_id) for the most-recently-modified matching JSONL transcript."""
    if TRANSCRIPT_DIR is None or not TRANSCRIPT_DIR.is_dir():
        return None, ""
    files = sorted(TRANSCRIPT_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:15]
    for f in files:
        try:
            with f.open("r", encoding="utf-8", errors="replace") as fh:
                head = "".join(fh.readline() for _ in range(JSONL_HEADER_SCAN_LINES))
            m = WAVE_ID_REGEX.search(head)
            if m:
                return f, m.group(1)
        except Exception:
            continue
    return None, ""


def is_stale_transcript_for_worker(
    jsonl_mtime: float,
    worker_elapsed_sec: float,
    jsonl_wave_id: str,
    expected_wave_id: str,
    now_ts: Optional[float] = None,
) -> bool:
    """Return True if a JSONL transcript belongs to an older wave/attempt than the live worker.

    Prevents false SIGTERM (rc=143) kicks right after a new wave starts before its
    first JSONL event flushes to disk.
    """
    now_val = time.time() if now_ts is None else now_ts
    worker_start_epoch = now_val - max(0.0, worker_elapsed_sec)
    if jsonl_mtime < (worker_start_epoch - 10.0):
        return True
    if (
        expected_wave_id not in ("", "UNKNOWN", "ALL_DONE")
        and jsonl_wave_id
        and jsonl_wave_id != expected_wave_id
    ):
        return True
    return False


def should_trigger_pre_timeout_checkpoint(
    elapsed_sec: float,
    wave_timeout_sec: float = WAVE_TIMEOUT_SEC,
    ratio: float = PRE_TIMEOUT_CHECKPOINT_RATIO,
    already_triggered: bool = False,
) -> bool:
    """Return True once per wave attempt when elapsed reaches ratio of timeout."""
    if already_triggered or wave_timeout_sec <= 0:
        return False
    return elapsed_sec >= (wave_timeout_sec * ratio)


def detect_deterministic_spin_loop(
    jsonl_path: Path,
    threshold: int = DETERMINISTIC_SPIN_THRESHOLD,
    scan_lines: int = 80,
) -> tuple[bool, str]:
    """Detect N identical consecutive (tool_name, canonical_input) calls at $0 LLM cost.

    Inspired by circuit-breaker patterns in autonomous coding loops so repeated
    identical failing calls are stopped on the 90 s tick instead of waiting for
    the 8-minute LLM check-in.
    """
    if threshold < 2 or not jsonl_path.exists():
        return False, ""
    try:
        lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()[-scan_lines:]
    except Exception:
        return False, ""

    calls: list[str] = []
    for ln in lines:
        try:
            d = json.loads(ln)
        except Exception:
            continue
        content = d.get("message", {}).get("content", "")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "tool_use":
                tname = str(part.get("name", ""))
                tinp = part.get("input") if isinstance(part.get("input"), dict) else {}
                try:
                    canon = json.dumps(tinp, sort_keys=True, separators=(",", ":"))
                except Exception:
                    canon = str(tinp)
                calls.append(f"{tname}:{canon}")

    if len(calls) < threshold:
        return False, ""
    tail = calls[-threshold:]
    if len(set(tail)) == 1:
        sig = tail[0]
        return True, (sig[:120] + ("..." if len(sig) > 120 else ""))
    return False, ""


def next_pending_wave_id() -> str:
    if not DB_PATH.exists():
        return "UNKNOWN"
    conn = sqlite3.connect(str(DB_PATH))
    try:
        row = conn.execute(
            "SELECT wave_id FROM waves WHERE status IN ('PENDING','RETRY') "
            "ORDER BY wave_order ASC, rowid ASC LIMIT 1"
        ).fetchone()
        return row[0] if row else "ALL_DONE"
    except Exception:
        return "UNKNOWN"
    finally:
        conn.close()


def all_waves_done() -> bool:
    if not DB_PATH.exists():
        return False
    conn = sqlite3.connect(str(DB_PATH))
    try:
        rem = conn.execute(
            "SELECT COUNT(*) FROM waves WHERE status IN ('PENDING','RETRY','PAUSED_GATE','RUNNING')"
        ).fetchone()[0]
        return rem == 0
    except Exception:
        return False
    finally:
        conn.close()


def summarize_jsonl_tail(jsonl_path: Path, n: int = 35) -> tuple[str, float]:
    """Return (transcript_tail_text, mtime_idle_seconds)."""
    st = jsonl_path.stat()
    idle_sec = max(0.0, time.time() - st.st_mtime)
    lines = jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    snippets: list[str] = []
    for ln in lines:
        try:
            d = json.loads(ln)
            content = d.get("message", {}).get("content", "")
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    t = part.get("type")
                    if t == "text" and part.get("text"):
                        snippets.append("TEXT: " + part["text"][:220].replace("\n", " "))
                    elif t == "tool_use":
                        snippets.append(f"TOOL({part.get('name')}): " + str(part.get("input", {}))[:200])
                    elif t == "tool_result":
                        snippets.append("RES: " + str(part.get("content", ""))[:200])
        except Exception:
            continue
    return "\n".join(snippets[-25:]), idle_sec


# ─── Observer LLM check-in ──────────────────────────────────────────────────

def run_observer_agent(
    wave_id: str,
    worker_pid: Optional[int],
    elapsed_min: float,
    idle_sec: float,
    tail_text: str,
) -> tuple[str, str]:
    """Run a lightweight LLM check-in. Returns (verdict, engine_label)."""
    ckpt_path = WORK_DIR / f"OBSERVER_CHECKPOINT_{wave_id}.md"
    prompt = (
        f"You are the READ-ONLY Observer Agent checking wave {wave_id} "
        f"(worker_pid={worker_pid}, elapsed={elapsed_min:.1f}m, jsonl_idle={idle_sec:.0f}s).\n"
        f"Do NOT modify any repo, database, or cluster. Analyze ONLY the transcript tail below.\n"
        f"Respond in compact Markdown (<=25 lines):\n"
        f"1. First line MUST be exactly one of:\n"
        f"   - STATUS: HEALTHY\n"
        f"   - STATUS: SLOW_WAIT\n"
        f"   - STATUS: SPIN_LOOP\n"
        f"   - STATUS: STUCK\n"
        f"2. CURRENT_STEP: 1 line describing what the agent is currently doing.\n"
        f"3. COMPLETED_SO_FAR: bullets of concrete completed items (PRs/commits/files/IDs).\n"
        f"4. PROBLEM_OR_RISK: any timeout, spin-loop, or repeated error (or 'none').\n"
        f"5. EXACT_NEXT_ACTION: 1-3 lines telling a retry worker exactly what to do next.\n\n"
        f"## RECENT TRANSCRIPT TAIL ({wave_id})\n{tail_text}\n"
    )

    env = os.environ.copy()
    engine = "observer:primary"
    res_text = ""

    for cmd_label, cmd in [("primary", OBSERVER_CMD), ("secondary", OBSERVER_FALLBACK_CMD)]:
        if cmd is None:
            continue
        try:
            proc = subprocess.run(
                list(cmd) + [prompt],
                capture_output=True, text=True, env=env,
                timeout=75, check=False,
                start_new_session=True,
            )
            res_text = (proc.stdout or "").strip()
            engine = f"observer:{cmd_label}"
            if proc.returncode == 0 and "STATUS:" in res_text:
                break
        except Exception:
            continue

    if not res_text:
        res_text = "STATUS: HEALTHY\nCURRENT_STEP: observer check failed\nEXACT_NEXT_ACTION: continue monitoring"

    m = re.search(r"STATUS:\s*(HEALTHY|SLOW_WAIT|SPIN_LOOP|STUCK)", res_text)
    verdict = m.group(1) if m else "HEALTHY"

    header = (
        f"# OBSERVER CHECKPOINT — {wave_id}\n"
        f"**Updated:** {dt.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')} · "
        f"**Engine:** {engine} · **Worker PID:** {worker_pid} · "
        f"**Elapsed:** {elapsed_min:.1f}m · **JSONL Idle:** {idle_sec:.0f}s\n\n"
    )
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    ckpt_path.write_text(header + res_text + "\n", encoding="utf-8")
    STATUS_FILE.write_text(header + res_text + "\n", encoding="utf-8")
    return verdict, engine


# ─── Healthy timeout auto-rescue ─────────────────────────────────────────────

def rescue_healthy_timeouts() -> None:
    """Grant up to 2 continuation slices for rc=124 (timeout) waves. Never for rc=98/99."""
    _rescue_healthy_timeouts_impl(max_rescues=2)


def _rescue_healthy_timeouts_impl(max_rescues: int = 2) -> None:
    if not DB_PATH.exists():
        return
    conn = sqlite3.connect(str(DB_PATH))
    try:
        rows = conn.execute(
            "SELECT wave_id FROM waves WHERE status='FAILED' AND last_exit=124"
        ).fetchall()
        for (wid,) in rows:
            key = f"rescues:{wid}"
            cur = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            n_rescues = int(cur[0]) if cur else 0
            if n_rescues < max_rescues:
                n_rescues += 1
                conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, str(n_rescues)))
                conn.execute(
                    """UPDATE waves
                       SET status='RETRY', attempts=?, last_note=?, updated_at=?
                       WHERE wave_id=?""",
                    (
                        2,  # keep attempts high so no further auto-retries from supervisor
                        f"Observer auto-rescue #{n_rescues}/{max_rescues} after timeout — "
                        f"read OBSERVER_CHECKPOINT_{wid}.md to resume",
                        dt.datetime.now().astimezone().isoformat(),
                        wid,
                    ),
                )
                conn.commit()
                log(f"[{wid}] AUTO-RESCUED timed-out wave (slice #{n_rescues}/{max_rescues}) → RETRY")
    finally:
        conn.close()


# ─── 30-min optimizer spawn ──────────────────────────────────────────────────

def spawn_optimizer(run_num: int, preflight_check_fn=None) -> subprocess.Popen:
    """Spawn a non-blocking read-only optimizer subprocess."""
    out_log = WORK_DIR / f"optimizer_{run_num}.log"
    ts_str = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    checker = preflight_check_fn if preflight_check_fn is not None else PREFLIGHT_CHECK_FN
    preflight_section = ""
    if callable(checker):
        try:
            preflight_section = f"\n## DETERMINISTIC PRE-FLIGHT TELEMETRY\n{checker()}\n"
        except Exception as exc:
            preflight_section = f"\n## DETERMINISTIC PRE-FLIGHT TELEMETRY\n- check error: {exc}\n"

    prompt = (
        f"# AUTONOMOUS LOOP 30-MINUTE OPTIMIZER (Run #{run_num} — {ts_str})\n\n"
        f"## HARD GUARDRAILS (NON-NEGOTIABLE)\n"
        f"1. ZERO git/PR/cluster mutations. Only write to {WORK_DIR}/ and "
        f"append non-weakening hints to status IN ('PENDING','RETRY') rows in {DB_PATH}.\n"
        f"2. NEVER weaken or remove gate checks, quality thresholds, or locked files.\n"
        f"3. Never recommend destructive auth/config overwrites — trust pre-flight telemetry.\n"
        f"4. Complete in <= 5 minutes.\n"
        f"{preflight_section}\n"
        f"## MISSION\n"
        f"1. Read {TIME_FILE}, {STATUS_FILE}, {FAST_CACHE_FILE} (if they exist).\n"
        f"2. Read wave statuses from {DB_PATH}.\n"
        f"3. Diagnose the top time sinks by bucket (exact durations/%).\n"
        f"4. Enrich {FAST_CACHE_FILE} with verified recipes/paths/gotchas.\n"
        f"5. Append non-weakening speedup hints to PENDING/RETRY waves in {DB_PATH} "
        f"(include chunked <=300s batching + 1-item smoke run within first 10m + incremental checkpoints).\n"
        f"6. Append a <=25-line section '## Run #{run_num} — {ts_str}' to {OPT_LOG_FILE} "
        f"covering: top time sinks, optimizations applied, updated ETA, risks.\n"
    )

    runner_code = f"""
import os, subprocess, sys, time
from pathlib import Path
prompt = {prompt!r}
out_log = Path({str(out_log)!r})
opt_log = Path({str(OPT_LOG_FILE)!r})
before_sz = opt_log.stat().st_size if opt_log.exists() else -1
env = os.environ.copy()
with out_log.open('w', encoding='utf-8') as fh:
    try:
        r = subprocess.run(
            {OPTIMIZER_CMD!r} + [prompt],
            stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
            env=env, timeout={OPT_TIMEOUT_SEC}, check=False,
            start_new_session=True,
        )
        rc = r.returncode
    except subprocess.TimeoutExpired:
        fh.write('\\n[OPT] Timed out\\n')
        rc = 124
after_sz = opt_log.stat().st_size if opt_log.exists() else -1
if after_sz <= before_sz and {OPTIMIZER_FALLBACK_CMD!r} is not None:
    with out_log.open('a', encoding='utf-8') as fh:
        fh.write('\\n[OPT] Primary did not write to optimizer log — trying fallback\\n')
        try:
            subprocess.run(
                {OPTIMIZER_FALLBACK_CMD!r} + [prompt],
                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                env=env, timeout={OPT_TIMEOUT_SEC}, check=False,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            fh.write('\\n[OPT] Fallback timed out\\n')
"""
    log(f"[OPT] Spawning optimizer Run #{run_num} → {out_log.name}")
    return subprocess.Popen(
        [sys.executable, "-c", runner_code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def kick_worker(worker_pid: int, reason: str) -> None:
    log(f"KICKING worker PID={worker_pid}: {reason}")
    try:
        pgid = os.getpgid(worker_pid)
        cleanup_process_group(pgid, signal.SIGTERM, escalate_after=3.0)
    except OSError:
        # Fallback: kill individual process if pgid lookup fails
        try:
            os.kill(worker_pid, signal.SIGTERM)
            time.sleep(3)
            try:
                os.kill(worker_pid, signal.SIGKILL)
            except OSError:
                pass
        except OSError:
            pass


# ─── Observer main loop ──────────────────────────────────────────────────────

def main() -> int:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    log(
        f"=== Observer STARTED "
        f"(poll={POLL_INTERVAL_SEC}s, child_kill={STUCK_CHILD_IDLE_SEC}s, "
        f"freeze_kick={STUCK_WORKER_IDLE_SEC}s, checkin={OBSERVER_CHECKIN_SEC}s, "
        f"optimizer={OPT_INTERVAL_SEC}s) ==="
    )

    last_checkin = 0.0
    last_opt = 0.0
    opt_run_num = 0
    opt_proc: Optional[subprocess.Popen] = None
    last_wave = ""
    pre_timeout_ckpt_key = ""

    while True:
        _rescue_healthy_timeouts_impl(max_rescues=2)

        if all_waves_done():
            log("All waves DONE — Observer exiting cleanly.")
            return 0

        try:
            generate_time_breakdown()
        except Exception as exc:
            log(f"WARN: time breakdown error: {exc}")

        # Reap finished optimizer
        if opt_proc is not None and opt_proc.poll() is not None:
            log(f"[OPT] Run #{opt_run_num} finished (rc={opt_proc.returncode})")
            opt_proc = None

        now_m = time.monotonic()

        # Spawn 30-min optimizer (first run immediately on startup)
        if opt_proc is None and (last_opt == 0.0 or (now_m - last_opt) >= OPT_INTERVAL_SEC):
            # Backpressure check before spawning optimizer
            bp_ok, bp_reason = check_backpressure()
            if not bp_ok:
                kill_orphaned_browsers()
                log(f"[OPT] BACKPRESSURE: {bp_reason} — deferring optimizer spawn 60s")
                time.sleep(60)
                continue

            opt_run_num += 1
            last_opt = now_m
            try:
                opt_proc = spawn_optimizer(opt_run_num)
            except Exception as exc:
                log(f"WARN: failed to spawn optimizer: {exc}")

        sup_pid, worker_pid, worker_cmd = find_supervisor_and_worker()
        if sup_pid is None:
            log("WARN: supervisor not running while waves remain — calling ensure_daemons.sh")
            if ENSURE_SCRIPT.exists():
                try:
                    subprocess.run(["/bin/bash", str(ENSURE_SCRIPT)], timeout=15, check=False)
                except Exception as exc:
                    log(f"WARN: ensure_daemons.sh failed: {exc}")
            time.sleep(POLL_INTERVAL_SEC)
            continue

        expected_wave = next_pending_wave_id()
        jsonl_path, wave_id = find_active_wave_jsonl()
        if not wave_id:
            wave_id = expected_wave

        if worker_pid is None:
            log(f"Supervisor PID={sup_pid} idle between waves (next={wave_id})")
            time.sleep(POLL_INTERVAL_SEC)
            continue

        # Compute worker elapsed time
        try:
            ps_out = subprocess.run(
                ["ps", "-p", str(worker_pid), "-o", "etime="],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout.strip()
            elapsed_sec = _parse_etime(ps_out) if ps_out else 0.0
            elapsed_min = elapsed_sec / 60.0
        except Exception:
            elapsed_sec = 0.0
            elapsed_min = 0.0

        # Get transcript idle time with stale-transcript fence (prevents false rc=143 kicks)
        tail_text, idle_sec = "", 0.0
        transcript_stale = False
        if jsonl_path and jsonl_path.exists():
            jmtime = jsonl_path.stat().st_mtime
            if is_stale_transcript_for_worker(jmtime, elapsed_sec, wave_id, expected_wave):
                transcript_stale = True
                wave_id = expected_wave
                log(
                    f"[{wave_id}] Stale JSONL ignored for worker PID={worker_pid} "
                    f"(elapsed={elapsed_sec:.0f}s) — treating as initializing"
                )
            else:
                tail_text, idle_sec = summarize_jsonl_tail(jsonl_path)

        # Kill hung network children (skip on stale transcript or initial grace window)
        if not transcript_stale and elapsed_sec >= MIN_WORKER_GRACE_SEC:
            killed = kill_hung_subcommands(worker_pid, idle_sec)
            for kc in killed:
                log(f"[{wave_id}] AUTO-UNBLOCKED hung child: {kc}")

        # Zero-LLM 90 s deterministic spin-loop circuit breaker (identical tool calls)
        if not transcript_stale and elapsed_sec >= MIN_WORKER_GRACE_SEC and jsonl_path:
            is_spin, spin_sig = detect_deterministic_spin_loop(jsonl_path, DETERMINISTIC_SPIN_THRESHOLD)
            if is_spin:
                log(f"[{wave_id}] DETERMINISTIC SPIN_LOOP ({DETERMINISTIC_SPIN_THRESHOLD}x identical): {spin_sig}")
                if tail_text:
                    run_observer_agent(wave_id, worker_pid, elapsed_min, idle_sec, tail_text)
                kick_worker(worker_pid, f"{wave_id} deterministic SPIN_LOOP ({DETERMINISTIC_SPIN_THRESHOLD}x identical tool call)")
                last_checkin = 0.0
                time.sleep(10)
                continue

        attempt_key = f"{wave_id}:{worker_pid}"
        need_pre_timeout = should_trigger_pre_timeout_checkpoint(
            elapsed_sec, WAVE_TIMEOUT_SEC, PRE_TIMEOUT_CHECKPOINT_RATIO,
            already_triggered=(pre_timeout_ckpt_key == attempt_key),
        )

        # 8-min LLM observer check-in (plus 85%-elapsed pre-timeout checkpoint)
        need_checkin = (
            not transcript_stale
            and (
                last_checkin == 0.0
                or wave_id != last_wave
                or (now_m - last_checkin) >= OBSERVER_CHECKIN_SEC
                or idle_sec >= STUCK_CHILD_IDLE_SEC
                or elapsed_min >= (LONG_WAVE_CHECKIN_SEC / 60.0)
                or need_pre_timeout
            )
        )
        if need_checkin and tail_text:
            verdict, engine = run_observer_agent(wave_id, worker_pid, elapsed_min, idle_sec, tail_text)
            last_checkin = now_m
            last_wave = wave_id
            if need_pre_timeout:
                pre_timeout_ckpt_key = attempt_key
                log(f"[{wave_id}] PRE-TIMEOUT CHECKPOINT at {elapsed_min:.1f}m (verdict={verdict})")
            else:
                log(f"[{wave_id}] OBSERVER({engine}) verdict={verdict} pid={worker_pid} elapsed={elapsed_min:.1f}m idle={idle_sec:.0f}s")
            if verdict == "SPIN_LOOP" and elapsed_sec >= MIN_WORKER_GRACE_SEC:
                kick_worker(worker_pid, f"{wave_id} OBSERVER detected SPIN_LOOP")
                time.sleep(10)
                continue

        # Hard freeze kick (only past grace window and matched non-stale transcript)
        if not transcript_stale and elapsed_sec >= MIN_WORKER_GRACE_SEC and jsonl_path and idle_sec >= STUCK_WORKER_IDLE_SEC:
            children = get_descendant_pids(worker_pid)
            legit_busy = any(is_legit_long_cmd(c) for _, c, _ in children)
            if not legit_busy:
                if tail_text:
                    run_observer_agent(wave_id, worker_pid, elapsed_min, idle_sec, tail_text)
                kick_worker(worker_pid, f"{wave_id} frozen (idle={idle_sec:.0f}s, no build/test active)")
                last_checkin = 0.0
            else:
                log(f"[{wave_id}] idle={idle_sec:.0f}s but legit long cmd active — NOT kicking")

        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    sys.exit(main())
