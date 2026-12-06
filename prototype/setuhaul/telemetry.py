"""OpenTelemetry traces, metrics and log correlation. A no-op unless switched on.

Core activity: let ops follow one WhatsApp message end to end - webhook, LangGraph steps, booking
commit, outbound send - in any OpenTelemetry backend (AWS X-Ray/CloudWatch via the ADOT collector,
Grafana Tempo, Jaeger, Honeycomb), without leaking personal data.

Switch it on with OTEL_ENABLED=true (or by setting OTEL_EXPORTER_OTLP_ENDPOINT). Standard OTEL_*
variables apply: OTEL_SERVICE_NAME, OTEL_EXPORTER_OTLP_ENDPOINT, OTEL_EXPORTER_OTLP_HEADERS,
OTEL_TRACES_SAMPLER. OTEL_TRACES_EXPORTER=console prints spans instead of exporting them.

What is recorded
- Spans: HTTP requests (FastAPI), Redis calls, whatsapp_turn, driver_turn, each LangGraph node
  (verify, dedupe, read, safety, dispatch), llm.read, capacity.commit, outbox.send, voice.hear/speak.
- Attributes: outcome, guardrail tags, slot and shipment ids, language, counts. Phone numbers are
  masked; message text is never recorded, only its length.
- Metrics: setuhaul.turns (by outcome), setuhaul.bookings (by result), setuhaul.escalations,
  setuhaul.outbox.sends (by result), setuhaul.turn.duration (ms).
- Logs: every log line carries trace_id and span_id, so a log line opens its trace.

Without the SDK installed, or switched off, every function here returns at once and nothing else
in SetuHaul changes: the engine stays standard-library only and its output is byte-identical.
"""
import contextlib
import functools
import logging
import os
import time

from .tracing import mask, tags_for

log = logging.getLogger("setuhaul.telemetry")

_STATE = {"tracer": None, "meter": None, "instruments": {}, "provider": None, "ready": False}
SKIP_URLS = "healthz,readyz,livez"


def enabled():
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    return os.environ.get("OTEL_ENABLED", "").lower() == "true" or bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


def active():
    """True once setup() has started telemetry in this process."""
    return _STATE["tracer"] is not None


def setup(app=None, service_name=None, span_exporter=None, metric_reader=None):
    """Start OpenTelemetry once per process. Returns True if it is running.

    app: the FastAPI app to instrument (optional). span_exporter / metric_reader: for tests."""
    if _STATE["ready"]:
        if app is not None:
            _instrument_app(app)
        return True
    if not (enabled() or span_exporter is not None):
        return False
    try:
        from opentelemetry import trace, metrics
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, ConsoleSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
    except ImportError:
        log.warning("OTEL_ENABLED is set but opentelemetry-sdk is not installed; telemetry stays off")
        return False

    name = service_name or os.environ.get("OTEL_SERVICE_NAME", "setuhaul-app")
    resource = Resource.create({"service.name": name, "service.namespace": "setuhaul",
                                "deployment.environment": os.environ.get("SETUHAUL_ENV", os.environ.get("ENV", "demo"))})
    provider = TracerProvider(resource=resource, id_generator=_id_generator())
    if span_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    elif os.environ.get("OTEL_TRACES_EXPORTER", "").lower() == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)

    readers = []
    if metric_reader is not None:
        readers.append(metric_reader)
    elif os.environ.get("OTEL_METRICS_EXPORTER", "otlp").lower() == "otlp" and os.environ.get("OTEL_TRACES_EXPORTER", "").lower() != "console":
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=60000))
    meter_provider = MeterProvider(resource=resource, metric_readers=readers)
    metrics.set_meter_provider(meter_provider)

    _STATE.update(provider=provider, meter_provider=meter_provider, tracer=provider.get_tracer("setuhaul"),
                  meter=meter_provider.get_meter("setuhaul"), ready=True)
    m = _STATE["meter"]
    _STATE["instruments"] = {
        "turns": m.create_counter("setuhaul.turns", description="Driver turns by outcome"),
        "bookings": m.create_counter("setuhaul.bookings", description="Booking commits by result"),
        "escalations": m.create_counter("setuhaul.escalations", description="Turns handed to a person"),
        "sends": m.create_counter("setuhaul.outbox.sends", description="Outbound WhatsApp sends by result"),
        "turn_ms": m.create_histogram("setuhaul.turn.duration", unit="ms", description="Time to decide one driver turn"),
        "eval_checks": m.create_counter("setuhaul.eval.checks", description="Live eval checks by layer and verdict (and check, if EVALS_METRIC_CHECKS=true)"),
        "dep_calls": m.create_counter("setuhaul.dependency.calls", description="Calls to outside services by dependency and result"),
        "dep_ms": m.create_histogram("setuhaul.dependency.duration", unit="ms", description="Time spent in an outside service"),
    }
    _instrument_libraries()
    if app is not None:
        _instrument_app(app)
    log.info("OpenTelemetry on: service=%s endpoint=%s", name, os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "(default or console)"))
    return True


def _id_generator():
    """X-Ray needs time-based trace ids: OTEL_PYTHON_ID_GENERATOR=xray uses the AWS generator when it is installed."""
    if os.environ.get("OTEL_PYTHON_ID_GENERATOR", "").lower() == "xray":
        try:
            from opentelemetry.sdk.extension.aws.trace import AwsXRayIdGenerator
            return AwsXRayIdGenerator()
        except ImportError:
            log.warning("OTEL_PYTHON_ID_GENERATOR=xray but opentelemetry-sdk-extension-aws is not installed")
    return None


def _instrument_libraries():
    try:
        from opentelemetry.instrumentation.redis import RedisInstrumentor
        RedisInstrumentor().instrument()
    except Exception:                                     # not installed, or already instrumented
        pass
    _add_trace_ids_to_logs()


class _TraceIds(logging.Filter):
    """Puts the current trace_id and span_id on every log record."""
    def filter(self, record):
        from opentelemetry import trace
        ctx = trace.get_current_span().get_span_context()
        record.otelTraceID = format(ctx.trace_id, "032x") if ctx and ctx.trace_id else "0"
        record.otelSpanID = format(ctx.span_id, "016x") if ctx and ctx.span_id else "0"
        return True


def _add_trace_ids_to_logs():
    """Append trace_id/span_id to every root handler's format, keeping the existing format. Undone by shutdown()."""
    tail = " trace_id=%(otelTraceID)s span_id=%(otelSpanID)s"
    saved = []
    for h in logging.getLogger().handlers:
        f = h.formatter
        base = getattr(f, "_fmt", None) or "%(levelname)s %(name)s %(message)s"
        if "otelTraceID" in base:
            continue
        flt = _TraceIds()
        h.addFilter(flt)
        h.setFormatter(logging.Formatter(base + tail, getattr(f, "datefmt", None)))
        saved.append((h, f, flt))
    _STATE["log_handlers"] = saved


def _instrument_app(app):
    if getattr(app, "_setuhaul_otel", False):
        return
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor.instrument_app(app, excluded_urls=SKIP_URLS)
        app._setuhaul_otel = True
    except Exception as e:
        log.warning("FastAPI instrumentation unavailable: %s", type(e).__name__)


def shutdown():
    for h, f, flt in _STATE.get("log_handlers") or []:
        h.removeFilter(flt)
        h.setFormatter(f)
    _STATE["log_handlers"] = []
    for key in ("provider", "meter_provider"):
        p = _STATE.get(key)
        if p is not None:
            try:
                p.force_flush()
                p.shutdown()
            except Exception:
                pass
    _STATE.update(tracer=None, meter=None, instruments={}, provider=None, meter_provider=None, ready=False)


def _clean(v):
    if isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, (list, tuple, set)):
        return [str(mask(str(x))) for x in v]
    return mask(str(v))


@contextlib.contextmanager
def span(name, **attrs):
    """A span named `name` with masked attributes, or nothing when telemetry is off."""
    tracer = _STATE["tracer"]
    if tracer is None:
        yield None
        return
    with tracer.start_as_current_span(name) as sp:
        from .evals import span_category
        sp.set_attribute("setuhaul.eval.category", span_category(name))
        for k, v in attrs.items():
            if v is not None:
                sp.set_attribute(k if "." in k else "setuhaul." + k, _clean(v))
        try:
            yield sp
        except Exception as e:
            sp.record_exception(e)
            from opentelemetry.trace import Status, StatusCode
            sp.set_status(Status(StatusCode.ERROR, type(e).__name__))
            raise


def traced(name):
    """Decorator: run the function inside span(name). Decided at call time, so setup() can come later."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if _STATE["tracer"] is None:
                return fn(*a, **kw)
            from .evals import span_category
            dep = span_category(name) == "dependency"
            t0, result = time.perf_counter(), "ok"
            try:
                with span(name):
                    return fn(*a, **kw)
            except Exception:
                result = "error"
                raise
            finally:
                if dep:
                    record_dependency(name, result, (time.perf_counter() - t0) * 1000)
        return wrapper
    return deco


def record_dependency(name, result, ms):
    """One call to an outside service: counted by result (ok, error, timeout, fallback) and timed."""
    count("dep_calls", dependency=name, result=result)
    inst = _STATE["instruments"].get("dep_ms")
    if inst is not None:
        inst.record(ms, {"dependency": name, "result": result})


def record_checks(sp, checks):
    """Live evals for one turn: a counter per check verdict, layer scores on the turn span, and a
    span event for each failure (layer, check, first bad step, evidence) so the trace explains itself."""
    if _STATE["tracer"] is None or not checks:
        return
    by = {}
    # Metric dimensions stay small on purpose: CloudWatch bills every dimension combination as its own
    # metric, so by default it is layer x verdict (at most 15). Check names ride on the span events, where
    # they cost nothing extra. EVALS_METRIC_CHECKS=true adds the check name as a dimension (~35 checks x 3).
    per_check = os.environ.get("EVALS_METRIC_CHECKS", "").lower() == "true"
    for c in checks:
        count("eval_checks", layer=c["category"], verdict=c["verdict"], **({"check": c["check"]} if per_check else {}))
        b = by.setdefault(c["category"], [0, 0])
        if c["ok"] is not None:
            b[0] += c["ok"] is True
            b[1] += 1
        if c["ok"] is False and sp is not None:
            sp.add_event("eval.fail", {"setuhaul.eval.layer": c["category"], "setuhaul.eval.check": c["check"],
                                       "setuhaul.eval.step": -1 if c["step"] is None else int(c["step"]),
                                       "setuhaul.eval.evidence": _clean(c["detail"] or "")})
    failed = sorted({c["category"] for c in checks if c["ok"] is False})
    set_attrs(sp, **{f"setuhaul.eval.{k}.score": round(p / n, 3) for k, (p, n) in by.items() if n},
              **{"setuhaul.eval.failed_layers": failed or ["none"], "setuhaul.eval.pass": not failed})


def set_attrs(sp, **attrs):
    if sp is None:
        return
    for k, v in attrs.items():
        if v is not None:
            sp.set_attribute(k if "." in k else "setuhaul." + k, _clean(v))


def current_trace_id():
    """The current OpenTelemetry trace id as 32 hex characters, or None."""
    if _STATE["tracer"] is None:
        return None
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx and ctx.trace_id else None


def count(name, n=1, **attrs):
    inst = _STATE["instruments"].get(name)
    if inst is not None:
        inst.add(n, {k: str(v) for k, v in attrs.items() if v is not None})


def record_turn(sp, result, started):
    """Tag the current turn span with its outcome and guardrail tags; update the metrics."""
    if _STATE["tracer"] is None or not isinstance(result, dict):
        return
    tags = tags_for(result)
    outcome = result.get("state") or result.get("outcome") or result.get("kind") or "UNKNOWN"
    set_attrs(sp, outcome=outcome, tags=tags, tool_calls=len(result.get("tools") or []))
    ms = (time.perf_counter() - started) * 1000
    count("turns", outcome=outcome)
    if "escalated" in tags or "safety" in tags:
        count("escalations", reason="safety" if "safety" in tags else "escalated")
    inst = _STATE["instruments"].get("turn_ms")
    if inst is not None:
        inst.record(ms, {"outcome": str(outcome)})


def annotate(**attrs):
    """Set masked attributes on the current span, if any."""
    if _STATE["tracer"] is None:
        return
    from opentelemetry import trace
    set_attrs(trace.get_current_span(), **attrs)


def event(name, **attrs):
    """Add an event to the current span, if any."""
    if _STATE["tracer"] is None:
        return
    from opentelemetry import trace
    trace.get_current_span().add_event(name, {k: _clean(v) for k, v in attrs.items() if v is not None})
