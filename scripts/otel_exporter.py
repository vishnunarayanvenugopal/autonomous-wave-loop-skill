#!/usr/bin/env python3
"""Zero-dependency OpenTelemetry GenAI OTLP JSON span exporter — stdlib only.

Emits standard gen_ai.* semantic convention attributes per wave / attempt /
tool call, compatible with Arize Phoenix and Langfuse OTLP endpoints.

Supports two output modes:
  1. HTTP OTLP endpoint  (--otlp-endpoint http://localhost:6006/v1/traces)
  2. JSONL file          (--otlp-jsonl /path/to/spans.jsonl)

Usage:
    from otel_exporter import WaveSpanExporter, SpanContext

    exporter = WaveSpanExporter.from_endpoint("http://localhost:6006/v1/traces")
    # or: WaveSpanExporter.from_jsonl("/tmp/spans.jsonl")

    with exporter.wave_span("W-01", prompt="...") as ctx:
        with exporter.tool_span(ctx, tool_name="bash", input="ls -la") as tctx:
            exporter.finish_tool(tctx, output="file1\nfile2", status="OK")
        exporter.finish_wave(ctx, status="DONE", tokens=1234, cost_usd=0.02)
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import urllib.request
from contextlib import contextmanager
from typing import Any, Dict, Generator, List, Optional


# ─── ID generation (no random — use hash of content+time) ────────────────────

def _make_trace_id(seed: str) -> str:
    """16-byte trace ID as 32-char hex."""
    raw = hashlib.sha256(seed.encode()).digest()[:16]
    return raw.hex()


def _make_span_id(seed: str) -> str:
    """8-byte span ID as 16-char hex."""
    raw = hashlib.sha256(seed.encode()).digest()[:8]
    return raw.hex()


# ─── Data structures ──────────────────────────────────────────────────────────

class SpanContext:
    """Carries IDs and timing for a single span."""

    __slots__ = (
        "trace_id", "span_id", "parent_span_id",
        "name", "kind", "start_ns", "end_ns",
        "attributes", "events", "status",
    )

    def __init__(
        self,
        trace_id: str,
        span_id: str,
        name: str,
        kind: str = "INTERNAL",
        parent_span_id: Optional[str] = None,
    ) -> None:
        self.trace_id = trace_id
        self.span_id = span_id
        self.parent_span_id = parent_span_id
        self.name = name
        self.kind = kind
        self.start_ns: int = time.time_ns()
        self.end_ns: int = 0
        self.attributes: Dict[str, Any] = {}
        self.events: List[Dict] = []
        self.status: str = "UNSET"

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def add_event(self, name: str, attributes: Optional[Dict] = None) -> None:
        self.events.append({
            "name": name,
            "timeUnixNano": str(time.time_ns()),
            "attributes": _encode_attrs(attributes or {}),
        })

    def finish(self, status: str = "OK") -> None:
        self.end_ns = time.time_ns()
        self.status = status

    def to_otlp_span(self) -> Dict:
        span: Dict[str, Any] = {
            "traceId": self.trace_id,
            "spanId": self.span_id,
            "name": self.name,
            "kind": _KIND_MAP.get(self.kind, 1),
            "startTimeUnixNano": str(self.start_ns),
            "endTimeUnixNano": str(self.end_ns or time.time_ns()),
            "attributes": _encode_attrs(self.attributes),
            "events": self.events,
            "status": {"code": _STATUS_MAP.get(self.status, 0)},
        }
        if self.parent_span_id:
            span["parentSpanId"] = self.parent_span_id
        return span


_KIND_MAP = {"INTERNAL": 1, "SERVER": 2, "CLIENT": 3, "PRODUCER": 4, "CONSUMER": 5}
_STATUS_MAP = {"UNSET": 0, "OK": 1, "ERROR": 2}


def _encode_attrs(attrs: Dict[str, Any]) -> List[Dict]:
    """Encode attributes to OTLP key-value list format."""
    result = []
    for k, v in attrs.items():
        if isinstance(v, bool):
            kv = {"key": k, "value": {"boolValue": v}}
        elif isinstance(v, int):
            kv = {"key": k, "value": {"intValue": str(v)}}
        elif isinstance(v, float):
            kv = {"key": k, "value": {"doubleValue": v}}
        elif isinstance(v, str):
            kv = {"key": k, "value": {"stringValue": v}}
        else:
            kv = {"key": k, "value": {"stringValue": str(v)}}
        result.append(kv)
    return result


# ─── Exporter ─────────────────────────────────────────────────────────────────

class WaveSpanExporter:
    """Exports wave/tool spans as OTLP JSON to an HTTP endpoint or JSONL file."""

    SCOPE_NAME = "autonomous-wave-loop"
    SCOPE_VERSION = "1.0.0"

    def __init__(
        self,
        otlp_endpoint: Optional[str] = None,
        jsonl_path: Optional[str] = None,
        service_name: str = "autonomous-wave-loop",
        disabled: bool = False,
    ) -> None:
        self._endpoint = otlp_endpoint
        self._jsonl_path = jsonl_path
        self._service_name = service_name
        self._disabled = disabled
        self._lock = threading.Lock()
        self._pending_spans: List[SpanContext] = []

    @classmethod
    def from_endpoint(cls, endpoint: str, service_name: str = "autonomous-wave-loop") -> "WaveSpanExporter":
        return cls(otlp_endpoint=endpoint, service_name=service_name)

    @classmethod
    def from_jsonl(cls, path: str, service_name: str = "autonomous-wave-loop") -> "WaveSpanExporter":
        return cls(jsonl_path=path, service_name=service_name)

    @classmethod
    def disabled(cls) -> "WaveSpanExporter":
        return cls(disabled=True)

    # ── Span builders ─────────────────────────────────────────────────────────

    def _new_span(
        self,
        name: str,
        trace_id: str,
        seed: str,
        parent_id: Optional[str] = None,
        kind: str = "INTERNAL",
    ) -> SpanContext:
        span_id = _make_span_id(seed + str(time.time_ns()))
        ctx = SpanContext(trace_id, span_id, name, kind=kind, parent_span_id=parent_id)
        return ctx

    @contextmanager
    def wave_span(
        self,
        wave_id: str,
        prompt: str = "",
        model: str = "",
        attempt: int = 1,
    ) -> Generator[SpanContext, None, None]:
        """Context manager for a wave-level span with gen_ai.* attributes."""
        if self._disabled:
            ctx = SpanContext("0" * 32, "0" * 16, wave_id)
            yield ctx
            return

        trace_id = _make_trace_id(wave_id)
        ctx = self._new_span(f"wave {wave_id}", trace_id, wave_id, kind="SERVER")
        ctx.set_attribute("gen_ai.system", "autonomous-wave-loop")
        ctx.set_attribute("gen_ai.operation.name", "wave")
        ctx.set_attribute("gen_ai.request.model", model or "unknown")
        ctx.set_attribute("wave.id", wave_id)
        ctx.set_attribute("wave.attempt", attempt)
        if prompt:
            ctx.set_attribute("gen_ai.request.prompt_preview", prompt[:500])
        try:
            yield ctx
        finally:
            if ctx.end_ns == 0:
                ctx.finish("OK")
            self._flush_span(ctx)

    @contextmanager
    def tool_span(
        self,
        parent: SpanContext,
        tool_name: str,
        input_preview: str = "",
    ) -> Generator[SpanContext, None, None]:
        """Context manager for a tool-call child span."""
        if self._disabled:
            ctx = SpanContext(parent.trace_id, "0" * 16, tool_name)
            yield ctx
            return

        seed = f"{parent.span_id}-{tool_name}-{input_preview[:64]}"
        ctx = self._new_span(
            f"tool {tool_name}", parent.trace_id, seed,
            parent_id=parent.span_id, kind="CLIENT",
        )
        ctx.set_attribute("gen_ai.tool.name", tool_name)
        if input_preview:
            ctx.set_attribute("gen_ai.tool.input_preview", input_preview[:500])
        try:
            yield ctx
        finally:
            if ctx.end_ns == 0:
                ctx.finish("OK")
            self._flush_span(ctx)

    def finish_wave(
        self,
        ctx: SpanContext,
        status: str = "OK",
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
        gate_passed: Optional[bool] = None,
    ) -> None:
        """Finalise wave span with output attributes."""
        ctx.set_attribute("gen_ai.usage.input_tokens", tokens_in)
        ctx.set_attribute("gen_ai.usage.output_tokens", tokens_out)
        ctx.set_attribute("gen_ai.usage.total_tokens", tokens_in + tokens_out)
        ctx.set_attribute("gen_ai.cost_usd", cost_usd)
        if gate_passed is not None:
            ctx.set_attribute("wave.gate_passed", gate_passed)
        ctx.finish(status)

    def finish_tool(
        self,
        ctx: SpanContext,
        output_preview: str = "",
        status: str = "OK",
        latency_sec: float = 0.0,
    ) -> None:
        if output_preview:
            ctx.set_attribute("gen_ai.tool.output_preview", output_preview[:500])
        if latency_sec:
            ctx.set_attribute("gen_ai.tool.latency_sec", latency_sec)
        ctx.finish(status)

    # ── Flush ─────────────────────────────────────────────────────────────────

    def _flush_span(self, ctx: SpanContext) -> None:
        with self._lock:
            self._pending_spans.append(ctx)
            self._do_flush()

    def _do_flush(self) -> None:
        spans = list(self._pending_spans)
        self._pending_spans.clear()
        if not spans:
            return

        payload = self._build_payload(spans)
        if self._endpoint:
            self._send_http(payload)
        if self._jsonl_path:
            self._write_jsonl(spans)

    def _build_payload(self, spans: List[SpanContext]) -> Dict:
        return {
            "resourceSpans": [{
                "resource": {
                    "attributes": _encode_attrs({
                        "service.name": self._service_name,
                        "telemetry.sdk.name": "autonomous-wave-loop",
                        "telemetry.sdk.language": "python",
                    })
                },
                "scopeSpans": [{
                    "scope": {
                        "name": self.SCOPE_NAME,
                        "version": self.SCOPE_VERSION,
                    },
                    "spans": [s.to_otlp_span() for s in spans],
                }],
            }]
        }

    def _send_http(self, payload: Dict) -> None:
        try:
            body = json.dumps(payload).encode()
            req = urllib.request.Request(
                self._endpoint,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                _ = resp.read()
        except Exception:
            pass  # Best-effort; never crash the caller

    def _write_jsonl(self, spans: List[SpanContext]) -> None:
        try:
            with open(self._jsonl_path, "a", encoding="utf-8") as f:
                for span in spans:
                    f.write(json.dumps(span.to_otlp_span()) + "\n")
        except Exception:
            pass

    def flush_all(self) -> None:
        """Force-flush remaining spans (call at process exit)."""
        with self._lock:
            self._do_flush()


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Emit a test wave span")
    ap.add_argument("--otlp-endpoint", default="")
    ap.add_argument("--otlp-jsonl", default="")
    ap.add_argument("--wave-id", default="W-test-0001")
    ap.add_argument("--model", default="claude-opus-4-8")
    args = ap.parse_args()

    exporter = WaveSpanExporter(
        otlp_endpoint=args.otlp_endpoint or None,
        jsonl_path=args.otlp_jsonl or None,
    )

    with exporter.wave_span(args.wave_id, prompt="test prompt", model=args.model) as wctx:
        with exporter.tool_span(wctx, "bash", input_preview="ls -la") as tctx:
            exporter.finish_tool(tctx, output_preview="file1\nfile2", latency_sec=0.123)
        exporter.finish_wave(wctx, tokens_in=100, tokens_out=200, cost_usd=0.001)

    exporter.flush_all()
    print(f"Span emitted: trace_id={wctx.trace_id}")
