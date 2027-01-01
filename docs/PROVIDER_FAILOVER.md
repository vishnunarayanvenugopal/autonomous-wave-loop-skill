# Provider Failover Reference

## Overview

The provider failover router handles automatic switching between LLM providers
when the current one becomes unavailable due to quota limits, rate limits,
outages, crashes, auth expiry, or silent hangs. All cooldown state is stored
in SQLite so it survives restarts and is shared between the supervisor and
observer daemons.

---

## Failure Classification Matrix

| Condition | Detected By | Classification | Action |
|:---|:---|:---|:---|
| Output contains "session limit" / "usage limit" / "plan limit" | output scan | `plan_limit` | Parse reset time, set cooldown until reset, switch to next provider in chain. Do NOT increment `attempts`. |
| Output contains "rate limit" / "too many requests" / HTTP 429 in output | output scan + exit code | `rate_limit` | Exponential backoff with jitter (base 60 s, max 900 s), switch provider. |
| Exit code 429, 500, 502, 503 or output contains "internal server error" / "bad gateway" | exit code + output scan | `outage` | Cooldown 300 s, switch provider. |
| CLI exits non-zero with no output / auth error / "unauthorized" | exit code + output | `crash` | Brief delay (30 s), switch provider, increment `attempts`. |
| Auth expiry detected in output ("token expired" / "unauthorized" / "auth") | output scan | `auth_expired` | Cooldown 600 s, switch provider. |
| Process alive but log/artifact mtime frozen > `mtime_stall_sec` | mtime monitor | `stall` | Kill process, classify as `stall`, switch provider. |
| All providers on cooldown | cooldown store query | `all_exhausted` | Sleep `min(all_cooldowns_remaining)`, then retry primary once cooldown expires. |
| Exit code 0 | — | `clean` | No failover needed. |
| Exit code 124 | — | `timeout` | Observer rescue logic applies (not provider failover). |
| Exit code 98 | — | `gate_fail` | No rescue, no failover. Mark FAILED immediately. |
| Exit code 99 | — | `tamper` | No rescue, no failover. Revert gate file. Mark FAILED. |

---

## Per-Role Provider Chains

Each role has its own ordered provider chain. The router always tries the
first non-cooldown provider in the chain. When a provider enters cooldown, the
next provider in the chain is tried. When the primary provider's cooldown
expires, it is automatically re-selected as the first choice.

### Recommended role assignments

| Role | Recommended tier | Rationale |
|:---|:---|:---|
| `worker` | Strong coding model | Main implementation work; quality matters most |
| `observer` | Fast/cheap model | 8-minute check-ins; speed matters over depth |
| `optimizer` | Frontier reasoning model | Diagnoses subtle time-waste patterns; depth matters |
| `critic` | Frontier reasoning model | Adversarial verification; must resist "looks fine" bias |

### Configuration example

```yaml
providers:
  worker:
    - id: primary
      cmd: ["claude", "--model", "claude-opus-4-8", "--dangerously-skip-permissions", "-p"]
      type: claude_cli
    - id: secondary
      cmd: ["opencode", "run", "-m", "some-provider/strong-model"]
      type: generic
  observer:
    - id: primary
      cmd: ["claude", "--model", "claude-haiku-4-5", "-p"]
      type: claude_cli
    - id: secondary
      cmd: ["opencode", "run", "-m", "some-provider/fast-model"]
      type: generic
  optimizer:
    - id: primary
      cmd: ["claude", "--model", "claude-opus-4-8", "--dangerously-skip-permissions", "-p"]
      type: claude_cli
    - id: secondary
      cmd: ["opencode", "run", "-m", "some-provider/frontier-model"]
      type: generic
  critic:
    - id: primary
      cmd: ["claude", "--model", "claude-opus-4-8", "--dangerously-skip-permissions", "-p"]
      type: claude_cli
```

---

## SQLite Cooldown Schema

```sql
-- Stored in meta table with compound key "cooldown:<provider_id>:<role>"
-- Value is ISO-8601 timestamp of when the cooldown expires

INSERT OR REPLACE INTO meta(key, value)
VALUES ('cooldown:primary:worker', '2025-01-01T08:30:00+05:30');
```

`select_provider(role, providers, store)` iterates the chain and returns the
first provider where `meta` has no matching cooldown key or the stored
timestamp is in the past.

---

## Exponential Backoff with Jitter

For rate-limit events:

```
delay = min(base * 2^attempt, max_delay) + random_jitter
```

Where:
- `base` = 60 seconds (configurable)
- `max_delay` = 900 seconds (configurable)
- `random_jitter` = `random.uniform(0, delay * 0.1)`

This prevents thundering-herd when multiple waves restart simultaneously after
a shared rate-limit window expires.

---

## Silent Hang (mtime-Stall) Detection

A process can appear alive in `ps` while producing no output. This happens
when the LLM CLI is blocked on a network read (e.g., waiting for a response
that never comes) or stuck in an internal loop without emitting tool calls.

Detection runs in a background thread or polling loop inside `run_with_failover`:

```python
while proc.poll() is None:
    age = time.time() - log_file.stat().st_mtime
    if age > mtime_stall_sec:
        proc.kill()
        return 124, "stall", "process alive but output frozen"
    time.sleep(10)
```

The returned `rc=124` with `engine="stall"` tells the caller to:
1. Classify the failure as `stall`.
2. Set cooldown on this provider.
3. Switch to the next provider in the chain.
4. Re-run the wave (same attempt count — stalls do not consume retry budget).

---

## Auto-Return to Primary Provider

When the primary provider enters cooldown, the router switches to secondary.
When the secondary provider is being used and the primary's cooldown expires,
the primary is automatically re-selected on the next provider selection call.

No explicit "switch back" action is needed — `select_provider` always
iterates the chain from the beginning, so once the cooldown timestamp is in
the past, the primary wins again.

---

## 5-Hour Plan Limit Handling (CLI-specific)

Some LLM CLIs enforce rolling session limits (e.g., "you have used your plan
for this session; resets at 8:30 AM"). The exact reset time is often printed
in the CLI output.

### Reset time parsing

```python
import re, datetime

def parse_reset_time(output: str) -> datetime.datetime | None:
    m = re.search(r"resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)", output, re.I)
    if not m:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
    minute = int(m.group(2) or 0)
    now = datetime.datetime.now().astimezone()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return target + datetime.timedelta(minutes=2)   # 2 min safety margin
```

### Handling rule

1. Detect "session limit" / "usage limit" / "plan limit" in output.
2. Parse reset time (fall back to `now + 90 min` if unparseable).
3. Store in meta: `key="cooldown:primary:worker", value=<reset_iso>`.
4. **Do not increment `attempts`** — the wave was not attempted; the quota
   was simply hit before meaningful work started.
5. Re-run the wave immediately on the secondary provider.
6. On the next supervisor loop iteration after `now >= reset_time`, primary
   is selected again automatically.

---

## Failover Event Log Format

All failover events are appended to `PROVIDER_EVENTS.log`:

```
[2025-01-01 02:30:00] FAILOVER wave=W3 role=worker from=primary to=secondary reason=plan_limit reset_at=2025-01-01T08:32:00+05:30
[2025-01-01 03:15:00] FAILOVER wave=W4 role=worker from=primary to=secondary reason=rate_limit cooldown=120s
[2025-01-01 04:00:00] RETURN   wave=W5 role=worker from=secondary to=primary reason=cooldown_expired
```

This log is read by the optimizer and included in the morning summary.

---

## All-Providers-Exhausted Backoff

When `select_provider` finds all providers on cooldown:

1. Query all active cooldowns for this role.
2. Find the minimum `cooldown_remaining` across all providers.
3. Sleep `min(remaining, 300)` seconds.
4. Retry `select_provider`.

This prevents a busy-wait loop while still recovering as quickly as possible.
The observer's 90-second poll will trigger a check-in and log the situation.
