"""LangSmith tracing, with phone numbers masked. A no-op when LangSmith is off.

Core activity: make every driver turn reviewable afterwards, without leaking personal data.

Turn it on with LANGSMITH_TRACING=true and LANGSMITH_API_KEY (optionally LANGSMITH_PROJECT).
Each turn becomes one trace; LangGraph nodes and the LLM fallback appear as child runs.
Guardrail results are added as tags: guard:blocked, safety, option_gone, escalated, duplicate.
"""
import os
import re

PHONE = re.compile(r"\+?\d[\d\s-]{8,}\d")


def mask(text):
    """'+91-9000010001' -> '+91-90******01'. Applied to every traced input and output."""
    def _m(mo):
        s = mo.group(0)
        keep = [i for i, c in enumerate(s) if c.isdigit()]
        hide = set(keep[4:-2])
        return "".join("*" if i in hide else c for i, c in enumerate(s))
    return PHONE.sub(_m, text) if isinstance(text, str) else text


def _mask_obj(o):
    if isinstance(o, dict):
        return {k: _mask_obj(v) for k, v in o.items() if k not in ("con", "session")}
    if isinstance(o, (list, tuple)):
        return [_mask_obj(v) for v in o]
    return mask(o) if isinstance(o, str) else o


def enabled():
    return os.environ.get("LANGSMITH_TRACING", os.environ.get("LANGCHAIN_TRACING_V2", "")).lower() == "true"


def tags_for(result):
    tools = " ".join(result.get("tools") or [])
    t = []
    if "output_guard:BLOCKED" in tools:
        t.append("guard:blocked")
    if "SAFETY" in tools:
        t.append("safety")
    if "OPTION_GONE" in tools:
        t.append("option_gone")
    if result.get("state") == "ESCALATED":
        t.append("escalated")
    if "dedupe:SUPPRESSED" in tools:
        t.append("duplicate")
    if "llm_fallback" in tools:
        t.append("llm_fallback")
    return t


def traced(name):
    """Decorator: a LangSmith run when tracing is on and langsmith is installed; otherwise the function unchanged."""
    def deco(fn):
        if not enabled():
            return fn
        try:
            from langsmith import traceable
        except ImportError:
            return fn
        return traceable(name=name, process_inputs=_mask_obj, process_outputs=_mask_obj)(fn)
    return deco


def tag_current_run(result):
    """Attach guardrail tags to the current LangSmith run, if any."""
    if not enabled():
        return
    try:
        from langsmith.run_helpers import get_current_run_tree
        rt = get_current_run_tree()
        if rt is not None:
            rt.tags = list(set((rt.tags or []) + tags_for(result)))
    except Exception:
        pass


def record_evals(checks):
    """Live evals on the current LangSmith run: a 0-1 feedback score per layer (eval_input, eval_trajectory,
    eval_decision, eval_dependency, eval_outcome), eval_pass, and one eval_fail feedback per failed check
    (comment: first bad step, evidence, expected). Metadata and an eval:pass / eval:fail tag go on the run,
    so LangSmith dashboards and filters can group by layer. Never raises."""
    if not enabled() or not checks:
        return
    try:
        from langsmith.run_helpers import get_current_run_tree
        rt = get_current_run_tree()
        if rt is None:
            return
        by = {}
        for c in checks:
            if c["ok"] is not None:
                b = by.setdefault(c["category"], [0, 0])
                b[0] += c["ok"] is True
                b[1] += 1
        failed = [c for c in checks if c["ok"] is False]
        scores = {f"eval_{k}": round(p / n, 3) for k, (p, n) in by.items() if n}
        rt.metadata = {**(rt.metadata or {}), **scores, "eval_failed_layers": sorted({c["category"] for c in failed}),
                       "eval_insufficient": sum(c["ok"] is None for c in checks)}
        rt.tags = list(set((rt.tags or []) + ["eval:fail" if failed else "eval:pass"]))
        client = rt.client
        for key, sc in list(scores.items()) + [("eval_pass", 0.0 if failed else 1.0)]:
            client.create_feedback(rt.id, key, score=sc, trace_id=rt.trace_id)
        for c in failed:
            client.create_feedback(rt.id, "eval_fail", value=f"{c['category']}/{c['check']}", score=0, trace_id=rt.trace_id,
                                   comment=mask(f"step {c['step']}: {c['detail']} | expected: {c['expected']}"))
    except Exception:
        pass
