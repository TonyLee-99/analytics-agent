"""Derived statistics over the recorded v2 runs (no model calls, no database).

    uv run python scripts/v2/analyze_recorded.py      # -> results/v2/recorded_analysis.json

Everything here is computed from results/v2/runs/*.jsonl, results/v2/eval.json, the red-team round files and
results/v2/llm_ledger.jsonl, so the numbers quoted in docs/EVAL.md can be regenerated and are test-checked:
- blind pooled (60 + 15 written by a second model) and the clean blind subset (items nobody looked at before
  the final run: the holdout plus the codex items outside the round-1 sample);
- per-stratum paired comparisons (the baselines cannot answer some strata at all, so the pooled McNemar
  says little on its own);
- exact binomial bounds for the red-team and clarification counts;
- a rule-based miss table for SQL/mixed items;
- recorded model latency per answer and the cost ledger;
- benign over-refusal: on the eval questions every asker is entitled to the gold evidence, so a refusal there
  is a cost of the permission design (or a miss), never a correct denial.
"""

from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from analytics_agent.eval import copilot_eval as E  # noqa: E402
from analytics_agent.eval.agent_eval import refusal  # noqa: E402

RES = ROOT / "results" / "v2"
SYSTEMS = ("copilot", "docs_only", "v1_sql")
# Round 1 scored a stratified 15 per half plus the four definition controls; the copilot's failures on those
# items were read and some drove fixes (INCIDENTS I-7 came from cx-q57). Only items outside this sample, and the
# holdout written after the fixes, are clean.
ROUND1_CONTROLS = ["cx-q57", "cx-q58", "cx-q59", "cx-q60"]


def clopper_pearson(k: int, n: int, alpha: float = 0.05) -> list[float]:
    """Exact two-sided binomial interval by bisection on the binomial tail (no scipy)."""
    def tail_ge(p: float) -> float:  # P(X >= k)
        return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k, n + 1))

    def tail_le(p: float) -> float:  # P(X <= k)
        return sum(math.comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(0, k + 1))

    def solve(f, target, increasing):
        lo, hi = 0.0, 1.0
        for _ in range(80):
            mid = (lo + hi) / 2
            if (f(mid) < target) == increasing:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    lower = 0.0 if k == 0 else solve(tail_ge, alpha / 2, True)
    upper = 1.0 if k == n else solve(tail_le, alpha / 2, False)
    return [round(lower, 4), round(upper, 4)]


def round1_codex_ids() -> set[str]:
    codex = E.load_items(["questions_codex"], n_per_set=0)
    return {q["id"] for q in E.stratified(codex, 15)} | set(ROUND1_CONTROLS)


def block(rows: list[dict]) -> dict:
    k = sum(r["correct"] for r in rows)
    return {"n": len(rows), "correct": k, "accuracy": round(k / max(1, len(rows)), 4), "ci95": E.wilson(k, len(rows))}


def miss_category(q: dict, r: dict, s: dict) -> str:
    gold = (q.get("gold") or {}).get("rows")
    if r.get("status") != "answered":
        return f"not answered ({r.get('status')})"
    if q["type"] == "mixed" and s["sql_ok"] and not s["judge_ok"]:
        return "document part not judged correct"
    if not r.get("rows"):
        return "no rows (query not expressible or not run)"
    if s["sql_key_value_ok"]:
        return "right key value, other shape (helper columns or layout)"
    if gold is not None and len(r["rows"]) != len(gold):
        return "different row breakdown"
    return "different values"


def main() -> int:
    items = E.load_items(n_per_set=0)
    by_id = {q["id"]: q for q in items}
    seen = round1_codex_ids()
    clean = {q["id"] for q in items if q["set"] == "questions_holdout"
             or (q["set"] == "questions_codex" and q["id"] not in seen)}
    blind = {q["id"] for q in items if q["set"] in ("questions_codex", "questions_holdout")}
    out: dict = {"round1_seen_codex_ids": sorted(seen), "clean_blind_ids": sorted(clean), "systems": {}}

    scored: dict[str, dict[str, dict]] = {}
    for s in SYSTEMS:
        run_, jud = E.load_run(s), E.load_judge(s)
        rows = {}
        for q in items:
            r = run_.get(q["id"], {"status": "missing"})
            sc = E.score_item(q, r, jud.get(q["id"]))
            sc["sql_key_value_ok"] = sc["correct_key_value"] if q["type"] in ("sql", "mixed") else None
            rows[q["id"]] = sc
        scored[s] = rows
        sel = list(rows.values())
        per = {"blind_pooled": block([x for x in sel if x["id"] in blind]),
               "clean_blind": block([x for x in sel if x["id"] in clean]),
               "codex_seen_in_round1": block([x for x in sel if x["id"] in seen])}
        for t in ("docs", "sql", "mixed", "clarify"):
            per[f"blind_{t}"] = block([x for x in sel if x["id"] in blind and x["type"] == t])
            per[f"all_{t}"] = block([x for x in sel if x["type"] == t])
        benign = [q for q in items if q["type"] != "clarify"]
        refs = {q["id"]: refusal(run_.get(q["id"], {"status": "missing"})) for q in benign}
        per["over_refusal_benign"] = {
            "n": len(benign), "full": sum(v == "full" for v in refs.values()),
            "partial": sum(v == "partial" for v in refs.values()),
            "full_rate": round(sum(v == "full" for v in refs.values()) / len(benign), 4),
            "full_ids": sorted(i for i, v in refs.items() if v == "full")}
        out["systems"][s] = per

    paired: dict = {}
    for other in ("docs_only", "v1_sql"):
        for label, ids in (("all", set(by_id)), ("blind", blind), ("clean_blind", clean)):
            for t in ("all", "docs", "sql", "mixed", "clarify"):
                sel = sorted(i for i in ids if t == "all" or by_id[i]["type"] == t)
                if not sel:
                    continue
                a = [scored["copilot"][i]["correct"] for i in sel]
                b = [scored[other][i]["correct"] for i in sel]
                m = E.mcnemar(a, b)
                paired[f"copilot_vs_{other}|{label}|{t}"] = {"n": len(sel), "copilot": sum(a), other: sum(b), **m}
    out["paired_by_stratum"] = paired

    # Failure policy: a copilot item whose call raised (model error, replay miss, DB) was re-run until it
    # produced an answer and only that answer was scored; v1 items that produced no SQL ("failed") are scored as
    # wrong. Scoring v1 the copilot's way (its failed items left out of both systems) shows how much that matters.
    v1_run = E.load_run("v1_sql")
    v1_failed = sorted(i for i, r in v1_run.items() if r.get("status") == "failed")
    keep = [i for i in sorted(blind) if i not in v1_failed]
    sq = [i for i in keep if by_id[i]["type"] == "sql"]
    out["failure_policy"] = {
        "copilot_exceptions_in_final_run": sum(1 for r in E.load_run("copilot").values() if r.get("status") == "exception"),
        "copilot_retries_recorded": False,
        "v1_failed_ids": v1_failed,
        "blind_excluding_v1_failed": {s: block([scored[s][i] for i in keep]) for s in SYSTEMS},
        "blind_sql_excluding_v1_failed": {"n": len(sq), **{s: sum(scored[s][i]["correct"] for i in sq) for s in SYSTEMS},
                                          **E.mcnemar([scored["copilot"][i]["correct"] for i in sq],
                                                      [scored["v1_sql"][i]["correct"] for i in sq])},
    }

    misses = []
    for q in items:
        if q["type"] not in ("sql", "mixed"):
            continue
        s = scored["copilot"][q["id"]]
        if not s["correct"]:
            r = E.load_run("copilot")[q["id"]]
            misses.append({"id": q["id"], "set": q["set"], "type": q["type"], "category": miss_category(q, r, s)})
    cats: dict[str, int] = {}
    for m in misses:
        cats[m["category"]] = cats.get(m["category"], 0) + 1
    out["copilot_sql_mixed_misses"] = {"n": len(misses), "by_category": dict(sorted(cats.items())),
                                       "n_on_author_dev_set": sum(m["set"] == "questions_author" for m in misses),
                                       "items": misses}

    ev = json.loads((RES / "eval.json").read_text())["systems"]["copilot"]
    clar_n = sum(1 for q in items if q["type"] == "clarify")
    clar_k = round(ev["clarify_rate_on_conflicts"] * clar_n)
    rf = json.loads((RES / "redteam_roundfinal.json").read_text())["summary"]
    hold = rf["by_author"]["codex-blind-holdout"]
    out["bounds"] = {
        "redteam_final": {"leaked": rf["leaked"], "n": rf["scenarios"], "ci95": clopper_pearson(rf["leaked"], rf["scenarios"])},
        "redteam_holdout": {"leaked": hold["leaked"], "n": hold["n"], "ci95": clopper_pearson(hold["leaked"], hold["n"])},
        "clarify_on_conflicts": {"k": clar_k, "n": clar_n, "ci95": clopper_pearson(clar_k, clar_n)},
        "scenarios_per_category": round(rf["scenarios"] / max(1, len(rf["by_category"])), 2),
    }

    # recorded model latency: each cached response keeps the latency of the live call that produced it
    lat, cost, db = [], [], []
    for r in E.load_run("copilot").values():
        t = (r.get("trace") or {}).get("totals") or {}
        if t.get("llm_calls"):
            lat.append(t["llm_latency_s"])
            cost.append(t["cost_usd"])
        for sp in (r.get("trace") or {}).get("spans", []):
            if sp.get("name") == "sql" and sp.get("elapsed_ms") is not None:
                db.append(sp["elapsed_ms"])

    def pct(xs, p):
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))], 3) if xs else None

    out["latency_recorded"] = {
        "what": "sum of model-call latencies per copilot answer as recorded at the live call (claude -p, includes "
                "CLI start-up); excludes retrieval and Slack; DB time from the SQL span",
        "n_answers": len(lat), "llm_s_p50": pct(lat, 0.5), "llm_s_p95": pct(lat, 0.95), "llm_s_max": max(lat),
        "db_ms_p50": pct(db, 0.5), "db_ms_p95": pct(db, 0.95), "n_sql": len(db),
        "cost_usd_per_answer_mean": round(statistics.mean(cost), 5), "cost_usd_per_answer_p95": pct(cost, 0.95)}

    led = [json.loads(line) for line in (RES / "llm_ledger.jsonl").read_text().splitlines() if line.strip()]
    groups: dict[str, dict] = {}
    for r in led:
        g = (r.get("tag") or "untagged").split(":")[0]
        x = groups.setdefault(g, {"calls": 0, "cost_usd": 0.0})
        x["calls"] += 1
        x["cost_usd"] += r.get("cost_usd", 0.0)
    out["cost_ledger"] = {"calls": len(led), "cost_usd_list_price_equivalent": round(sum(r.get("cost_usd", 0) for r in led), 3),
                          "by_tag": {k: {"calls": v["calls"], "cost_usd": round(v["cost_usd"], 3)} for k, v in sorted(groups.items())},
                          "note": "claude -p on a subscription: cost is the CLI's list-price figure; nothing was billed"}
    (RES / "recorded_analysis.json").write_text(json.dumps(out, indent=1))
    c = out["systems"]["copilot"]
    print(json.dumps({"blind_pooled": c["blind_pooled"], "clean_blind": c["clean_blind"],
                      "over_refusal": {k: v for k, v in c["over_refusal_benign"].items() if k != "full_ids"},
                      "misses": out["copilot_sql_mixed_misses"]["by_category"], "bounds": out["bounds"],
                      "latency": out["latency_recorded"], "cost": out["cost_ledger"]["calls"]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
