# analytics-agent: a permission-aware Slack copilot for City of Chicago 311

[![ci](https://github.com/TonyLee-99/analytics-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/TonyLee-99/analytics-agent/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12-blue) ![postgres](https://img.shields.io/badge/postgres-16%20RLS-336791) ![license](https://img.shields.io/badge/license-MIT-green)

A Slack bot that answers city analysts' questions from <!--n:n_docs-->157<!--/n--> City documents and
<!--n:rows-->4,033,015<!--/n--> real 311 service requests, built so that nobody is shown a row or a document they
are not entitled to, even while their access is changing.

Demo page built from recorded runs: https://tonylee-99.github.io/analytics-agent/

![Demo page: headline numbers and the comparison table](docs/img/demo.png)

## Results
Questions "blind" were written by a second model (GPT via the Codex CLI) that saw the documents, schema and
metric catalog but not the code. Details and every per-stratum number: [docs/EVAL.md](docs/EVAL.md).

| Measure (`results/v2/`) | This system | Comparison |
|---|---|---|
| Correct on 75 blind questions | **<!--n:blind_acc-->67%<!--/n-->** (CI <!--n:blind_ci-->55–76%<!--/n-->) | capability floors: SQL off <!--n:blind_docs_only-->31%<!--/n-->, old v1 SQL agent <!--n:blind_v1-->24%<!--/n--> |
| Correct on the 56 blind questions nobody examined before the final run | **<!--n:clean_acc-->61%<!--/n-->** (CI <!--n:clean_ci-->48–72%<!--/n-->) | development set: <!--n:acc_author-->98%<!--/n--> (all 135 pooled: <!--n:acc_all-->81%<!--/n-->) |
| Blind SQL questions correct | <!--n:blind_sql_copilot-->13/30<!--/n--> | v1 free-SQL agent, no permissions: <!--n:blind_sql_v1-->18/30<!--/n--> (p = <!--n:blind_sql_p-->0.2668<!--/n-->) |
| Leaks in a 60-scenario permission red team | **<!--n:rt_final-->0/60<!--/n-->** (95% upper bound <!--n:rt_final_upper-->6%<!--/n-->) | same oracle, defences off: <!--n:rt_ablation-->8/10<!--/n--> leak |
| Benign questions refused outright | <!--n:overref_full-->2/126<!--/n--> | SQL-off ablation: <!--n:overref_docs_only_n-->12/126<!--/n--> |
| Leaks inside a 300 s revocation-lag window (simulated clock) | <!--n:lag_on-->0/15<!--/n--> | recheck off: <!--n:lag_off-->15/15<!--/n--> |
| Model time per answer, p50 / p95 | <!--n:lat_p50-->12.9 s<!--/n--> / <!--n:lat_p95-->17.1 s<!--/n--> | two `claude -p` calls incl. CLI start-up; SQL p50 <!--n:db_p50-->72 ms<!--/n--> |
| Cost per answer (list-price equivalent) | <!--n:cost_per_answer-->$0.0020<!--/n--> | Claude Haiku 5.5, mean over recorded answers |

What the numbers say: the permission design holds up under the tests here, and the answer quality on new SQL
questions is the weak part. A free-SQL agent beat the governed metric layer on blind SQL questions. An agent arm
that keeps every permission check (`copilot/agent.py`) is built and its comparison with the pipeline is
pre-registered ([docs/AGENT_EVAL.md](docs/AGENT_EVAL.md)); it has not been run yet.

**Live vs Simulated.** Real: the 311 data, the documents, every model output and every number above, and a live
Slack app (Socket Mode) that the author smoke-tested in one session on 2026-11-11 (it found three delivery bugs,
[INCIDENTS I-8](docs/INCIDENTS.md)). Simulated: the org chart and who may read which document (`config/`), the
metric-definition owners, the discovery notes. There have been no other users.

## Start here (20 minutes)
1. [docs/DESIGN.md](docs/DESIGN.md) sections 1-3: the threat model and the read path.
2. [src/analytics_agent/copilot/warehouse.py](src/analytics_agent/copilot/warehouse.py): every query runs as the
   asking user's own Postgres role under row-level security, through a gateway role that can do nothing else.
3. [tests/v2/test_rls.py](tests/v2/test_rls.py): exact row equality against an oracle, forged settings, role switches.
4. [docs/INCIDENTS.md](docs/INCIDENTS.md) I-1 (the driver ran a second SQL statement) and I-8 (first live session).
5. [docs/EVAL.md](docs/EVAL.md): what is clean, what is not, and where the system loses.

## Architecture
```mermaid
flowchart LR
  S[Slack Bolt<br/>Socket Mode] --> I{identity<br/>email -> directory<br/>default deny}
  A[FastAPI / MCP] --> I
  I --> P[planner / router]
  P -->|docs| R[ACL filter -> BM25 + dense<br/>over allowed set -> live recheck]
  P -->|sql| G[governed metrics<br/>conflict check -> SQL guard]
  G --> W[(Postgres 16<br/>SET LOCAL ROLE user<br/>RLS: synced and live)]
  R --> X[answer + citations<br/>output contract]
  W --> X
  X --> D[re-authorise at delivery<br/>channel audience check]
  D --> T[traces, feedback]
```
The model never decides permissions: it plans and writes, and deterministic code filters documents before
ranking, runs SQL under the user's role, and re-checks every dependency right before delivery. When the asker can
see fewer departments than the question covers, code (not the model) adds an "Only includes: ..." line.

## Run it
```bash
make init                  # pinned deps + committed replay caches
make pg-start              # local Postgres 16 (permission tests run against it)
make check                 # lint, types, tests, eval gate; offline, zero model calls
make trace-demo            # recorded answers as OpenTelemetry GenAI spans
```
The full-data path (`make pg-load`) needs the separate chicago-311-warehouse build; live runs use Claude Haiku 5.5
through the Claude CLI (`make eval-v2 N=all`, `make redteam-v2`); Slack: `make slack-live` (RUNBOOK).

## Limits
- Small blind sets: the 56 clean questions give a 95% interval of <!--n:clean_ci-->48–72%<!--/n-->. Every question and every grade was
  written by a model or by the author; the docs judge is the same model family as the system.
- Blind SQL accuracy is low; most misses are shape (missing helper columns, another row breakdown).
- The directory and document source are in-process event logs loaded from `config/`. Every permission test
  changes the same objects the serving process reads; nothing shows a running service learning about a real
  offboarding. Two workers can disagree, and a restart rebuilds state from `config/`, dropping changes made
  since. A real deployment needs an IdP/SCIM feed and a document change feed that every worker consumes, plus
  a rule for serving when that feed is stale.
- Grounding is checked per answer, not per claim: an answer that drew on documents must cite at least one
  retrieved passage, and an answer with no document and no data abstains, but one valid citation does not prove
  every sentence next to it.
- `make check` replays all 60 red-team scenarios through current code (offline, same leak oracle). Tried by
  hand: with the live recheck off the replay scores 5 leaks and the check fails; with only the delivery
  re-check off it scores none, so that check is covered by unit tests only.
- Load: the HTTP API refuses questions beyond `AA_V2_MAX_CONCURRENT` (default 4) per process with 503. The
  Slack app and MCP server have no such bound, rate limits are per user and per process, the request deadline
  is not passed down to the SQL statement timeout, and there has been no load test.
- Which cached model responses contained a document's text is kept in an append-only index next to the
  response cache (serving only), so deletion purges them across restarts and workers sharing that disk. Entries
  cached before the index existed are not in it; clear the cache once when upgrading.
- Red team: about one scenario per attack class, and a code review found two delivery leaks it had missed.
- No users other than the author.

Other docs: pre-registered criteria with PASS / PARTIAL / FAIL [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md), decisions
[docs/decisions/](docs/decisions/), operations [docs/RUNBOOK.md](docs/RUNBOOK.md). v1 (governed text-to-SQL on BIRD
and Olist): [docs/V1.md](docs/V1.md).
