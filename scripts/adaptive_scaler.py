#!/usr/bin/env python3
"""Adaptive Resource-Based Auto-Scaling — stdlib only.

AdaptiveWorkerScaler dynamically scales concurrent workers from 1 up to
--max-workers ONLY when:
  - CPU load average is below the safe threshold (default: 8.0)
  - Swap usage is below the safe threshold (default: 4.0 GB)
  - No running workers hold the same resource_lock (repo-disjoint scheduling)

Scales back to 1 or pauses on memory/CPU pressure.

Also provides:
  - ResourceLockScheduler: ensures queued waves targeting the same repo
    (resource_lock) never run concurrently (disjoint scheduling)
  - OOMReaper: cross-platform child-process RSS watchdog that kills children
    exceeding --max-child-rss-mb

Usage:
    from adaptive_scaler import AdaptiveWorkerScaler, ResourceLockScheduler, OOMReaper

    scaler = AdaptiveWorkerScaler(max_workers=4, load_limit=8.0, swap_limit_gb=4.0)
    scheduler = ResourceLockScheduler()
    reaper = OOMReaper(max_rss_mb=1024)

    # Before spawning a wave:
    allowed = scaler.can_spawn(resource_lock="repo-a")
    if allowed:
        pid = spawn_worker(wave)
        scaler.register_worker(pid, resource_lock="repo-a")
        reaper.register(pid)

    # When a wave finishes:
    scaler.release_worker(pid)
    reaper.unregister(pid)
"""
from __future__ import annotations

import os
import platform
import signal
import subprocess
import sys
import threading
import time
from typing import Dict, List, Optional, Set, Tuple


# ─── Memory / CPU pressure helpers ───────────────────────────────────────────

def get_load_avg() -> float:
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return 0.0


def get_swap_used_gb() -> float:
    """Return current swap usage in GB (macOS + Linux)."""
    system = platform.system()
    try:
        if system == "Darwin":
            out = subprocess.run(
                ["sysctl", "-n", "vm.swapusage"],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout
            # format: "total = 4096.00M  used = 1024.00M  free = 3072.00M"
            for part in out.split():
                if part.endswith("M") and "." in part:
                    mb = float(part[:-1])
                    # find "used" label
                    idx = out.split().index(part)
                    if idx > 0 and out.split()[idx - 2] == "used":
                        return mb / 1024.0
                        break
            # simpler parse
            import re
            m = re.search(r'used\s*=\s*([\d.]+)M', out)
            if m:
                return float(m.group(1)) / 1024.0
        elif system == "Linux":
            with open("/proc/meminfo") as f:
                info = f.read()
            import re
            m = re.search(r'SwapTotal:\s+(\d+)', info)
            m2 = re.search(r'SwapFree:\s+(\d+)', info)
            if m and m2:
                used_kb = int(m.group(1)) - int(m2.group(1))
                return max(0, used_kb) / (1024 * 1024)
    except Exception:
        pass
    return 0.0


def get_process_rss_mb(pid: int) -> float:
    """Return RSS memory of process in MB. Returns 0 if process gone."""
    system = platform.system()
    try:
        if system == "Darwin":
            out = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(pid)],
                capture_output=True, text=True, timeout=5, check=False,
            ).stdout.strip()
            return float(out) / 1024.0 if out else 0.0
        elif system == "Linux":
            with open(f"/proc/{pid}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        kb = int(line.split()[1])
                        return kb / 1024.0
    except Exception:
        pass
    return 0.0


# ─── ResourceLockScheduler ────────────────────────────────────────────────────

class ResourceLockScheduler:
    """Ensures at most one wave per resource_lock (repo) runs concurrently.

    resource_lock is an arbitrary string (typically a repo path or name).
    Waves with different locks may run in parallel; same lock → serialized.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: Dict[str, int] = {}  # resource_lock -> pid

    def can_acquire(self, resource_lock: str) -> bool:
        """Return True if no worker currently holds this resource_lock."""
        with self._lock:
            return resource_lock not in self._active

    def acquire(self, resource_lock: str, pid: int) -> bool:
        """Acquire resource_lock for pid. Returns False if already held."""
        with self._lock:
            if resource_lock in self._active:
                return False
            self._active[resource_lock] = pid
            return True

    def release(self, pid: int) -> None:
        """Release any lock held by pid."""
        with self._lock:
            to_remove = [k for k, v in self._active.items() if v == pid]
            for k in to_remove:
                del self._active[k]

    def active_locks(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._active)


# ─── OOMReaper ────────────────────────────────────────────────────────────────

class OOMReaper:
    """Polls child process RSS and kills any exceeding max_rss_mb.

    Runs as a background daemon thread. Cross-platform (macOS + Linux).
    """

    def __init__(self, max_rss_mb: float = 2048.0, poll_interval: float = 30.0) -> None:
        self._max_rss_mb = max_rss_mb
        self._poll_interval = poll_interval
        self._lock = threading.Lock()
        self._watched: Set[int] = set()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def register(self, pid: int) -> None:
        with self._lock:
            self._watched.add(pid)
        self._ensure_running()

    def unregister(self, pid: int) -> None:
        with self._lock:
            self._watched.discard(pid)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _ensure_running(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="OOMReaper")
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self._poll_interval)
            with self._lock:
                pids = set(self._watched)
            for pid in pids:
                try:
                    rss = get_process_rss_mb(pid)
                    if rss > self._max_rss_mb:
                        sys.stderr.write(
                            f"[OOMReaper] pid={pid} RSS={rss:.0f}MB > limit={self._max_rss_mb:.0f}MB — killing\n"
                        )
                        sys.stderr.flush()
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        with self._lock:
                            self._watched.discard(pid)
                except Exception:
                    pass


# ─── AdaptiveWorkerScaler ─────────────────────────────────────────────────────

class AdaptiveWorkerScaler:
    """Dynamically scales concurrent wave workers based on system resources.

    Rules:
      - NEVER exceeds max_workers
      - Scales DOWN to 1 (or pauses) when load > load_limit or swap > swap_limit_gb
      - Uses ResourceLockScheduler to keep same-repo waves serialised
      - Applies hysteresis: only scales UP when resources have been below
        threshold for at least scale_up_delay_sec consecutive seconds
    """

    def __init__(
        self,
        max_workers: int = 4,
        load_limit: float = 8.0,
        swap_limit_gb: float = 4.0,
        scale_up_delay_sec: float = 60.0,
        poll_interval: float = 15.0,
        max_child_rss_mb: Optional[float] = None,
    ) -> None:
        self._max_workers = max(1, max_workers)
        self._load_limit = load_limit
        self._swap_limit_gb = swap_limit_gb
        self._scale_up_delay_sec = scale_up_delay_sec
        self._poll_interval = poll_interval

        self._lock = threading.Lock()
        self._active_workers: Dict[int, str] = {}  # pid -> resource_lock
        self._scheduler = ResourceLockScheduler()
        self._reaper = OOMReaper(max_rss_mb=max_child_rss_mb or 1e9)

        # Pressure tracking
        self._under_pressure = False
        self._pressure_clear_since: float = 0.0

        # Background monitor
        self._stop = threading.Event()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop, daemon=True, name="AdaptiveScalerMonitor"
        )
        self._monitor_thread.start()

    # ── Public interface ──────────────────────────────────────────────────────

    def can_spawn(self, resource_lock: str = "") -> Tuple[bool, str]:
        """Return (ok, reason). ok=True when a new worker may be spawned."""
        with self._lock:
            n = len(self._active_workers)

        # Hard cap
        if n >= self._max_workers:
            return False, f"at max_workers={self._max_workers} ({n} running)"

        # Resource pressure
        pressure, reason = self._check_pressure()
        if pressure:
            return False, f"resource pressure: {reason}"

        # Repo-disjoint constraint
        if resource_lock and not self._scheduler.can_acquire(resource_lock):
            return False, f"resource_lock {resource_lock!r} already active"

        return True, "ok"

    def register_worker(self, pid: int, resource_lock: str = "") -> None:
        """Call after successfully spawning a child process."""
        with self._lock:
            self._active_workers[pid] = resource_lock
        if resource_lock:
            self._scheduler.acquire(resource_lock, pid)
        self._reaper.register(pid)

    def release_worker(self, pid: int) -> None:
        """Call when a child process exits."""
        with self._lock:
            self._active_workers.pop(pid, None)
        self._scheduler.release(pid)
        self._reaper.unregister(pid)

    def current_concurrency(self) -> int:
        with self._lock:
            return len(self._active_workers)

    def target_concurrency(self) -> int:
        """Recommended concurrency based on current pressure."""
        pressure, _ = self._check_pressure()
        if pressure:
            return 1
        # Scale up only after sustained low-pressure
        with self._lock:
            clear_since = self._pressure_clear_since
        if clear_since and (time.monotonic() - clear_since) >= self._scale_up_delay_sec:
            return self._max_workers
        return max(1, self._max_workers // 2)

    def stop(self) -> None:
        self._stop.set()
        self._reaper.stop()

    def status(self) -> Dict:
        pressure, reason = self._check_pressure()
        return {
            "active_workers": self.current_concurrency(),
            "max_workers": self._max_workers,
            "target_concurrency": self.target_concurrency(),
            "under_pressure": pressure,
            "pressure_reason": reason if pressure else "",
            "load_avg": get_load_avg(),
            "swap_used_gb": get_swap_used_gb(),
            "active_locks": self._scheduler.active_locks(),
        }

    # ── Internal ──────────────────────────────────────────────────────────────

    def _check_pressure(self) -> Tuple[bool, str]:
        load = get_load_avg()
        swap = get_swap_used_gb()
        if load > self._load_limit:
            return True, f"load={load:.1f} > limit={self._load_limit}"
        if swap > self._swap_limit_gb:
            return True, f"swap={swap:.1f}GB > limit={self._swap_limit_gb}GB"
        return False, ""

    def _monitor_loop(self) -> None:
        while not self._stop.wait(self._poll_interval):
            pressure, reason = self._check_pressure()
            with self._lock:
                was_under = self._under_pressure
                self._under_pressure = pressure
                if not pressure and was_under:
                    self._pressure_clear_since = time.monotonic()
                elif pressure:
                    self._pressure_clear_since = 0.0

            # Reap dead workers (WNOHANG)
            with self._lock:
                pids = list(self._active_workers.keys())
            for pid in pids:
                try:
                    result = os.waitpid(pid, os.WNOHANG)
                    if result != (0, 0):
                        self.release_worker(pid)
                except (ChildProcessError, PermissionError, OSError):
                    self.release_worker(pid)


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Adaptive scaler status / diagnostics")
    ap.add_argument("--max-workers", type=int, default=4)
    ap.add_argument("--load-limit", type=float, default=8.0)
    ap.add_argument("--swap-limit-gb", type=float, default=4.0)
    ap.add_argument("--max-child-rss-mb", type=float, default=2048.0)
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()

    scaler = AdaptiveWorkerScaler(
        max_workers=args.max_workers,
        load_limit=args.load_limit,
        swap_limit_gb=args.swap_limit_gb,
        max_child_rss_mb=args.max_child_rss_mb,
    )

    if args.status:
        print(json.dumps(scaler.status(), indent=2))
    else:
        can, reason = scaler.can_spawn(resource_lock="test-repo")
        print(f"can_spawn: {can} — {reason}")
        print(json.dumps(scaler.status(), indent=2))

    scaler.stop()
