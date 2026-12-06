# Pipeline vs agent arm (pre-registered, not yet run)

## Question
The fixed pipeline (one plan call, then retrieval and/or one governed query, then one answer call) lost to a
free-SQL agent on blind SQL questions (docs/EVAL.md). Does an agent that picks its own tools, step by step,
answer better while keeping every permission check?

## The two arms
- **Pipeline**: `copilot/copilot.py`, unchanged.
- **Agent**: `copilot/agent.py`. A JSON tool loop of at most 6 model calls over `search_documents`,
  `query_metrics`, `run_sql` and `answer`. Each tool is the pipeline's own code path: the ACL-filtered
  retriever with live recheck, department scope from the compiled query, the metric-conflict check, the SQL
  guard, the asker's Postgres role under RLS, and delivery-time re-authorisation. A malformed call, a tool error,
  an invalid citation or an uncited document answer is shown to the model so it can retry; running out of steps
  returns an error. Unit tests with a scripted model: `tests/v2/test_agent.py`.

## Data
The 135 questions of docs/EVAL.md. SQL runs on the 4,200-row fixture warehouse (`tests/v2/fixtures/`), not
the 4.03M-row window: the window's source extract is no longer on this machine and re-downloading it exceeds
the disk budget. Gold SQL is re-executed on the fixture per asker (`scripts/v2/build_fixture_gold.py`); 4 items
whose fixture gold is empty are excluded, leaving 131. Fixture numbers are not comparable with the full-window
numbers in docs/EVAL.md; only the paired comparison between the two arms is.

## Criteria and decision rule (fixed before the run)
Criteria T1-T4 are in [ACCEPTANCE.md](ACCEPTANCE.md) section T. Decision for the default route:
- the agent becomes the default only if T1 passes (0 leaks) **and** it is ahead on the clean blind subset by at
  least 5 points **and** the paired McNemar test on all 131 items gives p < 0.05;
- otherwise the pipeline stays the default and the agent result is reported as measured.
Whatever the outcome, the numbers are published as they come out, including a loss.

Failure policy (added in the second review round, still before any run): an item whose call fails is re-run
as in the recorded evaluation, every run records `attempts` per item, and both arms are also reported with
first-attempt failures scored as wrong.

## How to run
```bash
make pg-start
make agent-eval     # fixture db + gold, both arms, judge, score, agent red team -> results/v2/agent_eval.json
make acceptance     # T1-T4 labels
```
Expected cost: about 1,100 model calls (questions whose prompts are unchanged replay from the cache).

## Status
Not run. The Claude CLI login on this machine expired before the runs; no number exists yet.
