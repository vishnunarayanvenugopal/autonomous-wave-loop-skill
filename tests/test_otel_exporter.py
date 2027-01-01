#!/usr/bin/env python3
"""Tests for otel_exporter.py — Zero-dependency OTel GenAI OTLP JSON exporter.

Run with:
    python3 -m unittest discover -s tests -p 'test_otel_exporter*' -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from otel_exporter import (
    WaveSpanExporter,
    SpanContext,
    _make_trace_id,
    _make_span_id,
    _encode_attrs,
    _KIND_MAP,
    _STATUS_MAP,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. ID generation helpers
# ─────────────────────────────────────────────────────────────────────────────

class TestIDGeneration(unittest.TestCase):

    def test_trace_id_is_32_hex_chars(self):
        tid = _make_trace_id("W-01")
        self.assertEqual(len(tid), 32)
        self.assertTrue(all(c in "0123456789abcdef" for c in tid))

    def test_span_id_is_16_hex_chars(self):
        sid = _make_span_id("W-01-tool")
        self.assertEqual(len(sid), 16)
        self.assertTrue(all(c in "0123456789abcdef" for c in sid))

    def test_same_seed_same_trace_id(self):
        t1 = _make_trace_id("stable-seed")
        t2 = _make_trace_id("stable-seed")
        self.assertEqual(t1, t2)

    def test_different_seeds_different_ids(self):
        t1 = _make_trace_id("wave-A")
        t2 = _make_trace_id("wave-B")
        self.assertNotEqual(t1, t2)


# ─────────────────────────────────────────────────────────────────────────────
# 2. SpanContext
# ─────────────────────────────────────────────────────────────────────────────

class TestSpanContext(unittest.TestCase):

    def _make_span(self, name="test-span"):
        return SpanContext("a" * 32, "b" * 16, name)

    def test_initial_end_ns_is_zero(self):
        ctx = self._make_span()
        self.assertEqual(ctx.end_ns, 0)

    def test_finish_sets_end_ns(self):
        ctx = self._make_span()
        ctx.finish("OK")
        self.assertGreater(ctx.end_ns, 0)
        self.assertEqual(ctx.status, "OK")

    def test_set_attribute(self):
        ctx = self._make_span()
        ctx.set_attribute("gen_ai.system", "test")
        self.assertEqual(ctx.attributes["gen_ai.system"], "test")

    def test_add_event(self):
        ctx = self._make_span()
        ctx.add_event("my-event", {"key": "val"})
        self.assertEqual(len(ctx.events), 1)
        self.assertEqual(ctx.events[0]["name"], "my-event")

    def test_to_otlp_span_has_required_fields(self):
        ctx = self._make_span("my-op")
        ctx.set_attribute("gen_ai.system", "aws")
        ctx.finish("OK")
        span = ctx.to_otlp_span()
        self.assertIn("traceId", span)
        self.assertIn("spanId", span)
        self.assertIn("name", span)
        self.assertIn("startTimeUnixNano", span)
        self.assertIn("endTimeUnixNano", span)
        self.assertIn("attributes", span)
        self.assertIn("status", span)

    def test_to_otlp_span_no_parent_span_id_key_when_none(self):
        ctx = self._make_span()
        ctx.finish()
        span = ctx.to_otlp_span()
        self.assertNotIn("parentSpanId", span)

    def test_to_otlp_span_has_parent_span_id(self):
        ctx = SpanContext("a" * 32, "c" * 16, "child", parent_span_id="p" * 16)
        ctx.finish()
        span = ctx.to_otlp_span()
        self.assertEqual(span["parentSpanId"], "p" * 16)


# ─────────────────────────────────────────────────────────────────────────────
# 3. _encode_attrs
# ─────────────────────────────────────────────────────────────────────────────

class TestEncodeAttrs(unittest.TestCase):

    def test_string_value(self):
        result = _encode_attrs({"k": "v"})
        self.assertEqual(result[0], {"key": "k", "value": {"stringValue": "v"}})

    def test_int_value(self):
        result = _encode_attrs({"n": 42})
        self.assertEqual(result[0], {"key": "n", "value": {"intValue": "42"}})

    def test_float_value(self):
        result = _encode_attrs({"f": 3.14})
        self.assertEqual(result[0], {"key": "f", "value": {"doubleValue": 3.14}})

    def test_bool_value(self):
        result = _encode_attrs({"b": True})
        self.assertEqual(result[0], {"key": "b", "value": {"boolValue": True}})

    def test_other_value_cast_to_string(self):
        result = _encode_attrs({"l": [1, 2, 3]})
        self.assertEqual(result[0]["value"]["stringValue"], "[1, 2, 3]")


# ─────────────────────────────────────────────────────────────────────────────
# 4. WaveSpanExporter — JSONL output
# ─────────────────────────────────────────────────────────────────────────────

class TestWaveSpanExporterJSONL(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.jsonl = os.path.join(self.tmpdir, "spans.jsonl")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_exporter(self):
        return WaveSpanExporter.from_jsonl(self.jsonl)

    def test_wave_span_writes_to_jsonl(self):
        exp = self._make_exporter()
        with exp.wave_span("W-01", prompt="hello", model="claude-opus-4-8") as ctx:
            exp.finish_wave(ctx, tokens_in=100, tokens_out=200, cost_usd=0.01)
        self.assertTrue(os.path.exists(self.jsonl))
        with open(self.jsonl) as f:
            spans = [json.loads(l) for l in f if l.strip()]
        self.assertGreaterEqual(len(spans), 1)

    def test_wave_span_has_gen_ai_attributes(self):
        exp = self._make_exporter()
        with exp.wave_span("W-02", model="claude-haiku-4-5") as ctx:
            exp.finish_wave(ctx, tokens_in=50, tokens_out=80)
        with open(self.jsonl) as f:
            spans = [json.loads(l) for l in f if l.strip()]
        attr_keys = {a["key"] for span in spans for a in span.get("attributes", [])}
        self.assertIn("gen_ai.system", attr_keys)
        self.assertIn("gen_ai.request.model", attr_keys)
        self.assertIn("wave.id", attr_keys)

    def test_tool_span_is_child_of_wave(self):
        exp = self._make_exporter()
        with exp.wave_span("W-03") as wctx:
            with exp.tool_span(wctx, "bash", input_preview="ls") as tctx:
                exp.finish_tool(tctx, output_preview="ok", latency_sec=0.5)
            exp.finish_wave(wctx)
        with open(self.jsonl) as f:
            spans = [json.loads(l) for l in f if l.strip()]
        tool_spans = [s for s in spans if "tool" in s.get("name", "")]
        self.assertGreater(len(tool_spans), 0)
        # Parent span ID should be set
        self.assertIn("parentSpanId", tool_spans[0])

    def test_finish_wave_sets_token_attributes(self):
        exp = self._make_exporter()
        with exp.wave_span("W-04") as ctx:
            exp.finish_wave(ctx, tokens_in=100, tokens_out=200, cost_usd=0.05, gate_passed=True)
        with open(self.jsonl) as f:
            spans = [json.loads(l) for l in f if l.strip()]
        attrs = {a["key"]: a["value"] for span in spans for a in span.get("attributes", [])}
        self.assertIn("gen_ai.usage.input_tokens", attrs)
        self.assertIn("gen_ai.cost_usd", attrs)
        self.assertIn("wave.gate_passed", attrs)

    def test_multiple_waves_append_to_same_jsonl(self):
        exp = self._make_exporter()
        for i in range(3):
            with exp.wave_span(f"W-{i:02d}") as ctx:
                exp.finish_wave(ctx)
        with open(self.jsonl) as f:
            spans = [json.loads(l) for l in f if l.strip()]
        self.assertGreaterEqual(len(spans), 3)

    def test_trace_ids_differ_across_waves(self):
        exp = self._make_exporter()
        trace_ids = []
        for i in range(3):
            with exp.wave_span(f"W-trace-{i}") as ctx:
                trace_ids.append(ctx.trace_id)
                exp.finish_wave(ctx)
        self.assertEqual(len(set(trace_ids)), 3)


# ─────────────────────────────────────────────────────────────────────────────
# 5. WaveSpanExporter — HTTP OTLP output
# ─────────────────────────────────────────────────────────────────────────────

class TestWaveSpanExporterHTTP(unittest.TestCase):

    @patch("otel_exporter.urllib.request.urlopen")
    def test_http_send_called(self, mock_open):
        mock_open.return_value.__enter__ = lambda s: s
        mock_open.return_value.__exit__ = MagicMock(return_value=False)
        mock_open.return_value.read = MagicMock(return_value=b"")

        exp = WaveSpanExporter.from_endpoint("http://localhost:6006/v1/traces")
        with exp.wave_span("W-http-01") as ctx:
            exp.finish_wave(ctx)

        self.assertTrue(mock_open.called)

    @patch("otel_exporter.urllib.request.urlopen", side_effect=Exception("connection refused"))
    def test_http_failure_does_not_raise(self, mock_open):
        exp = WaveSpanExporter.from_endpoint("http://localhost:9999/v1/traces")
        # Should not raise
        with exp.wave_span("W-silent-fail") as ctx:
            exp.finish_wave(ctx)

    @patch("otel_exporter.urllib.request.urlopen")
    def test_otlp_payload_structure(self, mock_open):
        captured = {}
        def fake_open(req, timeout=None):
            captured["body"] = json.loads(req.data.decode())
            m = MagicMock()
            m.read.return_value = b""
            m.__enter__ = lambda s: s
            m.__exit__ = MagicMock(return_value=False)
            return m
        mock_open.side_effect = fake_open

        exp = WaveSpanExporter.from_endpoint("http://localhost:6006/v1/traces")
        with exp.wave_span("W-payload") as ctx:
            exp.finish_wave(ctx)

        body = captured.get("body", {})
        self.assertIn("resourceSpans", body)
        rs = body["resourceSpans"][0]
        self.assertIn("scopeSpans", rs)
        self.assertIn("resource", rs)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Disabled exporter
# ─────────────────────────────────────────────────────────────────────────────

class TestDisabledExporter(unittest.TestCase):

    def test_disabled_no_output(self):
        with tempfile.TemporaryDirectory() as d:
            jsonl = os.path.join(d, "spans.jsonl")
            exp = WaveSpanExporter.disabled()
            with exp.wave_span("W-noop") as ctx:
                with exp.tool_span(ctx, "bash") as tctx:
                    exp.finish_tool(tctx)
                exp.finish_wave(ctx)
            self.assertFalse(os.path.exists(jsonl))

    def test_disabled_no_exception(self):
        exp = WaveSpanExporter.disabled()
        with exp.wave_span("W-safe") as ctx:
            exp.finish_wave(ctx, tokens_in=10, cost_usd=0.001)


# ─────────────────────────────────────────────────────────────────────────────
# 7. Thread safety
# ─────────────────────────────────────────────────────────────────────────────

class TestThreadSafety(unittest.TestCase):

    def test_concurrent_span_writes(self):
        with tempfile.TemporaryDirectory() as d:
            jsonl = os.path.join(d, "concurrent.jsonl")
            exp = WaveSpanExporter.from_jsonl(jsonl)
            errors = []

            def emit_span(i):
                try:
                    with exp.wave_span(f"W-concurrent-{i:03d}") as ctx:
                        exp.finish_wave(ctx, tokens_in=i, tokens_out=i * 2)
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=emit_span, args=(i,)) for i in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

            self.assertEqual(errors, [], f"Thread errors: {errors}")
            with open(jsonl) as f:
                spans = [json.loads(l) for l in f if l.strip()]
            self.assertGreaterEqual(len(spans), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
