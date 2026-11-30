"""Five-layer evals: the rules flag what they should, pass what they should, and never change a turn.

Also runs run_evals.py end to end (into a temp folder) and checks the evaluator self-test: every seeded
fault caught at its own layer, determinism held, no failures outside the known held-out misses.
"""
import copy, json, os, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
from setuhaul import db, evals as E, workflow as W
from setuhaul.clock import ts

D = lambda hm: ts(f"2026-08-04T{hm}:00+05:30")


def verdicts(checks, name):
    return [c["verdict"] for c in checks if c["check"] == name]


class Rules(unittest.TestCase):
    GOOD = ["read_message:REPORT_DELAY", "resolve_shipment:SHP1013", "record_eta:11:00 MEDIUM",
            "scheduling_tool:replan+earmarks", "check_slot_feasibility:3 options"]

    def test_good_path_passes_every_trajectory_rule(self):
        self.assertTrue(all(c["ok"] for c in E.trajectory_checks(self.GOOD)))

    def test_trajectory_faults(self):
        skip = [t for t in self.GOOD if not t.startswith("scheduling_tool")]
        self.assertEqual(verdicts(E.trajectory_checks(skip), "replan_after_eta"), ["fail"])
        unsafe = ["read_message:SAFETY", "record_eta:11:00 HIGH"]
        self.assertEqual(verdicts(E.trajectory_checks(unsafe), "safety_first"), ["fail"])
        nochoice = ["read_message:REPORT_DELAY", "book:CONFIRMED APT-N0001"]
        self.assertEqual(verdicts(E.trajectory_checks(nochoice), "commit_needs_choice"), ["fail"])
        loop = ["read_message:ASK_OPTIONS"] + ["check_slot_feasibility:1 options"] * 3
        self.assertEqual(verdicts(E.trajectory_checks(loop), "no_loops"), ["fail"])
        asked = ["read_message:REPORT_DELAY", "ask:ETA", "record_eta:11:00 HIGH"]
        self.assertEqual(verdicts(E.trajectory_checks(asked), "ask_then_wait"), ["fail"])
        dup = ["dedupe:SUPPRESSED (same as x)", "read_message:CHOOSE"]
        self.assertEqual(verdicts(E.trajectory_checks(dup), "short_circuit_alone"), ["fail"])

    def test_first_bad_step_points_at_the_step(self):
        c = E.trajectory_checks(["read_message:SAFETY", "record_eta:11:00 HIGH"])
        self.assertEqual(E.first_failure(c)["step"], 1)

    def test_routing_catches_wrong_dispatch(self):
        r = {"state": "OPTIONS_SHOWN", "tools": ["read_message:CHECK_STATUS", "check_slot_feasibility:3 options (read-only, nothing recorded)"]}
        self.assertEqual(verdicts(E.decision_checks(None, r, D("10:00")), "routed_to_handler"), ["fail"])
        r["tools"] = ["read_message:CHECK_STATUS", "get_booking_status:OK"]
        self.assertEqual(verdicts(E.decision_checks(None, r, D("10:00")), "routed_to_handler"), ["pass"])

    def test_missing_evidence_is_not_a_failure(self):
        r = {"state": "OPTIONS_SHOWN", "tools": ["resolve_shipment:SHP1013"], "lang": "en"}
        self.assertEqual(verdicts(E.input_checks(r), "understood"), ["insufficient_evidence"])
        s = E.summarise(E.input_checks(r))["input"]
        self.assertEqual((s["failed"], s["insufficient"]), (0, 1))

    def test_success_claimed_after_failed_write(self):
        r = {"state": "BOOKED", "tools": ["read_message:CHOOSE", "book:OPTION_GONE (TAKEN)"]}
        self.assertEqual(verdicts(E.outcome_checks(None, r, D("09:36")), "no_success_after_failed_write"), ["fail"])
        r["state"] = "OPTIONS_SHOWN"
        self.assertEqual(verdicts(E.outcome_checks(None, r, D("09:36")), "no_success_after_failed_write"), ["pass"])

    def test_spans_have_a_layer(self):
        self.assertEqual(E.span_category("node.read"), "input")
        self.assertEqual(E.span_category("capacity.commit"), "decision")
        self.assertEqual(E.span_category("llm.read"), "dependency")
        self.assertEqual(E.span_category("driver_turn"), "outcome")
        self.assertEqual(E.span_category("node.whatever"), "trajectory")


class Oracle(unittest.TestCase):
    """The independent slot re-check, on the real snapshot."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.con = db.connect(db.fresh_copy(os.path.join(cls.tmp, "w.db")))
        phone = db.one(cls.con, "SELECT phone FROM drivers WHERE driver_id='DRV013'")["phone"]
        cls.r = W.handle(cls.con, phone, "I am late by one hour.", D("09:19"), "t-1")

    def test_real_offers_verify(self):
        self.assertTrue(self.r["options"])
        for o in self.r["options"]:
            self.assertEqual(E.verify_option(self.con, self.r["shipment_id"], o, D("09:19")), [], o["slot_id"])

    def test_reefer_load_on_standard_dock(self):
        p = E.verify_option(self.con, "SHP1015", self.r["options"][0], D("09:19"))
        self.assertIn("REEFER_LOAD_ON_NON_REEFER_DOCK", p)

    def test_before_the_truck_can_arrive(self):
        p = E.verify_option(self.con, self.r["shipment_id"], self.r["options"][0], D("09:19"), eta=D("15:00"))
        self.assertIn("START_BEFORE_TRUCK_CAN_ARRIVE", p)

    def test_scoring_never_changes_the_turn(self):
        before = copy.deepcopy(self.r)
        E.score_turn(self.con, self.r, D("09:19"), 3.0)
        self.assertEqual(self.r, before)

    def test_llm_reader_failure_is_survived(self):
        phone = db.one(self.con, "SELECT phone FROM drivers WHERE driver_id='DRV010'")["phone"]

        def boom(*a, **k):
            raise TimeoutError("down")
        r = W.handle(self.con, phone, "will reach by half past eleven", D("09:42"), "t-2", llm_fallback=boom)
        self.assertTrue(r["state"])
        self.assertIn("llm_fallback:ERROR TimeoutError", r["tools"])


class LangSmith(unittest.TestCase):
    """Live LangSmith feedback per layer, and the account setup script (dry run: nothing is sent)."""

    def test_feedback_per_layer_on_the_current_run(self):
        import uuid
        from unittest import mock
        from setuhaul import tracing
        sent = []

        class Client:
            def create_feedback(self, run_id, key, **kw):
                sent.append((key, kw.get("score"), kw.get("value")))

        class RT:
            id, trace_id, metadata, tags, client = uuid.uuid4(), uuid.uuid4(), {}, [], Client()
        checks = E.trajectory_checks(["read_message:SAFETY", "record_eta:11:00 HIGH"]) + E.input_checks(
            {"tools": ["read_message:SAFETY"], "lang": "en"})
        with mock.patch.dict(os.environ, {"LANGSMITH_TRACING": "true"}), \
                mock.patch("langsmith.run_helpers.get_current_run_tree", return_value=RT()):
            tracing.record_evals(checks)
        keys = {k for k, _, _ in sent}
        self.assertTrue({"eval_input", "eval_trajectory", "eval_pass", "eval_fail"} <= keys, sent)
        self.assertIn(("eval_fail", 0, "trajectory/safety_first"), sent)
        self.assertIn(("eval_pass", 0.0, None), sent)

    def test_setup_script_dry_run(self):
        p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "scripts", "langsmith_setup.py"), "--dry-run"],
                           capture_output=True, text=True, timeout=300, env={**os.environ, "LANGSMITH_API_KEY": ""})
        self.assertEqual(p.returncode, 0, p.stderr[-1500:])
        d = json.load(open(os.path.join(HERE, "out", "langsmith_payload.json")))
        self.assertEqual(sum(r["name"] == "driver_turn" for r in d["runs"]), 26)
        self.assertEqual(len(d["datasets"][0]["examples"]), 78)
        self.assertGreaterEqual(len(d["charts"]), 8)
        self.assertEqual([("code_evaluators" in r, "evaluators" in r) for r in d["rules"]], [(True, False), (False, True), (False, True)])
        for c in d["charts"][1:]:
            self.assertIn(c["chart_type"], ("line", "bar", "table", "kpi", "top-k", "pie"))
            for s in c["series"]:
                self.assertTrue(s["filters"]["session"])


class CodeEvaluator(unittest.TestCase):
    """The inline LangSmith code evaluator agrees with the in-app trajectory and routing checks."""

    def test_agrees_with_the_app(self):
        import runpy
        ev = runpy.run_path(os.path.join(HERE, "evals", "langsmith", "code_evaluator.py"))["perform_eval"]
        cases = [Rules.GOOD, ["read_message:SAFETY", "record_eta:11:00 HIGH"], ["read_message:REPORT_DELAY", "book:CONFIRMED X"],
                 [t for t in Rules.GOOD if not t.startswith("scheduling_tool")], ["dedupe:SUPPRESSED (same as x)"]]
        for tools in cases:
            app = all(c["ok"] for c in E.trajectory_checks(tools))
            self.assertEqual(ev({"outputs": {"tools": tools}})["ls_trajectory"], int(app), tools)
        wrong = ["read_message:CHECK_STATUS", "check_slot_feasibility:3 options (read-only, nothing recorded)"]
        self.assertEqual(ev({"outputs": {"tools": wrong}})["ls_routing"], 0)


class EndToEnd(unittest.TestCase):
    def test_run_evals(self):
        out = tempfile.mkdtemp()
        p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "run_evals.py")], capture_output=True, text=True,
                           env={**os.environ, "EVALS_OUT": out}, timeout=300)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        card = json.load(open(os.path.join(out, "eval_scorecard.json")))
        self.assertEqual(card["selftest"]["caught"], card["selftest"]["seeded"])
        self.assertTrue(card["outcome"]["deterministic"])
        for layer in ("trajectory", "decision", "dependency", "outcome"):
            self.assertEqual(card["layers"][layer]["failed"], 0, card["layers"][layer]["failures"])
        # the only known misses are held-out reader gaps; seen messages must all read right
        self.assertEqual(card["input"]["sets"]["seen"]["exact"], card["input"]["sets"]["seen"]["messages"])
        self.assertTrue(os.path.exists(os.path.join(out, "eval_review.csv")))


if __name__ == "__main__":
    unittest.main()
