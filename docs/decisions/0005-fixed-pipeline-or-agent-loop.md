# 0005. Fixed pipeline or agent loop (proposed; decided by a pre-registered run)

**Status.** Proposed. The pipeline stays the default until the comparison in docs/AGENT_EVAL.md has run.

**Context.** On blind SQL questions the fixed pipeline (one plan, one governed query, one answer) got
<!--n:blind_sql_copilot-->13/30<!--/n--> and the v1 free-SQL agent, which has no permission layer,
<!--n:blind_sql_v1-->18/30<!--/n--> (docs/EVAL.md). Most pipeline misses were the shape of the result, which a
second query could fix.

**Options.** (a) Keep the pipeline. (b) An agent loop that may search, query and retry, but only through the
pipeline's own permission code (`copilot/agent.py`): it cannot see a document the retriever filters out, run SQL
outside the guard and the asker's role, or deliver an answer that fails the output contract or re-authorisation.

**Decision rule (fixed before the run).** Switch the default to (b) only if its red team shows 0 leaks, it is at
least 5 points ahead on the clean blind subset, and the paired McNemar test on all 131 fixture items gives
p < 0.05. Otherwise keep (a) and report (b) as measured. Cost and latency are reported either way (T3).
