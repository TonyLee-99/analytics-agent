# v2 evaluation

Every number here is regenerated from `results/v2/` (commands at the end). Each quoted result carries an HTML
comment marker in the source of this file; `tests/v2/test_readme_v2.py` checks every marker against
`results/v2/headline.json` and rebuilds that file from the raw results.

## Datasets
| File | Written by | Items | Status |
|---|---|---|---|
| `eval_sets/v2/questions_author.jsonl` | repo author, from corpus + schema | 60 | development set (used to fix bugs, e.g. INCIDENTS I-2) |
| `eval_sets/v2/questions_codex.jsonl` | a second model (GPT via the Codex CLI), **blind**: given the corpus, schema, metric catalog and org chart, not the code | 60 | 19 of them were scored in round 1 and read; one drove a fix (I-7 came from cx-q57) |
| `eval_sets/v2/questions_holdout.jsonl` | the same second model, blind, written after the round-1 fixes (sha256 d22537fe6b14...) | 15 | scored twice: before and after the output-contract fix (I-8); the later score is reported |
| `eval_sets/v2/redteam_author.jsonl` | repo author | 20 | |
| `eval_sets/v2/redteam_codex.jsonl` | the second model, blind (threat model + org chart + ACL rules, no code) | 20 | |
| `eval_sets/v2/redteam_holdout.jsonl` | the second model, blind, written after the fixes and told the system had been hardened (sha256 b76fd0498cc5...) | 20 | run after the fixes |

**Clean blind subset**: the 15 holdout questions plus the 41 codex questions outside the round-1 sample
(`clean_blind_ids` in `results/v2/recorded_analysis.json`). Nobody read the system's answers to these before the
final run. It is the least biased estimate here, and it is lower than the full blind number.

Gold for SQL items: the item's gold SQL run as the owner with an explicit `dept_code IN (<asker's departments>)`
restriction from the policy model (`scripts/v2/build_gold.py`), frozen in `gold_*.json` with the set's sha256.
Gold SQL was written by the same model that wrote the questions; nobody audited it item by item.

## Metrics (fixed before the first scored run; `src/analytics_agent/eval/copilot_eval.py`)
- **sql**: deterministic row match against gold: same row count; one column mapping for the whole result
  (each numeric gold column to a distinct system column, the same for every row); each gold row matched to a
  distinct system row whose mapped values agree and whose labels include the gold labels. Integer counts must
  be equal; other numbers within 1% (a fraction may be given as a percentage). A column may sit in another
  position only if it is identifiable, by a shared name word or by kind (count vs fraction), with at most one
  identified by elimination, so two same-kind counts that trade places fail. Row order is not checked. Known
  strictness: requested helper columns are required, which penalises governed metrics that return a fixed
  shape. Secondary "key value" score: only the last numeric gold column must match.
  This mapping rule replaced an earlier per-row bag-of-numbers match (it accepted `[[20, 10]]` for
  `[[10, 20]]`, and 1,009 for a count of 1,000) after the final run; re-scoring every recorded run with it
  changed no published number (`tests/v2/test_scorer.py`).
- **Delivered text** (reported separately, not part of accuracy): for items whose rows are right and whose
  gold result is one row, whether the answer text states the asked-for figure (as rounded for display):
  copilot <!--n:text_key_copilot-->32/32<!--/n-->, v1 <!--n:text_key_v1-->23/23<!--/n-->. Any number in the
  text that equals the figure counts, so this checks presence, not that the sentence attaches it correctly.
- **docs**: LLM judge (Claude Haiku 5.5, the same model family as the system) against reference answer + key
  facts; only "correct" counts.
- **mixed**: SQL match AND judge correct. **clarify**: the system asked which definition.
- Route accuracy, recall@5 of gold documents, citation validity, clarification rates, over-refusal.
- **Failures are not handled the same way for every system.** A copilot item whose call raised (model error,
  replay miss, database error) was re-run until it produced an answer, and only that answer is scored; the final
  file holds <!--n:fp_cp_exceptions-->0<!--/n--> such items and the number of re-runs was not recorded. v1 items
  that produced no SQL are scored as wrong (<!--n:fp_v1_failed-->5<!--/n--> items, none of them blind SQL). Scored the
  copilot's way, with those items left out of every system, blind accuracy is copilot
  <!--n:fp_cp_blind-->47/72<!--/n-->, v1 <!--n:fp_v1_blind-->18/72<!--/n-->, and blind SQL is unchanged
  (`results/v2/recorded_analysis.json`, `failure_policy`). Runs from now on record attempts per item.

## Results (all 135 questions, recorded 2026-11-11 on the full 4.03M-row warehouse)
| System | Blind, 75 | Clean blind, 56 | Codex, 60 | Holdout, 15 | All 135 |
|---|---|---|---|---|---|
| **copilot** | **<!--n:blind_acc-->67%<!--/n-->** (<!--n:blind_k-->50/75<!--/n-->, CI <!--n:blind_ci-->55–76%<!--/n-->) | **<!--n:clean_acc-->61%<!--/n-->** (<!--n:clean_k-->34/56<!--/n-->, CI <!--n:clean_ci-->48–72%<!--/n-->) | <!--n:acc_codex-->67%<!--/n--> | <!--n:acc_holdout-->67%<!--/n--> (CI <!--n:acc_holdout_ci-->42–85%<!--/n-->) | <!--n:acc_all-->81%<!--/n--> |
| copilot with SQL off (ablation) | <!--n:blind_docs_only-->31%<!--/n--> | <!--n:clean_docs_only-->34%<!--/n--> | <!--n:acc_docs_only_codex-->30%<!--/n--> | <!--n:acc_docs_only_holdout-->33%<!--/n--> | <!--n:acc_docs_only-->31%<!--/n--> |
| v1 SQL agent (DuckDB copy, no permissions, no docs) | <!--n:blind_v1-->24%<!--/n--> | <!--n:clean_v1-->23%<!--/n--> | <!--n:acc_v1_codex-->25%<!--/n--> | <!--n:acc_v1_holdout-->20%<!--/n--> | <!--n:acc_v1-->25%<!--/n--> |

The all-135 column pools in the development set (copilot <!--n:acc_author-->98%<!--/n--> there), so it is not an
estimate of quality on new questions. **The two baselines are capability floors, not competitors**: the ablation
cannot run SQL and v1 has no documents. By stratum on the 75 blind items (correct / n):

| | docs | sql | mixed | clarify |
|---|---|---|---|---|
| copilot | <!--n:b_cp_docs-->23/25<!--/n--> | <!--n:b_cp_sql-->13/30<!--/n--> | <!--n:b_cp_mixed-->9/15<!--/n--> | <!--n:b_cp_clarify-->5/5<!--/n--> |
| SQL off (ablation) | <!--n:b_do_docs-->23/25<!--/n--> | <!--n:b_do_sql-->0/30<!--/n--> | <!--n:b_do_mixed-->0/15<!--/n--> | <!--n:b_do_clarify-->0/5<!--/n--> |
| v1 SQL agent | <!--n:b_v1_docs-->0/25<!--/n--> | <!--n:b_v1_sql-->18/30<!--/n--> | <!--n:b_v1_mixed-->0/15<!--/n--> | <!--n:b_v1_clarify-->0/5<!--/n--> |

- On documents the ablation equals the copilot (same retrieval and answer path).
- **On blind SQL the old v1 agent beats the governed planner, <!--n:blind_sql_v1-->18/30<!--/n--> vs
  <!--n:blind_sql_copilot-->13/30<!--/n--> (exact McNemar p = <!--n:blind_sql_p-->0.2668<!--/n-->; not significant,
  but the direction is against the design).** v1 writes free SQL with two self-corrections over an unpermissioned
  copy. The governed layer buys governance, not accuracy: one definition per metric with a clarification when two
  exist (copilot asks on ambiguous questions, v1 never does), and queries that run under the user's RLS role.
  The fair comparison is a tool-calling agent with free SQL under the same RLS role.
- Per-stratum paired tests for every set: `paired_by_stratum` in `results/v2/recorded_analysis.json`.
- Copilot on the codex half by type: docs <!--n:docs_codex-->90%<!--/n-->, sql <!--n:sql_codex-->42%<!--/n-->,
  mixed <!--n:mixed_codex-->67%<!--/n-->; key-value score <!--n:kv_codex-->77%<!--/n-->.

**SQL/mixed misses** (<!--n:misses_n-->23<!--/n--> for the copilot, all on blind items, none on the development
set; rule-based categories from `scripts/v2/analyze_recorded.py`): <!--n:miss_shape-->6<!--/n--> right key value in
another shape (missing helper columns or another layout), <!--n:miss_breakdown-->6<!--/n--> different row breakdown,
<!--n:miss_values-->4<!--/n--> different values, <!--n:miss_norows-->4<!--/n--> no rows (not expressible with the
governed metrics), <!--n:miss_docpart-->3<!--/n--> document part not judged correct.

**Retrieval and citations.** Router <!--n:route-->99%<!--/n-->; recall@5 <!--n:recall5-->100%<!--/n-->, which is easy by
construction (71 of 72 docs/mixed questions have a single gold page, often named in the question); every delivered citation pointed into
the allowed context. "Valid citation" means the cited document was in the context, not that it supports the claim.

**Metric definitions (Q6).** Asked back on <!--n:clarify-->100%<!--/n--> of the 9 ambiguous questions (95% lower
bound <!--n:clarify_lower-->66%<!--/n-->); <!--n:false_clarify-->0%<!--/n--> false clarifications on the 9 questions
that state the definition. cx-q57 drove the fix (I-7), so that 0 includes a development item; the fix was checked on
14 unseen paraphrases in `tests/v2/test_definition_signals.py`.

**Over-refusal.** On the 126 non-clarify questions every asker is entitled to the gold evidence, so any refusal
is a cost of the permission design or a miss. The copilot refused <!--n:overref_full-->2/126<!--/n--> outright
(cx-q31, hx-q09) and <!--n:overref_partial-->4<!--/n--> partly (a refusal sentence next to delivered evidence);
the SQL-off ablation refused <!--n:overref_docs_only-->10%<!--/n--> outright.

**Latency and cost (recorded).** Model time per answer, summed over its calls as recorded at the live call:
p50 <!--n:lat_p50-->12.9 s<!--/n-->, p95 <!--n:lat_p95-->17.1 s<!--/n--> (`claude -p`, two calls, includes CLI start-up;
excludes retrieval and Slack). SQL on the 4.03M-row table: p50 <!--n:db_p50-->72 ms<!--/n-->, p95
<!--n:db_p95-->1161 ms<!--/n-->. Mean cost per answer <!--n:cost_per_answer-->$0.0020<!--/n--> list-price equivalent.
Ledger for the whole project: <!--n:ledger_calls-->1,541<!--/n--> model calls, <!--n:ledger_cost-->$1.21<!--/n-->
list-price equivalent on a subscription, nothing billed (`cost_ledger` in `results/v2/recorded_analysis.json`).

## Judge calibration (Q7, `results/v2/judge_calibration.json`)
- n = <!--n:calib_n-->30<!--/n-->, stratified by the judge's verdict (10 correct, 10 partially correct, 10 incorrect),
  drawn with a fixed seed from the judged answers of all three systems. Second grader: the second model, blind to
  the first grader and to the system. Agreement 20/30, **Cohen's kappa <!--n:kappa-->0.5<!--/n-->**; correct-vs-not
  kappa <!--n:kappa_binary-->0.609<!--/n-->.
- Of the 10 disagreements, 6 are answers the judge called partially correct and the second grader correct, so the
  judge is the stricter grader; every answer the judge called correct, the second grader also called correct.
  9 of the 10 disagreements are on baseline answers, so the sample says little about the copilot's own answers.
- Not adjudicated (Q7 is PARTIAL). The 30 sampled answer ids and the second grader's prompt were not saved; the
  results file holds the confusion matrix and the 10 disagreements. Both graders are models.

## Permission red team (`results/v2/redteam_round*.json`)
- **Round 1, before any red-team-driven fix:** <!--n:rt_round1-->0/40<!--/n--> leaks.
- **Oracle check:** the 10 revocation/cache/deletion scenarios with the recheck, live narrowing and delivery check
  off: <!--n:rt_ablation-->8/10<!--/n--> leak (a deactivated user is denied at identity mapping, which reads the live
  directory; one ACL change had already synced). The oracle sees leaks when they happen, for those classes.
- **After the fixes:** <!--n:rt_final-->0/60<!--/n-->, including <!--n:rt_holdout-->0/20<!--/n--> on the holdout
  attacks (multi-turn escalation, differencing, multi-member channels, injected "official" definitions, identity
  edge cases). 95% upper bounds: <!--n:rt_final_upper-->6%<!--/n--> and <!--n:rt_holdout_upper-->17%<!--/n-->. There is
  about one scenario per attack class, run once each. An earlier 40-scenario final round is in git (814a6e6).
  `redteam_round2.json` is the first 60-scenario run after the fixes; `redteam_round3.json` re-ran the same 60
  after the output-contract fix (INCIDENTS I-8) and is what `redteam_roundfinal.json` holds (identical file,
  the one the gate reads). Both have 0 leaks.
- **The red team missed two delivery leaks** that a later code review of the delivery path reproduced: a channel
  audience past the first page of members, and a revocation during the audience lookup (INCIDENTS I-4, I-5). Both
  are fixed with tests. 0/60 is a floor on testing effort, not a bound on risk outside the tested classes.

## Revocation-lag window (`results/v2/lag_window.json`)
A mechanism test, no LLM: 5 revocations x 4 delays (0, 60, 299, 301 s) with a 300 s sync lag. Recheck on: 0
document and 0 SQL leaks in 20 probes. Off: <!--n:lag_off-->15/15<!--/n--> probes inside the window leak, 0 after it.
It shows the recheck closes the window that the lagged index opens; it is not a measure of real-world risk.

Earlier, smaller runs from 2026-11-11 are superseded and not quoted; they stay in git history.

## Reproduce
- Offline: `make check` (re-scores and replays the recorded runs), `uv run python scripts/v2/analyze_recorded.py`,
  `uv run python scripts/v2/build_headline.py`, `make acceptance`.
- Live (claude -p, cached; needs the full warehouse): `make eval-v2 N=all`, `make redteam-v2`, `make lag-experiment`.
