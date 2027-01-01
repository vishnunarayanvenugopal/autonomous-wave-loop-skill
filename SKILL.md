---
name: autonomous-wave-loop
description: >
  Orchestrates multi-hour, overnight, or iterative agent loops using a
  durable SQLite wave state machine with observer/kicker daemons, a 30-minute
  read-only optimizer, SHA-256 tamper-locked verification gates, provider
  failover routing, and OS-level self-healing so long-running agentic work
  survives context compaction, PTY teardown, and machine sleep.

  Trigger this skill whenever the conversation involves:
  - Overnight or multi-hour autonomous agent runs
  - Wave queues with sequential or conditional task ordering
  - Observer/kicker patterns for monitoring a running agentic worker
  - Provider failover or quota-aware CLI switching during long jobs
  - Self-healing daemons that must survive sleep, reboots, and session loss
  - Shared fast context caches to eliminate repetitive LLM codebase exploration
  - Adversarial critic passes to verify gate integrity after a run completes
---

# Autonomous Wave Loop — Operator & Agent Protocol

## Overview

This skill provides a production-grade scaffold for running long autonomous
agent jobs. It consists of four daemons working together:

1. **Supervisor** — pulls waves from SQLite in `wave_order`, runs each wave
   under a configurable LLM worker command, verifies SHA-256-locked gates
   before marking DONE, and auto-switches to fallback providers on quota or
   outage events.

2. **Observer/Kicker** — polls every 90 s; rebuilds the 6-bucket time
   profiler; kills only hung network children (≥ 240 s idle); freezekicks the
   worker (≥ 420 s idle with no legitimate build/test running); runs an 8-minute
   lightweight LLM check-in; grants up to 2 continuation slices on healthy
   timeout (rc=124), never for gate/tamper failures (rc=98/99).

3. **30-Minute Optimizer** — read-only to all repos, spawned non-blocking;
   diagnoses time sinks from the JSONL profiler, enriches the Shared Fast
   Context Cache, and appends non-weakening speedup hints to pending waves.

4. **Adversarial Critic** — independent, read-only wave that verifies gate
   hashes, cross-checks evidence files against claims, and flags fake-greens.

All state lives in SQLite. Daemons are resurrected every 5 minutes by a
`launchd`/`systemd` timer calling `ensure_daemons.sh`. A `PreInvocation` hook
re-injects live progress into every new or compacted session automatically.

---

## Operator Protocol

### First-time setup

```bash
# 1. Copy and customize configuration
cp config.example.yaml config.yaml
# Edit config.yaml: set work_dir, provider commands, wave definitions

# 2. Seed waves into SQLite
python3 scripts/supervisor.py --init-only

# 3. Install OS self-heal (choose one)
#    macOS:
launchctl load ~/Library/LaunchAgents/com.autonomous-wave-loop.ensure.plist
#    Linux:
systemctl --user enable autonomous-wave-loop-ensure.service

# 4. Start daemons (script handles sleep inhibition automatically)
bash scripts/ensure_daemons.sh
```

### Runtime monitoring

```bash
# Live wave status
python3 -c "
import sqlite3, sys
c = sqlite3.connect('~/.autonomous-loop/queue.db'.replace('~', __import__('os').path.expanduser('~')))
for r in c.execute('SELECT wave_order,wave_id,status,attempts,last_note FROM waves ORDER BY wave_order'):
    print(r)
"

# Live logs
tail -f ~/.autonomous-loop/logs/supervisor.log
tail -f ~/.autonomous-loop/logs/observer.log

# Ensure daemons alive (idempotent, safe to run repeatedly)
bash scripts/ensure_daemons.sh
```

### Gate locks

Any file listed in `config.yaml > gates > locked_files` is SHA-256 locked
before each wave starts. If an agent modifies it, the supervisor:
1. Reverts the file via `git checkout -- <path>`.
2. Sets `rc=99` (TAMPER) on that attempt.
3. The attempt counts toward `max_attempts` but is **never** rescued by the
   observer (only `rc=124` healthy timeouts are rescued).

### Provider failover

The supervisor and optimizer auto-switch providers when they detect:
- Plan/session limit reached (output contains limit keywords)
- HTTP 429 / rate limit
- HTTP 5xx outage
- Auth expiry or CLI crash (non-zero exit with error output)
- Silent hang (process alive but output file mtime frozen > `mtime_stall_sec`)

Cooldowns are stored in SQLite and expire automatically. The primary provider
is re-selected once its cooldown expires.

---

## Agent Protocol (worker prompt instructions)

When your session starts, read `OBSERVER_CHECKPOINT_<WAVE_ID>.md` and
`SHARED_FAST_CONTEXT_CACHE.md` **first** — they tell you exactly what has
been completed and what to do next so you never repeat already-done work.

**Anti-shortcut rules (enforced by SHA-256 gate locks):**
- NEVER modify or weaken any file in `gates.locked_files`.
- NEVER fabricate evidence files — every artifact must be real output.
- NEVER mark a wave complete by removing acceptance criteria; meet them.

- **Efficiency rules (from the optimizer):**
- Read checkpoints before any exploration — skip re-deriving known facts.
- Batch related changes into one commit/PR per wave; avoid micro-PR loops.
- Chunk long loops (tests, builds, API scans) into `<= 8–10` items (`<= 300s`
  per shell command), run a 1-item smoke test within the first 10 minutes, and
  persist structured JSON progress after every chunk.
- Persist a checkpoint (`OBSERVER_CHECKPOINT_<WAVE_ID>.md`) before any
  long-running operation (CI wait, deploy, benchmark) so a kicked/timed-out
  wave can resume without restarting from scratch.
- Use bounded polling loops with explicit timeouts; never busy-wait forever.

**Hardening safeguards (v1.1.0):**
- **Stale-transcript kick fence:** Scans the first 40 JSONL header lines with
  a general wave-ID regex, ignores transcripts older than the active worker's
  birth time or belonging to another wave, and enforces a 180 s launch grace
  window to eliminate false `rc=143` kicks.
- **Pre-timeout checkpointing:** Triggers an automatic observer checkpoint at
  85% of the wave timeout so progress near the slice boundary is captured.
- **Terminal state preservation:** `upsert_waves()` refreshes `PENDING`/`RETRY`
  prompts without resetting `DONE`, `FAILED`, `SUPERSEDED`, or `RUNNING` rows.
- **Recursive artifact verification:** `count_artifacts_recursive()` counts
  nested files via `rglob("*")` rather than flat `iterdir()`.
- **Deterministic optimizer pre-flight:** Injects live health facts into the
  30-min optimizer and allows non-weakening hints on `PENDING` and `RETRY` rows.

**Ecosystem-inspired primitives (v1.2.0):**
- **Zero-LLM 90 s spin-loop breaker:** `detect_deterministic_spin_loop()` halts
  4× identical consecutive tool calls at $0 LLM cost on the 90 s poll tick.
- **Decision Parking Lot:** Non-blocking SQLite `decisions` table +
  `DECISION_PARKING_LOT.md` export surfaced automatically by `preinvocation_hook.py`.
- **Atomic SQLite Fact Memory:** `remember_fact()` / `recall_facts()` (`--remember`
  / `--recall`) eliminate markdown write races across workers & optimizer runs.
- **Quantitative Metric Ratchet:** `MetricRatchet.evaluate()` blocks regressions
  against the stored best value in `meta` (`ratchet:<name>`) for `higher`/`lower` KPIs.
- **Optional Cross-Model Review Gate & Dashboard:** `PROVIDERS_REVIEWER` requires
  `VERDICT: PASS` before `DONE`; `python3 scripts/supervisor.py --dashboard`
  prints progress bars, ratchets, parked decisions, and fact counts.

**Handoff rule:**
Every wave must write a handoff file (`HANDOFF_<WAVE_ID>.md`) that the next
wave reads. This file is checked by the supervisor's non-LLM contract verifier.
