# Autonomous Wave Loop — Overnight Autonomous Coding Agent Supervisor

[![Tests: 418 passing](https://img.shields.io/badge/tests-418%20passing-brightgreen)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](#license)
[![Python 3.9+ stdlib-only](https://img.shields.io/badge/python-3.9%2B%20stdlib--only-informational)](#)
[![State: SQLite WAL](https://img.shields.io/badge/state-SQLite%20WAL-orange)](#)
[![Platform: macOS · Linux](https://img.shields.io/badge/platform-macOS%20%C2%B7%20Linux-lightgrey)](#)

> **Run Claude Code, Codex CLI, or OpenCode unattended for hours** — a
> production-grade watchdog kicker and overnight agent scheduler that survives
> context compaction, PTY teardown, machine sleep, and provider quota limits.

A production-grade scaffold for running **multi-hour and overnight autonomous
agent loops** using a durable SQLite wave state machine, self-healing OS
timers, SHA-256 tamper-locked verification gates, multi-provider quota
failover, and a 90-second observer/kicker daemon.

---

## TL;DR

| | |
|:---|:---|
| **Problem** | Autonomous coding agent loops die from context compaction, PTY teardown, machine sleep, or quota limits after 15–30 minutes |
| **Solution** | SQLite-backed supervisor that chains agent runs into durable "waves," revives daemons every 300 s, and kills/restarts processes only when safe |
| **Result** | **4.1× faster** overnight loops in production; 11 of 12 waves completed with 34 artifacts merged in a real run |
| **Provider support** | Claude Code, Codex CLI, OpenCode, or any provider reachable via a shell command |
| **Dependencies** | Python 3.9+ stdlib only — no `pip install` required |

---

## 60-Second Quickstart

```bash
# 1. Copy the scaffold into your project
cp -r autonomous-wave-loop-skill ~/my-project/.wave-loop

# 2. Customize
cp config.example.yaml config.yaml
# Set: work_dir, provider commands, wave definitions

# 3. Seed waves into SQLite
python3 scripts/supervisor.py --init-only

# 4. Start (sleep inhibition applied automatically)
bash scripts/ensure_daemons.sh

# 5. Monitor
tail -f ~/.autonomous-loop/logs/supervisor.log
python3 scripts/supervisor.py --dashboard
```

---

## Architecture

```mermaid
flowchart TD
    LAUNCHD["launchd / systemd\n(300 s self-heal timer)"]
    ENSURE["ensure_daemons.sh\n(idempotent restart)"]
    SUP["Supervisor\n(SQLite Wave State Machine)"]
    OBS["Observer / Kicker\n(90 s profiler · 240 s child killer · 420 s freeze kicker)"]
    WORKER["LLM Worker\n(wave prompt → agent CLI)"]
    CACHE["Shared Fast Context Cache\n(SHARED_FAST_CONTEXT_CACHE.md)"]
    OPT["30-Min Read-Only Optimizer\n(diagnoses time sinks, updates cache)"]
    CRITIC["Adversarial Critic Wave\n(verifies gate hashes, evidence files)"]
    ROUTER["Provider Failover Router\n(SQLite cooldown · primary → secondary)"]
    DB[("SQLite\nWave Queue\n(PENDING→RUNNING→DONE)")]
    GATE["SHA-256 Tamper-Locked\nVerification Gates\n(rc=99 on tamper → revert)"]
    HOOK["PreInvocation Hook\n(injects live progress into\nevery new/compacted session)"]

    LAUNCHD -->|every 300 s| ENSURE
    ENSURE -->|starts if missing| SUP
    ENSURE -->|starts if missing| OBS
    OBS -->|resurrects if down| SUP
    SUP -->|reads wave| DB
    SUP -->|spawns| WORKER
    SUP -->|verifies before DONE| GATE
    WORKER -->|reads| CACHE
    OBS -->|90 s| OBS
    OBS -->|8 min LLM| OBS
    OBS -->|30 min, non-blocking| OPT
    OPT -->|enriches| CACHE
    OPT -->|hints → PENDING rows| DB
    OBS -->|rc=124 rescue| DB
    SUP <-->|provider selection| ROUTER
    ROUTER -->|cooldown tracking| DB
    CRITIC -->|read-only audit| DB
    CRITIC -->|read-only audit| GATE
    HOOK -->|SessionStart / PreInvocation| WORKER
```

---

## Key Components

| Component | File | Role |
|:---|:---|:---|
| Wave Supervisor | `scripts/supervisor.py` | SQLite state machine, gate verifier, provider switcher |
| **Hidden Gates** | `scripts/supervisor.py` | `HiddenGateRunner`: held-out scripts workers never see; run after rc=0 before DONE |
| **Blind Critic** | `scripts/supervisor.py` | `AdversarialBlindCritic`: independent critic sees task+evidence only; REJECT→RETRY |
| Observer & Kicker | `scripts/observer_kicker.py` | Time profiler, child killer, freeze kicker, LLM check-in |
| Provider Router | `scripts/provider_router.py` | Failover, cooldowns, mtime-stall detection |
| Notifications | `scripts/notify_human.py` | Cross-platform desktop alerts (macOS/Linux), rate-limited, headless-safe |
| Self-Heal Script | `scripts/ensure_daemons.sh` | Idempotent daemon restart under sleep inhibition |
| PreInvocation Hook | `scripts/preinvocation_hook.py` | Injects live progress into every session |
| Process Guard | `scripts/process_guard.py` | CPU/load concurrency guard, exponential 429 backoff |
| Trajectory Telemetry | `scripts/trajectory.py` | SQLite trajectory events, JSONL export, CLI summary |
| HTML Execution Tree | `scripts/trajectory_html.py` | Self-contained interactive HTML report with timeline |
| **Secret Manager** | `scripts/secret_manager.py` | Pluggable SecretProvider (Keychain/SOPS/dotenvx/Infisical/none) + output redactor |
| **OTel Exporter** | `scripts/otel_exporter.py` | Zero-dependency GenAI OTLP JSON span exporter (Arize Phoenix / Langfuse compatible) |
| **Policy Gate** | `scripts/policy_gate.py` | Declarative JSON policy-as-code: allow/deny/require_approval + OPA CLI hook |
| **Adaptive Scaler** | `scripts/adaptive_scaler.py` | Resource-based auto-scaling, repo-disjoint scheduler, OOM child reaper |
| launchd template | `templates/launchd.plist.template` | macOS 300 s self-heal timer |
| systemd template | `templates/systemd.service.template` | Linux 300 s self-heal timer |

---

## CLI Reference

### `scripts/supervisor.py`

| Flag | Description |
|:---|:---|
| `--init-only` | Seed waves into SQLite and exit |
| `--status` | Print current wave statuses and exit |
| `--dashboard` | Print live ASCII dashboard: progress bars, ratchets, parked decisions, fact counts |
| `--remember TOPIC FACT` | Store an atomic fact in SQLite (`facts` table) |
| `--recall [TOPIC]` | Recall stored facts; omit `TOPIC` to list all topics |
| `--wave WAVE_ID` | Tag a `--remember` fact with a specific wave ID |
| `--park-decision WAVE_ID QUESTION DEFAULT_TAKEN` | Park a non-blocking decision for async review |
| `--hidden-gates-dir PATH` | Directory of held-out verification scripts (never shown to workers; run after rc=0) |

### `scripts/secret_manager.py`

| Flag | Description |
|:---|:---|
| `--secret-backend` | `keychain` · `sops` · `dotenvx` · `infisical` · `none` (default) |
| `--scrub TEXT` | Print TEXT with all secrets replaced by `[REDACTED]` |
| `--list-env-keys` | Print injected env var names (not values) |

Secrets are injected **only at child-process runtime** via environment variables — never as CLI arguments or written to plaintext files.

### `scripts/otel_exporter.py`

| Flag | Description |
|:---|:---|
| `--otlp-endpoint URL` | OTLP HTTP endpoint (e.g. `http://localhost:6006/v1/traces`) |
| `--otlp-jsonl PATH` | Append spans as JSONL to file instead of (or in addition to) HTTP |
| `--wave-id ID` | Wave ID for the test span |
| `--model MODEL` | Model name for the test span |

Emits standard `gen_ai.*` semantic-convention attributes. Compatible with **Arize Phoenix** and **Langfuse** OTLP endpoints.

### `scripts/policy_gate.py`

| Flag | Description |
|:---|:---|
| `--policy-file PATH` | JSON policy file (default: `policy.json`) |
| `--wave-id ID` | Wave ID to evaluate |
| `--wave-tags TAGS` | Comma-separated tags (e.g. `deploy,prod`) |
| `--tool NAME` | Tool name to evaluate |
| `--db-path PATH` | SQLite DB for parking `require_approval` decisions |

Exit codes: `0` = allow, `1` = deny, `2` = require_approval (and parks decision + plays alert sound).

### `scripts/adaptive_scaler.py`

| Flag | Description |
|:---|:---|
| `--max-workers N` | Max concurrent workers (default: 4) |
| `--load-limit F` | Load-average ceiling before pausing spawns (default: 8.0) |
| `--swap-limit-gb F` | Swap ceiling in GB before pausing spawns (default: 4.0) |
| `--max-child-rss-mb F` | Kill any child process exceeding this RSS (OOM reaper) |
| `--status` | Print current scaler status as JSON |

---

## Benchmark: Real Overnight Results (Anonymized)

These numbers come from a real production overnight run using this scaffold.

| Metric | Value |
|:---|---:|
| Waves attempted | 12 |
| Waves completed | **11 / 12** |
| Artifacts merged | **34** |
| Avg wave time — baseline (pre-cache) | 93.2 min |
| Avg wave time — after Shared Fast Context Cache + auto-kick | **22.9 min** |
| Speedup | **4.1×** |
| Observer-rescued healthy timeouts (rc=124) | 3 |
| Gate tamper attempts blocked | 0 |
| Provider failover events | 2 |
| Spin-loop detections + kicks | 1 |

**Root cause of the 4.1× improvement:** 82.5% of pre-optimization wall time
was LLM reasoning and repetitive codebase exploration on every retry. Adding
the Shared Fast Context Cache (enriched by the 30-min Optimizer) eliminated
the re-exploration on retries and fed verified code paths, recipe snippets,
and completed-work summaries directly into each wave's opening context.

---

## Comparison Matrix

Feature comparison versus common autonomous agent loop alternatives.
Comparison is approximate; verify against each project's latest documentation.

| Feature | **autonomous-wave-loop** | ralph | continuous-claude | nightshift | gastown/beads | autoresearch |
|:---|:---:|:---:|:---:|:---:|:---:|:---:|
| Durable SQLite wave state | ✅ | ❌ | ❌ | ~ | ~ | ❌ |
| OS-level 300 s self-heal timer | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| SHA-256 tamper-locked gates | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Multi-provider failover + cooldowns | ✅ | ❌ | ❌ | ~ | ❌ | ❌ |
| Observer/kicker daemon (90 s poll) | ✅ | ❌ | ❌ | ~ | ❌ | ❌ |
| Sleep inhibition (caffeinate/systemd-inhibit) | ✅ | ❌ | ~ | ~ | ❌ | ❌ |
| 6-bucket time profiler | ✅ | ❌ | ❌ | ❌ | ❌ | ~ |
| PreInvocation context injection | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Spin-loop detection at $0 LLM cost | ✅ | ❌ | ❌ | ❌ | ❌ | ❌ |
| Decision parking lot (SQLite) | ✅ | ❌ | ❌ | ❌ | ~ | ❌ |
| Metric ratchet (non-regression) | ✅ | ❌ | ❌ | ❌ | ❌ | ~ |
| stdlib-only (no pip install) | ✅ | ~ | ✅ | ~ | ~ | ❌ |
| Provider-agnostic (any shell CLI) | ✅ | ~ | ~ | ~ | ~ | ❌ |

> ✅ documented · ~ partial/varies · ❌ not documented

---

## Time Bucket Taxonomy

The observer's 6-bucket profiler attributes every JSONL tool call to one of:

| Bucket | What counts |
|:---|:---|
| External CI & Release Wait | CI polling, release pipeline waits, artifact publishes |
| Infrastructure Deploy & Rollout | Container/VM deploys, rollout status waits |
| External Service / API Wait | Calls to external APIs, polling run results |
| Local Tests & Gates | Unit tests, integration tests, non-LLM gate scripts |
| Repo Exploration & Reads | File reads, greps, git log/diff, directory traversal |
| LLM Reasoning & Edits | All other time: thinking, code generation, edits |

The optimizer diagnoses which bucket dominates and adds concrete speedup hints
to pending waves to reduce that bucket in future waves.

---

## Safety Properties

- **Gate integrity**: SHA-256 of locked files checked before every wave. Any
  modification reverts the file and records `rc=99` (never rescued).
- **Healthy timeout rescue**: `rc=124` (native Python timeout) granted up to 2
  continuation slices; the observer writes a checkpoint so the retry skips
  already-completed work. Gate/tamper failures (`rc=98`, `rc=99`) are **never**
  rescued.
- **Surgical child killing**: Only commands matching the safe-to-kill list
  (network waits: `curl`, `port-forward`) are killed. Build/test/CI/git
  commands (`go test`, `pytest`, `docker build`, `gh run watch`) are **never**
  killed.
- **Stale-transcript `rc=143` fence**: Observer scans the first 40 JSONL lines
  with a general `# WAVE (<id>):` pattern, ignores transcripts older than the
  active worker's birth time or belonging to an earlier wave, and enforces a
  180 s startup grace window before any kick is permitted.
- **Pre-timeout checkpointing**: Forces an observer checkpoint at 85% of
  `WAVE_TIMEOUT_SEC` (before a `rc=124` slice timeout) so the continuation
  slice resumes cleanly without repeating finished work.
- **Restart-safe wave upsert & orphan recovery**: `upsert_waves()` never resets
  `DONE`, `FAILED`, `SUPERSEDED`, or `RUNNING` rows; `recover_orphaned_running()`
  re-queues crashed `RUNNING` rows to `RETRY`.
- **Recursive artifact gates**: `count_artifacts_recursive()` counts files
  across nested subdirectories so categorized outputs never trip flat-count gates.
- **Deterministic optimizer pre-flight**: Injects live host/auth/network facts
  into the 30-min optimizer and applies chunked `<= 300s` speedup hints to both
  `PENDING` and `RETRY` waves.
- **Zero-LLM 90 s spin-loop breaker (`v1.2.0`)**: Detects 4× identical
  consecutive tool calls immediately at $0 LLM cost instead of waiting for the
  8-minute LLM observer check-in.
- **Decision Parking Lot & Atomic Fact Memory (`v1.2.0`)**: SQLite-backed
  `decisions` (`DECISION_PARKING_LOT.md`, surfaced in `preinvocation_hook.py`)
  and `facts` (`--remember` / `--recall`) tables prevent 3 AM deadlocks and
  concurrent markdown write races.
- **Quantitative Metric Ratchet (`v1.2.0`)**: `MetricRatchet` blocks regressions
  against stored high/low-water marks in SQLite (`meta`).
- **Cross-Model Review Gate & CLI Dashboard (`v1.2.0`)**: Optional independent
  critic CLI (`PROVIDERS_REVIEWER`) requiring `VERDICT: PASS` before `DONE`,
  plus `supervisor.py --dashboard`.
- **Hidden-Gates Runner (`v1.5.0`)**: `--hidden-gates-dir` loads held-out `.py`/`.sh`
  verification scripts that workers never see in their context. Runs after `rc=0`
  before marking DONE; any failure becomes an actionable RETRY hint. Files prefixed
  with `_` are skipped (use as helpers).
- **Adversarial Blind Critic (`v1.5.0`)**: `AdversarialBlindCritic` runs after the
  contract and hidden-gate checks. The critic receives only the wave task description
  + final evidence artifacts — never internal prompts, guardrails, or retry context.
  `VERDICT: REJECT` forces RETRY with the exact gap; fail-open if all reviewer
  engines are unavailable.
- **SIGHUP immunity**: Supervisor and observer set `signal.SIG_IGN` for SIGHUP
  and spawn worker subprocesses with `start_new_session=True` to survive PTY
  teardown.
- **Sleep prevention**: Daemons run under `caffeinate -dims` (macOS) or
  `systemd-inhibit` (Linux) to prevent the OS from sleeping mid-wave.

---

## Full Quickstart

```bash
# 1. Clone / copy the skill into your project
cp -r autonomous-wave-loop-skill ~/my-project/.wave-loop

# 2. Customize configuration
cp config.example.yaml config.yaml
# Edit config.yaml: provider commands, work_dir, wave definitions

# 3. Add wave definitions to scripts/supervisor.py (WAVES constant)
#    or seed them programmatically via WaveStateMachine.add_wave()

# 4. Install OS self-heal timer
#    macOS — fill in paths in template, then:
launchctl load ~/Library/LaunchAgents/com.autonomous-wave-loop.ensure.plist
#    Linux:
systemctl --user enable autonomous-wave-loop-ensure.service

# 5. Start (script picks caffeinate on macOS, systemd-inhibit on Linux)
bash scripts/ensure_daemons.sh

# 6. Monitor
tail -f ~/.autonomous-loop/logs/supervisor.log
tail -f ~/.autonomous-loop/logs/observer.log
```

---

## 4-Pillar Agentic Verification Architecture (v1.3.0)

| Pillar | Class | What It Does |
|:---|:---|:---|
| **Tier 1-2-3 Gate** | `ThreeTierGate` | Tier 1 (lint/compile), Tier 2 (real execution — not size-only), Tier 3 (negative/mutation anti-fake-green) |
| **Expectation Contract** | `ExpectationContract` | SQLite-backed acceptance criteria binding + optional Critic check before DONE |
| **pass^k Consistency** | `ConsistencyScorecard` | Run same check k times; all must pass. Per-wave trajectory events in SQLite |
| **Golden-PR Harness** | `GoldenPRHarness` | SHA-256 artifact comparison for snapshot-based regression detection |

### Hatchet-Inspired Operational Practices

- **ConcurrencyGuard**: Limits concurrent workers with CPU/load-average spawn gating
- **exponential_429_backoff**: `min(base * 2^attempt, max) + jitter` for rate-limited endpoints

### Structured Trajectory Telemetry

```bash
python3 scripts/trajectory.py --summary                    # All waves
python3 scripts/trajectory.py --summary --wave W1          # Single wave
python3 scripts/trajectory.py --export out.jsonl --wave W1  # Export JSONL
python3 scripts/trajectory_html.py --db queue.db --trajectory-html out.html  # Interactive HTML tree
```

---

## FAQ

**Q: How is this different from just running `claude code` in a shell loop?**

A shell loop has no durable state — if the process dies or the machine sleeps,
you lose all context about which tasks are done, retried, or failed. This
scaffold keeps every wave state in SQLite, revives daemons via a launchd/systemd
timer every 300 s, writes observer checkpoints before slice timeouts, and
prevents accidental process kills with a surgical safe-to-kill list.

**Q: What exactly is a "wave"?**

A wave is one unit of autonomous agent work: a prompt, a worker command, a
timeout budget, and pass/fail gate criteria. Waves run sequentially in
`wave_order` from a SQLite queue. Failed waves retry up to `max_attempts` times;
healthy timeouts (`rc=124`) get up to 2 continuation slices.

**Q: What do the exit codes rc=124, rc=98, and rc=99 mean?**

| Code | Meaning | Observer action |
|:---|:---|:---|
| `rc=124` | Native Python timeout (healthy, wave was alive) | Rescue up to 2× with a continuation slice |
| `rc=98` | Non-LLM gate contract verification failed | Never rescued — must meet acceptance criteria |
| `rc=99` | SHA-256 tamper detected on a locked file | Never rescued — gate file reverted via `git checkout` |

**Q: Does this work with providers other than Claude Code?**

Yes. Any provider reachable via a shell command works: Codex CLI, OpenCode, or
a custom wrapper. Set `providers.worker` in `config.yaml` to your command. The
provider router handles failover between any ordered list of commands.

**Q: Does this work on Linux as well as macOS?**

Yes. On macOS it uses `caffeinate -dims` for sleep inhibition and launchd for
the self-heal timer. On Linux it uses `systemd-inhibit` and a systemd timer
unit. Templates for both are in `templates/`.

**Q: Can I run the tests locally?**

```bash
python3 -m unittest discover -s tests -q
# Runs 219 tests; expected output: OK
```

No external dependencies. All tests use stdlib only.

**Q: What is the Decision Parking Lot?**

When a wave hits a blocking decision at 3 AM (e.g., "should I delete this
table?"), it parks the question in the SQLite `decisions` table with a safe
default taken, and continues. The parked decision appears in every subsequent
session via the PreInvocation hook so a human can review and resolve it without
blocking the overnight run.

---

## License

MIT — use freely, customize for your project.
