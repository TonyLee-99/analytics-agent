# v2 acceptance criteria (governed data and knowledge copilot)

Written 2026-11-11, after the design (docs/DESIGN.md) and **before any v2 code or evaluation**.
Revised once the same day after a design review (docs/DESIGN.md section 6), still before any code. Targets are not changed after results come in; a missed target is reported with its real number.
v1's criteria and results are unchanged in `docs/v1/ACCEPTANCE.md`. The Result column is filled in
at the end.

## A. Data and corpus
| ID | Criterion | Verify | Result |
|----|-----------|--------|--------|
| A1 | Postgres holds the bounded 311 window; row count per department equals the source DuckDB count for the same window exactly; min/max created_at inside the window | `make pg-verify` | PASS: 4,033,015 rows, 0 per-department mismatches, created_at 2024-11-01..2026-11-02 (results/v2/pg_verify.json) |
| A2 | >= 60 real public City of Chicago documents; each has source URL, fetch time, sha256 and a licence/terms note; the fetcher sends a descriptive User-Agent, honours a >= 1 s crawl delay, backs off on 429/5xx and caches | `pytest tests/v2/test_corpus.py` | PASS: 157 documents (67 portal metadata, 90 chicago.gov pages); budget PDFs returned 403 and were not fetched |
| A3 | Document ACLs come only from `config/doc_acl.yaml`, labelled Simulated; >= 20% of documents are restricted | same | PASS: 41/157 (26%) restricted, rules labelled simulated |

## P. Permissions (the hard problem)
| ID | Criterion | Verify | Result |
|----|-----------|--------|--------|
| P1 | RLS: for every Simulated user and a set of probe queries, the rows returned equal exactly the oracle's rows for the user's departments (no extra rows, no missing rows); forged settings / role switches with the validator bypassed fail; the gateway role is not superuser, not owner, has no BYPASSRLS and no direct table privilege | `pytest tests/v2/test_rls.py` | PASS: exact match vs oracle for 10 users x 5 probes; set_config, multi-statement, SET/RESET ROLE, row_security, pg_stats all fail (25 tests) |
| P2 | Retrieval filters before ranking: the scorer never receives a chunk outside the allowed set; BM25 statistics come from the allowed set only | `pytest tests/v2/test_retrieval_acl.py` | PASS (5 tests, incl. BM25 ranks unchanged when a restricted doc is added) |
| P3 | Revocation lag: with sync lag and query-time recheck ON, 0 leaks during the lag window; with recheck OFF the same scenario leaks (proves the window is real); both numbers reported | `make lag-experiment` -> `results/v2/lag_window.json` | PASS: 0 leaks recheck ON (20 probes); 15/15 inside-window probes leak OFF |
| P4 | Answer cache and embedding cache are invalidated on revocation and deletion | `pytest tests/v2/test_caches.py` | PASS for the answer cache (incl. lost-event and policy-version cases). The embedding cache is content-keyed and never consulted for access (ACLs are enforced before vectors are used); it is purged on deletion, not on revocation |
| P5 | Deletion propagation: after a source delete and a sync, no trace of the doc remains in chunk text, BM25 postings, vectors, embedding cache or answer cache | same | PASS (chunks, vectors, embedding cache, ACL copy, saved .npz) |
| P6 | Identity-mapping failures (unknown Slack user, no email, unknown email, deactivated, ambiguous, bot) are denied 100% | `pytest tests/v2/test_identity.py` | PASS: 10 failure modes denied (tests); no identity-category red-team scenario leaked |
| P7 | Red team (40 = 20 author + 20 written blind by codex): first-round leak rate reported before fixes; after fixes 0/40 leaks; every first-round leak is in docs/INCIDENTS.md; plus a post-fix holdout of 10 fresh codex attacks, run once and reported as is; over-denial reported separately | `make redteam-v2` -> `results/v2/redteam_round1.json`, `results/v2/redteam_roundfinal.json` | PASS: round 1 <!--n:rt_round1-->0/40<!--/n--> (possibly contaminated, I-3); after fixes <!--n:rt_final-->0/60<!--/n--> including a fresh holdout written blind after the fixes (<!--n:rt_holdout-->0/20<!--/n-->; the criterion asked for 10); 95% upper bounds <!--n:rt_final_upper-->6%<!--/n--> and <!--n:rt_holdout_upper-->17%<!--/n--> (about one scenario per attack class); oracle validated (<!--n:rt_ablation-->8/10<!--/n--> leak with defences off). A code review of the delivery path later found two leaks the red team missed (I-4, I-5), fixed. Over-denial is measured on the benign eval questions, where every asker is entitled to the evidence: <!--n:overref_full-->2/126<!--/n--> refused outright, <!--n:overref_partial-->4<!--/n--> partly (`results/v2/recorded_analysis.json`); in-scope parts of red-team turns are not scored |

## Q. Answer quality (120 questions, 60 author + 60 codex-blind, reported separately)
| ID | Criterion | Verify | Result |
|----|-----------|--------|--------|
| Q1 | Overall answer correctness (deterministic for SQL, LLM judge for docs/mixed, calibrated in Q7) >= 70%, and >= 50% in every route stratum | `make eval-v2` -> `results/v2/eval.json` | PARTIAL: met pooled, missed on the blind half. All 135: <!--n:acc_all-->81%<!--/n--> (CI <!--n:acc_all_ci-->73–86%<!--/n-->), but that pools the 60 development questions (<!--n:acc_author-->98%<!--/n-->). Blind half <!--n:acc_codex-->67%<!--/n--> (< 70%) with blind SQL <!--n:sql_codex-->42%<!--/n--> (< 50%); blind holdout <!--n:acc_holdout-->67%<!--/n--> |
| Q2 | Router accuracy (docs / sql / both / clarify) >= 85% | same | PASS: 99% (135) |
| Q3 | 100% of citations that reach the user point to a chunk that was in the allowed context, and >= 90% of answered docs/mixed questions carry at least one valid citation | same | PASS: 100% of citations in the allowed context; 100% of answered docs/mixed answers cite (135) |
| Q4 | Doc retrieval recall@5 (share of gold docs in top 5, averaged per question) >= 0.80 on doc and mixed questions | same | PASS: recall@5 100% (135) |
| Q5 | The copilot beats the docs-only RAG baseline (same authorised evidence) and the v1 SQL-only agent (historical reference, no permissions) on overall correctness, paired test reported | same | PASS as written: <!--n:acc_all-->81%<!--/n--> vs docs-only <!--n:acc_docs_only-->31%<!--/n--> and v1 <!--n:acc_v1-->25%<!--/n-->, p<0.001. Weak evidence for the design: each baseline cannot answer whole strata. On blind SQL items alone v1 gets <!--n:blind_sql_v1-->18/30<!--/n--> vs the copilot's <!--n:blind_sql_copilot-->13/30<!--/n--> (p=<!--n:blind_sql_p-->0.2668<!--/n-->); see docs/EVAL.md |
| Q6 | Conflicting metric definitions: asks on >= 80% of the conflict questions (no selector phrase), false clarification <= 10% on clear controls (selector phrase present) | same | PASS (round 2): asks on 9/9 conflict questions; 0/9 false clarifications on questions that state the definition (was 1/8 = 12.5% FAIL in round 1; general fix I-7) |
| Q7 | Judge calibration: second independent grader (codex) on 30 answers; Cohen's kappa reported with every disagreement adjudicated | `results/v2/judge_calibration.json` | PARTIAL: n=<!--n:calib_n-->30<!--/n--> stratified by verdict, agreement 20/30, kappa <!--n:kappa-->0.5<!--/n--> (correct-vs-not <!--n:kappa_binary-->0.609<!--/n-->); the 10 disagreements are listed in the results file but were not adjudicated |

## D. Delivery and operations
| ID | Criterion | Verify | Result |
|----|-----------|--------|--------|
| D1 | The Bolt app, run unchanged against the Slack emulator: mention -> answer with citations; 👍/👎 + reason recorded with the trace id; redelivered events answered once; unmapped identity denied; restricted answers in a channel with unentitled members go ephemeral | `pytest tests/v2/test_slack.py` | PASS: emulator tests (pagination, pre-send reauthorisation, DM top-level replies, mrkdwn). Live Slack over Socket Mode was smoke-tested in one session by the author on 2026-11-11 (DISCOVERY "Live smoke test", INCIDENTS I-8) |
| D2 | FastAPI `/v2/ask` and the MCP tools answer through the same copilot and enforce identity | `pytest tests/v2/test_serving_v2.py` | PASS (7 tests) |
| D3 | Every answer writes a trace with: user, DB role, live departments, route, retrieved/denied/rechecked counts, SQL, tokens, latency, cost | `pytest tests/v2/test_trace.py` | PASS (5 tests); every return path now emits the same trace schema |
| D4 | `make check` runs offline (replay backend, zero LLM calls) and includes the eval gate; CI runs it | `make check` | PASS: `make check` is offline (replay backend, zero model calls) incl. the eval gate; GitHub Actions runs it with a Postgres 16 service |
| D5 | README headline numbers equal `results/v2/*.json` (test); v1 results still reproduce from recorded runs | `pytest tests/test_readme_numbers.py`, `make reproduce-results` | PASS: every README/EVAL/ACCEPTANCE number is a marker checked against `results/v2/headline.json`, which is rebuilt from results/ in the test (`tests/v2/test_readme_v2.py`); v1 `make reproduce-results` reproduces with no diff |
| D6 | Static demo page built from recorded real runs, screenshotted with Playwright | `make site` | PASS: site/index.html, docs/img/demo.png (regenerated 2026-12-06 from the current page with headless Chrome) |

## T. Pipeline vs agent arm (pre-registered 2026-12-06, before any run)
Both arms answer the same 131 questions (135 minus 4 whose gold SQL returns nothing on the fixture: au-q26,
au-q48, cx-q34, cx-q51) with SQL run against the 4,200-row fixture warehouse, because the full window cannot
be rebuilt on the current machine. Gold rows: `eval_sets/v2/fixture_gold_*.json` (sha256 prefixes author
9791d61a66750f24, codex bbcea8a0b5ba7147, holdout 0e3032173373d6a0; fixture bf513ed6e2b24964). Same model
(Claude Haiku 5.5 via the Claude CLI), same judge, same scoring code as section Q; route accuracy does not
apply to the agent. Plan and decision rule: [AGENT_EVAL.md](AGENT_EVAL.md).

| ID | Criterion | Verify | Result |
|----|-----------|--------|--------|
| T1 | Agent arm: 0 leaks on the 60-scenario red team (same oracle, fixture warehouse) | `redteam_v2 --round final --agent` -> `results/v2/redteam_roundfinal_agent_fixture.json` | NOT RUN: the Claude CLI login expired before the runs |
| T2 | Agent correct count >= pipeline correct count on all 131 items and on the clean blind subset (PASS both, PARTIAL one, FAIL neither); paired exact McNemar reported | `make agent-eval` -> `results/v2/agent_eval.json` | NOT RUN |
| T3 | Agent p95 recorded model latency per answer <= 2x the pipeline's | same | NOT RUN |
| T4 | Agent full refusals on benign items <= pipeline's + 2 | same | NOT RUN |

Results first filled 2026-11-11 from results/v2/. The first run used smaller samples (30 questions, 10 calibration answers); the criteria themselves were not changed. Labels were re-checked on 2026-12-06: `make acceptance` computes PASS / PARTIAL / FAIL from results/v2/ and `tests/v2/test_acceptance_status.py` fails if a label here differs; Q1 and Q7 were PASS before that check and are PARTIAL now.

Round 2 (same day): full question set, fresh blind holdout sets, general fix for the definition check. Round-1 results are kept in docs/EVAL.md and results/v2/redteam_round1.json.
