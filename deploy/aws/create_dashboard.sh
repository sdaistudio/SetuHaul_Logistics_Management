#!/bin/bash
# CloudWatch dashboard "SetuHaul-Evals": the five eval layers from live WhatsApp turns.
#   Row 1  pass rate % per layer (input, trajectory, decision, dependency, outcome) and failed checks per layer
#   Row 2  driver turns by outcome, turn time (average and max), escalations
#   Row 3  outside services: calls by result (ok / error) and time per call
#   Row 4  X-Ray: how to open the failing traces (each failed check is an eval.fail span event)
# Needs telemetry on and the ADOT collector (OTEL_COLLECTOR=adot; see deploy/README.md) so metrics reach
# CloudWatch under the SetuHaul namespace. Safe to run again: put-dashboard replaces the same dashboard.
# Usage: deploy/aws/create_dashboard.sh [--dry-run]
. "$(dirname "$0")/common.sh"
check_aws
DASH="SetuHaul-Evals"
NS="SetuHaul"

step "Plan"
cost "CloudWatch dashboard '$DASH' in $REGION" \
     "US\$0.00/month within the free tier (3 dashboards of up to 50 metrics each); US\$3/month otherwise. The metrics it shows are billed by the collector, not by this dashboard: about 20-30 custom metrics at US\$0.30 each after the first 10 free, roughly US\$3-6/month (see deploy/README.md)."
confirm

command -v python3 >/dev/null || die "python3 is needed to build the dashboard (AWS CloudShell has it)."
BODY=$(REGION="$REGION" NS="$NS" python3 - <<'PY'
import json, os
R, NS = os.environ["REGION"], os.environ["NS"]
LAYERS = ["input", "trajectory", "decision", "dependency", "outcome"]


def search(metric, extra="", stat="Sum"):
    q = f'Namespace="{NS}" MetricName="{metric}"' + (" " + extra if extra else "")
    return f"SEARCH('{q}', '{stat}', 300)"


def metric(title, metrics, x, y, w=12, h=6, **props):
    return {"type": "metric", "x": x, "y": y, "width": w, "height": h,
            "properties": {"title": title, "view": "timeSeries", "region": R, "period": 300, "metrics": metrics, **props}}


rate, fails = [], []
for i, l in enumerate(LAYERS, 1):
    p = search("setuhaul.eval.checks", f'layer="{l}" verdict="pass"')
    f = search("setuhaul.eval.checks", f'layer="{l}" verdict="fail"')
    # graded = pass + fail. "No evidence" is left out, and SEARCH's NOT keeps the rate defined when a layer
    # has no failures at all (a fail-only search would return no series and blank the line).
    g = search("setuhaul.eval.checks", f'layer="{l}" NOT verdict="insufficient_evidence"')
    rate += [[{"expression": f"SUM({p})", "id": f"p{i}", "visible": False}],
             [{"expression": f"SUM({g})", "id": f"g{i}", "visible": False}],
             [{"expression": f"100*p{i}/g{i}", "id": f"r{i}", "label": l}]]
    fails += [[{"expression": f"SUM({f})", "id": f"x{i}", "label": l}]]
md1 = ("## SetuHaul evals: five layers, live\n"
       "Every driver turn is scored: **input** (read right?), **trajectory** (allowed path?), **decision** (right and safe?), "
       "**dependency** (outside services failed safely?), **outcome** (does the reply match the database?). "
       "The offline scorecard is the portal's Evals page. Failed checks appear as *eval.fail* events on the turn's X-Ray trace.")
md2 = ("### Find the failing turns\n"
       "CloudWatch > X-Ray traces: open a *driver_turn* span. It carries *setuhaul.eval.<layer>.score*, *setuhaul.eval.failed_layers* "
       "and *setuhaul.eval.pass*; each failure is an *eval.fail* event with the layer, check, first bad step and evidence. "
       "Message text is never recorded; phone numbers are masked.")
body = {"start": "-PT24H", "widgets": [
    {"type": "text", "x": 0, "y": 0, "width": 24, "height": 2, "properties": {"markdown": md1}},
    metric("Pass rate by layer (%)", rate, 0, 2, h=7, yAxis={"left": {"min": 0, "max": 100, "showUnits": False}}),
    metric("Failed checks by layer (per 5 min)", fails, 12, 2, h=7, stacked=True),
    metric("Driver turns by outcome", [[{"expression": search("setuhaul.turns"), "id": "t1"}]], 0, 9, w=8, stacked=True),
    metric("Turn time (ms)", [[{"expression": search("setuhaul.turn.duration", stat="Average"), "id": "d1"}],
                              [{"expression": search("setuhaul.turn.duration", stat="Maximum"), "id": "d2"}]], 8, 9, w=8),
    metric("Escalations to a person", [[{"expression": search("setuhaul.escalations"), "id": "e1"}]], 16, 9, w=8, stacked=True),
    metric("Outside services: calls by result", [[{"expression": search("setuhaul.dependency.calls"), "id": "c1"}]], 0, 15, stacked=True),
    metric("Outside services: time per call (ms, average)",
           [[{"expression": search("setuhaul.dependency.duration", stat="Average"), "id": "c2"}]], 12, 15),
    {"type": "text", "x": 0, "y": 21, "width": 24, "height": 3, "properties": {"markdown": md2}},
]}
print(json.dumps(body))
PY
)
if [ "$DRY_RUN" = 1 ]; then
  say "  [dry-run] dashboard body:"; printf '%s\n' "$BODY" | head -c 1600; say "  ..."
fi
act aws cloudwatch put-dashboard --dashboard-name "$DASH" --dashboard-body "$BODY" >/dev/null
step "Done"
say "  Open: https://$REGION.console.aws.amazon.com/cloudwatch/home?region=$REGION#dashboards/dashboard/$DASH"
say "  Empty at first: data appears once telemetry is on and live turns arrive (metrics flush every 60 s)."
