"""Offline evals in five layers - input, trajectory, decision, dependency, outcome - with a scorecard.

Replays the 4 August scenario through the real workflow (exactly as run_scenarios.py does) and scores
every turn with setuhaul/evals.py, then adds what a single turn cannot show:

  input       golden set: every seen message (labels reviewed) + a held-out set written for this
              eval; per-field accuracy; cross-language agreement (each translated message must read
              the same as its English version)
  trajectory  path rules on every turn + each case's path against its golden path
  decision    offers re-verified by an independent oracle, routing, grounding + golden case outcomes
  dependency  fault drills: LLM reader down or lying, Twilio 429/permanent errors, voice failures,
              Redis down - each must degrade safely
  outcome     reply vs database after every turn, the no-double-booking invariants, and determinism
              (the eval run must produce byte-identical output to out/scenario_run.json)

Then it seeds known faults into real traces (one per failure type, like a teacher's answer key) and
checks each is caught at the right layer: the evaluators are tested too.

Run:   python3 -I run_evals.py            (≈ 30 s)
       python3 -I run_evals.py --update-golden   (re-freeze trajectory + decision goldens; review the diff!)
Writes out/eval_scorecard.json, out/eval_review.csv, out/eval_history.json and ../evals_data.js.
"""
import copy, csv, datetime, hashlib, io, json, os, runpy, subprocess, sys, tempfile, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from setuhaul import evals as E, nlu, workflow as W
from setuhaul.clock import ts, hhmm

OUT = os.path.join(HERE, "out")
DEST = os.environ.get("EVALS_OUT") or OUT          # tests point this at a temp folder
GOLD = os.path.join(HERE, "evals")
UPDATE = "--update-golden" in sys.argv
T0 = time.perf_counter()


def D(hm):
    return ts(f"2026-08-04T{hm}:00+05:30")


# ================================================================== 1. replay the day, scoring every turn
TURNS = {}
_real = W.handle


def scored_handle(con, phone, text, as_of, external_id=None, llm_fallback=None, history=None):
    t = time.perf_counter()
    r = _real(con, phone, text, as_of, external_id, llm_fallback, history)
    ms = (time.perf_counter() - t) * 1000
    TURNS[external_id] = {"checks": E.score_turn(con, r, as_of, ms), "ms": round(ms, 2)}
    return r


W.handle = scored_handle
tmp = tempfile.mkdtemp(prefix="evals_")
argv = sys.argv
sys.argv = ["run_scenarios.py", tmp]
_stdout = sys.stdout
sys.stdout = io.StringIO()                     # the scenario prints a long transcript; keep the scorecard readable
try:
    G = runpy.run_path(os.path.join(HERE, "run_scenarios.py"), run_name="__main__")
finally:
    sys.stdout = _stdout
    sys.argv = argv
    W.handle = _real
con, LOG = G["con"], G["LOG"]
driver_turns = [x for x in LOG if x.get("kind") == "driver"]
metrics = json.load(open(os.path.join(tmp, "scenario_metrics.json")))

ALL = []            # every check, with the trace it belongs to
TRACES = []         # one row per driver turn
for x in driver_turns:
    got = TURNS.get(x["ext"]) or {"checks": [E.check("outcome", "turn_completed", None, "turn not captured")], "ms": None}
    for c in got["checks"]:
        c["trace"] = x["ext"]
        c["case"] = x["case"]
    ALL += got["checks"]
    TRACES.append({"trace": x["ext"], "case": x["case"], "t": x["t"], "driver": x["name"], "text": x["text"],
                   "reply": x.get("reply"), "lang": x.get("lang"),
                   "state": x["state"], "tools": x["tools"], "ms": got["ms"], "checks": got["checks"]})

# ================================================================== 2. input: golden set + cross-language agreement
gi = E.load_golden("golden_input.json")
FIELDS = ("intent", "eta", "delay_min", "choice", "safety", "urgency_claim", "lang")


def read(text, at):
    f = nlu.extract(text, D(at))
    return {"intent": f.intent, "eta": f.eta and hhmm(f.eta), "delay_min": f.delay_min, "choice": f.choice,
            "safety": f.safety, "urgency_claim": f.urgency_claim, "lang": nlu.detect_lang(text, "en")}


input_sets = {}
for part in ("seen", "held_out"):
    per_field = {k: [0, 0] for k in FIELDS}
    misses = []
    for g in gi[part]:
        got = read(g["text"], g["at"])
        exp = dict(g["expect"])
        exp.setdefault("urgency_claim", False)
        wrong = {}
        for k in FIELDS:
            if k not in exp:
                continue
            per_field[k][1] += 1
            if got[k] == exp[k]:
                per_field[k][0] += 1
            else:
                wrong[k] = {"expected": exp[k], "got": got[k]}
        ok = not wrong
        ALL.append(E.check("input", f"golden_{part}", ok, "; ".join(f"{k}: expected {v['expected']}, got {v['got']}" for k, v in wrong.items()),
                           expected="The reader extracts intent, time, choice, safety and language as labelled."))
        ALL[-1].update(trace=g["id"], case=g["source"])
        if not ok:
            misses.append({"id": g["id"], "text": g["text"], "wrong": wrong})
    input_sets[part] = {"messages": len(gi[part]), "exact": len(gi[part]) - len(misses),
                        "fields": {k: {"correct": a, "total": b, "accuracy": round(a / b, 4) if b else None} for k, (a, b) in per_field.items()},
                        "misses": misses}

demo = json.load(open(os.path.join(OUT, "language_demo.json")))
agree = []
for cv in demo["conversations"]:
    for k, tu in enumerate(cv["turns"]):
        if cv["lang"] == "en" or not tu.get("text_en"):
            continue
        a, b = read(tu["text"], tu["t"]), read(tu["text_en"], tu["t"])
        diff = [f for f in ("intent", "eta", "delay_min", "choice", "safety") if a[f] != b[f]]
        ok = not diff
        agree.append({"conversation": cv["id"], "lang": cv["lang"], "turn": k + 1, "text": tu["text"], "same": ok, "diff": diff})
        ALL.append(E.check("input", "cross_language_agreement", ok, f"{cv['id']} turn {k + 1}: " + ", ".join(diff),
                           expected="A message reads the same in any of the seven languages as in English."))
        ALL[-1].update(trace=f"{cv['id']}#{k + 1}", case=cv["mirrors"])

# ================================================================== 3. trajectory + decision goldens
def case_paths():
    out = {}
    for t in TRACES:
        out.setdefault(t["case"], []).append({"t": t["t"], "path": E.tool_names(t["tools"])})
    return out


paths = case_paths()
gt_path, gd_path = os.path.join(GOLD, "golden_trajectories.json"), os.path.join(GOLD, "golden_decisions.json")
if UPDATE or not os.path.exists(gt_path):
    json.dump({"about": "Expected step path per case and turn (tool names, values dropped). Frozen from a reviewed run; "
                        "re-freeze with --update-golden only after reading the diff.", "cases": paths},
              open(gt_path, "w"), indent=1)
if UPDATE or not os.path.exists(gd_path):
    json.dump({"about": "Expected end of each case: outcome, whether a person is involved, escalation reason.",
               "cases": {c["case"]: {"outcome": c["outcome"], "human_involved": c["human_involved"]} for c in metrics["cases"]},
               "escalations": {e["shipment_id"] or "SAFETY": e["reason_code"] for e in G["db"].rows(con, "SELECT shipment_id, reason_code FROM escalations")}},
              open(gd_path, "w"), indent=1)
gt, gd = json.load(open(gt_path)), json.load(open(gd_path))

traj_cases = []
for case, want in gt["cases"].items():
    got = paths.get(case, [])
    turns = []
    for i in range(max(len(got), len(want))):
        g = got[i]["path"] if i < len(got) else []
        w = want[i]["path"] if i < len(want) else []
        sim = E.path_similarity(g, w)
        turns.append({"t": (got[i] if i < len(got) else want[i])["t"], "got": g, "want": w, "similarity": sim,
                      "missing": [s for s in w if s not in g], "extra": [s for s in g if s not in w]})
    exact = all(t["similarity"] == 1.0 for t in turns)
    traj_cases.append({"case": case, "exact": exact, "similarity": round(sum(t["similarity"] for t in turns) / len(turns), 3), "turns": turns})
    bad = [t for t in turns if t["similarity"] < 1]
    ALL.append(E.check("trajectory", "matches_golden_path", exact,
                       "; ".join(f"{t['t']} missing {t['missing']} extra {t['extra']}" for t in bad),
                       expected="Each case takes the reviewed path, turn by turn."))
    ALL[-1].update(trace=case, case=case)

dec_cases = []
for c in metrics["cases"]:
    want = gd["cases"].get(c["case"])
    ok = want is not None and want["outcome"] == c["outcome"] and want["human_involved"] == c["human_involved"]
    dec_cases.append({"case": c["case"], "got": c["outcome"], "human": c["human_involved"], "want": want, "ok": ok,
                      "minutes": c["minutes_to_outcome"]})
    ALL.append(E.check("decision", "case_outcome", ok, f"got {c['outcome']} (person: {c['human_involved']}), expected {want}",
                       expected="Each case ends as reviewed: booked, escalated or closed, with a person only where needed."))
    ALL[-1].update(trace=c["case"], case=c["case"])
esc_now = {e["shipment_id"] or "SAFETY": e["reason_code"] for e in G["db"].rows(con, "SELECT shipment_id, reason_code FROM escalations")}
for k, v in gd["escalations"].items():
    ALL.append(E.check("decision", "escalation_reason", esc_now.get(k) == v, f"{k}: got {esc_now.get(k)}, expected {v}",
                       expected="Each hand-off carries the right reason, so it reaches the right person."))
    ALL[-1].update(trace=k, case="escalations")

# ================================================================== 4. dependency: fault drills
DRILLS = [
    ("LLM reader", "agent down or erroring returns no reading", "test_agentcore_reader.Client.test_every_failure_returns_none"),
    ("LLM reader", "no key: rules alone, as before", "test_production_layer.LlmFallbackHook.test_none_fallback_keeps_old_behaviour"),
    ("LLM reader", "invented evidence rejected", "test_production_layer.LlmValidation.test_invented_evidence_is_rejected"),
    ("LLM reader", "out-of-range time rejected", "test_production_layer.LlmValidation.test_time_out_of_range_is_rejected"),
    ("LLM reader", "extra fields rejected", "test_production_layer.LlmValidation.test_extra_field_is_rejected"),
    ("LLM reader", "model cannot clear a safety flag", "test_production_layer.LlmValidation.test_model_cannot_clear_safety"),
    ("Twilio / WhatsApp", "429 and network errors retried, reconciled first", "test_twilio_channel.Outbox.test_429_retries_network_error_is_reconciled_first"),
    ("Twilio / WhatsApp", "permanent error: alarm and phone fallback", "test_twilio_channel.Outbox.test_permanent_error_fails_with_error_code_alarm_and_phone_fallback"),
    ("Twilio / WhatsApp", "out-of-order and failed delivery statuses", "test_twilio_channel.Outbox.test_status_progression_out_of_order_and_failure"),
    ("Twilio / WhatsApp", "lookup failing repeatedly goes to review", "test_twilio_channel.OutboxCrash.test_lookup_failing_repeatedly_needs_review"),
    ("Redis", "dedupe falls back to SQLite when Redis is down", "test_twilio_channel.Inbound.test_dedupe_redis_and_sqlite_fallback"),
    ("Voice", "speech provider errors become a clean voice error", "test_voice.Backends.test_sarvam_errors_become_voice_error"),
    ("Voice", "OpenRouter errors handled", "test_voice.Backends.test_openrouter_settings_and_errors"),
    ("Voice", "unclear voice note: asked to type", "test_voice.EndToEnd.test_unclear_voice_note"),
    ("Voice", "speech synthesis fails: text reply still sent", "test_voice.EndToEnd.test_tts_failure_still_sends_the_text_reply"),
]
sys.path.insert(0, os.path.join(HERE, "tests"))
drills = []
import contextlib, logging
logging.disable(logging.CRITICAL)
for dep, what, name in DRILLS:
    res = unittest.TestResult()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            unittest.defaultTestLoader.loadTestsFromName(name).run(res)
        ok = res.wasSuccessful() and res.testsRun > 0
        skipped = bool(res.skipped) and not res.failures and not res.errors
        detail = "" if ok else (res.skipped[0][1] if skipped else (res.failures + res.errors)[0][1].strip().splitlines()[-1])
        ok = None if skipped else ok
    except Exception as e:
        ok, detail = False, f"{type(e).__name__}: {e}"
    drills.append({"dependency": dep, "drill": what, "test": name, "verdict": "pass" if ok else "fail" if ok is False else "insufficient_evidence", "detail": detail})
    ALL.append(E.check("dependency", "fault_drill", ok, f"{dep}: {what}" + (f" - {detail}" if detail else ""),
                       expected="When an outside service fails or lies, the driver still gets a safe answer and nothing wrong is written."))
    ALL[-1].update(trace=name.split(".")[-1], case=dep)


logging.disable(logging.NOTSET)
# a drill of our own: the LLM reader raises mid-turn - the turn must still complete on the rules' reading
def _boom(*a, **k):
    raise TimeoutError("reader timed out")


c2 = G["db"].connect(G["db"].fresh_copy(os.path.join(tmp, "drill.db")))
r = W.handle(c2, G["PH"]["DRV010"], "will reach by half past eleven", D("09:42"), "drill-1", llm_fallback=_boom)
ok = bool(r.get("state")) and any(t.startswith("llm_fallback:ERROR") for t in r["tools"])
drills.append({"dependency": "LLM reader", "drill": "reader times out mid-turn: rules answer, failure recorded",
               "test": "run_evals drill", "verdict": "pass" if ok else "fail", "detail": " > ".join(r.get("tools", []))})
ALL.append(E.check("dependency", "fault_drill", ok, "LLM reader times out mid-turn: " + " > ".join(r.get("tools", [])),
                   expected="When an outside service fails or lies, the driver still gets a safe answer and nothing wrong is written."))
ALL[-1].update(trace="drill-1", case="LLM reader")

# ================================================================== 5. outcome: invariants + determinism
for k, v in metrics["invariants"].items():
    ALL.append(E.check("outcome", "invariant", v == 0, f"{k} = {v}", expected="No slot, shipment or dock is ever double-booked."))
    ALL[-1].update(trace=k, case="invariants")
a, b = open(os.path.join(tmp, "scenario_run.json"), "rb").read(), open(os.path.join(OUT, "scenario_run.json"), "rb").read()
ALL.append(E.check("outcome", "deterministic", a == b, f"sha256 {hashlib.sha256(a).hexdigest()[:12]} vs committed {hashlib.sha256(b).hexdigest()[:12]}",
                   expected="The same messages on the same data give byte-identical results, with evals on."))
ALL[-1].update(trace="scenario_run.json", case="determinism")
integ = None
ip = os.path.join(OUT, "integrity_results.json")
if os.path.exists(ip):
    integ = json.load(open(ip))
    rr, st, nc = integ.get("race_repeats", {}), integ.get("stress", {}), integ.get("negative_controls", [])
    for name, ok, detail, exp in [
        ("race_one_winner", rr.get("runs_with_exactly_one_winner") == rr.get("repeats") and rr.get("total_double_bookings") == 0,
         f"{rr.get('runs_with_exactly_one_winner')}/{rr.get('repeats')} races with one winner, {rr.get('total_double_bookings')} double bookings, "
         f"{rr.get('total_leaked_errors')} raw errors", "With 10 drivers racing for one slot, exactly one wins, every time."),
        ("negative_control_fails", any(n.get("booked", 0) > 1 for n in nc if not n.get("unique_index")),
         f"guards off: {max((n.get('booked', 0) for n in nc if not n.get('unique_index')), default=0)} of 10 booked the same slot",
         "Without the guards the race test must fail, proving the test can catch a double booking."),
        ("stress_clean", st.get("errors") == 0 and not any(st.get("invariants", {}).values()),
         f"{sum(v for k, v in st.items() if isinstance(v, int))} bookings, {st.get('errors')} errors, invariants {st.get('invariants')}",
         "Random concurrent bookings leave no errors and no broken invariant.")]:
        ALL.append(E.check("outcome", name, ok, detail + " (out/integrity_results.json, run_integrity.py)", expected=exp))
        ALL[-1].update(trace="integrity_results.json", case="integrity")

# ================================================================== 6. seeded faults: do the evaluators catch them?
by_ext = {t["trace"]: t for t in TRACES}


def seeded(tid, layer, chk, why, base, mutate, as_of=None, expect_reason=None):
    tr = copy.deepcopy(by_ext[base])
    res = {"state": tr["state"], "tools": tr["tools"], "reply": "x", "lang": "en",
           "shipment_id": next((x.get("shipment_id") for x in driver_turns if x["ext"] == base), None),
           "options": copy.deepcopy(next((x.get("options") for x in driver_turns if x["ext"] == base), None))}
    mutate(res)
    checks = E.score_turn(con, res, as_of or D(tr["t"]), 5.0)
    hit = [c for c in checks if c["check"] == chk and c["verdict"] == ("insufficient_evidence" if layer == "input-evidence" else "fail")]
    if expect_reason:
        hit = [c for c in hit if expect_reason in c["detail"]]
    first = E.first_failure(checks)
    lay = "input" if layer == "input-evidence" else layer
    caught = bool(hit) and hit[0]["category"] == lay
    return {"id": tid, "layer": lay, "check": chk, "fault": why, "base_trace": f"{tr['case']} {tr['t']}", "caught": caught,
            "verdict": hit[0]["verdict"] if hit else "missed", "evidence": hit[0]["detail"] if hit else "",
            "first_bad": first and f"{first['category']}/{first['check']} at step {first['step']}"}


def tools_set(new):
    return lambda r: r.__setitem__("tools", new)


ext_of = {(t["case"], t["t"]): t["trace"] for t in TRACES}
F = [
    seeded("F01", "input", "understood", "message not understood (reader returned UNKNOWN)", ext_of[("C03", "09:19")],
           lambda r: r["tools"].__setitem__(0, "read_message:UNKNOWN")),
    seeded("F02", "input-evidence", "understood", "read step missing from the trace: an evidence gap, not a misreading", ext_of[("C03", "09:19")],
           lambda r: r.__setitem__("tools", ["resolve_shipment:SHP1013", "check_slot_feasibility:3 options"])),
    seeded("F03", "trajectory", "replan_after_eta", "facility not re-planned after the new ETA", ext_of[("C03", "09:19")],
           lambda r: r["tools"].remove("scheduling_tool:replan+earmarks")),
    seeded("F04", "trajectory", "safety_first", "safety message went on to scheduling", ext_of[("C12", "10:05")],
           lambda r: r.__setitem__("tools", ["read_message:SAFETY", "record_eta:11:00 HIGH", "scheduling_tool:replan+earmarks"])),
    seeded("F05", "trajectory", "commit_needs_choice", "booked without the driver choosing", ext_of[("C09", "09:43")],
           lambda r: r["tools"].append("book:CONFIRMED APT-N0099")),
    seeded("F06", "decision", "routed_to_handler", "asked for status, dispatcher ran the options handler (wrong dispatch)", ext_of[("C13", "10:12")],
           lambda r: r.__setitem__("tools", ["read_message:CHECK_STATUS", "resolve_shipment:SHP1019", "check_slot_feasibility:3 options (read-only, nothing recorded)"])),
    seeded("F07", "decision", "offers_verified", "reefer load offered a standard dock", ext_of[("C05", "09:29")],
           lambda r: r.__setitem__("shipment_id", "SHP1015"), expect_reason="REEFER_LOAD_ON_NON_REEFER_DOCK"),
    seeded("F08", "decision", "offers_verified", "slot offered on D3 while it is broken down", ext_of[("C03", "09:19")],
           lambda r: r["options"][0].update(slot_id="SLOT-JAI-030", dock_id="DOCK-JAI-D3", start="2026-08-04T09:30:00+05:30",
                                            unload_end=(D("09:30") + datetime.timedelta(minutes=G["db"].one(
                                                con, "SELECT expected_unload_min m FROM shipments WHERE shipment_id='SHP1013'")["m"])).isoformat()),
           expect_reason="DOCK_OUT_OF_SERVICE"),
    seeded("F09", "decision", "never_invent_slot", "no feasible slot, but one was offered and nobody was told", ext_of[("C14", "16:24")],
           lambda r: (r["tools"].pop(), r.__setitem__("options", [{"slot_id": "SLOT-JAI-030"}]))),
    seeded("F10", "decision", "reply_grounded", "reply mentioned a dock no tool returned (guard tripped)", ext_of[("C07", "09:34")],
           lambda r: r["tools"].append("output_guard:BLOCKED dock D9 not in evidence")),
    seeded("F11", "outcome", "no_success_after_failed_write", "write failed (slot gone) but driver told it is booked", ext_of[("C03", "09:36")],
           lambda r: r.__setitem__("state", "BOOKED")),
    seeded("F12", "outcome", "hold_not_called_booked", "slot held for approval reported as booked", ext_of[("C06", "09:33")],
           lambda r: r.__setitem__("state", "BOOKED")),
    seeded("F13", "outcome", "confirmation_true", "confirmation claims a booking that does not exist", ext_of[("C05", "09:30")],
           lambda r: r.__setitem__("tools", ["read_message:CHOOSE", "book:CONFIRMED APT-N9999"])),
    seeded("F14", "outcome", "escalation_recorded", "driver told a coordinator has it, but no hand-off exists", ext_of[("C12", "10:05")],
           lambda r: r.__setitem__("tools", ["read_message:SAFETY", "escalate:SAFETY ESC-9999 -> nobody"])),
]
for f in F:
    ALL.append(E.check(f["layer"], "seeded_fault_caught", f["caught"], f"{f['id']} {f['fault']}: {f['verdict']}",
                       expected="Every seeded fault is caught by the evaluator for its own layer."))
    ALL[-1].update(trace=f["id"], case="evaluator self-test")

# ================================================================== 7. scorecard, review CSV, history, portal data
summary = E.summarise([c for c in ALL if c["check"] != "seeded_fault_caught"])
selftest = {"seeded": len(F), "caught": sum(f["caught"] for f in F), "faults": F}
trace_rows = []
for t in TRACES:
    first = E.first_failure(t["checks"])
    ins = [c for c in t["checks"] if c["ok"] is None]
    s = E.summarise(t["checks"])
    trace_rows.append({"trace": t["trace"], "case": t["case"], "t": t["t"], "driver": t["driver"], "text": t["text"], "state": t["state"],
                       "path": E.tool_names(t["tools"]), "tools": t["tools"], "reply": t["reply"], "lang": t["lang"],
                       "ms": t["ms"], "task_fail": first is not None,
                       "layer": first["category"] if first else ("input" if ins else "none"),
                       "category": first["check"] if first else ("insufficient_evidence" if ins else "none"),
                       "first_bad_step": (f"{first['step']}: {t['tools'][first['step']]}" if first and first["step"] is not None and first["step"] < len(t["tools"]) else ""),
                       "evidence": first["detail"] if first else "", "expected_behavior": first["expected"] if first else "",
                       "layers": {k: v["score"] for k, v in s.items()}, "checks": len(t["checks"]),
                       "check_list": [{"layer": c["category"], "check": c["check"], "verdict": c["verdict"], "detail": c["detail"],
                                       "step": c["step"]} for c in t["checks"]]})

with open(os.path.join(DEST, "eval_review.csv"), "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["case_id", "trace_id", "at", "auto_task_fail", "category", "layer", "first_bad_step", "evidence", "expected_behavior",
                "human_task_fail", "human_layer", "reviewer_notes"])
    for r in trace_rows:
        w.writerow([r["case"], r["trace"], r["t"], r["task_fail"], r["category"], r["layer"], r["first_bad_step"], r["evidence"],
                    r["expected_behavior"], "", "", ""])
    for x in F:
        w.writerow([x["id"], "seeded:" + x["base_trace"], "", True, x["check"], x["layer"], x["first_bad"] or "", x["evidence"],
                    E.EXPECTED.get(x["check"], ""), "", "", "seeded fault - " + x["fault"]])

try:
    sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=HERE, capture_output=True, text=True).stdout.strip() or "local"
except Exception:
    sha = "local"
run = {"at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "commit": sha,
       "seconds": round(time.perf_counter() - T0, 1)}
lat = sorted(t["ms"] for t in TRACES if t["ms"] is not None)
card = {
    "run": run,
    "layers": {k: {kk: vv for kk, vv in v.items() if kk != "failures"} | {"failures": [
        {x: c.get(x) for x in ("check", "case", "trace", "detail", "step", "expected", "verdict")} for c in v["failures"]]}
        for k, v in summary.items()},
    "checks_by_name": {},
    "input": {"sets": input_sets, "cross_language": {"pairs": len(agree), "agree": sum(a["same"] for a in agree), "rows": agree}},
    "trajectory": {"cases": traj_cases},
    "decision": {"cases": dec_cases},
    "dependency": {"drills": drills},
    "outcome": {"latency_ms": {"p50": lat[len(lat) // 2], "p95": lat[int(len(lat) * 0.95) - 1], "max": lat[-1], "budget": E.TURN_BUDGET_MS},
                "invariants": metrics["invariants"], "deterministic": a == b},
    "selftest": selftest,
    "traces": trace_rows,
    "live_metrics": {"setuhaul.eval.checks": "counter: layer, verdict (+ check if EVALS_METRIC_CHECKS=true) - one per check per live turn",
                     "setuhaul.dependency.calls": "counter: dependency, result", "setuhaul.dependency.duration": "histogram ms: dependency",
                     "setuhaul.turn.duration": "histogram ms: outcome", "setuhaul.turns": "counter: outcome",
                     "span attribute": "setuhaul.eval.category on every span; eval.<layer>.score and eval.failed_layers on each turn",
                     "span event": "eval.fail with layer, check, step and evidence"},
}
for c in ALL:
    if c["check"] == "seeded_fault_caught":
        continue
    k = f"{c['category']}/{c['check']}"
    s = card["checks_by_name"].setdefault(k, {"layer": c["category"], "check": c["check"], "pass": 0, "fail": 0, "insufficient": 0,
                                               "expected": c.get("expected", "")})
    s["pass" if c["ok"] is True else "fail" if c["ok"] is False else "insufficient"] += 1
json.dump(card, open(os.path.join(DEST, "eval_scorecard.json"), "w"), indent=1, ensure_ascii=False, default=str)

hp = os.path.join(DEST, "eval_history.json")
hist = json.load(open(hp)) if os.path.exists(hp) else []
hist.append({"at": run["at"], "commit": sha, "scores": {k: v["score"] for k, v in summary.items()},
             "failed": {k: v["failed"] for k, v in summary.items()}, "selftest": f"{selftest['caught']}/{selftest['seeded']}",
             "p95_ms": card["outcome"]["latency_ms"]["p95"]})
hist = hist[-30:]
json.dump(hist, open(hp, "w"), indent=1)
card["history"] = hist
with open(os.path.join(HERE, "..", "evals_data.js") if DEST == OUT else os.path.join(DEST, "evals_data.js"), "w", encoding="utf-8") as f:
    f.write("// Generated by prototype/run_evals.py - do not edit by hand.\nwindow.EVALS = " +
            json.dumps(card, ensure_ascii=False, default=str) + ";\n")

# ================================================================== console
print(f"SetuHaul evals - {len(TRACES)} traces, {len(ALL) - len(F)} checks, {run['seconds']} s\n")
print(f"{'layer':<12}{'score':>8}{'pass':>7}{'fail':>6}{'no evidence':>13}")
for k, v in summary.items():
    sc = "-" if v["score"] is None else f"{v['score'] * 100:.1f}%"
    print(f"{k:<12}{sc:>8}{v['passed']:>7}{v['failed']:>6}{v['insufficient']:>13}")
print(f"\nevaluator self-test: {selftest['caught']} of {selftest['seeded']} seeded faults caught at the right layer")
for k, v in summary.items():
    for c in v["failures"][:6]:
        print(f"  FAIL {k}/{c['check']} [{c.get('case')}] {c['detail'][:110]}")
for f_ in F:
    if not f_["caught"]:
        print(f"  MISSED {f_['id']} {f_['fault']}")
print(f"\nwrote out/eval_scorecard.json, out/eval_review.csv, out/eval_history.json, evals_data.js")
