#!/usr/bin/env python3
"""Structured Agent-Call & Tool-Access Trajectory Telemetry.

Parses per-wave tool calls, tool latency, error/retry/rollback counts,
token/cost estimates, and peak RAM into a SQLite trajectory_events table
+ per-wave JSONL log + CLI summary view.

Usage:
    python3 trajectory.py --summary                # All waves
    python3 trajectory.py --summary --wave W1      # Single wave
    python3 trajectory.py --export out.jsonl --wave W1  # Export JSONL
    python3 trajectory.py --ingest log.jsonl --wave W1  # Ingest transcript
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import Optional

DEFAULT_DB_PATH = Path.home() / ".autonomous-loop" / "queue.db"


class TrajectoryTelemetry:
    """Structured trajectory telemetry backed by SQLite.

    Ingests JSONL transcripts, records individual events, produces
    summary statistics, and exports per-wave JSONL logs.
    """

    def __init__(self, db_path: Path = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_table()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_table(self) -> None:
        conn = self._connect()
        conn.execute(
            """CREATE TABLE IF NOT EXISTS trajectory_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                wave_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                tool_name TEXT DEFAULT '',
                latency_sec REAL DEFAULT 0.0,
                error INTEGER DEFAULT 0,
                retry INTEGER DEFAULT 0,
                rollback INTEGER DEFAULT 0,
                tokens INTEGER DEFAULT 0,
                tokens_in INTEGER DEFAULT 0,
                tokens_out INTEGER DEFAULT 0,
                cost_usd REAL DEFAULT 0.0,
                peak_ram_mb REAL DEFAULT 0.0,
                detail TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        conn.commit()
        conn.close()

    def ingest_jsonl(self, jsonl_path: Path, wave_id: str = None) -> int:
        """Parse JSONL transcript and ingest tool events into SQLite.

        Each line in the JSONL file should be a JSON object. If wave_id is
        not given, each record must contain a 'wave_id' field.

        Recognised fields:
            - event_type (str): e.g. "tool_call", "api_call", "error"
            - wave_id (str): wave identifier (used if wave_id arg is None)
            - tool_name / tool (str): name of the tool/API invoked
            - latency_sec / duration_ms (float): call duration
            - error (bool): whether the call errored
            - retry (bool): whether it was a retry
            - rollback (bool): whether a rollback occurred
            - tokens, tokens_in, tokens_out (int): token counts
            - cost_usd (float): estimated cost
            - peak_ram_mb (float): memory usage
            - detail (str): free-form detail
            - timestamp / ts (str): ISO timestamp; defaults to now

        Returns the number of events ingested.
        """
        jsonl_path = Path(jsonl_path)
        if not jsonl_path.exists():
            raise FileNotFoundError(f"JSONL file not found: {jsonl_path}")

        conn = self._connect()
        count = 0
        with jsonl_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue

                wid = wave_id or rec.get("wave_id", "unknown")
                event_type = rec.get("event_type", "unknown")
                tool_name = str(rec.get("tool_name", rec.get("tool", "")))
                latency_sec = float(rec.get("duration_ms", 0)) / 1000.0 if "duration_ms" in rec else float(rec.get("latency_sec", 0.0))
                error = 1 if rec.get("error", False) or event_type == "error" else 0
                retry = 1 if rec.get("retry", False) or event_type == "retry" else 0
                rollback = 1 if rec.get("rollback", False) or event_type == "rollback" else 0
                tokens = int(rec.get("tokens", 0))
                tokens_in = int(rec.get("tokens_in", 0))
                tokens_out = int(rec.get("tokens_out", 0))
                cost_usd = float(rec.get("cost_usd", 0.0))
                peak_ram_mb = float(rec.get("peak_ram_mb", 0.0))
                detail = str(rec.get("detail", ""))
                created_at = rec.get("timestamp", rec.get("ts", dt.datetime.now().astimezone().isoformat()))

                conn.execute(
                    """INSERT INTO trajectory_events(
                        wave_id, event_type, tool_name, latency_sec, error, retry,
                        rollback, tokens, tokens_in, tokens_out, cost_usd, peak_ram_mb,
                        detail, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        wid, event_type, tool_name, latency_sec, error, retry,
                        rollback, tokens, tokens_in, tokens_out, cost_usd,
                        peak_ram_mb, detail, created_at,
                    ),
                )
                count += 1

        conn.commit()
        conn.close()
        return count

    def record(self, wave_id: str, event_type: str, data: dict = None, **kwargs) -> int:
        """Record a single event.

        Accepts either a data dict or keyword arguments.
        Returns the event_id.
        """
        if data is None:
            data = kwargs
        now_iso = dt.datetime.now().astimezone().isoformat()
        tool_name = str(data.get("tool_name", data.get("tool", "")))
        latency_sec = float(data.get("duration_ms", 0)) / 1000.0 if "duration_ms" in data else float(data.get("latency_sec", 0.0))
        error = 1 if data.get("error", False) or event_type == "error" else 0
        retry = 1 if data.get("retry", False) or event_type == "retry" else 0
        rollback = 1 if data.get("rollback", False) or event_type == "rollback" else 0
        tokens = int(data.get("tokens", 0))
        tokens_in = int(data.get("tokens_in", 0))
        tokens_out = int(data.get("tokens_out", 0))
        cost_usd = float(data.get("cost_usd", 0.0))
        peak_ram_mb = float(data.get("peak_ram_mb", 0.0))
        detail = str(data.get("detail", ""))

        conn = self._connect()
        cur = conn.execute(
            """INSERT INTO trajectory_events(
                wave_id, event_type, tool_name, latency_sec, error, retry,
                rollback, tokens, tokens_in, tokens_out, cost_usd, peak_ram_mb,
                detail, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                wave_id, event_type, tool_name, latency_sec, error, retry,
                rollback, tokens, tokens_in, tokens_out, cost_usd,
                peak_ram_mb, detail, now_iso,
            ),
        )
        eid = int(cur.lastrowid)
        conn.commit()
        conn.close()
        return eid

    def summary(self, wave_id: str = None) -> dict:
        """Return summary dict for a wave or all waves.

        Returns dict with: wave_id, total_events, event_counts, total_tokens_in,
        total_tokens_out, total_cost_usd, peak_ram_mb, etc.
        """
        conn = self._connect()
        if wave_id:
            where = "WHERE wave_id=?"
            params = (wave_id,)
        else:
            where = ""
            params = ()

        rows = conn.execute(
            f"SELECT event_type, COUNT(*) FROM trajectory_events {where} GROUP BY event_type",
            params,
        ).fetchall()
        event_counts = {r[0]: r[1] for r in rows}

        agg = conn.execute(
            f"""SELECT
                COUNT(*),
                COALESCE(SUM(tokens_in), 0),
                COALESCE(SUM(tokens_out), 0),
                COALESCE(SUM(cost_usd), 0.0),
                COALESCE(MAX(peak_ram_mb), 0.0),
                COALESCE(SUM(latency_sec), 0.0),
                COALESCE(SUM(error), 0),
                COALESCE(SUM(retry), 0),
                COALESCE(SUM(rollback), 0),
                COALESCE(SUM(tokens), 0)
            FROM trajectory_events {where}""",
            params,
        ).fetchone()
        conn.close()

        return {
            "wave_id": wave_id or "(all)",
            "total_events": agg[0],
            "event_counts": event_counts,
            "total_tokens_in": agg[1],
            "total_tokens_out": agg[2],
            "total_cost_usd": agg[3],
            "peak_ram_mb": agg[4],
            "total_latency_sec": agg[5],
            "errors": agg[6],
            "retries": agg[7],
            "rollbacks": agg[8],
            "total_tokens": agg[9],
        }

    def print_summary(self, wave_id: str = None, file=None) -> None:
        """Print human-readable summary to a file object (default stdout)."""
        if file is None:
            file = sys.stdout
        s = self.summary(wave_id)
        file.write(f"Wave: {s['wave_id']}\n")
        file.write(f"  Total events: {s['total_events']}\n")
        for etype, count in sorted(s["event_counts"].items()):
            file.write(f"  {etype}: {count}\n")
        file.write(f"  Total latency: {s['total_latency_sec']:.1f}s\n")
        file.write(f"  Errors: {s['errors']}\n")
        file.write(f"  Tokens in: {s['total_tokens_in']}\n")
        file.write(f"  Tokens out: {s['total_tokens_out']}\n")
        file.write(f"  Est. cost: ${s['total_cost_usd']:.4f}\n")
        file.write(f"  Peak RAM: {s['peak_ram_mb']:.1f} MB\n")

    def cli_summary(self, wave_id: str = None) -> None:
        """Print CLI-formatted summary table to stdout."""
        self.print_summary(wave_id)

    def export_jsonl(self, out_path: Path, wave_id: str = None) -> int:
        """Export events as JSONL. If wave_id is given, filters to that wave.
        Returns count of exported events.
        """
        conn = self._connect()
        if wave_id:
            rows = conn.execute(
                """SELECT event_id, wave_id, event_type, tool_name, latency_sec,
                          error, retry, rollback, tokens, cost_usd, peak_ram_mb,
                          detail, created_at
                   FROM trajectory_events WHERE wave_id=? ORDER BY event_id ASC""",
                (wave_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT event_id, wave_id, event_type, tool_name, latency_sec,
                          error, retry, rollback, tokens, cost_usd, peak_ram_mb,
                          detail, created_at
                   FROM trajectory_events ORDER BY event_id ASC"""
            ).fetchall()
        conn.close()

        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as fh:
            for r in rows:
                record = {
                    "event_id": r[0], "wave_id": r[1], "event_type": r[2],
                    "tool_name": r[3], "latency_sec": r[4], "error": bool(r[5]),
                    "retry": bool(r[6]), "rollback": bool(r[7]),
                    "tokens": r[8], "cost_usd": r[9], "peak_ram_mb": r[10],
                    "detail": r[11], "created_at": r[12],
                }
                fh.write(json.dumps(record) + "\n")
        return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Trajectory telemetry CLI for the autonomous wave loop."
    )
    parser.add_argument(
        "--db", type=str, default=str(DEFAULT_DB_PATH),
        help=f"Path to SQLite database (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--summary", action="store_true",
        help="Print trajectory summary table",
    )
    parser.add_argument(
        "--wave", type=str, default=None,
        help="Filter to a specific wave_id",
    )
    parser.add_argument(
        "--export", type=str, default=None, metavar="PATH",
        help="Export trajectory events as JSONL (optionally filter with --wave)",
    )
    parser.add_argument(
        "--ingest", type=str, default=None, metavar="PATH",
        help="Ingest a JSONL transcript file (optionally tag with --wave)",
    )
    args = parser.parse_args()

    tt = TrajectoryTelemetry(db_path=Path(args.db))

    if args.ingest:
        count = tt.ingest_jsonl(Path(args.ingest), wave_id=args.wave)
        print(f"Ingested {count} events" + (f" for wave {args.wave}" if args.wave else ""))
        sys.exit(0)

    if args.export:
        count = tt.export_jsonl(Path(args.export), wave_id=args.wave)
        print(f"Exported {count} events to {args.export}")
        sys.exit(0)

    if args.summary:
        tt.cli_summary(args.wave)
        sys.exit(0)

    # Default: print summary
    tt.cli_summary(args.wave)
