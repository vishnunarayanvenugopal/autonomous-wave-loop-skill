#!/usr/bin/env python3
"""PreInvocation / SessionStart hook — inject live wave progress into every session.

Register this hook with your LLM CLI's hook system so that every new or
compacted session automatically receives live wave progress, daemon PIDs,
and telemetry file pointers — making the system compaction-proof.

Claude Code hook registration example (add to .claude/settings.json):
{
  "hooks": {
    "PreInvocation": [
      {"matcher": "", "hooks": [{"type": "command", "command": "python3 /path/to/preinvocation_hook.py"}]}
    ],
    "SessionStart": [
      {"matcher": "", "hooks": [{"type": "command", "command": "python3 /path/to/preinvocation_hook.py"}]}
    ]
  }
}

The hook reads stdin (JSON from the CLI), checks the event type, and outputs
a JSON response that injects a system message into the session context.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

WORK_DIR = Path(os.environ.get("AUTONOMOUS_LOOP_WORK_DIR", Path.home() / ".autonomous-loop"))
DB_PATH = WORK_DIR / "queue.db"
SOP_FILE = WORK_DIR / "AUTONOMOUS_LOOP_SOP.md"
ENSURE_SCRIPT = Path(__file__).parent / "ensure_daemons.sh"


def wave_summary() -> str:
    """Return compact wave progress summary from SQLite."""
    if not DB_PATH.exists():
        return (
            f"[Autonomous Wave Loop] DB not initialized.\n"
            f"  Run: python3 scripts/supervisor.py --init-only\n"
            f"  Then: bash scripts/ensure_daemons.sh"
        )
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=3)
        done = conn.execute("SELECT COUNT(*) FROM waves WHERE status='DONE'").fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM waves").fetchone()[0]
        rem = conn.execute(
            "SELECT COUNT(*) FROM waves WHERE status IN ('PENDING','RETRY','PAUSED_GATE','RUNNING')"
        ).fetchone()[0]
        nxt = conn.execute(
            "SELECT wave_id, status, attempts FROM waves "
            "WHERE status IN ('PENDING','RETRY') "
            "ORDER BY wave_order ASC, rowid ASC LIMIT 1"
        ).fetchone()
        open_decisions = 0
        try:
            open_decisions = conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE status='OPEN'"
            ).fetchone()[0]
        except Exception:
            open_decisions = 0
        conn.close()
    except Exception as exc:
        return f"[Autonomous Wave Loop] DB unavailable ({exc}). Run: bash {ENSURE_SCRIPT}"

    sup_pid = obs_pid = "DOWN"
    try:
        ps_out = subprocess.run(
            ["ps", "-eo", "pid,command"],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout
        for ln in ps_out.splitlines()[1:]:
            parts = ln.strip().split(None, 1)
            if len(parts) < 2:
                continue
            pid_str, cmd = parts
            if "supervisor.py" in cmd and "python" in cmd.lower():
                sup_pid = pid_str
            elif "observer_kicker.py" in cmd and "python" in cmd.lower():
                obs_pid = pid_str
    except Exception:
        pass

    nxt_str = f"{nxt[0]}({nxt[1]}, att={nxt[2]})" if nxt else "ALL_DONE"
    telemetry = WORK_DIR

    lines = [
        "[Autonomous Wave Loop — Disk-Backed State]",
        f"  Progress: {done}/{total} DONE (remaining={rem}, next={nxt_str})",
        f"  Daemons: supervisor={sup_pid}, observer={obs_pid}",
        f"  Self-heal: bash {ENSURE_SCRIPT}",
        f"  Telemetry: {telemetry}/TIME_BREAKDOWN_LIVE.md | OBSERVER_LIVE_STATUS.md | OPTIMIZER_LOG.md",
        f"  Cache: {telemetry}/SHARED_FAST_CONTEXT_CACHE.md",
    ]
    if open_decisions > 0:
        lines.append(f"  Parked Decisions: {open_decisions} OPEN (see {telemetry}/DECISION_PARKING_LOT.md)")
    if SOP_FILE.exists():
        lines.append(f"  SOP: {SOP_FILE}")
    return "\n".join(lines)


def main() -> None:
    try:
        inp = json.load(sys.stdin)
    except Exception:
        print(json.dumps({}))
        return

    event = inp.get("hookEventName", "")
    invocation = inp.get("invocationNum", 0)

    if event == "SessionStart" or (event == "PreInvocation" and invocation == 0):
        summary = wave_summary()
        response = {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": summary,
                    }
                }
            ]
        }
        print(json.dumps(response))
    else:
        print(json.dumps({}))


if __name__ == "__main__":
    main()
