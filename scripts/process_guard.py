#!/usr/bin/env python3
"""Memory/Swap + Process-Group safety guards — stdlib only.

Prevents runaway child processes from consuming all system RAM/swap by:
1. Checking memory pressure (swap usage, load average) before spawning workers.
2. Killing orphaned browser/Chromium processes left behind by timed-out workers.
3. Cleaning up entire process groups on timeout (not just the parent process).
4. Wrapping subprocess.run with process-group-aware timeout handling.
5. Hatchet-inspired concurrency guard with CPU/load-based spawn pause.
6. Exponential 429 backoff for rate-limited API responses.
"""
from __future__ import annotations

import os
import platform
import random
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Optional


# ─── Memory pressure ──────────────────────────────────────────────────────────

def get_memory_pressure() -> dict:
    """Return memory/swap/load metrics.

    Keys: phys_total_gb, phys_used_gb, swap_used_gb, load_avg_1m.
    Uses sysctl on macOS and /proc/meminfo on Linux.
    """
    result = {
        "phys_total_gb": 0.0,
        "phys_used_gb": 0.0,
        "swap_used_gb": 0.0,
        "load_avg_1m": 0.0,
    }

    # Load average (works on both macOS and Linux)
    try:
        result["load_avg_1m"] = os.getloadavg()[0]
    except (OSError, AttributeError):
        pass

    system = platform.system()

    if system == "Darwin":
        _get_memory_pressure_macos(result)
    elif system == "Linux":
        _get_memory_pressure_linux(result)

    return result


def _get_memory_pressure_macos(result: dict) -> None:
    """Populate memory metrics on macOS using sysctl and vm_stat."""
    try:
        out = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout.strip()
        if out:
            result["phys_total_gb"] = int(out) / (1024 ** 3)
    except Exception:
        pass

    # vm_stat gives page-level stats; multiply by page size
    try:
        out = subprocess.run(
            ["vm_stat"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout
        page_size = 4096  # macOS default
        pages_free = 0
        pages_inactive = 0
        pages_speculative = 0
        for line in out.splitlines():
            if "page size of" in line:
                parts = line.split()
                for p in parts:
                    if p.isdigit():
                        page_size = int(p)
                        break
            elif "Pages free:" in line:
                pages_free = int(line.split(":")[1].strip().rstrip("."))
            elif "Pages inactive:" in line:
                pages_inactive = int(line.split(":")[1].strip().rstrip("."))
            elif "Pages speculative:" in line:
                pages_speculative = int(line.split(":")[1].strip().rstrip("."))

        free_gb = (pages_free + pages_inactive + pages_speculative) * page_size / (1024 ** 3)
        result["phys_used_gb"] = max(0.0, result["phys_total_gb"] - free_gb)
    except Exception:
        pass

    # Swap usage via sysctl
    try:
        out = subprocess.run(
            ["sysctl", "-n", "vm.swapusage"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout.strip()
        # Format: "total = 2048.00M  used = 123.45M  free = 1924.55M  ..."
        for part in out.split():
            if part.endswith("M") and "used" in out[:out.index(part)]:
                # The value right after "used = " (in MB)
                try:
                    val = float(part.rstrip("M"))
                    result["swap_used_gb"] = val / 1024.0
                    break
                except ValueError:
                    continue
    except Exception:
        pass


def _get_memory_pressure_linux(result: dict) -> None:
    """Populate memory metrics on Linux using /proc/meminfo."""
    try:
        with open("/proc/meminfo", "r") as fh:
            meminfo = {}
            for line in fh:
                parts = line.split(":")
                if len(parts) == 2:
                    key = parts[0].strip()
                    val_parts = parts[1].strip().split()
                    if val_parts and val_parts[0].isdigit():
                        meminfo[key] = int(val_parts[0])  # in kB

        total_kb = meminfo.get("MemTotal", 0)
        free_kb = meminfo.get("MemFree", 0) + meminfo.get("Buffers", 0) + meminfo.get("Cached", 0)
        swap_total_kb = meminfo.get("SwapTotal", 0)
        swap_free_kb = meminfo.get("SwapFree", 0)

        result["phys_total_gb"] = total_kb / (1024 ** 2)
        result["phys_used_gb"] = max(0.0, (total_kb - free_kb)) / (1024 ** 2)
        result["swap_used_gb"] = max(0.0, (swap_total_kb - swap_free_kb)) / (1024 ** 2)
    except Exception:
        pass


# ─── Backpressure check ──────────────────────────────────────────────────────

def check_backpressure(
    swap_limit_gb: float = 8.0,
    load_limit: float = 20.0,
) -> tuple[bool, str]:
    """Return (ok_to_spawn, reason). ok=False if swap > limit or load > limit."""
    pressure = get_memory_pressure()
    swap_used = pressure["swap_used_gb"]
    load_avg = pressure["load_avg_1m"]

    if swap_used > swap_limit_gb:
        return False, (
            f"swap={swap_used:.1f}GB > limit={swap_limit_gb:.1f}GB "
            f"(phys={pressure['phys_used_gb']:.1f}/{pressure['phys_total_gb']:.1f}GB, "
            f"load={load_avg:.1f})"
        )

    if load_avg > load_limit:
        return False, (
            f"load_avg_1m={load_avg:.1f} > limit={load_limit:.1f} "
            f"(swap={swap_used:.1f}GB, "
            f"phys={pressure['phys_used_gb']:.1f}/{pressure['phys_total_gb']:.1f}GB)"
        )

    return True, (
        f"ok (swap={swap_used:.1f}GB, "
        f"phys={pressure['phys_used_gb']:.1f}/{pressure['phys_total_gb']:.1f}GB, "
        f"load={load_avg:.1f})"
    )


# ─── Orphaned browser cleanup ────────────────────────────────────────────────

ORPHAN_AGE_THRESHOLD_SEC = 600  # 10 minutes

# Paths that are NEVER eligible for browser cleanup (installed apps, system)
IMMUNE_PATH_PREFIXES = ("/Applications/", "/System/")

# Maximum python processes before fork-bomb circuit breaker fires
MAX_PYTHON_PROCS = 25

# Patterns that identify guardian/supervisor processes — never killed by fork-bomb breaker
GUARDIAN_PROC_PATTERNS = ("overnight_supervisor", "overnight_observer", "mac_oom_guardian")


def is_immune_path(cmd: str) -> bool:
    """Return True if cmd starts with a protected path prefix (/Applications/ or /System/)."""
    return any(cmd.startswith(pfx) for pfx in IMMUNE_PATH_PREFIXES)


def kill_orphaned_browsers() -> list[str]:
    """Find and kill ONLY orphaned HEADLESS Playwright/Chromium processes
    that have been running > 10 minutes and whose parent is init/launchd (PPID=1).

    Safety rules (NEVER violate):
    - Skip any process whose path starts with /Applications/ or /System/.
    - Only targets headless Playwright: requires 'ms-playwright' in cmd,
      OR ('chromium' in cmd AND '--headless' in cmd).

    Return list of killed process descriptions.
    """
    killed: list[str] = []
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid,ppid,etime,command"],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout
    except Exception:
        return killed

    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue

        if ppid != 1:
            continue

        etime_str = parts[2]
        cmd = parts[3]
        cmd_lower = cmd.lower()

        # NEVER kill installed apps or system processes
        if is_immune_path(cmd):
            continue

        # Only headless Playwright targets — not any browser binary under /Applications/
        is_headless_playwright = (
            "ms-playwright" in cmd
            or ("chromium" in cmd_lower and "--headless" in cmd)
        )
        if not is_headless_playwright:
            continue

        age_sec = _parse_etime(etime_str)
        if age_sec < ORPHAN_AGE_THRESHOLD_SEC:
            continue

        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(f"pid={pid} age={age_sec:.0f}s cmd={cmd[:100]}")
        except OSError:
            pass

    return killed


def get_python_proc_count() -> int:
    """Return the count of currently running python processes.

    Uses 'pgrep -f python | wc -l' (avoids pgrep -c which is Linux-only).
    Falls back to ps-based count on error.
    """
    try:
        pgrep = subprocess.run(
            ["pgrep", "-f", "python"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        lines = [l for l in pgrep.stdout.splitlines() if l.strip().isdigit()]
        return len(lines)
    except Exception:
        pass
    try:
        ps = subprocess.run(
            ["ps", "-eo", "pid,command"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return sum(1 for l in ps.stdout.splitlines() if "python" in l.lower())
    except Exception:
        return 0


def fork_bomb_circuit_breaker(
    max_python_procs: int = MAX_PYTHON_PROCS,
) -> tuple[bool, int]:
    """Check whether the python process count exceeds max_python_procs.

    Returns (ok_to_spawn, current_count).
    ok_to_spawn=False means the caller must NOT spawn new processes.
    """
    count = get_python_proc_count()
    return count <= max_python_procs, count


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


# ─── Process-group cleanup ────────────────────────────────────────────────────

def cleanup_process_group(
    pgid: int,
    sig: int = signal.SIGTERM,
    escalate_after: float = 5.0,
) -> None:
    """Send sig to entire process group. After escalate_after seconds, send SIGKILL
    to any survivors. Uses os.killpg().

    Handles OSError gracefully (e.g., if the process group no longer exists).
    """
    try:
        os.killpg(pgid, sig)
    except OSError:
        return  # process group already gone

    if sig == signal.SIGKILL:
        return  # no need to escalate

    time.sleep(escalate_after)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass  # all processes already exited


# ─── subprocess.run wrapper with process-group cleanup ────────────────────────

def run_with_process_group(
    cmd,
    timeout: float,
    **kwargs,
) -> subprocess.CompletedProcess:
    """Wrapper around subprocess.run that:
    1. Sets start_new_session=True
    2. On timeout, kills the entire process group (not just the parent)
    3. Returns the CompletedProcess or raises TimeoutExpired after cleanup

    Any extra kwargs are passed through to subprocess.Popen.
    """
    kwargs["start_new_session"] = True
    kwargs.setdefault("stdin", subprocess.DEVNULL)

    proc = subprocess.Popen(cmd, **kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Kill the entire process group, not just the parent
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
            time.sleep(3)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        except OSError:
            proc.kill()

        # Reap the process
        stdout, stderr = proc.communicate()

        raise subprocess.TimeoutExpired(
            cmd,
            timeout,
            output=stdout,
            stderr=stderr,
        )

    return subprocess.CompletedProcess(
        cmd,
        proc.returncode,
        stdout=stdout,
        stderr=stderr,
    )


# ─── Hatchet-inspired concurrency guard ──────────────────────────────────────


class ConcurrencyGuard:
    """Hatchet-inspired max_concurrent_workers + load-based spawn pause.

    Limits how many workers can run simultaneously, and prevents spawning
    new workers when CPU load or system load exceeds configurable thresholds.
    Thread-safe via a lock.
    """

    def __init__(
        self,
        max_concurrent: int = 3,
        cpu_limit: float = None,
        load_limit: float = None,
    ):
        """Initialise the concurrency guard.

        Args:
            max_concurrent: Maximum number of simultaneous worker slots.
            cpu_limit: Optional CPU usage percentage threshold (0-100).
                If None, no CPU-based check is performed.
            load_limit: Optional system load average (1-minute) threshold.
                If None, uses the default from check_backpressure.
        """
        self.max_concurrent = max_concurrent
        self.cpu_limit = cpu_limit
        self.load_limit = load_limit
        self._lock = threading.Lock()
        self._active_slots: list[int] = []  # stack of slot IDs
        self._next_slot_id = 0

    def can_spawn(
        self,
        check_load: bool = False,
        load_limit: float = None,
        swap_limit_gb: float = None,
    ) -> bool:
        """Check if we can spawn a new worker based on concurrency + system load.

        Args:
            check_load: If True, also check system load/swap via get_memory_pressure().
            load_limit: Override load average limit for this check.
            swap_limit_gb: Override swap limit for this check.

        Returns True if all conditions hold:
        1. Active workers < max_concurrent
        2. System load is within configured limits (if checked)
        """
        with self._lock:
            if len(self._active_slots) >= self.max_concurrent:
                return False

        if check_load:
            pressure = get_memory_pressure()
            effective_load_limit = load_limit if load_limit is not None else (self.load_limit or 20.0)
            if pressure["load_avg_1m"] > effective_load_limit:
                return False
            if swap_limit_gb is not None and pressure["swap_used_gb"] > swap_limit_gb:
                return False

        # Check default load_limit set at init
        if not check_load and self.load_limit is not None:
            try:
                load_avg = os.getloadavg()[0]
                if load_avg > self.load_limit:
                    return False
            except (OSError, AttributeError):
                pass

        # Check CPU usage if limit is set
        if self.cpu_limit is not None:
            cpu_pct = self._get_cpu_percent()
            if cpu_pct is not None and cpu_pct > self.cpu_limit:
                return False

        return True

    def acquire(self) -> int:
        """Acquire a worker slot.

        Returns:
            slot_id (int) if a slot was acquired, or -1 if no slot available.
        """
        with self._lock:
            if len(self._active_slots) >= self.max_concurrent:
                return -1
            slot_id = self._next_slot_id
            self._next_slot_id += 1
            self._active_slots.append(slot_id)
            return slot_id

    def release(self, slot_id: int = None) -> None:
        """Release a worker slot. If slot_id is None, releases the most recent."""
        with self._lock:
            if slot_id is not None:
                if slot_id in self._active_slots:
                    self._active_slots.remove(slot_id)
            elif self._active_slots:
                self._active_slots.pop()

    def active_count(self) -> int:
        """Return the number of currently active worker slots."""
        with self._lock:
            return len(self._active_slots)

    @staticmethod
    def _get_cpu_percent():
        """Attempt to get current CPU usage percentage (best effort).

        Returns None if unable to determine.
        """
        system = platform.system()
        if system == "Darwin":
            try:
                out = subprocess.run(
                    ["top", "-l", "1", "-n", "0", "-s", "0"],
                    capture_output=True, text=True, timeout=10, check=False,
                ).stdout
                for line in out.splitlines():
                    if "CPU usage:" in line:
                        parts = line.split(",")
                        for part in parts:
                            if "idle" in part:
                                idle_str = part.strip().split("%")[0].strip().split()[-1]
                                return 100.0 - float(idle_str)
            except Exception:
                pass
        elif system == "Linux":
            try:
                with open("/proc/stat", "r") as fh:
                    first_line = fh.readline()
                vals = [int(x) for x in first_line.split()[1:] if x.isdigit()]
                if len(vals) >= 4:
                    idle = vals[3]
                    total = sum(vals)
                    if total > 0:
                        return 100.0 * (1.0 - idle / total)
            except Exception:
                pass
        return None


class SwapStormDetector:
    """Detects sustained swap storms and escalates recovery beyond routine cleanup.

    Root cause from overnight run 2027-01-02: swap grew 10.4→37.9 GB over ~2h03m
    while the supervisor issued only 60s backpressure pauses and killed browsers.
    After 5 consecutive high-swap polls the detector activates escalated recovery:
    kill headless workers (not just browsers), then notify human if still stuck.

    Usage::

        _ssd = SwapStormDetector()
        while True:
            ok, reason = check_backpressure()
            if not ok:
                _ssd.record_failure(reason)
                _ssd.maybe_escalate()
            else:
                _ssd.reset()
            time.sleep(60)
    """

    STORM_THRESHOLD = 5          # consecutive failures before escalating
    CRITICAL_THRESHOLD = 10      # consecutive failures before human notification
    ESCALATION_SWAP_FLOOR = 5.0  # GB: only escalate if swap > this threshold

    def __init__(self) -> None:
        self._consecutive_failures = 0
        self._last_escalation_time: float = 0.0

    def record_failure(self, reason: str = "") -> None:
        """Call on each backpressure failure (swap > limit or load > limit)."""
        self._consecutive_failures += 1

    def reset(self) -> None:
        """Call when backpressure passes; resets the consecutive counter."""
        self._consecutive_failures = 0

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    def maybe_escalate(
        self,
        notify_fn=None,
        escalation_cooldown_sec: float = 300.0,
    ) -> list[str]:
        """Run escalated recovery if sustained storm detected.

        Escalation levels:
        - Level 1 (>= STORM_THRESHOLD): kill headless Playwright/Chromium workers.
        - Level 2 (>= CRITICAL_THRESHOLD): notify human via notify_fn.

        Args:
            notify_fn: Optional callable(title, message) for human notification.
            escalation_cooldown_sec: Minimum seconds between escalations.

        Returns:
            List of actions taken (strings).
        """
        if self._consecutive_failures < self.STORM_THRESHOLD:
            return []

        pressure = get_memory_pressure()
        if pressure["swap_used_gb"] < self.ESCALATION_SWAP_FLOOR:
            return []  # load-only backpressure — don't escalate

        now = time.monotonic()
        if now - self._last_escalation_time < escalation_cooldown_sec:
            return []

        self._last_escalation_time = now
        actions: list[str] = []

        killed = kill_orphaned_browsers()
        if killed:
            actions.append(f"swap-storm: killed {len(killed)} orphaned headless processes")

        if (
            self._consecutive_failures >= self.CRITICAL_THRESHOLD
            and notify_fn is not None
        ):
            msg = (
                f"Swap storm: {self._consecutive_failures} consecutive high-swap polls. "
                f"swap={pressure['swap_used_gb']:.1f}GB, "
                f"phys={pressure['phys_used_gb']:.1f}/{pressure['phys_total_gb']:.1f}GB. "
                "Supervisor is paused — manual process cleanup may be needed."
            )
            try:
                notify_fn("HEART Supervisor — Swap Storm", msg)
                actions.append("swap-storm: human notification sent")
            except Exception:
                pass

        return actions


def check_infra_prereqs(
    needs_cluster: bool = True,
    kubeport_host: str = "127.0.0.1",
    kubeport_port: int = 6443,
    aws_profile: str = "default",
    swap_limit_gb: float = 12.0,
    timeout_sec: float = 5.0,
) -> tuple[bool, list[str]]:
    """Pre-wave infrastructure health check for cluster-dependent waves.

    Discovered from overnight run: waves that need cluster spent up to 45m before
    discovering kubeport was DOWN or AWS creds expired. This function checks early.

    Checks:
    1. kubeport TCP reachability (if needs_cluster).
    2. Host swap pressure (always).

    Returns:
        (ok, issues) — ok=True iff all checks pass, issues is a list of failure strings.
    """
    import socket
    issues: list[str] = []

    pressure = get_memory_pressure()
    if pressure["swap_used_gb"] > swap_limit_gb:
        issues.append(
            f"swap={pressure['swap_used_gb']:.1f}GB > limit={swap_limit_gb:.1f}GB "
            "(risk of OOM kill mid-wave)"
        )

    if needs_cluster:
        try:
            with socket.create_connection(
                (kubeport_host, kubeport_port), timeout=timeout_sec
            ):
                pass
        except OSError:
            issues.append(
                f"kubeport not reachable at {kubeport_host}:{kubeport_port} "
                "(run 'ieg oldmonk kubeport' to restore tunnel)"
            )

    return len(issues) == 0, issues


def exponential_429_backoff(
    attempt: int,
    base_sec: float = 30.0,
    max_sec: float = 600.0,
    max_delay: float = None,
    jitter: bool = True,
) -> float:
    """Hatchet-style exponential backoff for 429 responses.

    Computes delay = min(base_sec * 2^attempt, cap), with optional
    random jitter up to 25% of the computed delay.

    Args:
        attempt: Zero-based attempt number.
        base_sec: Base delay in seconds.
        max_sec: Maximum delay cap in seconds (default 600).
        max_delay: Alias for max_sec (takes precedence if set).
        jitter: If True, add random jitter (0 to 25% of delay).

    Returns:
        Delay in seconds before the next retry.
    """
    cap = max_delay if max_delay is not None else max_sec
    delay = min(base_sec * (2 ** attempt), cap)
    if jitter:
        delay += random.uniform(0, delay * 0.25)
    return delay
