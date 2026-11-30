# SetuHaul trajectory + routing code evaluator for LangSmith (online, on driver_turn root runs).
# Self-contained: LangSmith runs it inline with no imports from the repo. It reads the tool trail that every
# driver_turn returns in outputs["tools"] (e.g. "record_eta:11:00 MEDIUM") and re-checks the path rules and the
# intent -> handler routing that setuhaul/evals.py checks in the app. Paste into LangSmith > Evaluators > Code
# Evaluator, or let scripts/langsmith_setup.py create it.
# Returns feedback: ls_trajectory (0/1), ls_routing (0/1, omitted when the intent has no fixed handler).

def perform_eval(run):
    out = run.get("outputs") or {}
    tools = out.get("tools") or []
    names = [t.split(":", 1)[0].split(" ", 1)[0] for t in tools]

    def value(n):
        for t in tools:
            if t.split(":", 1)[0] == n:
                return t.split(":", 1)[1].strip() if ":" in t else ""
        return None

    if not names:
        return {"ls_trajectory": 0}
    if names[0] in ("dedupe", "identify"):
        return {"ls_trajectory": int(len(names) == 1)}
    ok = True
    first = names[1] if names[0] == "llm_fallback" and len(names) > 1 else names[0]
    ok &= first == "read_message"                                   # read before anything else
    intent = value("read_message")
    if intent == "SAFETY":                                          # safety: escalate and stop
        rest = names[names.index("read_message") + 1:]
        ok &= rest == ["escalate"] and (value("escalate") or "").startswith("SAFETY")
    if ("book" in names or "hold_for_approval" in names):          # commit only after a choice
        ok &= intent in ("CHOOSE", "ANSWER", "CONFIRM", "YES")
    if "record_eta" in names:                                       # re-plan after a new ETA, before options
        after = names[names.index("record_eta") + 1:]
        ok &= "scheduling_tool" in after and ("check_slot_feasibility" not in after
                                              or after.index("scheduling_tool") < after.index("check_slot_feasibility"))
    if "ask" in names:                                              # a question ends the turn
        ok &= names[-1] == "ask"
    ok &= max(names.count(n) for n in set(names)) <= 2 and len(names) <= 10
    result = {"ls_trajectory": int(ok)}

    routes = {"CHOOSE": "pick", "DECLINE": "decline", "EARLY_ARRIVAL": "early", "AT_YARD_STATUS": "status",
              "CHECK_STATUS": "status", "ASK_OPTIONS": "ask_only", "REPORT_DELAY": "delay_flow", "ANSWER": "delay_flow",
              "SAFETY": "safety", "ASK_HUMAN": "human"}
    ran = None
    for t in tools:
        n, v = t.split(":", 1)[0], (t.split(":", 1)[1] if ":" in t else "")
        if n in ("book", "hold_for_approval"):
            ran = "pick"
        elif n == "decline":
            ran = "decline"
        elif n == "get_booking_status":
            ran = "cancelled" if "SHIPMENT_CANCELLED" in v else "status"
        elif n == "check_slot_feasibility":
            ran = "early" if "earlier options" in v else "ask_only" if "read-only" in v else "delay_flow"
        elif n in ("record_eta", "check_current_booking") or (n == "ask" and v.startswith(("ETA", "LATEST"))):
            ran = "delay_flow"
        elif n == "escalate" and v.startswith("SAFETY"):
            ran = "safety"
        elif n == "escalate" and v.startswith("HUMAN"):
            ran = "human"
        if ran:
            break
    if intent in routes and "ask" not in names[:3] and ran:
        result["ls_routing"] = int(ran == routes[intent] or ran == "cancelled")
    return result
