# autonomous-wave-loop-skill

A production-grade scaffold for running **multi-hour and overnight autonomous
agent loops** that survive context compaction, PTY teardown, machine sleep,
and provider quota limits.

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
| Observer & Kicker | `scripts/observer_kicker.py` | Time profiler, child killer, freeze kicker, LLM check-in |
| Provider Router | `scripts/provider_router.py` | Failover, cooldowns, mtime-stall detection |
| Self-Heal Script | `scripts/ensure_daemons.sh` | Idempotent daemon restart under sleep inhibition |
| PreInvocation Hook | `scripts/preinvocation_hook.py` | Injects live progress into every session |
| launchd template | `templates/launchd.plist.template` | macOS 300 s self-heal timer |
| systemd template | `templates/systemd.service.template` | Linux 300 s self-heal timer |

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

## Quickstart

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
- **SIGHUP immunity**: Supervisor and observer set `signal.SIG_IGN` for SIGHUP
  and spawn worker subprocesses with `start_new_session=True` to survive PTY
  teardown.
- **Sleep prevention**: Daemons run under `caffeinate -dims` (macOS) or
  `systemd-inhibit` (Linux) to prevent the OS from sleeping mid-wave.

---

## License

MIT — use freely, customize for your project.
