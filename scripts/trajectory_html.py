#!/usr/bin/env python3
"""Interactive Execution Tree & Timeline Graph exporter — stdlib only.

Renders Wave -> Attempt -> Agent/Model -> Tool Calls -> Gate Checks ->
Pass/Fail/Retry/Rollback branches over time as a clickable SVG/HTML tree
with latency, error badges, and peak RAM.

Usage:
    python3 trajectory_html.py --db queue.db --trajectory-html out.html
    python3 trajectory_html.py --db queue.db --wave W1 --trajectory-html out.html
"""
from __future__ import annotations

import argparse
import html as html_mod
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


# ─── Data Models ───────────────────────────────────────────────────────────

@dataclass
class TrajectoryEvent:
    event_id: int
    wave_id: str
    event_type: str  # tool_call, gate_check, attempt_start, attempt_end, error, retry, rollback
    tool_name: str
    latency_sec: float
    error: int
    retry: int
    rollback: int
    tokens: int
    cost_usd: float
    peak_ram_mb: float
    detail: str
    created_at: str


@dataclass
class WaveRecord:
    wave_id: str
    title: str
    status: str
    attempts: int
    last_engine: str
    last_exit: Optional[int]
    last_note: str
    updated_at: str
    wave_order: int
    role: str = ""
    events: list[TrajectoryEvent] = field(default_factory=list)
    duration_min: float = 0.0
    gate_checks: list[dict] = field(default_factory=list)


# ─── Data Extraction ──────────────────────────────────────────────────────

def _parse_duration(note: str) -> float:
    """Extract duration in minutes from last_note like '... (12.5m)'."""
    m = re.search(r'\((\d+(?:\.\d+)?)m\)\s*$', note)
    if m:
        return float(m.group(1))
    return 0.0


def _parse_gate_checks(note: str) -> list[dict]:
    """Parse [PASS] / [FAIL] gate check lines from last_note."""
    checks = []
    for line in note.split('\n'):
        line = line.strip()
        gm = re.match(
            r'\[(?P<status>PASS|FAIL)\]\s+(?P<id>[^:]+):\s*(?P<desc>.*)', line
        )
        if gm:
            checks.append({
                'status': gm.group('status'),
                'id': gm.group('id').strip(),
                'desc': gm.group('desc').strip(),
            })
    return checks


def _status_color(status: str) -> str:
    s = status.upper()
    if s in ('DONE', 'PASS'):
        return 'pass'
    if s in ('FAILED', 'FAIL'):
        return 'fail'
    if s in ('RETRY', 'RUNNING'):
        return 'retry'
    if s in ('SUPERSEDED', 'ROLLBACK'):
        return 'rollback'
    return 'pending'


def load_waves(db_path: str, wave_filter: Optional[str] = None) -> list[WaveRecord]:
    """Load wave records from SQLite database."""
    if not os.path.exists(db_path):
        print(f"Error: database not found: {db_path}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Detect columns available in the waves table
    cursor = conn.execute("PRAGMA table_info(waves)")
    columns = {row['name'] for row in cursor.fetchall()}

    # Only select columns that actually exist in the table
    desired_cols = ['wave_id', 'title', 'status', 'attempts', 'last_engine',
                    'last_exit', 'last_note', 'updated_at', 'wave_order']
    select_cols = [c for c in desired_cols if c in columns]
    # wave_id is required
    if 'wave_id' not in select_cols:
        select_cols.insert(0, 'wave_id')
    has_role = 'role' in columns
    if has_role:
        select_cols.insert(1, 'role')

    sql = f"SELECT {', '.join(select_cols)} FROM waves"
    params: list[str] = []
    if wave_filter:
        sql += " WHERE wave_id = ?"
        params.append(wave_filter)
    if 'wave_order' in columns:
        sql += " ORDER BY wave_order ASC, rowid ASC"
    else:
        sql += " ORDER BY rowid ASC"

    rows = conn.execute(sql, params).fetchall()
    waves: list[WaveRecord] = []
    for r in rows:
        row_keys = r.keys()
        w = WaveRecord(
            wave_id=r['wave_id'],
            title=r['title'] or '' if 'title' in row_keys else '',
            status=r['status'] or 'PENDING' if 'status' in row_keys else 'PENDING',
            attempts=r['attempts'] or 0 if 'attempts' in row_keys else 0,
            last_engine=r['last_engine'] or '' if 'last_engine' in row_keys else '',
            last_exit=r['last_exit'] if 'last_exit' in row_keys else None,
            last_note=r['last_note'] or '' if 'last_note' in row_keys else (r['note'] or '' if 'note' in row_keys else ''),
            updated_at=r['updated_at'] or '' if 'updated_at' in row_keys else '',
            wave_order=r['wave_order'] if 'wave_order' in row_keys else 99,
            role=r['role'] if has_role else '',
        )
        w.duration_min = _parse_duration(w.last_note)
        w.gate_checks = _parse_gate_checks(w.last_note)
        waves.append(w)

    # Load trajectory_events if the table exists
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()]

    if 'trajectory_events' in tables:
        evt_sql = "SELECT * FROM trajectory_events"
        evt_params: list[str] = []
        if wave_filter:
            evt_sql += " WHERE wave_id = ?"
            evt_params.append(wave_filter)
        evt_sql += " ORDER BY created_at ASC"

        evt_rows = conn.execute(evt_sql, evt_params).fetchall()
        events_by_wave: dict[str, list[TrajectoryEvent]] = {}
        for er in evt_rows:
            te = TrajectoryEvent(
                event_id=er['event_id'],
                wave_id=er['wave_id'],
                event_type=er['event_type'],
                tool_name=er['tool_name'] or '',
                latency_sec=er['latency_sec'] or 0.0,
                error=er['error'] or 0,
                retry=er['retry'] or 0,
                rollback=er['rollback'] or 0,
                tokens=er['tokens'] or 0,
                cost_usd=er['cost_usd'] or 0.0,
                peak_ram_mb=er['peak_ram_mb'] or 0.0,
                detail=er['detail'] or '',
                created_at=er['created_at'] or '',
            )
            events_by_wave.setdefault(te.wave_id, []).append(te)
        for w in waves:
            w.events = events_by_wave.get(w.wave_id, [])

    conn.close()
    return waves


# ─── HTML Generation ──────────────────────────────────────────────────────

def _esc(text: str) -> str:
    """HTML-escape text."""
    return html_mod.escape(str(text), quote=True)


def _truncate(text: str, maxlen: int = 80) -> str:
    text = text.replace('\n', ' ').strip()
    if len(text) > maxlen:
        return text[:maxlen - 3] + '...'
    return text


def _format_duration(minutes: float) -> str:
    if minutes <= 0:
        return ''
    if minutes < 1:
        return f'{minutes * 60:.0f}s'
    if minutes < 60:
        return f'{minutes:.1f}m'
    h = int(minutes // 60)
    m = minutes % 60
    return f'{h}h {m:.0f}m'


def _parse_timestamp(ts: str) -> Optional[datetime]:
    """Best-effort parse of ISO timestamps. Returns timezone-naive UTC."""
    if not ts:
        return None
    for fmt in (
        '%Y-%m-%dT%H:%M:%S.%f%z',
        '%Y-%m-%dT%H:%M:%S%z',
        '%Y-%m-%dT%H:%M:%S.%f',
        '%Y-%m-%dT%H:%M:%S',
    ):
        try:
            dt = datetime.strptime(ts, fmt)
            # Normalize to naive (strip tz) so all timestamps are comparable
            if dt.tzinfo is not None:
                dt = dt.replace(tzinfo=None)
            return dt
        except ValueError:
            continue
    return None


def _compute_timeline_stats(waves: list[WaveRecord]) -> dict:
    """Compute aggregate statistics for the timeline header."""
    total = len(waves)
    done = sum(1 for w in waves if w.status.upper() == 'DONE')
    failed = sum(1 for w in waves if w.status.upper() == 'FAILED')
    retry = sum(1 for w in waves if w.status.upper() in ('RETRY', 'RUNNING'))
    superseded = sum(1 for w in waves if w.status.upper() == 'SUPERSEDED')
    pending = sum(1 for w in waves if w.status.upper() == 'PENDING')
    total_dur = sum(w.duration_min for w in waves)
    total_attempts = sum(w.attempts for w in waves)
    total_gates_passed = sum(len([g for g in w.gate_checks if g['status'] == 'PASS']) for w in waves)
    total_gates_failed = sum(len([g for g in w.gate_checks if g['status'] == 'FAIL']) for w in waves)

    timestamps = [_parse_timestamp(w.updated_at) for w in waves]
    valid_ts = [t for t in timestamps if t is not None]
    earliest = min(valid_ts).isoformat() if valid_ts else ''
    latest = max(valid_ts).isoformat() if valid_ts else ''

    engines = {}
    for w in waves:
        if w.last_engine:
            engines[w.last_engine] = engines.get(w.last_engine, 0) + 1

    return {
        'total': total,
        'done': done,
        'failed': failed,
        'retry': retry,
        'superseded': superseded,
        'pending': pending,
        'total_duration_min': total_dur,
        'total_attempts': total_attempts,
        'total_gates_passed': total_gates_passed,
        'total_gates_failed': total_gates_failed,
        'earliest': earliest,
        'latest': latest,
        'engines': engines,
    }


def _build_wave_json(waves: list[WaveRecord]) -> str:
    """Serialize waves to JSON for the JavaScript runtime."""
    data = []
    for w in waves:
        wave_data: dict[str, Any] = {
            'id': w.wave_id,
            'title': w.title,
            'status': w.status,
            'statusClass': _status_color(w.status),
            'attempts': w.attempts,
            'engine': w.last_engine,
            'exit': w.last_exit,
            'note': w.last_note,
            'updatedAt': w.updated_at,
            'order': w.wave_order,
            'role': w.role,
            'durationMin': w.duration_min,
            'durationFmt': _format_duration(w.duration_min),
            'gateChecks': w.gate_checks,
            'events': [],
        }
        for e in w.events:
            wave_data['events'].append({
                'id': e.event_id,
                'type': e.event_type,
                'toolName': e.tool_name,
                'latencySec': e.latency_sec,
                'error': e.error,
                'retry': e.retry,
                'rollback': e.rollback,
                'tokens': e.tokens,
                'costUsd': e.cost_usd,
                'peakRamMb': e.peak_ram_mb,
                'detail': e.detail,
                'createdAt': e.created_at,
            })
        data.append(wave_data)
    return json.dumps(data, indent=2, default=str)


def generate_html(waves: list[WaveRecord], title: str = 'Execution Trajectory') -> str:
    """Generate a fully self-contained HTML document."""
    stats = _compute_timeline_stats(waves)
    wave_json = _build_wave_json(waves)

    # Timeline bar data — position each wave proportionally
    valid_ts = []
    for w in waves:
        t = _parse_timestamp(w.updated_at)
        if t is not None:
            valid_ts.append((w.wave_id, t))
    valid_ts.sort(key=lambda x: x[1])

    if len(valid_ts) >= 2:
        t0 = valid_ts[0][1].timestamp()
        t1 = valid_ts[-1][1].timestamp()
        span = t1 - t0 if t1 != t0 else 1
    else:
        t0, span = 0, 1

    timeline_marks = []
    for wid, ts in valid_ts:
        pct = ((ts.timestamp() - t0) / span) * 100
        wave_rec = next((w for w in waves if w.wave_id == wid), None)
        sc = _status_color(wave_rec.status) if wave_rec else 'pending'
        timeline_marks.append({
            'id': wid,
            'pct': round(pct, 2),
            'ts': ts.strftime('%H:%M'),
            'statusClass': sc,
        })

    timeline_json = json.dumps(timeline_marks)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_esc(title)}</title>
<style>
/* ─── Reset & Base ─── */
*, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
html {{ font-size: 14px; }}
body {{
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto,
               'Helvetica Neue', Arial, sans-serif;
  background: #0d1117;
  color: #c9d1d9;
  line-height: 1.6;
  min-height: 100vh;
}}

/* ─── Layout ─── */
.container {{
  max-width: 1400px;
  margin: 0 auto;
  padding: 24px 32px;
}}

/* ─── Header ─── */
.header {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 20px 28px;
  background: linear-gradient(135deg, #161b22 0%, #1c2333 100%);
  border: 1px solid #30363d;
  border-radius: 12px;
  margin-bottom: 24px;
  box-shadow: 0 4px 24px rgba(0,0,0,0.3);
}}
.header h1 {{
  font-size: 1.5rem;
  font-weight: 600;
  color: #e6edf3;
  letter-spacing: -0.02em;
}}
.header .subtitle {{
  font-size: 0.85rem;
  color: #7d8590;
  margin-top: 2px;
}}

/* ─── Stats Bar ─── */
.stats-bar {{
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 24px;
}}
.stat-card {{
  flex: 1;
  min-width: 140px;
  padding: 16px 20px;
  background: #161b22;
  border: 1px solid #30363d;
  border-radius: 10px;
  box-shadow: 0 2px 8px rgba(0,0,0,0.2);
  transition: transform 0.15s ease, box-shadow 0.15s ease;
}}
.stat-card:hover {{
  transform: translateY(-2px);
  box-shadow: 0 4px 16px rgba(0,0,0,0.35);
}}
.stat-card .label {{
  font-size: 0.75rem;
  color: #7d8590;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  margin-bottom: 4px;
}}
.stat-card .value {{
  font-size: 1.5rem;
  font-weight: 700;
  color: #e6edf3;
}}
.stat-card .value.pass {{ color: #3fb950; }}
.stat-card .value.fail {{ color: #f85149; }}
.stat-card .value.retry {{ color: #d29922; }}
.stat-card .value.rollback {{ color: #8b949e; }}

/* ─── Timeline ─── */
.timeline-section {{
  background: #161b22;
  border: 1px solid #30363d;
  border-radius: 10px;
  padding: 20px 24px;
  margin-bottom: 24px;
  box-shadow: 0 2px 8px rgba(0,0,0,0.2);
}}
.timeline-section h2 {{
  font-size: 0.9rem;
  color: #7d8590;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  margin-bottom: 16px;
}}
.timeline-track {{
  position: relative;
  height: 48px;
  background: #21262d;
  border-radius: 8px;
  overflow: visible;
  margin-bottom: 8px;
}}
.timeline-rail {{
  position: absolute;
  top: 50%;
  left: 16px;
  right: 16px;
  height: 3px;
  background: #30363d;
  transform: translateY(-50%);
  border-radius: 2px;
}}
.timeline-dot {{
  position: absolute;
  top: 50%;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  transform: translate(-50%, -50%);
  cursor: pointer;
  transition: transform 0.15s ease, box-shadow 0.15s ease;
  z-index: 2;
  border: 2px solid #0d1117;
}}
.timeline-dot:hover {{
  transform: translate(-50%, -50%) scale(1.5);
  box-shadow: 0 0 12px currentColor;
  z-index: 10;
}}
.timeline-dot.pass {{ background: #3fb950; color: #3fb950; }}
.timeline-dot.fail {{ background: #f85149; color: #f85149; }}
.timeline-dot.retry {{ background: #d29922; color: #d29922; }}
.timeline-dot.rollback {{ background: #8b949e; color: #8b949e; }}
.timeline-dot.pending {{ background: #484f58; color: #484f58; }}
.timeline-tooltip {{
  display: none;
  position: absolute;
  bottom: calc(100% + 8px);
  left: 50%;
  transform: translateX(-50%);
  background: #1c2333;
  border: 1px solid #30363d;
  border-radius: 6px;
  padding: 6px 10px;
  font-size: 0.75rem;
  color: #e6edf3;
  white-space: nowrap;
  z-index: 100;
  box-shadow: 0 4px 12px rgba(0,0,0,0.4);
  pointer-events: none;
}}
.timeline-dot:hover .timeline-tooltip {{ display: block; }}
.timeline-labels {{
  display: flex;
  justify-content: space-between;
  font-size: 0.7rem;
  color: #7d8590;
  padding: 0 16px;
}}

/* ─── Tree Container ─── */
.tree-section {{
  background: #161b22;
  border: 1px solid #30363d;
  border-radius: 10px;
  padding: 20px 24px;
  box-shadow: 0 2px 8px rgba(0,0,0,0.2);
}}
.tree-section h2 {{
  font-size: 0.9rem;
  color: #7d8590;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  margin-bottom: 16px;
}}
.tree-controls {{
  display: flex;
  gap: 8px;
  margin-bottom: 16px;
}}
.tree-controls button {{
  padding: 6px 14px;
  border: 1px solid #30363d;
  border-radius: 6px;
  background: #21262d;
  color: #c9d1d9;
  font-size: 0.8rem;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}}
.tree-controls button:hover {{
  background: #30363d;
  border-color: #484f58;
}}
.tree-controls .filter-btn.active {{
  border-color: #58a6ff;
  background: #1f3a5f;
  color: #58a6ff;
}}

/* ─── Wave Node ─── */
.wave-node {{
  margin-bottom: 4px;
}}
.wave-header {{
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px 16px;
  background: #21262d;
  border: 1px solid #30363d;
  border-radius: 8px;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
  user-select: none;
}}
.wave-header:hover {{
  background: #272c35;
  border-color: #484f58;
}}
.wave-header .toggle {{
  width: 20px;
  height: 20px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 0.7rem;
  color: #7d8590;
  transition: transform 0.2s ease;
  flex-shrink: 0;
}}
.wave-header .toggle.open {{
  transform: rotate(90deg);
}}
.wave-header .wave-id {{
  font-weight: 700;
  font-size: 0.95rem;
  color: #e6edf3;
  min-width: 70px;
}}
.wave-header .wave-title {{
  flex: 1;
  font-size: 0.85rem;
  color: #c9d1d9;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.badge {{
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 20px;
  font-size: 0.7rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  flex-shrink: 0;
}}
.badge.pass {{ background: rgba(63,185,80,0.15); color: #3fb950; }}
.badge.fail {{ background: rgba(248,81,73,0.15); color: #f85149; }}
.badge.retry {{ background: rgba(210,153,34,0.15); color: #d29922; }}
.badge.rollback {{ background: rgba(139,148,158,0.15); color: #8b949e; }}
.badge.pending {{ background: rgba(72,79,88,0.15); color: #484f58; }}
.badge.engine {{
  background: rgba(88,166,255,0.1);
  color: #58a6ff;
  font-weight: 400;
  text-transform: none;
  max-width: 200px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}}
.badge.duration {{
  background: rgba(188,143,243,0.12);
  color: #bc8ff3;
  font-weight: 500;
}}
.badge.attempts {{
  background: rgba(210,153,34,0.1);
  color: #d29922;
  font-weight: 500;
}}
.badge.ram {{
  background: rgba(63,185,80,0.1);
  color: #3fb950;
  font-weight: 400;
}}

/* ─── Wave Body (collapsible) ─── */
.wave-body {{
  overflow: hidden;
  max-height: 0;
  transition: max-height 0.35s cubic-bezier(0.4, 0, 0.2, 1),
              opacity 0.25s ease;
  opacity: 0;
  margin-left: 30px;
  border-left: 2px solid #30363d;
  padding-left: 16px;
}}
.wave-body.open {{
  max-height: 4000px;
  opacity: 1;
}}

/* ─── Sub-nodes ─── */
.sub-node {{
  margin: 6px 0;
  padding: 10px 14px;
  background: #1c2128;
  border: 1px solid #272c35;
  border-radius: 6px;
  font-size: 0.82rem;
  transition: border-color 0.15s ease;
}}
.sub-node:hover {{
  border-color: #484f58;
}}
.sub-node .node-label {{
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}}
.sub-node .node-type {{
  font-weight: 600;
  color: #7d8590;
  text-transform: uppercase;
  font-size: 0.7rem;
  letter-spacing: 0.04em;
}}
.sub-node .node-name {{
  color: #e6edf3;
  font-weight: 500;
}}
.sub-node .node-detail {{
  color: #8b949e;
  font-size: 0.78rem;
  margin-top: 4px;
  word-break: break-word;
}}

/* Gate checks */
.gate-check {{
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 12px;
  margin: 4px 0;
  background: #1c2128;
  border: 1px solid #272c35;
  border-radius: 6px;
  font-size: 0.8rem;
}}
.gate-check .gate-icon {{
  flex-shrink: 0;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 0.65rem;
  font-weight: 700;
  margin-top: 1px;
}}
.gate-check .gate-icon.pass {{ background: rgba(63,185,80,0.2); color: #3fb950; }}
.gate-check .gate-icon.fail {{ background: rgba(248,81,73,0.2); color: #f85149; }}
.gate-check .gate-id {{
  font-weight: 600;
  color: #c9d1d9;
  min-width: 100px;
}}
.gate-check .gate-desc {{
  color: #8b949e;
  flex: 1;
  word-break: break-word;
}}

/* Note block */
.note-block {{
  margin: 8px 0;
  padding: 10px 14px;
  background: #1c2128;
  border: 1px solid #272c35;
  border-left: 3px solid #484f58;
  border-radius: 4px;
  font-size: 0.78rem;
  color: #8b949e;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 120px;
  overflow-y: auto;
  font-family: 'SF Mono', SFMono-Regular, Consolas, 'Liberation Mono', Menlo, monospace;
  line-height: 1.5;
}}
.note-block.error {{
  border-left-color: #f85149;
}}

/* Attempt info */
.attempt-info {{
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 8px 14px;
  margin: 6px 0;
  background: rgba(88,166,255,0.05);
  border: 1px solid #272c35;
  border-radius: 6px;
  font-size: 0.8rem;
  color: #7d8590;
}}
.attempt-info .att-label {{
  font-weight: 600;
  color: #c9d1d9;
}}

/* ─── Footer ─── */
.footer {{
  text-align: center;
  padding: 24px 0;
  color: #484f58;
  font-size: 0.75rem;
}}

/* ─── Scrollbar ─── */
::-webkit-scrollbar {{ width: 6px; height: 6px; }}
::-webkit-scrollbar-track {{ background: transparent; }}
::-webkit-scrollbar-thumb {{ background: #30363d; border-radius: 3px; }}
::-webkit-scrollbar-thumb:hover {{ background: #484f58; }}

/* ─── Search ─── */
.search-box {{
  flex: 1;
  max-width: 300px;
  padding: 6px 12px;
  border: 1px solid #30363d;
  border-radius: 6px;
  background: #0d1117;
  color: #c9d1d9;
  font-size: 0.82rem;
  outline: none;
  transition: border-color 0.15s ease;
}}
.search-box:focus {{
  border-color: #58a6ff;
}}
.search-box::placeholder {{
  color: #484f58;
}}
.wave-node.hidden {{ display: none; }}
.wave-node.highlight > .wave-header {{
  border-color: #58a6ff;
  box-shadow: 0 0 8px rgba(88,166,255,0.2);
}}
</style>
</head>
<body>
<div class="container">

  <!-- Header -->
  <div class="header">
    <div>
      <h1>{_esc(title)}</h1>
      <div class="subtitle">
        {_esc(stats['earliest'][:19] if stats['earliest'] else '?')}
        &mdash;
        {_esc(stats['latest'][:19] if stats['latest'] else '?')}
      </div>
    </div>
    <div style="text-align:right">
      <div style="font-size:0.85rem;color:#e6edf3;font-weight:600">{stats['total']} Waves</div>
      <div style="font-size:0.75rem;color:#7d8590">{stats['total_attempts']} total attempts</div>
    </div>
  </div>

  <!-- Stats Bar -->
  <div class="stats-bar">
    <div class="stat-card">
      <div class="label">Passed</div>
      <div class="value pass">{stats['done']}</div>
    </div>
    <div class="stat-card">
      <div class="label">Failed</div>
      <div class="value fail">{stats['failed']}</div>
    </div>
    <div class="stat-card">
      <div class="label">Retry / Running</div>
      <div class="value retry">{stats['retry']}</div>
    </div>
    <div class="stat-card">
      <div class="label">Superseded</div>
      <div class="value rollback">{stats['superseded']}</div>
    </div>
    <div class="stat-card">
      <div class="label">Pending</div>
      <div class="value" style="color:#484f58">{stats['pending']}</div>
    </div>
    <div class="stat-card">
      <div class="label">Total Duration</div>
      <div class="value" style="color:#bc8ff3">{_format_duration(stats['total_duration_min']) or 'N/A'}</div>
    </div>
    <div class="stat-card">
      <div class="label">Gate Checks</div>
      <div class="value pass">{stats['total_gates_passed']}<span style="color:#484f58;font-size:0.85rem"> / {stats['total_gates_passed'] + stats['total_gates_failed']}</span></div>
    </div>
  </div>

  <!-- Timeline -->
  <div class="timeline-section">
    <h2>Timeline</h2>
    <div class="timeline-track" id="timelineTrack">
      <div class="timeline-rail"></div>
    </div>
    <div class="timeline-labels" id="timelineLabels"></div>
  </div>

  <!-- Execution Tree -->
  <div class="tree-section">
    <h2>Execution Tree</h2>
    <div class="tree-controls">
      <input type="text" class="search-box" id="searchBox" placeholder="Search waves...">
      <button onclick="expandAll()">Expand All</button>
      <button onclick="collapseAll()">Collapse All</button>
      <button class="filter-btn" data-filter="all" onclick="filterWaves(this,'all')">All</button>
      <button class="filter-btn" data-filter="pass" onclick="filterWaves(this,'pass')">Pass</button>
      <button class="filter-btn" data-filter="fail" onclick="filterWaves(this,'fail')">Fail</button>
      <button class="filter-btn" data-filter="retry" onclick="filterWaves(this,'retry')">Retry</button>
      <button class="filter-btn" data-filter="pending" onclick="filterWaves(this,'pending')">Pending</button>
    </div>
    <div id="treeContainer"></div>
  </div>

  <div class="footer">
    Generated by trajectory_html.py &mdash; self-contained, no external dependencies
  </div>
</div>

<script>
// ─── Data ───
const WAVES = {wave_json};
const TIMELINE = {timeline_json};

// ─── Helpers ───
function esc(s) {{
  const el = document.createElement('span');
  el.textContent = s;
  return el.innerHTML;
}}

function truncate(s, n) {{
  s = (s || '').replace(/\\n/g, ' ').trim();
  return s.length > n ? s.slice(0, n - 3) + '...' : s;
}}

// ─── Timeline Rendering ───
function renderTimeline() {{
  const track = document.getElementById('timelineTrack');
  const labels = document.getElementById('timelineLabels');
  if (!TIMELINE.length) return;

  TIMELINE.forEach(function(m) {{
    const dot = document.createElement('div');
    dot.className = 'timeline-dot ' + m.statusClass;
    dot.style.left = 'calc(16px + ' + m.pct + '% * (100% - 32px) / 100)';
    // Compute left using calc
    dot.style.left = (16 + m.pct * (track.offsetWidth - 32) / 100) + 'px';

    const tip = document.createElement('div');
    tip.className = 'timeline-tooltip';
    tip.innerHTML = '<b>' + esc(m.id) + '</b> &middot; ' + esc(m.ts);
    dot.appendChild(tip);

    dot.addEventListener('click', function() {{
      scrollToWave(m.id);
    }});

    track.appendChild(dot);
  }});

  // Labels
  if (TIMELINE.length >= 2) {{
    labels.innerHTML =
      '<span>' + esc(TIMELINE[0].ts) + '</span>' +
      '<span>' + esc(TIMELINE[TIMELINE.length - 1].ts) + '</span>';
  }}
}}

// Reposition timeline dots on resize
function repositionDots() {{
  const track = document.getElementById('timelineTrack');
  const dots = track.querySelectorAll('.timeline-dot');
  dots.forEach(function(dot, i) {{
    if (TIMELINE[i]) {{
      dot.style.left = (16 + TIMELINE[i].pct * (track.offsetWidth - 32) / 100) + 'px';
    }}
  }});
}}

// ─── Tree Rendering ───
function renderTree() {{
  const container = document.getElementById('treeContainer');
  container.innerHTML = '';

  WAVES.forEach(function(w) {{
    const node = document.createElement('div');
    node.className = 'wave-node';
    node.dataset.waveId = w.id;
    node.dataset.status = w.statusClass;

    // Header
    const header = document.createElement('div');
    header.className = 'wave-header';
    header.innerHTML =
      '<div class="toggle">&#9654;</div>' +
      '<span class="wave-id">' + esc(w.id) + '</span>' +
      '<span class="wave-title">' + esc(truncate(w.title, 100)) + '</span>' +
      '<span class="badge ' + w.statusClass + '">' + esc(w.status) + '</span>' +
      (w.durationFmt ? '<span class="badge duration">' + esc(w.durationFmt) + '</span>' : '') +
      (w.attempts > 1 ? '<span class="badge attempts">' + w.attempts + ' attempts</span>' : '') +
      (w.engine ? '<span class="badge engine">' + esc(w.engine) + '</span>' : '');

    header.addEventListener('click', function() {{
      toggleWave(node);
    }});

    // Body
    const body = document.createElement('div');
    body.className = 'wave-body';

    // Attempt info
    if (w.engine || w.exit !== null) {{
      const att = document.createElement('div');
      att.className = 'attempt-info';
      att.innerHTML =
        '<span class="att-label">Engine:</span> ' + esc(w.engine || 'N/A') +
        ' &middot; <span class="att-label">Exit:</span> ' + (w.exit !== null ? w.exit : 'N/A') +
        ' &middot; <span class="att-label">Attempts:</span> ' + w.attempts +
        (w.role ? ' &middot; <span class="att-label">Role:</span> ' + esc(w.role) : '');
      body.appendChild(att);
    }}

    // Gate checks
    if (w.gateChecks && w.gateChecks.length > 0) {{
      const gateHeader = document.createElement('div');
      gateHeader.style.cssText = 'font-size:0.75rem;color:#7d8590;text-transform:uppercase;letter-spacing:0.04em;margin:8px 0 4px;font-weight:600';
      gateHeader.textContent = 'Gate Checks (' + w.gateChecks.length + ')';
      body.appendChild(gateHeader);

      w.gateChecks.forEach(function(g) {{
        const gc = document.createElement('div');
        gc.className = 'gate-check';
        const iconClass = g.status === 'PASS' ? 'pass' : 'fail';
        const iconChar = g.status === 'PASS' ? '&#10003;' : '&#10007;';
        gc.innerHTML =
          '<div class="gate-icon ' + iconClass + '">' + iconChar + '</div>' +
          '<span class="gate-id">' + esc(g.id) + '</span>' +
          '<span class="gate-desc">' + esc(g.desc) + '</span>';
        body.appendChild(gc);
      }});
    }}

    // Trajectory events
    if (w.events && w.events.length > 0) {{
      const evtHeader = document.createElement('div');
      evtHeader.style.cssText = 'font-size:0.75rem;color:#7d8590;text-transform:uppercase;letter-spacing:0.04em;margin:8px 0 4px;font-weight:600';
      evtHeader.textContent = 'Events (' + w.events.length + ')';
      body.appendChild(evtHeader);

      w.events.forEach(function(e) {{
        const sn = document.createElement('div');
        sn.className = 'sub-node';

        let typeLabel = e.type;
        let nameStr = e.toolName || '';
        let badges = '';

        if (e.latencySec > 0) {{
          const durStr = e.latencySec < 60
            ? e.latencySec.toFixed(1) + 's'
            : (e.latencySec / 60).toFixed(1) + 'm';
          badges += '<span class="badge duration">' + durStr + '</span>';
        }}
        if (e.error) {{
          badges += '<span class="badge fail">ERROR</span>';
        }}
        if (e.retry) {{
          badges += '<span class="badge retry">RETRY</span>';
        }}
        if (e.rollback) {{
          badges += '<span class="badge rollback">ROLLBACK</span>';
        }}
        if (e.peakRamMb > 0) {{
          badges += '<span class="badge ram">' + e.peakRamMb.toFixed(0) + ' MB</span>';
        }}
        if (e.tokens > 0) {{
          badges += '<span class="badge engine">' + e.tokens.toLocaleString() + ' tok</span>';
        }}

        sn.innerHTML =
          '<div class="node-label">' +
            '<span class="node-type">' + esc(typeLabel) + '</span>' +
            (nameStr ? '<span class="node-name">' + esc(nameStr) + '</span>' : '') +
            badges +
          '</div>' +
          (e.detail ? '<div class="node-detail">' + esc(truncate(e.detail, 200)) + '</div>' : '');

        body.appendChild(sn);
      }});
    }}

    // Last note (raw)
    if (w.note && w.note.trim()) {{
      const noteHeader = document.createElement('div');
      noteHeader.style.cssText = 'font-size:0.75rem;color:#7d8590;text-transform:uppercase;letter-spacing:0.04em;margin:8px 0 4px;font-weight:600;cursor:pointer';
      noteHeader.textContent = 'Raw Output';
      noteHeader.addEventListener('click', function(ev) {{
        ev.stopPropagation();
        const nb = noteHeader.nextElementSibling;
        if (nb) nb.style.display = nb.style.display === 'none' ? 'block' : 'none';
      }});
      body.appendChild(noteHeader);

      const noteBlock = document.createElement('div');
      noteBlock.className = 'note-block' + (w.statusClass === 'fail' ? ' error' : '');
      noteBlock.textContent = w.note;
      noteBlock.style.display = 'none';
      body.appendChild(noteBlock);
    }}

    node.appendChild(header);
    node.appendChild(body);
    container.appendChild(node);
  }});
}}

// ─── Interaction ───
function toggleWave(node) {{
  const body = node.querySelector('.wave-body');
  const toggle = node.querySelector('.toggle');
  if (body.classList.contains('open')) {{
    body.classList.remove('open');
    toggle.classList.remove('open');
  }} else {{
    body.classList.add('open');
    toggle.classList.add('open');
  }}
}}

function expandAll() {{
  document.querySelectorAll('.wave-node').forEach(function(n) {{
    const b = n.querySelector('.wave-body');
    const t = n.querySelector('.toggle');
    if (b && !n.classList.contains('hidden')) {{
      b.classList.add('open');
      t.classList.add('open');
    }}
  }});
}}

function collapseAll() {{
  document.querySelectorAll('.wave-body').forEach(function(b) {{
    b.classList.remove('open');
  }});
  document.querySelectorAll('.toggle').forEach(function(t) {{
    t.classList.remove('open');
  }});
}}

function scrollToWave(waveId) {{
  const node = document.querySelector('[data-wave-id="' + waveId + '"]');
  if (node) {{
    node.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    node.classList.add('highlight');
    const body = node.querySelector('.wave-body');
    const toggle = node.querySelector('.toggle');
    if (body) body.classList.add('open');
    if (toggle) toggle.classList.add('open');
    setTimeout(function() {{ node.classList.remove('highlight'); }}, 2000);
  }}
}}

let activeFilter = 'all';
function filterWaves(btn, filterVal) {{
  activeFilter = filterVal;
  document.querySelectorAll('.filter-btn').forEach(function(b) {{ b.classList.remove('active'); }});
  btn.classList.add('active');
  applyFilters();
}}

function applyFilters() {{
  const query = (document.getElementById('searchBox').value || '').toLowerCase();
  document.querySelectorAll('.wave-node').forEach(function(n) {{
    const waveId = (n.dataset.waveId || '').toLowerCase();
    const status = n.dataset.status || '';
    const title = (n.querySelector('.wave-title') || {{}}).textContent || '';

    let show = true;
    if (activeFilter !== 'all' && status !== activeFilter) show = false;
    if (query && waveId.indexOf(query) === -1 && title.toLowerCase().indexOf(query) === -1) show = false;

    n.classList.toggle('hidden', !show);
  }});
}}

document.getElementById('searchBox').addEventListener('input', applyFilters);

// ─── Init ───
document.addEventListener('DOMContentLoaded', function() {{
  renderTimeline();
  renderTree();
  // Set 'All' filter active
  document.querySelector('.filter-btn[data-filter="all"]').classList.add('active');
}});
window.addEventListener('resize', repositionDots);
</script>
</body>
</html>"""


# ─── High-level exporter class ─────────────────────────────────────────────


class TrajectoryHTMLExporter:
    """High-level API for exporting trajectory events to self-contained HTML.

    Wraps the lower-level load_waves/generate_html functions with a simple
    object-oriented interface suitable for programmatic use and testing.
    """

    def __init__(self, db_path: str | Path = None):
        self.db_path = str(db_path) if db_path else str(Path.home() / ".autonomous-loop" / "queue.db")

    def export(self, out_path: str | Path, wave_id: str = None, title: str = "Execution Trajectory") -> None:
        """Export trajectory events to a self-contained HTML file.

        Args:
            out_path: Path to write the HTML file.
            wave_id: Optional wave_id to filter events (None = all waves).
            title: Title for the HTML report.
        """
        waves = load_waves(self.db_path, wave_filter=wave_id)
        html_content = generate_html(waves, title=title)
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(html_content, encoding="utf-8")


# ─── CLI ──────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description='Interactive Execution Tree & Timeline Graph exporter',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  python3 trajectory_html.py --db queue.db --trajectory-html out.html
  python3 trajectory_html.py --db queue.db --wave W1 --trajectory-html out.html
  python3 trajectory_html.py --db queue.db --trajectory-html out.html --title "Night Run"
""",
    )
    parser.add_argument(
        '--db', required=True,
        help='Path to the SQLite database',
    )
    parser.add_argument(
        '--wave', default=None,
        help='Filter to a specific wave_id (optional)',
    )
    parser.add_argument(
        '--trajectory-html', required=True, dest='trajectory_html',
        help='Output path for the self-contained HTML file',
    )
    parser.add_argument(
        '--title', default='Execution Trajectory',
        help='Custom title for the HTML report',
    )

    args = parser.parse_args()
    waves = load_waves(args.db, wave_filter=args.wave)

    if not waves:
        print(f"Warning: no waves found in {args.db}"
              + (f" for wave_id={args.wave}" if args.wave else ""),
              file=sys.stderr)

    html_content = generate_html(waves, title=args.title)
    out_path = Path(args.trajectory_html)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_content, encoding='utf-8')
    size_kb = out_path.stat().st_size / 1024
    print(f"Wrote {out_path} ({size_kb:.1f} KB, {len(waves)} waves)")


if __name__ == '__main__':
    main()
