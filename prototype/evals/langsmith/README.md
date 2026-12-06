# LangSmith evaluators for SetuHaul

`scripts/langsmith_setup.py` creates these for you. If the API refuses one, set it up by hand in the screen you
reach from **Tracing → setuhaul-evals → Evaluators → + Evaluator**. Each one takes about two minutes.

**Rule of thumb: code grades code, and a judge grades only what the LLM touches.** The decision is deterministic
(feasible slots, booking, hand-off), so it is checked exactly: in the app, with access to the database
(`setuhaul/evals.py`, sent as `eval_*` feedback), and here by a code evaluator. The LLM only *reads* a message
when the rules return UNKNOWN, so that reading, and the reply wording, are what the judges look at.

| Evaluator | Type | Runs on | Sampling | Feedback key |
|---|---|---|---|---|
| setuhaul-trajectory-routing | Code Evaluator | `driver_turn` root runs | 100% | `ls_trajectory`, `ls_routing` (0/1) |
| judge-fallback-reading | LLM-as-a-Judge | root runs tagged `llm_fallback` | 100% | `judge_reading_supported` (true/false) |
| judge-reply-quality | LLM-as-a-Judge | `driver_turn` root runs | 25% | `judge_reply_ok` (true/false) |

## 1. Code Evaluator: trajectory and routing

1. Choose **Create from scratch → Code Evaluator**. Name it `setuhaul-trajectory-routing`.
2. Set the filter to *Root runs only*, with **Name** equal to `driver_turn`, and sampling at 100%.
3. Paste the whole of [`code_evaluator.py`](code_evaluator.py) as the code (Python), then save.
4. Optional: turn on *Apply to past runs* with a date of yesterday, so the replayed turns are scored too.

It re-checks the path rules from `outputs.tools`:
- the message is read first;
- a safety message escalates and stops;
- nothing is booked without a choice;
- the facility is re-planned after a new ETA;
- a question ends the turn;
- there are no loops.

It also checks that the handler that ran matches the intent (catching wrong dispatch).

## 2 and 3. LLM-as-a-Judge

1. Choose **Create from scratch → LLM-as-a-Judge Evaluator**.
2. Copy the prompts and output schema from [`judges.json`](judges.json):
   - the system message is `system`;
   - the human message is `human`, which uses `{{message}}`, `{{reading}}`, `{{reply}}` and `{{steps}}`;
   - the output schema is `schema`, with one boolean and a `reasoning` string.
3. Map the variables:

   | Variable | Maps to |
   |---|---|
   | `message` | Input → `text` |
   | `reading` / `steps` | Output → `tools` |
   | `reply` | Output → `reply` |

4. Use a model whose key is saved under **Settings → Secrets**. The script defaults to Anthropic `claude-haiku-5-5` with `ANTHROPIC_API_KEY`; OpenAI also works.
5. Set the filter and sampling from the table above.

**Calibrating the judges:**
1. Fill the `human_task_fail` and `human_layer` columns in `out/eval_review.csv` for a few dozen traces.
2. Load them through **Create from scratch → From labeled data**.
3. Keep a judge only where it agrees with your reviewers.

## What not to add

- **Decision Model Evaluator:** no model makes decisions here.
- **Trajectory templates:** the path rules above are exact.
- **A judge on booking correctness:** the slot oracle in the app checks offers against the database, which LangSmith cannot see.

The `fallback-reading` judge stays idle until the LLM fallback is switched on: the replayed morning is read entirely by the rules. Switch the fallback on with `READER=anthropic` (needs `ANTHROPIC_API_KEY`) or `READER=agentcore`, as described under *Production layer* in `prototype/README.md`.
