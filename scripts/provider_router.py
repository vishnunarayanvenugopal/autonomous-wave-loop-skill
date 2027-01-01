#!/usr/bin/env python3
"""Provider failover & cooldown router — stdlib only.

Handles automatic switching between LLM providers when the current one fails
due to plan limits, rate limits, outages, crashes, auth expiry, or silent
mtime stalls. Cooldown state is stored in SQLite and shared between daemons.

Public API:
    classify_failure(returncode, output, mtime_age_sec=None) -> str
    ProviderCooldownStore(db_path)
    select_provider(role, providers, store) -> dict | None
    run_with_failover(role, prompt, providers, store, work_dir, timeout_sec,
                      mtime_stall_sec, env=None, log_file=None) -> (rc, engine, output)
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import random
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

# Signal immunity for the router process itself
signal.signal(signal.SIGHUP, signal.SIG_IGN)

# ─── Failure classification ─────────────────────────────────────────────────

PLAN_LIMIT_KEYWORDS = ("session limit", "usage limit", "plan limit", "reached your limit")
RATE_LIMIT_KEYWORDS = ("rate limit", "too many requests", "ratelimit", "quota exceeded")
OUTAGE_KEYWORDS = ("internal server error", "bad gateway", "service unavailable", "502", "503")
AUTH_KEYWORDS = ("unauthorized", "token expired", "auth", "invalid credentials", "forbidden")
CRASH_RC = {1, 2, 126, 127, 130, 141, 143}


def classify_failure(
    returncode: int,
    output: str,
    mtime_age_sec: Optional[float] = None,
) -> str:
    """Classify a provider failure into a category for routing decisions.

    Returns one of: 'plan_limit', 'rate_limit', 'outage', 'auth_expired',
    'stall', 'crash', 'timeout', 'gate_fail', 'tamper', 'clean'.
    """
    if returncode == 0:
        return "clean"
    if returncode == 124:
        return "timeout"
    if returncode == 98:
        return "gate_fail"
    if returncode == 99:
        return "tamper"

    low = output.lower()

    for kw in PLAN_LIMIT_KEYWORDS:
        if kw in low:
            return "plan_limit"

    if returncode == 429 or any(kw in low for kw in RATE_LIMIT_KEYWORDS):
        return "rate_limit"

    if returncode in (500, 502, 503) or any(kw in low for kw in OUTAGE_KEYWORDS):
        return "outage"

    if any(kw in low for kw in AUTH_KEYWORDS):
        return "auth_expired"

    # mtime stall: process was alive but output was frozen — classify as stall
    # (only reached when returncode is not a special value and output doesn't match above)
    if mtime_age_sec is not None and mtime_age_sec > 0:
        return "stall"

    return "crash"


def parse_reset_time(output: str) -> Optional[dt.datetime]:
    """Extract provider reset time from CLI output. Returns local-tz datetime or None."""
    import re
    m = re.search(r"resets\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", output, re.I)
    if not m:
        return None
    hour = int(m.group(1)) % 12
    minute = int(m.group(2) or 0)
    if m.group(3).lower() == "pm":
        hour += 12
    now = dt.datetime.now().astimezone()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += dt.timedelta(days=1)
    return target + dt.timedelta(minutes=2)


# ─── Cooldown store ─────────────────────────────────────────────────────────

class ProviderCooldownStore:
    """SQLite-backed cooldown tracker. Thread-safe via per-call connections."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )"""
        )
        conn.commit()
        conn.close()

    def _cooldown_key(self, provider_id: str, role: str) -> str:
        return f"cooldown:{provider_id}:{role}"

    def set_cooldown(self, provider_id: str, role: str, seconds: float) -> None:
        """Set cooldown for provider+role, expiring `seconds` from now."""
        expiry = (dt.datetime.now().astimezone() + dt.timedelta(seconds=seconds)).isoformat()
        key = self._cooldown_key(provider_id, role)
        conn = self._connect()
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, expiry))
        conn.commit()
        conn.close()

    def set_cooldown_until(self, provider_id: str, role: str, until: dt.datetime) -> None:
        """Set cooldown for provider+role until a specific datetime."""
        key = self._cooldown_key(provider_id, role)
        conn = self._connect()
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, until.isoformat()))
        conn.commit()
        conn.close()

    def clear_cooldown(self, provider_id: str, role: str) -> None:
        key = self._cooldown_key(provider_id, role)
        conn = self._connect()
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
        conn.commit()
        conn.close()

    def is_on_cooldown(self, provider_id: str, role: str) -> bool:
        key = self._cooldown_key(provider_id, role)
        conn = self._connect()
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        conn.close()
        if row is None:
            return False
        try:
            expiry = dt.datetime.fromisoformat(row[0])
            return dt.datetime.now().astimezone() < expiry
        except (ValueError, TypeError):
            return False

    def get_cooldown_remaining(self, provider_id: str, role: str) -> float:
        """Return seconds remaining on cooldown, or 0 if not on cooldown."""
        key = self._cooldown_key(provider_id, role)
        conn = self._connect()
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        conn.close()
        if row is None:
            return 0.0
        try:
            expiry = dt.datetime.fromisoformat(row[0])
            remaining = (expiry - dt.datetime.now().astimezone()).total_seconds()
            return max(0.0, remaining)
        except (ValueError, TypeError):
            return 0.0

    def min_cooldown_remaining(self, role: str) -> float:
        """Return the minimum cooldown remaining across all providers for this role."""
        conn = self._connect()
        rows = conn.execute(
            "SELECT value FROM meta WHERE key LIKE ?",
            (f"cooldown:%:{role}",),
        ).fetchall()
        conn.close()
        now = dt.datetime.now().astimezone()
        remainders = []
        for (val,) in rows:
            try:
                expiry = dt.datetime.fromisoformat(val)
                remainders.append(max(0.0, (expiry - now).total_seconds()))
            except (ValueError, TypeError):
                pass
        return min(remainders) if remainders else 0.0


# ─── Provider selection ─────────────────────────────────────────────────────

def select_provider(
    role: str,
    providers: list[dict],
    store: ProviderCooldownStore,
) -> Optional[dict]:
    """Return first non-cooldown provider for the role, or None if all exhausted."""
    for p in providers:
        if not store.is_on_cooldown(p["id"], role):
            return p
    return None


def backoff_delay(attempt: int, base: float = 60.0, max_delay: float = 900.0) -> float:
    """Exponential backoff with 10% jitter."""
    delay = min(base * (2 ** attempt), max_delay)
    jitter = random.uniform(0, delay * 0.1)
    return delay + jitter


# ─── Main runner with failover ──────────────────────────────────────────────

def run_with_failover(
    role: str,
    prompt: str,
    providers: list[dict],
    store: ProviderCooldownStore,
    work_dir: str | Path = ".",
    timeout_sec: float = 2700.0,
    mtime_stall_sec: float = 180.0,
    env: Optional[dict] = None,
    log_file: Optional[str | Path] = None,
    plan_limit_fallback_sec: float = 5400.0,
    rate_limit_base_sec: float = 60.0,
    outage_sec: float = 300.0,
    auth_expired_sec: float = 600.0,
    all_exhausted_sleep_sec: float = 60.0,
) -> tuple[int, str, str]:
    """Run a prompt with automatic provider failover.

    Returns (returncode, engine_label, output_tail).
    rc=99 (TAMPER) and rc=98 (GATE_FAIL) are returned immediately with no
    failover — they are not provider errors.
    rc=0 (CLEAN) is returned immediately on success.
    """
    attempt = 0
    while True:
        provider = select_provider(role, providers, store)
        if provider is None:
            # All providers on cooldown — sleep the minimum cooldown and retry
            min_rem = store.min_cooldown_remaining(role)
            sleep_sec = max(all_exhausted_sleep_sec, min(min_rem, 300.0))
            time.sleep(sleep_sec)
            attempt += 1
            continue

        engine_label = f"{provider['id']}:{','.join(provider['cmd'][:2])}"
        rc, output = _run_single(
            provider["cmd"],
            prompt,
            timeout_sec=timeout_sec,
            mtime_stall_sec=mtime_stall_sec,
            work_dir=work_dir,
            env=env,
            log_file=log_file,
        )

        failure = classify_failure(rc, output)

        # Success or non-provider failures → return immediately
        if failure in ("clean", "timeout", "gate_fail", "tamper"):
            return rc, engine_label, output

        # Silent stall — detect and re-classify
        if failure == "stall":
            store.set_cooldown(provider["id"], role, outage_sec)
            continue

        # Plan limit — parse reset time, set cooldown, do NOT consume attempt
        if failure == "plan_limit":
            reset = parse_reset_time(output)
            if reset:
                store.set_cooldown_until(provider["id"], role, reset)
            else:
                store.set_cooldown(provider["id"], role, plan_limit_fallback_sec)
            continue

        # Rate limit — exponential backoff
        if failure == "rate_limit":
            delay = backoff_delay(attempt, base=rate_limit_base_sec)
            store.set_cooldown(provider["id"], role, delay)
            attempt += 1
            continue

        # Outage
        if failure == "outage":
            store.set_cooldown(provider["id"], role, outage_sec)
            continue

        # Auth expired
        if failure == "auth_expired":
            store.set_cooldown(provider["id"], role, auth_expired_sec)
            continue

        # Generic crash — brief delay, switch provider
        store.set_cooldown(provider["id"], role, 30.0)
        attempt += 1


def _run_single(
    base_cmd: list[str],
    prompt: str,
    timeout_sec: float,
    mtime_stall_sec: float,
    work_dir: str | Path,
    env: Optional[dict],
    log_file: Optional[str | Path],
) -> tuple[int, str]:
    """Run a single provider invocation with native Python timeout and mtime monitoring."""
    cmd = list(base_cmd) + [prompt]
    _env = os.environ.copy()
    if env:
        _env.update(env)

    log_path = Path(log_file) if log_file else None
    output_parts: list[str] = []

    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = log_path.open("w", encoding="utf-8")
    else:
        fh = None

    proc = subprocess.Popen(
        cmd,
        stdout=fh or subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=_env,
        cwd=str(work_dir),
        start_new_session=True,      # SIGHUP immunity
        stdin=subprocess.DEVNULL,
    )

    stall_detected = threading.Event()

    def _monitor_mtime():
        if log_path is None or mtime_stall_sec <= 0:
            return
        time.sleep(30)  # grace period before monitoring starts
        last_mtime = log_path.stat().st_mtime if log_path.exists() else time.time()
        while not stall_detected.is_set():
            if proc.poll() is not None:
                return
            time.sleep(10)
            if not log_path.exists():
                continue
            current_mtime = log_path.stat().st_mtime
            if current_mtime != last_mtime:
                last_mtime = current_mtime
            else:
                age = time.time() - last_mtime
                if age > mtime_stall_sec:
                    proc.kill()
                    stall_detected.set()
                    return

    monitor_thread = threading.Thread(target=_monitor_mtime, daemon=True)
    monitor_thread.start()

    try:
        if fh:
            proc.communicate(timeout=timeout_sec)
            rc = proc.returncode
            output = log_path.read_text(encoding="utf-8", errors="replace")[-4000:] if log_path and log_path.exists() else ""
        else:
            stdout_bytes, _ = proc.communicate(timeout=timeout_sec)
            rc = proc.returncode
            output = (stdout_bytes or b"").decode("utf-8", errors="replace")[-4000:]
    except subprocess.TimeoutExpired:
        proc.kill()
        if fh:
            proc.communicate()
            output = log_path.read_text(encoding="utf-8", errors="replace")[-4000:] if log_path and log_path.exists() else ""
        else:
            _out, _ = proc.communicate()
            output = (_out or b"").decode("utf-8", errors="replace")[-4000:]
        rc = 124
    finally:
        stall_detected.set()
        if fh:
            fh.close()

    if stall_detected.is_set() and rc != 124:
        rc = 124

    return rc, output


# ─── CLI entry ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    print("provider_router.py — import and use as a library. See SKILL.md for usage.", file=sys.stderr)
    sys.exit(1)
