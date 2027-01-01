#!/usr/bin/env bash
# ensure_daemons.sh — Idempotent self-heal: start supervisor and observer if missing.
# Safe to call repeatedly; exits 0 cleanly when all waves are already done.
#
# Usage: bash ensure_daemons.sh
# Install as a launchd/systemd timer (see templates/) for automatic 5-min self-heal.
set -euo pipefail

WORK_DIR="${AUTONOMOUS_LOOP_WORK_DIR:-${HOME}/.autonomous-loop}"
DB="${WORK_DIR}/queue.db"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUP="${SCRIPT_DIR}/supervisor.py"
OBS="${SCRIPT_DIR}/observer_kicker.py"
LOG_DIR="${WORK_DIR}/logs"
PY="${AUTONOMOUS_LOOP_PYTHON:-python3}"
TS="$(date '+%Y-%m-%d %H:%M:%S %Z')"

mkdir -p "${LOG_DIR}"

# ─── Check if any waves remain ──────────────────────────────────────────────
if [[ ! -f "${DB}" ]]; then
    echo "[${TS}] DB not found: ${DB} — nothing to do (run supervisor.py --init-only first)"
    exit 0
fi

REM="$("${PY}" -c "
import sqlite3, sys
try:
    c = sqlite3.connect(sys.argv[1])
    print(c.execute(\"SELECT COUNT(*) FROM waves WHERE status IN ('PENDING','RETRY','PAUSED_GATE','RUNNING')\").fetchone()[0])
except Exception as e:
    print(0)
" "${DB}" 2>/dev/null || echo 0)"

if [[ "${REM}" == "0" ]]; then
    echo "[${TS}] ALL_WAVES_DONE (0 remaining) — no action needed"
    exit 0
fi

# ─── Detect sleep inhibitor ──────────────────────────────────────────────────
if command -v caffeinate &>/dev/null; then
    # macOS: prevent idle/disk/display/system sleep for the lifetime of the child
    SLEEP_INHIBIT="caffeinate -dims"
elif command -v systemd-inhibit &>/dev/null; then
    # Linux with systemd: hold inhibitor lock
    SLEEP_INHIBIT="systemd-inhibit --what=sleep:handle-lid-switch --who=autonomous-wave-loop --why=Running autonomous agent waves --mode=block"
else
    # Fallback: nohup prevents SIGHUP; no sleep inhibition
    SLEEP_INHIBIT=""
fi

# ─── Check if daemon is alive ────────────────────────────────────────────────
sup_alive() {
    ps -eo command 2>/dev/null | grep -F "supervisor.py" | grep -v grep | grep -qi python
}

obs_alive() {
    ps -eo command 2>/dev/null | grep -F "observer_kicker.py" | grep -v grep | grep -qi python
}

# ─── Start missing daemons ───────────────────────────────────────────────────
ACTION=""

if ! sup_alive; then
    if [[ -n "${SLEEP_INHIBIT}" ]]; then
        # shellcheck disable=SC2086
        nohup ${SLEEP_INHIBIT} "${PY}" "${SUP}" \
            >> "${LOG_DIR}/supervisor_stdout.log" 2>&1 < /dev/null &
    else
        nohup "${PY}" "${SUP}" \
            >> "${LOG_DIR}/supervisor_stdout.log" 2>&1 < /dev/null &
    fi
    ACTION="${ACTION} STARTED_SUP(pid=$!)"
fi

if ! obs_alive; then
    if [[ -n "${SLEEP_INHIBIT}" ]]; then
        # shellcheck disable=SC2086
        nohup ${SLEEP_INHIBIT} "${PY}" "${OBS}" \
            >> "${LOG_DIR}/observer_stdout.log" 2>&1 < /dev/null &
    else
        nohup "${PY}" "${OBS}" \
            >> "${LOG_DIR}/observer_stdout.log" 2>&1 < /dev/null &
    fi
    ACTION="${ACTION} STARTED_OBS(pid=$!)"
fi

if [[ -z "${ACTION}" ]]; then
    ACTION="BOTH_ALIVE"
fi

# ─── Print status ────────────────────────────────────────────────────────────
CUR="$("${PY}" -c "
import sqlite3, sys
try:
    c = sqlite3.connect(sys.argv[1])
    r = c.execute(\"SELECT wave_id, status, attempts FROM waves WHERE status IN ('PENDING','RETRY') ORDER BY wave_order ASC, rowid ASC LIMIT 1\").fetchone()
    d = c.execute(\"SELECT COUNT(*) FROM waves WHERE status='DONE'\").fetchone()[0]
    t = c.execute(\"SELECT COUNT(*) FROM waves\").fetchone()[0]
    print(f'{d}/{t} done; next={r}')
except Exception as e:
    print(f'db error: {e}')
" "${DB}" 2>/dev/null || echo "db unavailable")"

echo "[${TS}] ${ACTION} | remaining=${REM} | ${CUR}"
