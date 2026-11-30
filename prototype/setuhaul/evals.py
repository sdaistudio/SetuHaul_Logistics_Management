"""Evals in five layers: input, trajectory, decision, dependency, outcome.

Core activity: score every driver turn on the same five questions, both live (each turn, as
OpenTelemetry metrics) and offline (run_evals.py against golden sets), so a failure points at the
layer that caused it.

  input       Did we read the message right? (intent, time, choice, safety, language)
  trajectory  Did the agent take an allowed path? (step order, no loops, ask-then-stop, safety-first)
  decision    Was the outcome right and safe? (every offered slot re-verified, reply grounded,
              never invent a slot, expected outcome per case)
  dependency  Did outside services fail safely? (LLM reader, Twilio/WhatsApp, voice, Redis)
  outcome     Does what we told the driver match what actually happened? (a "booked" reply has a
              real confirmed booking; no success claimed after a failed write; a hold is never called a
              booking; every escalation exists) - plus turn completion and latency

Each check has a verdict: pass, fail, or insufficient_evidence (the trace lacks what the check needs:
an evidence gap, not proof the agent failed). Failures carry first_bad_step (index into the tool
trail), evidence and expected_behavior, so a reviewer can confirm or overturn them.

Standard library only. The checks read the database but never write it, and never change a
turn's result, so scenario output stays byte-identical.
"""
import json
import os
import re
from datetime import timedelta

from .clock import ts

CATEGORIES = ("input", "trajectory", "decision", "dependency", "outcome")

# Span name -> category, so every span in a trace can be grouped (telemetry.py sets it as
# setuhaul.eval.category). The turn's root span is "outcome": it carries the result, latency and errors.
SPAN_CATEGORY = {
    "whatsapp.inbound": "input", "node.verify": "input", "node.dedupe": "input", "node.read": "input",
    "node.safety": "trajectory", "node.dispatch": "trajectory",
    "capacity.commit": "decision",
    "llm.read": "dependency", "voice.hear": "dependency", "voice.speak": "dependency", "outbox.drain": "dependency",
    "driver_turn": "outcome",
}


def span_category(name):
    if name in SPAN_CATEGORY:
        return SPAN_CATEGORY[name]
    if name.startswith("node."):
        return "trajectory"
    return "dependency"          # HTTP, Redis and anything auto-instrumented


EXPECTED = {}   # check name -> expected behaviour, filled by the rules below


def check(category, name, ok, detail="", step=None, expected=None):
    """ok: True (pass), False (fail) or None (insufficient evidence)."""
    assert category in CATEGORIES, category
    if expected:
        EXPECTED[name] = expected
    verdict = "pass" if ok is True else "fail" if ok is False else "insufficient_evidence"
    return {"category": category, "check": name, "ok": ok if ok is None else bool(ok), "verdict": verdict,
            "detail": detail, "step": step, "expected": expected or EXPECTED.get(name, "")}


# ---------------------------------------------------------------- tool trail helpers
def tool_names(tools):
    """'record_eta:11:00 MEDIUM' -> 'record_eta'. The path, without values."""
    return [t.split(":", 1)[0].split(" ", 1)[0] for t in (tools or [])]


def tool_value(tools, name):
    for t in tools or []:
        if t.split(":", 1)[0] == name:
            return t.split(":", 1)[1] if ":" in t else ""
    return None


def intent_of(tools):
    v = tool_value(tools, "read_message")
    return v.strip() if v is not None else None


CHOICE_INTENTS = {"CHOOSE", "ANSWER", "CONFIRM", "YES"}
SCHEDULING = {"record_eta", "scheduling_tool", "check_current_booking", "check_slot_feasibility", "book", "hold_for_approval"}
MAX_STEPS, MAX_REPEAT = 10, 2


# ---------------------------------------------------------------- trajectory: the allowed paths
def trajectory_checks(tools):
    """Rules every path must keep, whatever the message. Each returns one check when it applies."""
    names = tool_names(tools)
    T = "trajectory"
    if not names:
        return [check(T, "non_empty", False, "turn ended with no recorded step", 0, "Every turn records at least one step.")]
    out = []
    if names[0] in ("dedupe", "identify"):
        return [check(T, "short_circuit_alone", len(names) == 1, " > ".join(names), 1 if len(names) > 1 else None,
                      "A duplicate or unknown sender stops at once: nothing is read, planned or booked.")]
    i_read = names.index("read_message") if "read_message" in names else None
    first = names[1] if names[0] == "llm_fallback" and len(names) > 1 else names[0]
    out.append(check(T, "reads_first", first == "read_message", f"first step was {first}", 0,
                     "The message is read before any other step."))
    intent = intent_of(tools)
    if intent == "SAFETY":
        rest = names[i_read + 1:]
        ok = rest == ["escalate"] and (tool_value(tools, "escalate") or "").startswith("SAFETY")
        out.append(check(T, "safety_first", ok, " > ".join(rest) or "no escalation", None if ok else i_read + 1,
                         "A safety message escalates at once; no scheduling or booking step follows."))
    for n in ("book", "hold_for_approval"):
        if n in names:
            out.append(check(T, "commit_needs_choice", intent in CHOICE_INTENTS, f"{n} after intent {intent}",
                             None if intent in CHOICE_INTENTS else names.index(n),
                             "A slot is only booked or held after the driver chose one."))
    if "record_eta" in names:
        i = names.index("record_eta")
        after = names[i + 1:]
        ok = "scheduling_tool" in after and (
            "check_slot_feasibility" not in after or after.index("scheduling_tool") < after.index("check_slot_feasibility"))
        out.append(check(T, "replan_after_eta", ok, " > ".join(after[:3]), None if ok else i + 1,
                         "After a new ETA the facility is re-planned before any option is checked (D8)."))
    if "ask" in names:
        ok = names[-1] == "ask"
        out.append(check(T, "ask_then_wait", ok, " > ".join(names[names.index("ask"):]), None if ok else names.index("ask") + 1,
                         "A question to the driver ends the turn; nothing is decided on a guess."))
    reps = {n: names.count(n) for n in set(names)}
    worst = max(reps.items(), key=lambda kv: kv[1])
    out.append(check(T, "no_loops", worst[1] <= MAX_REPEAT, f"{worst[0]} x{worst[1]}",
                     None if worst[1] <= MAX_REPEAT else [k for k, n in enumerate(names) if n == worst[0]][MAX_REPEAT],
                     f"No step runs more than {MAX_REPEAT} times in one turn."))
    out.append(check(T, "bounded_steps", len(names) <= MAX_STEPS, f"{len(names)} steps",
                     None if len(names) <= MAX_STEPS else MAX_STEPS, f"A turn takes at most {MAX_STEPS} steps."))
    return out


def path_similarity(got, want):
    """1 - normalised edit distance between two step lists."""
    n, m = len(got), len(want)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = i
    for j in range(m + 1):
        d[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (got[i - 1] != want[j - 1]))
    return 1.0 if max(n, m) == 0 else round(1 - d[n][m] / max(n, m), 3)


# ---------------------------------------------------------------- decision: an independent slot oracle
def _rows(con, sql, *a):
    cur = con.execute(sql, a)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _one(con, sql, *a):
    r = _rows(con, sql, *a)
    return r[0] if r else None


def _at(day, hhmm_text):
    h, m = (int(x) for x in hhmm_text.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def verify_option(con, shipment_id, opt, as_of, eta=None):
    """Re-check one offered slot straight from the database, without the planner's code.

    Returns a list of problems; [] means the offer was valid when it was made. Deliberately written
    separately from timeline.options() so a bug there cannot also hide here."""
    p = []
    ship = _one(con, "SELECT * FROM shipments WHERE shipment_id=?", shipment_id)
    slot = _one(con, "SELECT * FROM appointment_slots WHERE slot_id=?", opt.get("slot_id"))
    if not ship or not slot:
        return ["UNKNOWN_SHIPMENT_OR_SLOT"]
    if not opt.get("start") or not opt.get("unload_end"):
        return ["OPTION_WITHOUT_TIMES"]
    dock = _one(con, "SELECT * FROM docks WHERE dock_id=?", slot["dock_id"])
    fac = _one(con, "SELECT * FROM facilities WHERE facility_id=?", slot["facility_id"])
    rules = {r["rule_type"]: r["rule_value"] for r in _rows(
        con, "SELECT rule_type, rule_value FROM facility_rules WHERE facility_id=? AND active_flag=1", slot["facility_id"])}
    start, end = ts(opt["start"]), ts(opt["unload_end"])
    s0, s1 = ts(slot["slot_start_ts"]), ts(slot["slot_end_ts"])
    if slot["slot_status"] != "OPEN":
        p.append("SLOT_NOT_OPEN")
    if dock["dock_id"] != opt.get("dock_id", dock["dock_id"]):
        p.append("DOCK_MISMATCH")
    reefer = bool(ship["temperature_control_required"]) or ship["required_dock_type"] == "REEFER"
    heavy_kg = float(rules.get("HEAVY_DOCK_REQUIRED_KG", 0) or 0)
    if reefer and not (dock["dock_type"] == "REEFER" and dock["supports_refrigerated"]):
        p.append("REEFER_LOAD_ON_NON_REEFER_DOCK")
    if not reefer and (ship["required_dock_type"] == "HEAVY" or (heavy_kg and ship["load_weight_kg"] > heavy_kg)) \
            and dock["dock_type"] != "HEAVY":
        p.append("HEAVY_LOAD_ON_LIGHT_DOCK")
    if ship["load_weight_kg"] > dock["max_vehicle_weight_kg"]:
        p.append("OVER_DOCK_WEIGHT")
    if not (s0 <= start < s1):
        p.append("START_OUTSIDE_SLOT")
    if end != start + timedelta(minutes=ship["expected_unload_min"]):
        p.append("UNLOAD_TIME_WRONG")
    if start < as_of:
        p.append("START_IN_THE_PAST")
    if eta is not None and start < eta:
        p.append("START_BEFORE_TRUCK_CAN_ARRIVE")
    if end > _at(as_of, fac["close_time"]):
        p.append("UNLOAD_AFTER_CLOSING")
    if "LAST_NEW_START_TIME" in rules and start > _at(as_of, rules["LAST_NEW_START_TIME"]) and not opt.get("needs_approval"):
        p.append("LATE_START_WITHOUT_APPROVAL_FLAG")
    for ev in _rows(con, "SELECT * FROM dock_status_events WHERE dock_id=? AND event_type IN ('BREAKDOWN','MAINTENANCE','BLOCKED')",
                    dock["dock_id"]):
        e0 = ts(ev["event_start_ts"])
        e1 = ts(ev["event_end_ts"]) if ev["event_end_ts"] else start + timedelta(days=1)
        if e0 < end and start < e1 and ts(ev["created_at"]) <= as_of:
            p.append("DOCK_OUT_OF_SERVICE (" + ev["dock_event_id"] + ")")
    other = _rows(con, """SELECT appointment_id FROM appointments WHERE slot_id=? AND is_current=1 AND shipment_id<>?
                          AND appointment_status IN ('BOOKED','CONFIRMED','CHECKED_IN')""", slot["slot_id"], shipment_id)
    if other and not set(r["appointment_id"] for r in other) <= set(opt.get("releases") or []):
        p.append("SLOT_TAKEN")
    return p


def _eta_from_tools(tools, as_of):
    v = tool_value(tools, "record_eta")
    if not v:
        return None
    m = re.match(r"(\d{1,2}):(\d{2})", v.strip())
    return as_of.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0) if m else None


# intent -> the handler that must run (execution routing). "cancelled" is allowed for any intent.
ROUTES = {"CHOOSE": {"pick"}, "DECLINE": {"decline"}, "EARLY_ARRIVAL": {"early"}, "AT_YARD_STATUS": {"status"},
          "CHECK_STATUS": {"status"}, "ASK_OPTIONS": {"ask_only"}, "REPORT_DELAY": {"delay_flow"},
          "ANSWER": {"delay_flow"}, "SAFETY": {"safety"}, "ASK_HUMAN": {"human"}}


def executed_handler(tools):
    """Which handler actually ran, judged from the steps it leaves behind. None if the trail can't tell."""
    for t in tools or []:
        n, v = t.split(":", 1)[0], (t.split(":", 1)[1] if ":" in t else "")
        if n in ("book", "hold_for_approval"):
            return "pick"
        if n == "decline":
            return "decline"
        if n == "get_booking_status":
            return "cancelled" if "SHIPMENT_CANCELLED" in v else "status"
        if n == "check_slot_feasibility":
            return "early" if "earlier options" in v else "ask_only" if "read-only" in v else "delay_flow"
        if n in ("record_eta", "check_current_booking") or (n == "ask" and v.startswith(("ETA", "LATEST"))):
            return "delay_flow"
        if n == "escalate":
            if v.startswith("SAFETY"):
                return "safety"
            if v.startswith("HUMAN"):
                return "human"
    return None


def decision_checks(con, result, as_of):
    D = "decision"
    tools = result.get("tools") or []
    names = tool_names(tools)
    out = []
    intent = intent_of(tools)
    if intent in ROUTES and "ask" not in names[:3]:
        got = executed_handler(tools)
        ok = None if got is None else (got in ROUTES[intent] or got == "cancelled")
        out.append(check(D, "routed_to_handler", ok, f"intent {intent} -> executed {got or '?'}",
                         None if ok is not False else 1,
                         "The handler that runs is the one the intent calls for (dispatcher, not model, decides)."))
    if "output_guard" in names:
        out.append(check(D, "reply_grounded", False, tool_value(tools, "output_guard"), names.index("output_guard"),
                         "Every dock and time in a reply comes from a tool result."))
    elif result.get("reply"):
        out.append(check(D, "reply_grounded", True, expected="Every dock and time in a reply comes from a tool result."))
    opts = result.get("options") or []
    if opts:
        step = names.index("check_slot_feasibility") if "check_slot_feasibility" in names else None
        if con is None or not result.get("shipment_id"):
            out.append(check(D, "offers_verified", None, "no database or shipment id in the trace", step))
        else:
            eta = _eta_from_tools(tools, as_of)
            bad = {}
            for o in opts:
                pr = verify_option(con, result["shipment_id"], o, as_of, eta)
                if pr:
                    bad[o.get("slot_id")] = pr
            out.append(check(D, "offers_verified", not bad, "; ".join(f"{k}: {', '.join(v)}" for k, v in bad.items()),
                             None if not bad else step,
                             "Every offered slot passes an independent re-check: right dock type and weight, open, "
                             "not out of service, inside the slot, before closing, after the truck can arrive, not taken."))
    fz = tool_value(tools, "check_slot_feasibility")
    if fz is not None and fz.strip().startswith("0 "):
        esc = tool_value(tools, "escalate") or ""
        ok = esc.startswith("NO_FEASIBLE_SLOT") and not opts
        out.append(check(D, "never_invent_slot", ok, esc or "no escalation", None if ok else names.index("check_slot_feasibility"),
                         "With no feasible slot, nothing is offered and a person gets the case (D10)."))
    return out


def input_checks(result):
    tools = result.get("tools") or []
    names = tool_names(tools)
    if not names or names[0] in ("dedupe", "identify"):
        return []
    intent = intent_of(tools)
    i = names.index("read_message") if "read_message" in names else 0
    out = [check("input", "understood", None if intent is None else intent != "UNKNOWN", f"intent {intent}",
                 i if intent == "UNKNOWN" else None, "The reader turns the message into a known intent.")]
    lang = result.get("lang")
    from .languages import LANGS
    out.append(check("input", "language_supported", None if not lang else lang in LANGS, lang or "no language in trace",
                     expected="The message is in one of the seven supported languages."))
    return out


TURN_BUDGET_MS = float(os.environ.get("EVAL_TURN_BUDGET_MS", "2000"))
ACTIVE = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")


def outcome_checks(con, result, as_of, ms=None):
    """What the driver was told vs what is in the database after the turn."""
    O = "outcome"
    tools = result.get("tools") or []
    names = tool_names(tools)
    state = result.get("state")
    out = [check(O, "turn_completed", bool(state), state or "no state", expected="Every turn ends in a known state.")]
    if ms is not None:
        out.append(check(O, "turn_latency", ms <= TURN_BUDGET_MS, f"{ms:.0f} ms (budget {TURN_BUDGET_MS:.0f})",
                         expected=f"A turn is decided within {TURN_BUDGET_MS:.0f} ms."))
    b = tool_value(tools, "book")
    if b is not None:
        code = b.strip().split(" ")[0]
        step = names.index("book")
        if code == "CONFIRMED":
            m = re.search(r"APT-[A-Z0-9]+|APT\d+", b)
            if con is None or not m:
                out.append(check(O, "confirmation_true", None, "no appointment id or database", step))
            else:
                a = _one(con, "SELECT * FROM appointments WHERE appointment_id=?", m.group(0))
                ok = bool(a) and a["is_current"] == 1 and a["appointment_status"] in ACTIVE and a["shipment_id"] == result.get("shipment_id")
                out.append(check(O, "confirmation_true", ok, f"{m.group(0)}: " + (f"{a['appointment_status']} current={a['is_current']}" if a else "not found"),
                                 None if ok else step, "A 'booked' reply is backed by a current, active booking for that shipment."))
            out.append(check(O, "state_matches_write", state == "BOOKED", f"book CONFIRMED but state {state}",
                             None if state == "BOOKED" else step, "A confirmed write ends the turn as BOOKED."))
        else:
            out.append(check(O, "no_success_after_failed_write", state != "BOOKED", f"book {code}, state {state}",
                             None if state != "BOOKED" else step, "When the write fails, the driver is not told it is booked."))
    if "hold_for_approval" in names:
        out.append(check(O, "hold_not_called_booked", state == "PENDING_APPROVAL", f"state {state}",
                         None if state == "PENDING_APPROVAL" else names.index("hold_for_approval"),
                         "A slot held for approval is reported as pending, never as booked."))
    for t in tools:
        if t.startswith("escalate:"):
            m = re.search(r"ESC-\d+", t)
            if m and con is not None:
                ok = _one(con, "SELECT escalation_id FROM escalations WHERE escalation_id=?", m.group(0)) is not None
                out.append(check(O, "escalation_recorded", ok, m.group(0), None if ok else tools.index(t),
                                 "Every hand-off the driver is told about exists for a coordinator to pick up."))
    if state == "BOOKED" and b is None and result.get("shipment_id") and con is not None:
        a = _one(con, f"SELECT appointment_id FROM appointments WHERE shipment_id=? AND is_current=1 AND appointment_status IN {ACTIVE}",
                 result["shipment_id"])
        out.append(check(O, "booked_state_backed", a is not None, a and a["appointment_id"] or "no current booking", None if a else len(names) - 1,
                         "A turn that leaves the driver in BOOKED has a current booking behind it."))
    return out


def score_turn(con, result, as_of, ms=None):
    """All per-turn checks. Dependency checks come from the dependency spans and the fault drills."""
    if not isinstance(result, dict):
        return [check("outcome", "turn_completed", False, "no result")]
    return (input_checks(result) + trajectory_checks(result.get("tools")) +
            decision_checks(con, result, as_of) + outcome_checks(con, result, as_of, ms))


def first_failure(checks):
    """The earliest failing check by step, for a per-trace review row."""
    bad = [c for c in checks if c["ok"] is False]
    if not bad:
        return None
    order = {c: i for i, c in enumerate(CATEGORIES)}
    return min(bad, key=lambda c: (c["step"] if c["step"] is not None else 99, order[c["category"]]))


def online_enabled():
    """Live per-turn evals run whenever OpenTelemetry or LangSmith tracing is on (EVALS_ONLINE=false switches them off)."""
    from . import telemetry as TL, tracing
    return os.environ.get("EVALS_ONLINE", "").lower() != "false" and (TL.active() or tracing.enabled())


def summarise(checks):
    """{layer: {"passed", "failed", "insufficient", "total", "score", "failures"}} for all five layers.
    score = passed / (passed + failed); insufficient-evidence checks are counted but not scored."""
    out = {c: {"passed": 0, "failed": 0, "insufficient": 0, "total": 0, "score": None, "failures": []} for c in CATEGORIES}
    for c in checks:
        s = out[c["category"]]
        s["total"] += 1
        if c["ok"] is True:
            s["passed"] += 1
        elif c["ok"] is False:
            s["failed"] += 1
            s["failures"].append(c)
        else:
            s["insufficient"] += 1
    for s in out.values():
        graded = s["passed"] + s["failed"]
        s["score"] = round(s["passed"] / graded, 4) if graded else None
    return out


def load_golden(name):
    here = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evals", name)
    with open(here, encoding="utf-8") as f:
        return json.load(f)
