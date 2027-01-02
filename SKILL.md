---
name: autonomous-wave-loop
version: v1.5.0
description: >
  Orchestrates multi-hour, overnight, or iterative autonomous coding agent
  loops using a durable SQLite wave state machine with observer/kicker daemons,
  a 30-minute read-only optimizer, SHA-256 tamper-locked verification gates,
  multi-provider quota failover routing, and OS-level self-healing so
  long-running agentic work survives context compaction, PTY teardown, and
  machine sleep. Works with Claude Code, Codex CLI, OpenCode, or any
  provider reachable via a shell command.

  Trigger this skill whenever the conversation involves:
  - Overnight or multi-hour autonomous agent runs
  - Autonomous coding agent loop that needs a watchdog or kicker
  - Wave queues with sequential or conditional task ordering
  - Observer/kicker patterns for monitoring a running agentic worker
  - Provider failover or quota-aware CLI switching during long jobs
  - Self-healing daemons that must survive sleep, reboots, and session loss
  - Shared fast context caches to eliminate repetitive LLM codebase exploration
  - SHA-256 tamper-locked verification gates for anti-shortcut enforcement
  - Adversarial critic passes to verify gate integrity after a run completes
  - 3-Tier execution-first gate contract (lint, real execution, anti-fake-green)
  - Expectation-to-gate contract binding acceptance criteria to gate tiers
  - pass^k consistency checks and trajectory/cost scorecard telemetry
  - Golden-PR regression harness with SHA-256 artifact comparison
  - CPU/load concurrency guard (Hatchet-inspired max_concurrent + spawn pause)
  - Exponential 429 backoff with jitter for rate-limited endpoints
  - Structured trajectory telemetry with SQLite + JSONL export
  - Interactive HTML execution tree and timeline graph visualization
  - Spin-loop detection or stuck-process kicking in an agent pipeline
  - Decision parking lot for non-blocking 3 AM autonomous decisions
  - Metric ratchet for non-regression enforcement across agent waves
  - SQLite wave state machine for durable agent task queue management
  - Alternative to ralph, continuous-claude, nightshift, beads, or autoresearch
    when production robustness and tamper-proofing are required
---

# Autonomous Wave Loop — Operator & Agent Protocol

## Capability Index (Machine-Scannable)

**Skill name:** `autonomous-wave-loop`  
**Version:** v1.5.0  
**Language:** Python 3.9+ (stdlib only — no pip install required)  
**State store:** SQLite (WAL mode, crash-safe)  
**Platforms:** macOS (launchd + caffeinate) · Linux (systemd + systemd-inhibit)

### What this skill provides

| Capability | Implementation | Key constant / flag |
|:---|:---|:---|
| Multi-wave SQLite state machine | `WaveStateMachine` in `scripts/supervisor.py` | `PENDING→RUNNING→DONE/RETRY/FAILED` |
| Stuck-process detection & kicking | `scripts/observer_kicker.py` | 90 s poll · 240 s child kill · 420 s freeze kick |
| 8-minute LLM observer check-in | `run_observer_agent()` | Returns `CONTINUE/CHECKPOINT/KICK/ESCALATE` |
| SHA-256 tamper-locked gates | `check_gate_tamper()` | `rc=99` on tamper → revert via `git checkout` |
| Multi-provider failover | `scripts/provider_router.py` | SQLite cooldowns · exponential backoff with jitter |
| OS self-heal timer | `scripts/ensure_daemons.sh` | launchd/systemd 300 s interval |
| 6-bucket time profiler | `generate_time_breakdown()` | JSONL transcript → markdown attribution |
| 30-min read-only optimizer | `spawn_optimizer()` | Non-blocking single-flight spawn |
| Healthy timeout auto-rescue | `rescue_healthy_timeouts()` | `rc=124` → up to 2 continuation slices |
| Decision parking lot | `park_decision()` | SQLite `decisions` + `DECISION_PARKING_LOT.md` |
| Atomic fact memory | `remember_fact()` / `recall_facts()` | SQLite `facts` table |
| Metric ratchet | `MetricRatchet.evaluate()` | `higher`/`lower` KPI non-regression |
| Cross-model review gate | `run_cross_model_review_gate()` | Requires `VERDICT: PASS` before `DONE` |
| Live ASCII dashboard | `render_dashboard()` | `--dashboard` flag |
| Zero-LLM spin-loop breaker | `detect_deterministic_spin_loop()` | 4× identical tool calls → kick at $0 LLM cost |
| Cross-platform human alerts | `scripts/notify_human.py` | macOS (osascript+afplay) · Linux (notify-send+bell) · rate-limited · headless-safe |
| PreInvocation context injection | `scripts/preinvocation_hook.py` | SessionStart / PreInvocation(invocationNum==0) |
| 3-Tier execution-first gate | `ThreeTierGate` in `scripts/supervisor.py` | Tier 1 lint, Tier 2 real exec, Tier 3 anti-fake-green |
| Expectation-to-gate contract | `ExpectationContract` in `scripts/supervisor.py` | SQLite-backed criteria + Critic check before DONE |
| pass^k consistency | `ConsistencyScorecard` in `scripts/supervisor.py` | Run check k times; all must pass |
| Golden-PR regression harness | `GoldenPRHarness` in `scripts/supervisor.py` | SHA-256 artifact snapshot regression detection |
| Concurrency guard | `ConcurrencyGuard` in `scripts/process_guard.py` | max_concurrent + CPU/load spawn gating |
| Exponential 429 backoff | `exponential_429_backoff()` in `scripts/process_guard.py` | `min(base*2^attempt, max) + jitter` |
| Trajectory telemetry | `TrajectoryTelemetry` in `scripts/trajectory.py` | SQLite events + JSONL export + CLI summary |
| HTML execution tree | `scripts/trajectory_html.py` | Self-contained interactive dark-theme HTML report |
| **Secret management** | `build_provider()` in `scripts/secret_manager.py` | Pluggable SecretProvider (Keychain/SOPS/dotenvx/Infisical/none); zero plaintext |
| **Secret redaction** | `SecretRedactor` in `scripts/secret_manager.py` | Scrubs bearer tokens, sk-*, ghp_*, AKIA/ASIA*, dynamic values from all output |
| **OTel span exporter** | `WaveSpanExporter` in `scripts/otel_exporter.py` | gen_ai.* OTLP JSON per wave/tool; HTTP or JSONL; Arize Phoenix & Langfuse |
| **Policy gate** | `PolicyGate` in `scripts/policy_gate.py` | allow/deny/require_approval JSON rules; OPA CLI hook; Decision Parking Lot |
| **Adaptive scaler** | `AdaptiveWorkerScaler` in `scripts/adaptive_scaler.py` | CPU/swap-based scale 1→N; repo-disjoint ResourceLockScheduler; OOMReaper |
| **Hidden-gates runner** | `HiddenGateRunner` in `scripts/supervisor.py` | Held-out `.py`/`.sh` scripts workers never see; `--hidden-gates-dir`; run after rc=0; FAIL→RETRY with actionable feedback |
| **Adversarial Blind Critic** | `AdversarialBlindCritic` in `scripts/supervisor.py` | Independent critic sees task+evidence only (no worker internals); `VERDICT: REJECT`→RETRY; fail-open on binary errors |

### CLI reference (`python3 scripts/supervisor.py`)

| Flag | Description |
|:---|:---|
| `--init-only` | Seed waves into SQLite and exit |
| `--status` | Print current wave statuses and exit |
| `--dashboard` | Print live ASCII dashboard: progress bars, ratchets, parked decisions, fact counts |
| `--remember TOPIC FACT` | Store an atomic fact in the SQLite `facts` table |
| `--recall [TOPIC]` | Recall stored facts; omit `TOPIC` to list all |
| `--wave WAVE_ID` | Tag a `--remember` fact with a specific wave ID |
| `--park-decision WAVE_ID QUESTION DEFAULT_TAKEN` | Park a non-blocking decision for async review |
| `--hidden-gates-dir PATH` | Directory of held-out `.py`/`.sh` gate scripts (never shown to workers); run after rc=0 before DONE |

### CLI reference (`python3 scripts/trajectory.py`)

| Flag | Description |
|:---|:---|
| `--summary` | Print trajectory summary table |
| `--wave WAVE_ID` | Filter to a specific wave |
| `--export PATH` | Export trajectory events as JSONL |
| `--ingest PATH` | Ingest a JSONL transcript file |
| `--db PATH` | SQLite database path (default: `~/.autonomous-loop/queue.db`) |

### CLI reference (`python3 scripts/trajectory_html.py`)

| Flag | Description |
|:---|:---|
| `--db PATH` | Path to SQLite database (required) |
| `--trajectory-html PATH` | Output path for self-contained HTML file (required) |
| `--wave WAVE_ID` | Filter to a specific wave |
| `--title TEXT` | Custom title for the HTML report |

### Key file paths (runtime)

| File | Purpose |
|:---|:---|
| `~/.autonomous-loop/queue.db` | SQLite database — all wave state, cooldowns, facts, decisions |
| `~/.autonomous-loop/logs/supervisor.log` | Supervisor daemon log |
| `~/.autonomous-loop/logs/observer.log` | Observer/kicker daemon log |
| `SHARED_FAST_CONTEXT_CACHE.md` | Enriched context cache written by the 30-min optimizer |
| `OBSERVER_CHECKPOINT_<WAVE_ID>.md` | Per-wave checkpoint written before slice timeouts |
| `HANDOFF_<WAVE_ID>.md` | Wave handoff file (required by contract verifier) |
| `DECISION_PARKING_LOT.md` | Exported parked decisions (injected by PreInvocation hook) |

---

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

**Human intervention alerts (v1.2.1):**
- **Cross-platform notifications:** `notify_human.py` fires desktop alerts when waves require human intervention
  - **macOS:** Uses `osascript` for native notifications + `afplay` for audio (sounds: Sosumi/urgent, Hero/done, Glass/info)
  - **Linux:** Uses `notify-send` for desktop alerts + terminal bell for audio
  - **Rate-limited:** One alert per type per 15 minutes to prevent alert fatigue
  - **Headless-safe:** Silent no-op in CI (`GITHUB_ACTIONS`, `CI` env vars) or when `DISPLAY` not set
  - **Usage:** `notify_human(title, message, level="urgent", rate_limit_key="auth_fail")`

**Handoff rule:**
Every wave must write a handoff file (`HANDOFF_<WAVE_ID>.md`) that the next
wave reads. This file is checked by the supervisor's non-LLM contract verifier.
