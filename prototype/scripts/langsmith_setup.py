"""Put SetuHaul's five-layer evals into your LangSmith account, with a dashboard.

What it creates (all safe to run again):
  1. Project "setuhaul-evals": one trace per driver turn of the replayed 4 August morning. Each tool step
     is a child run, so the trajectory is visible. Feedback on every trace: eval_input, eval_trajectory,
     eval_decision, eval_outcome (0-1 per layer), eval_pass, and eval_fail per failed check (comment = first
     bad step, evidence, expected). Fault drills are traces named fault_drill with eval_dependency feedback.
  2. Project "setuhaul-evals-selftest": the 14 seeded faults, each with selftest_caught feedback.
  3. Dataset "setuhaul-input-golden" (78 labelled driver messages) and an experiment "input-reader-..." that
     scores the reader field by field (intent, eta, delay_min, choice, safety, lang, exact).
  4. Custom dashboard "SetuHaul Evals": pass rate per layer, failing turns per layer, turns by outcome,
     turn latency, dependency drills, failures by check, reader accuracy.
  5. Online evaluators on the project (evals/langsmith/): a Code Evaluator re-checking trajectory and routing
     on every driver turn (ls_trajectory, ls_routing), and two LLM-as-a-Judge evaluators - the LLM fallback's
     reading (only turns tagged llm_fallback) and reply quality (a 25% sample). Code grades code; judges grade
     only what the LLM touches and the wording. The judges need a model key saved in LangSmith as a workspace
     secret (Settings > Secrets): ANTHROPIC_API_KEY by default, or set JUDGE_PROVIDER=openai and OPENAI_API_KEY.

Run it on a machine that can reach LangSmith, with your own key in the environment (never in a file):

    pip install langsmith==0.15.0 requests
    export LANGSMITH_API_KEY=...            # LangSmith > Settings > API Keys
    export LANGSMITH_ENDPOINT=https://api.smith.langchain.com   # EU: https://eu.api.smith.langchain.com
    python3 -I scripts/langsmith_setup.py                        # ~1 minute

    --dry-run        build everything and write out/langsmith_payload.json, send nothing
    --project NAME   tracing project (default setuhaul-evals)
    --skip-experiment / --skip-dashboard / --skip-evaluators
    JUDGE_PROVIDER=anthropic|openai, JUDGE_MODEL=<model name>   (judge model; defaults below)

Live: set LANGSMITH_TRACING=true and LANGSMITH_PROJECT=setuhaul-evals on the server, and every real turn gets
the same feedback (setuhaul/tracing.py: record_evals), so the dashboard keeps updating.
"""
import argparse, datetime, json, os, subprocess, sys, tempfile, uuid

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from setuhaul import nlu, evals as E
from setuhaul.clock import ts, hhmm
from setuhaul.tracing import mask

ap = argparse.ArgumentParser()
ap.add_argument("--dry-run", action="store_true")
ap.add_argument("--project", default=os.environ.get("LANGSMITH_PROJECT_EVALS", "setuhaul-evals"))
ap.add_argument("--skip-experiment", action="store_true")
ap.add_argument("--skip-dashboard", action="store_true")
ap.add_argument("--skip-evaluators", action="store_true")
A = ap.parse_args()
ENDPOINT = os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com").rstrip("/")
LAYERS = ["input", "trajectory", "decision", "dependency", "outcome"]
SENT = {"runs": [], "feedback": [], "datasets": [], "experiments": [], "sections": [], "charts": [], "rules": []}


def say(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ 0. fresh scorecard (same code as the portal)
say("1/6  running the evals (run_evals.py)...")
tmp = tempfile.mkdtemp(prefix="ls_")
p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "run_evals.py")], env={**os.environ, "EVALS_OUT": tmp,
                   "LANGSMITH_TRACING": "false"}, capture_output=True, text=True)
if p.returncode:
    sys.exit("run_evals.py failed:\n" + p.stderr[-2000:])
card = json.load(open(os.path.join(tmp, "eval_scorecard.json")))
say("     " + ", ".join(f"{k} {v['score'] * 100:.1f}%" for k, v in card["layers"].items() if v["score"] is not None))

# ------------------------------------------------------------------ client (real, or a recorder for --dry-run)
if A.dry_run:
    class _Rec:
        def __init__(self):
            self.projects = {}

        def create_feedback(self, run_id, key, **kw):
            SENT["feedback"].append({"run_id": str(run_id), "key": key, **{k: v for k, v in kw.items() if k != "trace_id"}})

        def read_project(self, project_name):
            return type("P", (), {"id": self.projects.setdefault(project_name, str(uuid.uuid4()))})()

        def create_project(self, project_name, **kw):
            return self.read_project(project_name)

        def has_dataset(self, dataset_name):
            return False

    client = _Rec()
else:
    if not os.environ.get("LANGSMITH_API_KEY"):
        sys.exit("Set LANGSMITH_API_KEY in your environment first (LangSmith > Settings > API Keys).")
    from langsmith import Client
    client = Client(api_url=ENDPOINT)


def ensure_project(name, description):
    try:
        return client.read_project(project_name=name)
    except Exception:
        return client.create_project(name, description=description)


# ------------------------------------------------------------------ 1. traces with feedback
def post_tree(project, name, inputs, outputs, steps, start, ms, metadata, tags, run_type="chain"):
    """One root run with a child run per step. Returns the root id."""
    rid = uuid.uuid4()
    end = start + datetime.timedelta(milliseconds=max(ms or 1, 1))
    if A.dry_run:
        SENT["runs"].append({"project": project, "id": str(rid), "name": name, "inputs": inputs, "outputs": outputs,
                             "steps": steps, "metadata": metadata, "tags": tags})
        return rid
    from langsmith.run_trees import RunTree
    root = RunTree(id=rid, name=name, run_type=run_type, inputs=inputs, project_name=project, start_time=start,
                   extra={"metadata": metadata}, tags=tags, client=client)
    step_ms = (end - start) / max(len(steps), 1)
    for i, (sname, value) in enumerate(steps):
        s0 = start + step_ms * i
        ch = root.create_child(name=sname, run_type="tool", inputs={"step": i}, start_time=s0)
        ch.end(outputs={"result": value}, end_time=s0 + step_ms)
    root.end(outputs=outputs, end_time=end)
    root.post(exclude_child_runs=False)
    return rid


def fb(run_id, key, score=None, value=None, comment=None):
    kw = {k: v for k, v in {"score": score, "value": value, "comment": comment}.items() if v is not None}
    client.create_feedback(run_id, key, trace_id=run_id, **kw)


say(f"2/6  sending {len(card['traces'])} driver turns to project '{A.project}'...")
proj = ensure_project(A.project, "SetuHaul driver turns scored in five eval layers (input, trajectory, decision, dependency, outcome)")
now = datetime.datetime.now(datetime.timezone.utc)
n = len(card["traces"])
for i, t in enumerate(card["traces"]):
    start = now - datetime.timedelta(minutes=(n - i) * 2)
    steps = [(s.split(":", 1)[0].split(" ", 1)[0], s.split(":", 1)[1] if ":" in s else "") for s in t["tools"]]
    failed = [c for c in t["check_list"] if c["verdict"] == "fail"]
    meta = {"case": t["case"], "scenario_time": t["t"], "outcome": t["state"], "lang": t["lang"], "source": "replay 4 Aug 2026",
            "external_id": t["trace"], "first_failure": f"{t['layer']}/{t['category']}" if t["task_fail"] else "none",
            **{f"eval_{k}": v for k, v in t["layers"].items() if v is not None}}
    rid = post_tree(A.project, "driver_turn", {"text": mask(t["text"]), "case": t["case"]},     # same keys as live turns
                    {"reply": mask(t["reply"] or ""), "state": t["state"], "tools": t["tools"], "lang": t["lang"]},
                    steps, start, t["ms"], meta,
                    [t["case"], "eval:fail" if t["task_fail"] else "eval:pass", "replay"])
    for k, v in t["layers"].items():
        if v is not None:
            fb(rid, f"eval_{k}", score=v)
    fb(rid, "eval_pass", score=0.0 if t["task_fail"] else 1.0)
    for c in failed:
        fb(rid, "eval_fail", score=0, value=f"{c['layer']}/{c['check']}", comment=f"step {c['step']}: {c['detail']}")

for i, d in enumerate(card["dependency"]["drills"]):
    start = now - datetime.timedelta(seconds=(len(card["dependency"]["drills"]) - i) * 20)
    ok = d["verdict"] == "pass"
    rid = post_tree(A.project, "fault_drill", {"dependency": d["dependency"], "drill": d["drill"]}, {"verdict": d["verdict"]},
                    [("drill", d["test"])], start, 5, {"dependency": d["dependency"], "outcome": "DRILL", "source": "fault drill"},
                    ["fault_drill", "eval:pass" if ok else "eval:fail"])
    fb(rid, "eval_dependency", score=1.0 if ok else 0.0, comment=None if ok else d["detail"][:500])

st_proj = A.project + "-selftest"
ensure_project(st_proj, "Seeded faults: each must be caught by its own layer's evaluator")
for i, f in enumerate(card["selftest"]["faults"]):
    rid = post_tree(st_proj, "seeded_fault", {"fault": f["fault"], "into": f["base_trace"]}, {"caught_by": f["check"], "verdict": f["verdict"]},
                    [("evaluate", f["evidence"][:300])], now - datetime.timedelta(seconds=(20 - i) * 10), 5,
                    {"fault_id": f["id"], "layer": f["layer"], "check": f["check"]}, [f["id"], f["layer"]])
    fb(rid, "selftest_caught", score=1.0 if f["caught"] else 0.0, value=f["layer"], comment=f["evidence"][:500])

# ------------------------------------------------------------------ 2. dataset + experiment for the reader
FIELDS = ["intent", "eta", "delay_min", "choice", "safety", "lang"]


def reader(inputs):
    f = nlu.extract(inputs["text"], ts(f"2026-08-04T{inputs['at']}:00+05:30"))
    return {"intent": f.intent, "eta": f.eta and hhmm(f.eta), "delay_min": f.delay_min, "choice": f.choice,
            "safety": f.safety, "urgency_claim": f.urgency_claim, "lang": nlu.detect_lang(inputs["text"], "en")}


def field_eval(name):
    def ev(outputs, reference_outputs):
        if name not in reference_outputs:
            return None
        return {"key": name, "score": int(outputs.get(name) == reference_outputs[name])}
    ev.__name__ = f"field_{name}"
    return ev


def exact(outputs, reference_outputs):
    return {"key": "exact", "score": int(all(outputs.get(k) == v for k, v in reference_outputs.items()))}


gi = E.load_golden("golden_input.json")
DS = "setuhaul-input-golden"
examples = [{"inputs": {"text": g["text"], "at": g["at"]}, "outputs": g["expect"],
             "metadata": {"id": g["id"], "split": part, "source": g["source"]}, "split": part}
            for part in ("seen", "held_out") for g in gi[part]]
if not A.skip_experiment:
    say(f"3/6  dataset '{DS}' ({len(examples)} examples) and reader experiment...")
    if A.dry_run:
        SENT["datasets"].append({"name": DS, "examples": examples})
        SENT["experiments"].append({"dataset": DS, "evaluators": [f"field_{f}" for f in FIELDS] + ["exact"]})
    else:
        if not client.has_dataset(dataset_name=DS):
            client.create_dataset(DS, description="SetuHaul driver messages with labelled intent, time, choice, safety and "
                                                  "language. Splits: seen (scenario + language replay) and held_out.")
            client.create_examples(dataset_name=DS, examples=examples)
        from langsmith import evaluate
        evaluate(reader, data=DS, evaluators=[field_eval(f) for f in FIELDS] + [exact], experiment_prefix="input-reader",
                 description="Rules reader (nlu.extract) against the labelled golden set", max_concurrency=2,
                 metadata={"commit": card["run"]["commit"]})
else:
    say("3/6  experiment skipped")

# ------------------------------------------------------------------ 3. custom dashboard
ROOT = "eq(is_root, true)"


def series(name, project_id, metric=None, feedback_key=None, flt=ROOT, group_by=None):
    s = {"name": name, "filters": {"session": [str(project_id)], "filter": flt}}
    if metric:
        s["metric"] = metric
    if feedback_key:
        s["feedback_key"] = feedback_key
    if group_by:
        s["group_by"] = group_by
    return s


def dashboard(project_id, st_id):
    T = 'eq(name, "driver_turn")'
    charts = [
        {"chart_type": "line", "title": "Pass rate by layer (average 0-1 per turn)",
         "description": "Average eval feedback score per layer on driver turns. 1.0 = every check in that layer passed.",
         "series": [series(l, project_id, "feedback_score_avg", f"eval_{l}", f"and({ROOT}, {T})") for l in LAYERS if l != "dependency"]
                   + [series("dependency (fault drills)", project_id, "feedback_score_avg", "eval_dependency", f'and({ROOT}, eq(name, "fault_drill"))')]},
        {"chart_type": "bar", "title": "Turns failing, by layer",
         "description": "Driver turns with at least one failed check in the layer (feedback score below 1).",
         "series": [series(l, project_id, "run_count", flt=f'and({ROOT}, {T}, and(eq(feedback_key, "eval_{l}"), lt(feedback_score, 1)))')
                    for l in LAYERS if l != "dependency"]},
        {"chart_type": "bar", "title": "Driver turns by outcome",
         "series": [series("turns", project_id, "run_count", flt=f"and({ROOT}, {T})", group_by={"attribute": "metadata", "path": "outcome", "max_groups": 8})]},
        {"chart_type": "line", "title": "Turn latency (s)",
         "series": [series("p50", project_id, "latency_p50", flt=f"and({ROOT}, {T})"), series("p99", project_id, "latency_p99", flt=f"and({ROOT}, {T})")]},
        {"chart_type": "bar", "title": "Failed checks by name",
         "description": "eval_fail feedback, grouped by which layer/check failed.",
         "series": [series("failed checks", project_id, "feedback", "eval_fail", f"and({ROOT}, {T})")]},
        {"chart_type": "line", "title": "Overall: turns with every check passing (0-1)",
         "series": [series("eval_pass", project_id, "feedback_score_avg", "eval_pass", f"and({ROOT}, {T})")]},
        {"chart_type": "line", "title": "Evaluator self-test: seeded faults caught (0-1)",
         "series": [series("caught", st_id, "feedback_score_avg", "selftest_caught")]},
        {"chart_type": "line", "title": "Error rate (driver turns)",
         "series": [series("error rate", project_id, "error_rate", flt=f"and({ROOT}, {T})")]},
    ]
    return charts


if not A.skip_dashboard:
    say("4/6  dashboard 'SetuHaul Evals'...")
    pid = proj.id
    sid = client.read_project(project_name=st_proj).id
    charts = dashboard(pid, sid)
    text = ("**SetuHaul evals: five layers.** Every driver turn is scored: **input** (read right?), **trajectory** (allowed path?), "
            "**decision** (right and safe?), **dependency** (outside services failed safely?), **outcome** (does the reply match the "
            "database?). Open a trace in project `" + A.project + "` to see its steps and its eval feedback; `eval_fail` comments give "
            "the first bad step and the evidence. Reader accuracy per field: Datasets > setuhaul-input-golden > Experiments.")
    if A.dry_run:
        SENT["sections"].append({"title": "SetuHaul Evals"})
        SENT["charts"] = [{"chart_type": "text", "markdown": text}] + charts
    else:
        import requests
        H = {"X-Api-Key": os.environ["LANGSMITH_API_KEY"], "Content-Type": "application/json"}
        if os.environ.get("LANGSMITH_WORKSPACE_ID"):
            H["X-Tenant-Id"] = os.environ["LANGSMITH_WORKSPACE_ID"]
        r = requests.post(f"{ENDPOINT}/api/v1/charts/section", headers=H, timeout=30,
                          json={"title": "SetuHaul Evals", "description": "Five-layer evals for the SetuHaul driver-exception agent", "index": 0})
        r.raise_for_status()
        sec = r.json()["id"]
        made = 0
        r = requests.post(f"{ENDPOINT}/api/v1/charts/create", headers=H, timeout=30,
                          json={"chart_type": "text", "section_id": sec, "markdown": text, "index": 0})
        if r.ok:
            made += 1
        else:
            say(f"     text block skipped ({r.status_code})")
        for i, c in enumerate(charts, 1):
            r = requests.post(f"{ENDPOINT}/api/v1/charts/create", headers=H, timeout=30, json={**c, "section_id": sec, "index": i})
            if r.ok:
                made += 1
            else:
                say(f"     chart '{c['title']}' failed: {r.status_code} {r.text[:300]}")
        say(f"     {made} of {len(charts) + 1} charts created")
else:
    say("4/6  dashboard skipped")

# ------------------------------------------------------------------ 4. online evaluators
EVD = os.path.join(HERE, "evals", "langsmith")
PROVIDER = os.environ.get("JUDGE_PROVIDER", "anthropic").lower()
MODEL_NAME = os.environ.get("JUDGE_MODEL", "claude-haiku-5-5" if PROVIDER == "anthropic" else "gpt-4.1-mini")


def judge_model():
    if PROVIDER == "openai":
        return {"lc": 1, "type": "constructor", "id": ["langchain", "chat_models", "openai", "ChatOpenAI"], "name": "ChatOpenAI",
                "kwargs": {"model_name": MODEL_NAME, "temperature": 0,
                           "openai_api_key": {"lc": 1, "type": "secret", "id": ["OPENAI_API_KEY"]}}}
    return {"lc": 1, "type": "constructor", "id": ["langchain", "chat_models", "anthropic", "ChatAnthropic"], "name": "ChatAnthropic",
            "kwargs": {"model": MODEL_NAME, "temperature": 0, "max_tokens": 400,
                       "anthropic_api_key": {"lc": 1, "type": "secret", "id": ["ANTHROPIC_API_KEY"]}}}


def rules(project_id):
    """Run-rule bodies: one code evaluator, two LLM-as-a-Judge evaluators. Backfilled over the last day so the
    replayed turns are scored too; afterwards they run on new turns as they arrive."""
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)).isoformat()
    code = open(os.path.join(EVD, "code_evaluator.py"), encoding="utf-8").read()
    out = [{"display_name": "setuhaul-trajectory-routing (code)", "session_id": str(project_id), "sampling_rate": 1.0,
            "filter": 'and(eq(is_root, true), eq(name, "driver_turn"))', "backfill_from": since,
            "code_evaluators": [{"code": code, "language": "python"}]}]
    for j in json.load(open(os.path.join(EVD, "judges.json")))["judges"]:
        out.append({"display_name": j["name"] + " (LLM judge)", "session_id": str(project_id), "sampling_rate": j["sampling_rate"],
                    "filter": j["filter"], "backfill_from": since,
                    "evaluators": [{"structured": {"prompt": [["system", j["system"]], ["human", j["human"]]],
                                                   "template_format": "mustache", "schema": j["schema"],
                                                   "variable_mapping": j["variable_mapping"], "model": judge_model()}}]})
    return out


if not A.skip_evaluators:
    say(f"5/6  online evaluators (code + 2 LLM judges, judge model {PROVIDER}:{MODEL_NAME})...")
    bodies = rules(proj.id)
    if A.dry_run:
        SENT["rules"] = bodies
    else:
        import requests
        H = {"X-Api-Key": os.environ["LANGSMITH_API_KEY"], "Content-Type": "application/json"}
        if os.environ.get("LANGSMITH_WORKSPACE_ID"):
            H["X-Tenant-Id"] = os.environ["LANGSMITH_WORKSPACE_ID"]
        have = set()
        try:
            r = requests.get(f"{ENDPOINT}/api/v1/runs/rules", headers=H, params={"session_id": str(proj.id)}, timeout=30)
            have = {x.get("display_name") for x in (r.json() if r.ok else [])}
        except Exception:
            pass
        for b in bodies:
            if b["display_name"] in have:
                say(f"     '{b['display_name']}' already exists: kept")
                continue
            r = requests.post(f"{ENDPOINT}/api/v1/runs/rules", headers=H, json=b, timeout=30)
            if r.ok:
                say(f"     created '{b['display_name']}'")
            else:
                say(f"     '{b['display_name']}' not created: {r.status_code} {r.text[:300]}\n"
                    f"       Set it up by hand instead: prototype/evals/langsmith/README.md")
else:
    say("5/6  evaluators skipped")

# ------------------------------------------------------------------ done
if A.dry_run:
    out = os.path.join(HERE, "out", "langsmith_payload.json")
    json.dump(SENT, open(out, "w"), indent=1, ensure_ascii=False, default=str)
    say(f"6/6  dry run: nothing sent. {len(SENT['runs'])} traces, {len(SENT['feedback'])} feedback, "
        f"{len(SENT['charts'])} dashboard blocks written to out/langsmith_payload.json")
else:
    try:
        client.flush()
    except Exception:
        pass
    web = ENDPOINT.replace("api.smith", "smith").replace("eu.api.smith", "eu.smith")
    say(f"6/6  done. Open {web} > Monitoring > Dashboards > 'SetuHaul Evals', and Tracing > '{A.project}'.")
