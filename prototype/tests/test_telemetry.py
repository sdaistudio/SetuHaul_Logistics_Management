"""OpenTelemetry: spans and metrics for a driver turn, personal data masked, and nothing changes when it is off."""
import importlib.util
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from setuhaul import telemetry as TL, graph as G, workflow as W          # noqa: E402
from test_production_layer import fresh_world, at, MESSAGES, C03, C12    # noqa: E402

HAS_SDK = importlib.util.find_spec("opentelemetry.sdk") is not None


def replay(runner):
    con, d = fresh_world()
    try:
        return [runner(con, p, t, at(h), f"wa-{i}") for i, (p, t, h) in enumerate(MESSAGES)]
    finally:
        con.close()
        shutil.rmtree(d, ignore_errors=True)


class Off(unittest.TestCase):
    def test_off_by_default_and_a_no_op(self):
        TL.shutdown()
        env = {k: os.environ.pop(k) for k in ("OTEL_ENABLED", "OTEL_EXPORTER_OTLP_ENDPOINT") if k in os.environ}
        try:
            self.assertFalse(TL.enabled())
            self.assertFalse(TL.setup())
            with TL.span("x", a=1) as sp:
                self.assertIsNone(sp)
            self.assertIsNone(TL.current_trace_id())
            TL.count("turns", outcome="X")                    # silently nothing
        finally:
            os.environ.update(env)


@unittest.skipUnless(HAS_SDK, "opentelemetry-sdk not installed")
class On(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader
        TL.shutdown()
        cls.plain = replay(lambda c, p, t, a, e: W.handle(c, p, t, a, e))          # telemetry off
        cls.exporter, cls.reader = InMemorySpanExporter(), InMemoryMetricReader()
        assert TL.setup(span_exporter=cls.exporter, metric_reader=cls.reader)
        cls.traced = replay(lambda c, p, t, a, e: G.run_turn(c, p, t, a, e, use_langgraph=False))
        cls.spans = cls.exporter.get_finished_spans()

    @classmethod
    def tearDownClass(cls):
        TL.shutdown()

    def test_same_answers_with_telemetry_on(self):
        self.assertEqual(self.plain, self.traced)

    def test_turn_node_and_commit_spans(self):
        names = [s.name for s in self.spans]
        self.assertEqual(names.count("driver_turn"), 3)
        for n in ("node.verify", "node.dedupe", "node.read", "node.safety", "node.dispatch", "capacity.commit"):
            self.assertIn(n, names)
        turns = [s for s in self.spans if s.name == "driver_turn"]
        self.assertEqual([s.attributes["setuhaul.outcome"] for s in turns], [r["state"] for r in self.plain])
        self.assertIn("safety", turns[2].attributes["setuhaul.tags"])
        commit = next(s for s in self.spans if s.name == "capacity.commit")
        self.assertIn(commit.attributes["setuhaul.result"], ("BOOKED", "OPTION_GONE", "HELD_FOR_APPROVAL"))
        node = next(s for s in self.spans if s.name == "node.dispatch")
        self.assertEqual(node.parent.span_id, turns[0].context.span_id)          # nodes are children of their turn

    def test_no_personal_data_in_spans(self):
        blob = repr([dict(s.attributes) for s in self.spans])
        for raw in ("9000010013", "9000010011", "accident", "late by one hour"):
            self.assertNotIn(raw, blob)
        self.assertIn("setuhaul.text_len", self.spans[-1].attributes if self.spans[-1].name == "driver_turn"
                      else next(s for s in self.spans if s.name == "driver_turn").attributes)

    def test_live_evals_on_every_turn(self):
        """Each turn span carries a score per layer and passes; every span is tagged with its layer."""
        turns = [s for s in self.spans if s.name == "driver_turn"]
        self.assertTrue(turns)
        for t in turns:
            self.assertEqual(t.attributes["setuhaul.eval.category"], "outcome")
            self.assertTrue(t.attributes["setuhaul.eval.pass"], dict(t.attributes))
            self.assertEqual(t.attributes["setuhaul.eval.decision.score"], 1.0)
        self.assertIn("input", {s.attributes.get("setuhaul.eval.category") for s in self.spans})
        pts = [p for rm in self.reader.get_metrics_data().resource_metrics for sm in rm.scope_metrics for m in sm.metrics
               if m.name == "setuhaul.eval.checks" for p in m.data.data_points]
        self.assertTrue({"input", "trajectory", "decision", "outcome"} <= {p.attributes["layer"] for p in pts})
        self.assertNotIn("check", pts[0].attributes)            # low-cardinality by default (CloudWatch cost)

    def test_metrics(self):
        data = self.reader.get_metrics_data()
        names = {m.name: m for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics}
        for n in ("setuhaul.turns", "setuhaul.bookings", "setuhaul.escalations", "setuhaul.turn.duration"):
            self.assertIn(n, names)
        turns = sum(p.value for p in names["setuhaul.turns"].data.data_points)
        self.assertGreaterEqual(turns, 3)                     # 3 per replay (the LangGraph test may add 3 more)

    def test_trace_id_inside_a_span(self):
        with TL.span("probe"):
            tid = TL.current_trace_id()
        self.assertRegex(tid, r"^[0-9a-f]{32}$")

    def test_log_lines_carry_the_trace_id(self):
        import logging
        rec = logging.LogRecord("setuhaul.test", logging.INFO, __file__, 1, "hello", None, None)
        with TL.span("probe"):
            TL._TraceIds().filter(rec)
            self.assertEqual(rec.otelTraceID, TL.current_trace_id())

    @unittest.skipUnless(importlib.util.find_spec("fastapi") and importlib.util.find_spec("opentelemetry.instrumentation.fastapi"),
                         "fastapi instrumentation not installed")
    def test_http_requests_traced_except_health(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.get("/ping")(lambda: {"ok": True})
        app.get("/healthz")(lambda: {"ok": True})
        TL.setup(app)
        self.exporter.clear()
        c = TestClient(app)
        c.get("/ping"); c.get("/healthz")
        names = [s.name for s in self.exporter.get_finished_spans()]
        self.assertTrue(any(n.startswith("GET /ping") for n in names), names)
        self.assertFalse(any("healthz" in n for n in names), names)

    @unittest.skipUnless(importlib.util.find_spec("langgraph"), "langgraph not installed")
    def test_langgraph_path_traced_too(self):
        self.exporter.clear()
        out = replay(lambda c, p, t, a, e: G.run_turn(c, p, t, a, e))
        self.assertEqual(out, self.plain)
        self.assertEqual([s.name for s in self.exporter.get_finished_spans()].count("driver_turn"), 3)


if __name__ == "__main__":
    unittest.main()
