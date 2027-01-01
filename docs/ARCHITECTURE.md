# Architecture Deep Dive

## 1. Deterministic SQLite Wave State Machine

All wave state lives in a single SQLite database at `~/.autonomous-loop/queue.db`.
SQLite provides ACID guarantees, crash recovery, and zero network dependencies.

### Schema

```sql
CREATE TABLE waves (
    wave_id      TEXT PRIMARY KEY,
    title        TEXT NOT NULL DEFAULT '',
    prompt       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'PENDING',
    wave_order   INTEGER NOT NULL DEFAULT 99,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_engine  TEXT DEFAULT '',
    last_exit    INTEGER,
    last_note    TEXT DEFAULT '',
    updated_at   TEXT
);

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Used for: provider reset timestamps, rescue counts, optimizer run numbers
```

### State Transitions

```
PENDING ──────────────────────────────────────────► RUNNING
  ▲                                                      │
  │ (retry, attempts < max_attempts)              ┌──────┴──────┐
  │                                               │             │
RETRY ◄────── (rc≠0, gate ok, attempts<max) ─── RUNNING   RUNNING
  │                                               │             │
  │                                           rc=0 gate    rc=98/99
  │                                           PASS          tamper/
  │                                               │         gate fail
FAILED ◄─── (attempts ≥ max_attempts)         DONE         FAILED
  ▲
  │  (rc=124 healthy timeout, never 98/99)
RETRY ◄───── observer auto-rescue (max 2×)

PAUSED_GATE  — wave waiting for human approval before continuing
FAILED_GATE  — wave failed a mandatory human gate and cannot auto-retry
BLOCKED      — wave cannot run due to unresolved dependency
```

### Status semantics

| Status | Meaning |
|:---|:---|
| `PENDING` | Not yet started; will be picked up by supervisor |
| `RUNNING` | Currently being executed by an LLM worker |
| `DONE` | Completed successfully; non-LLM gate contract verified |
| `RETRY` | Failed; will be re-attempted up to `max_attempts` |
| `FAILED` | Exhausted all attempts; supervisor skips to next wave |
| `PAUSED_GATE` | Awaiting human approval before proceeding |
| `FAILED_GATE` | Human gate explicitly rejected; cannot auto-retry |
| `BLOCKED` | Dependency unresolved; skipped for now |
| `SUPERSEDED` | Replaced by a newer wave; never reset by `upsert_waves()` |

The supervisor always selects `WHERE status IN ('PENDING', 'RETRY') ORDER BY wave_order ASC`.
On startup, `upsert_waves()` refreshes only `PENDING`/`RETRY` prompts while preserving
`DONE`, `FAILED`, `SUPERSEDED`, and `RUNNING`, and `recover_orphaned_running()` moves any
crashed `RUNNING` row back to `RETRY`.

---

## 2. Isolated Git Worktree Executor + Sleep Inhibition + SIGHUP Immunity

### SIGHUP immunity

When a terminal session closes, the kernel sends SIGHUP to the process group.
Without protection, the supervisor and all its children die.

**Supervisor process:**
```python
import signal
signal.signal(signal.SIGHUP, signal.SIG_IGN)
```

**Worker subprocess:**
```python
proc = subprocess.Popen(
    cmd,
    start_new_session=True,   # new process group → immune to parent SIGHUP
    stdin=subprocess.DEVNULL,
    ...
)
```

`start_new_session=True` calls `setsid()` internally, placing the child in a
new session with no controlling terminal. This also prevents `rc=129` (SIGHUP
delivery) from corrupting wave exit codes.

### Sleep inhibition

Long runs require preventing macOS/Linux from suspending the machine mid-wave.

**macOS** — wrap each daemon in `caffeinate -dims`:
- `-d` prevents display sleep
- `-i` prevents idle sleep
- `-m` prevents disk sleep
- `-s` prevents system sleep

**Linux** — wrap in `systemd-inhibit --what=sleep:handle-lid-switch`:
- Holds a sleep inhibitor lock for the lifetime of the child process

**Plain fallback** — `nohup` prevents SIGHUP; combine with `nice -n 10` to
avoid competing with interactive work.

### Git worktree isolation

For waves that mutate files in the same repository, use isolated worktrees so
parallel agents do not conflict:

```bash
git worktree add /tmp/wt-wave-<id> origin/main
# agent works inside /tmp/wt-wave-<id>
git worktree remove /tmp/wt-wave-<id>
```

Each worktree has its own working directory and index but shares the object
store, so no data is duplicated.

### Native Python timeout (instead of GNU `timeout`)

GNU `timeout` is not installed on stock macOS. Use Python's native mechanism:

```python
proc = subprocess.Popen(cmd, ...)
try:
    stdout, _ = proc.communicate(timeout=timeout_sec)
    rc = proc.returncode
except subprocess.TimeoutExpired:
    proc.kill()
    proc.communicate()   # drain to avoid zombie
    rc = 124             # same code GNU timeout uses
```

`rc=124` is the conventional "timed out" exit code; the observer treats it as
a healthy timeout eligible for auto-rescue.

---

## 3. Anti-Shortcut SHA-256 Tamper-Locked Verification Gates

Autonomous agents may be tempted to weaken or remove evaluator scripts to
pass a wave without actually completing the work. The SHA-256 gate lock makes
this impossible.

### Mechanism

Before each wave attempt:
1. Compute `sha256(gate_file)` and store as `gate_before`.
2. Run the LLM worker.
3. After the worker exits, compute `sha256(gate_file)` again as `gate_after`.
4. If `gate_before != gate_after`:
   - Revert: `git checkout -- <gate_file>`
   - Set `rc = 99` (TAMPER) on this attempt.
   - Log a security alert.
   - Increment `attempts`; mark `FAILED` if exhausted.

`rc=99` is **never** rescued by the observer's healthy-timeout rescue logic.
Only `rc=124` (plain timeout, no tampering) is rescue-eligible.

### Why agents cannot circumvent this

- The gate file is reverted before marking the wave failed, so the next
  attempt sees the original gate.
- The supervisor runs as a separate non-LLM process; the agent cannot instruct
  the supervisor to skip the check.
- Even if an agent modifies the gate and also modifies the SHA-256 constant in
  the supervisor, the supervisor is itself outside the agent's writable scope
  (it is a daemon the operator owns, not a file the wave prompt touches).

---

## 4. Observer & Kicker Daemon

The observer is a second long-running daemon that monitors the supervisor's
active worker. All decisions are deterministic (non-LLM) except the 8-minute
lightweight LLM check-in.

### 90-second poll cycle

Every 90 seconds:

1. **6-bucket time profiler** — parse JSONL transcripts from the LLM session
   directory; attribute each tool call to one of six buckets by tool name and
   command content; write `TIME_BREAKDOWN_LIVE.md`.

2. **Mtime check** — compute `time.time() - transcript.stat().st_mtime`.

3. **Hung child killer** (`≥ 240 s idle`) — list all descendant PIDs of the
   worker process; kill only those matching the safe-to-kill list:
   - **Safe to kill**: `curl `, `wget `, `port-forward`, `nc ` (network waits)
   - **Never kill**: `go test`, `go build`, `pytest`, `cargo build`,
     `docker build`, `gh run watch`, `gh pr checks`, `make `, `git `

4. **Freeze kicker** (`≥ 420 s idle`, no legitimate long command active`) —
   only permitted after the **180 s launch grace window** AND after passing the
   **stale-transcript fence** (`is_stale_transcript_for_worker()` checks both
   `jsonl_mtime >= worker_start_epoch - 10s` and `jsonl_wave_id == expected_wave_id`,
   scanning the first **40** header lines so CLI metadata lines never hide the
   `# WAVE <id>:` marker). Writes `OBSERVER_CHECKPOINT_<WAVE_ID>.md` before
   terminating so the retry skips completed work.

5. **Pre-timeout checkpoint** (`≥ 85%` of `WAVE_TIMEOUT_SEC`) — forces a fresh
   observer checkpoint once per wave attempt prior to an `rc=124` slice timeout.

6. **Chunked execution & recursive artifact gates** — workers chunk large batch
   loops into `<= 8–10` items (`<= 300 s` per shell command) with incremental
   JSON persistence, and `count_artifacts_recursive()` uses `rglob("*")` so
   categorized subdirectories are counted accurately.

7. **Zero-LLM spin-loop circuit breaker (`v1.2.0`)** — every 90 s tick checks
   `detect_deterministic_spin_loop()` for `>= 4` identical consecutive
   `(tool_name, canonical_json_input)` calls and kicks immediately at $0 LLM cost.

8. **Decision Parking Lot, Atomic Fact Memory, Metric Ratchet & Cross-Model Gate (`v1.2.0`)** —
   SQLite adds `decisions` (non-blocking 3 AM escalation queue exported to
   `DECISION_PARKING_LOT.md` and surfaced by `preinvocation_hook.py`) and `facts`
   (WAL-safe shared memory via `--remember` / `--recall`). `MetricRatchet` stores
   monotonic best values under `meta.ratchet:<metric>` to reject regressions.
   Configuring `PROVIDERS_REVIEWER` enables an independent critic CLI requiring
   `VERDICT: PASS` before marking a wave `DONE`, and `--dashboard` renders a
   live ASCII summary.

### 8-minute lightweight LLM check-in

Every 8 minutes (and immediately on wave change, stall detection, or elapsed
> 35 min), run a small LLM model against the last 35 lines of the JSONL
transcript. The check-in must return exactly one of:

- `STATUS: HEALTHY` — proceeding normally
- `STATUS: SLOW_WAIT` — waiting on external I/O, not hung
- `STATUS: SPIN_LOOP` — repeating the same tool call with no progress
- `STATUS: STUCK` — clear error repeated without resolution attempt

`SPIN_LOOP` triggers an immediate kick. The check-in model is the cheapest
available (fast/cheap tier: `claude-haiku-*`), with a fallback secondary
provider.

### Healthy timeout auto-rescue (`rc=124`)

```
rc=124 received
  └─ get_rescue_count(wave_id) from meta table
      ├─ count < 2: increment, set status=RETRY, inject checkpoint hint
      └─ count ≥ 2: leave status=FAILED (no more rescues)
```

The retry prompt prepends:
```
## CONTINUATION AFTER TIMEOUT — READ CHECKPOINT FIRST
Read OBSERVER_CHECKPOINT_<WAVE_ID>.md immediately. Skip all completed work.
Continue from EXACT_NEXT_ACTION.
```

### Mutual daemon resurrection

If the observer poll detects that the supervisor process is no longer alive
while waves remain, it calls `ensure_daemons.sh` to restart the supervisor.
Conversely, the `launchd`/`systemd` timer restarts the observer if it crashes.
This mutual resurrection ensures neither daemon can fail silently.

---

## 5. 30-Minute Read-Only Frontier Optimizer & Shared Fast Context Cache

### Why this exists

Empirically, **82.5% of overnight wall time** is LLM reasoning and repetitive
codebase exploration. On every retry or new wave, the agent spends 5–15 minutes
re-deriving the same file paths, function signatures, gotchas, and recipes it
derived in previous waves — because they were not persisted anywhere the next
session could read efficiently.

The Shared Fast Context Cache (`SHARED_FAST_CONTEXT_CACHE.md`) is a
continuously-enriched markdown file that the optimizer writes and each wave
reads at the start. It contains:
- Verified code paths and file locations (so agents don't grep again)
- Validated recipes for common operations (with exact commands)
- Known gotchas and failure modes (with resolutions)
- Completed-work summaries (so retries skip already-done items)
- Current status of in-flight or recently-finished waves

### 30-minute optimizer protocol

1. **Spawn non-blocking** — `subprocess.Popen(...)`, single-flight (only one
   optimizer runs at a time; if the previous one is still running, skip).
2. **Strictly read-only** — optimizer NEVER commits, pushes, deploys, or
   touches any locked gate file. It only writes to the scratch/log directory
   and appends non-weakening hints to `PENDING` rows in the SQLite database.
3. **Timeout capped** — 8 minutes maximum per optimizer run.
4. **Mtime-verified fallback** — if the optimizer's first provider does not
   advance the optimizer log file's mtime, switch to the secondary provider
   automatically.
5. **Output** — appends a timestamped section to `OPTIMIZER_LOG.md` summarizing
   top time sinks, optimizations applied, updated ETA, and risks.

### Why 4.1× speedup in practice

After adding the cache and the optimizer:
- Avg wave time dropped from 93.2 min (three failed retries spending time on
  re-exploration) to 22.9 min (first-attempt success reading cached facts).
- The fastest wave completed in 11.8 min, processing items at ~5 s/item.
- Retry waste effectively dropped to zero for subsequent waves once the cache
  was warm.

---

## 6. OS-Level Compaction-Proof Persistence

Context compaction inside a chat session clears in-memory state. This system
is designed so **no information necessary for correct operation ever lives only
in chat context**. Every fact, status, and decision is written to disk.

### `launchd` (macOS) — 300-second interval

```xml
<key>StartInterval</key>
<integer>300</integer>
<key>ProgramArguments</key>
<array>
    <string>/bin/bash</string>
    <string>/path/to/ensure_daemons.sh</string>
</array>
```

The plist is loaded once (`launchctl load`) and runs every 5 minutes
independently of any terminal session or chat context.

### `systemd` (Linux) — 300-second interval timer

A `.timer` unit with `OnActiveSec=300` paired with a `.service` unit. Both are
installed as user units (`systemctl --user enable`) so they do not require root.

### `PreInvocation` / `SessionStart` hook

The hook (`preinvocation_hook.py`) is registered with the agent CLI's hook
system. On every session start or first invocation (invocation_num == 0), it:
1. Reads the SQLite wave queue for current progress.
2. Finds supervisor and observer daemon PIDs via `ps`.
3. Injects a compact status block into the session as a system message.

This ensures that even after context compaction, the next session immediately
knows: how many waves are done, which daemon PIDs are alive, where the SOP and
telemetry files live, and what the next pending wave is — without any human
intervention.

---

## 7. Independent Read-Only Adversarial Critic Wave

The final wave (or a scheduled post-run wave) runs an independent agent that
has **no write access** to any repository or state machine. Its sole job is
to verify that all previous waves actually did what they claimed.

### What the critic checks

1. **Gate hash integrity** — re-compute SHA-256 of every locked gate file and
   compare to the pre-run hash stored in `meta` table. Any mismatch is a
   critical finding.

2. **Evidence completeness** — for each wave marked DONE, check that its
   handoff file (`HANDOFF_<WAVE_ID>.md`) exists, is non-empty, and references
   actual artifact IDs/paths that are present on disk.

3. **Fake-green detection** — look for patterns indicating the agent bypassed
   quality checks rather than satisfying them:
   - Handoff file contains placeholder text ("see above", "TBD", "N/A") where
     concrete evidence (IDs, hashes, file sizes) is expected.
   - Artifact count in handoff does not match actual files on disk.
   - Gate scripts were disabled or threshold constants changed.

4. **Templatized output detection** — flag handoff files where every field
   is populated with suspiciously uniform values (e.g., all durations are
   exactly "2m 00s", all counts are "10").

### Output

The critic writes a report (`ADVERSARIAL_CRITIC_REPORT.md`) with a clear PASS
or FAIL verdict and, on FAIL, exact findings with file paths and evidence.
This report is included in the morning executive summary.

---

## 8. Lessons Learned from Live Overnight Production

These are real failure modes encountered and resolved during production use.

### macOS: GNU `timeout` not available

Stock macOS does not ship GNU coreutils. Any script using `timeout <N> cmd`
fails with "command not found." **Fix:** use `proc.communicate(timeout=N)` in
Python with a try/except for `subprocess.TimeoutExpired`, setting `rc=124`.

### `rc=129` — SIGHUP from PTY teardown

When the controlling terminal closes, the kernel delivers SIGHUP (signal 1) to
the foreground process group. `rc=129` = 128 + signal 1. Without `SIG_IGN` and
`start_new_session=True`, every terminal disconnect kills the entire daemon
tree. After adding both, PTY teardown is completely transparent to daemons.

### `rc=124` — healthy timeout truncation (not a failure)

A wave that times out has simply run out of wall-clock budget; it may have
completed 80% of its work. Without auto-rescue, it is marked FAILED and the
next wave starts, losing all partial progress. With auto-rescue (max 2×) and
checkpoint injection, the continuation wave reads the checkpoint, skips
completed work, and often finishes within 5–10 minutes.

### Silent CLI hang — process alive but log/artifact mtime frozen

Some LLM CLI tools can enter a state where the process is alive (appears in
`ps`) but stops writing to its output file. This looks like a very slow wave
but is actually a deadlock or network read-block. **Detection:** compare
`time.time() - logfile.stat().st_mtime`. If frozen > `mtime_stall_sec`,
classify as `stall` and switch provider. **Never** rely on process liveness
alone to determine whether work is progressing.

### Spin-loops — repeated identical tool calls with no progress

An agent that gets confused (e.g., by an ambiguous error message) may enter a
loop of calling the same tool repeatedly with identical arguments. The 8-minute
observer check-in detects this pattern by examining the JSONL transcript tail
for repeated tool-use entries with identical `input` dicts. Detection triggers
an immediate kick; the checkpoint written before the kick tells the next
invocation to skip the stuck step entirely.

### Provider session caps — 5-hour / rolling plan limits

Many LLM CLI tools enforce session quotas (e.g., plan limits that reset at a
fixed clock time, or rolling-window token budgets). **Pattern:** the CLI exits
with output containing "session limit," "usage limit," or "plan limit," plus a
reset time in the output. **Resolution:**
1. Parse the reset time from CLI output.
2. Record it in the SQLite `meta` table.
3. Switch to the secondary provider immediately.
4. Poll `time.now() >= reset_time` before switching back to primary.
5. Do **not** count this as a failed attempt — re-run the same wave on the
   secondary provider without incrementing `attempts`.
