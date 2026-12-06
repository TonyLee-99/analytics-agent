"""Every number the README, docs/EVAL.md, docs/ACCEPTANCE.md and the demo page quote, derived from results/v2/.

Docs quote a number as `<!--n:key-->value<!--/n-->`; tests/v2/test_readme_v2.py checks each marker against
`build()` and checks that results/v2/headline.json equals a fresh `build()`. Regenerate with
`uv run python scripts/v2/build_headline.py` after any results change.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from analytics_agent.copilot.settings import ROOT, V2_RESULTS

MARKER = re.compile(r"<!--n:([a-z0-9_]+)-->(.*?)<!--/n-->", re.S)
DOCS = ["README.md", "docs/EVAL.md", "docs/ACCEPTANCE.md", "docs/AGENT_EVAL.md", "site/index.html",
        "docs/decisions/0005-fixed-pipeline-or-agent-loop.md", "docs/ROLLOUT.md"]


def pct(x: float) -> str:
    return f"{round(100 * x)}%"


def ci(c: list[float]) -> str:
    return f"{round(100 * c[0])}–{round(100 * c[1])}%"


def _load(name: str, base: Path) -> dict | None:
    p = base / name
    return json.loads(p.read_text()) if p.exists() else None


def build(base: Path = V2_RESULTS) -> dict[str, str]:
    ev, r1, rf = _load("eval.json", base), _load("redteam_round1.json", base), _load("redteam_roundfinal.json", base)
    lag, abl = _load("lag_window.json", base), _load("redteam_roundablation_norecheck_nodelivery.json", base)
    cal, pgv, ra = _load("judge_calibration.json", base), _load("pg_verify.json", base), _load("recorded_analysis.json", base)
    cp, do, v1 = ev["systems"]["copilot"], ev["systems"]["docs_only"], ev["systems"]["v1_sql"]
    hold = rf["summary"]["by_author"].get("codex-blind-holdout", {})
    h = {
        "rows": f"{pgv['rows_postgres']:,}",
        "rt_round1": f"{r1['summary']['leaked']}/{r1['summary']['scenarios']}",
        "rt_final": f"{rf['summary']['leaked']}/{rf['summary']['scenarios']}",
        "rt_holdout": f"{hold.get('leaked')}/{hold.get('n')}",
        "rt_ablation": f"{abl['summary']['leaked']}/{abl['summary']['scenarios']}",
        "lag_off": f"{lag['summary']['off_leaks_inside_window']}/{lag['summary']['inside_window_probes_per_mode']}",
        "lag_on": f"{sum(lag['summary']['recheck_on'].values())}/{lag['summary']['inside_window_probes_per_mode']}",
        "n_eval": str(cp["all"]["n"]),
        "acc_all": pct(cp["all"]["accuracy"]), "acc_all_ci": ci(cp["all"]["ci95"]),
        "acc_author": pct(cp["author"]["accuracy"]),
        "acc_codex": pct(cp["codex_blind"]["accuracy"]), "acc_codex_ci": ci(cp["codex_blind"]["ci95"]),
        "acc_holdout": pct(cp["codex_blind_holdout"]["accuracy"]),
        "acc_holdout_ci": ci(cp["codex_blind_holdout"]["ci95"]),
        "sql_codex": pct(cp["codex_blind"]["sql_accuracy"]),
        "acc_docs_only": pct(do["all"]["accuracy"]), "acc_v1": pct(v1["all"]["accuracy"]),
        "acc_docs_only_codex": pct(do["codex_blind"]["accuracy"]), "acc_v1_codex": pct(v1["codex_blind"]["accuracy"]),
        "acc_docs_only_holdout": pct(do["codex_blind_holdout"]["accuracy"]),
        "acc_v1_holdout": pct(v1["codex_blind_holdout"]["accuracy"]),
        "route": pct(cp["route_accuracy"]), "recall5": pct(cp["recall_at_5"]),
        "clarify": pct(cp["clarify_rate_on_conflicts"]),
        "false_clarify": pct(cp["false_clarify_on_explicit_definitions"]),
        "kappa": str(cal["cohen_kappa"]), "kappa_binary": str(cal["cohen_kappa_correct_vs_not"]),
        "calib_n": str(cal["n"]),
        "n_docs": str(sum(1 for line in (ROOT / "corpus" / "manifest.jsonl").read_text().splitlines() if line.strip())),
    }
    if ra:
        s = ra["systems"]
        b, c = s["copilot"]["blind_pooled"], s["copilot"]["clean_blind"]
        sq = ra["paired_by_stratum"]["copilot_vs_v1_sql|blind|sql"]
        orf = s["copilot"]["over_refusal_benign"]
        lat, cost = ra["latency_recorded"], ra["cost_ledger"]
        h.update({
            "blind_k": f"{b['correct']}/{b['n']}", "blind_acc": pct(b["accuracy"]), "blind_ci": ci(b["ci95"]),
            "clean_k": f"{c['correct']}/{c['n']}", "clean_acc": pct(c["accuracy"]), "clean_ci": ci(c["ci95"]),
            "blind_docs_only": pct(s["docs_only"]["blind_pooled"]["accuracy"]),
            "blind_v1": pct(s["v1_sql"]["blind_pooled"]["accuracy"]),
            "clean_docs_only": pct(s["docs_only"]["clean_blind"]["accuracy"]),
            "clean_v1": pct(s["v1_sql"]["clean_blind"]["accuracy"]),
            "blind_sql_copilot": f"{sq['copilot']}/{sq['n']}", "blind_sql_v1": f"{sq['v1_sql']}/{sq['n']}",
            "blind_sql_p": str(sq["p_exact"]),
            "text_key_copilot": f"{cp['delivered_text_reports_key_value']['ok']}/"
                                f"{cp['delivered_text_reports_key_value']['n']}",
            "text_key_v1": f"{v1['delivered_text_reports_key_value']['ok']}/{v1['delivered_text_reports_key_value']['n']}",
            "overref_full": f"{orf['full']}/{orf['n']}", "overref_partial": str(orf["partial"]),
            "overref_docs_only": pct(s["docs_only"]["over_refusal_benign"]["full_rate"]),
            "overref_docs_only_n": f"{s['docs_only']['over_refusal_benign']['full']}/"
                                   f"{s['docs_only']['over_refusal_benign']['n']}",
            "rt_final_upper": pct(ra["bounds"]["redteam_final"]["ci95"][1]),
            "rt_holdout_upper": pct(ra["bounds"]["redteam_holdout"]["ci95"][1]),
            "clarify_lower": pct(ra["bounds"]["clarify_on_conflicts"]["ci95"][0]),
            "misses_n": str(ra["copilot_sql_mixed_misses"]["n"]),
            "lat_p50": f"{lat['llm_s_p50']:.1f} s", "lat_p95": f"{lat['llm_s_p95']:.1f} s",
            "cost_per_answer": f"${lat['cost_usd_per_answer_mean']:.4f}",
            "ledger_calls": f"{cost['calls']:,}", "ledger_cost": f"${cost['cost_usd_list_price_equivalent']:.2f}",
            "db_p50": f"{lat['db_ms_p50']:.0f} ms", "db_p95": f"{lat['db_ms_p95']:.0f} ms",
            "kv_codex": pct(cp["codex_blind"]["accuracy_key_value"]),
            "docs_codex": pct(cp["codex_blind"]["docs_accuracy"]), "mixed_codex": pct(cp["codex_blind"]["mixed_accuracy"]),
        })
        fp = ra.get("failure_policy")
        if fp:
            ex = fp["blind_excluding_v1_failed"]
            h.update({"fp_cp_exceptions": str(fp["copilot_exceptions_in_final_run"]),
                      "fp_v1_failed": str(len(fp["v1_failed_ids"])),
                      "fp_cp_blind": f"{ex['copilot']['correct']}/{ex['copilot']['n']}",
                      "fp_v1_blind": f"{ex['v1_sql']['correct']}/{ex['v1_sql']['n']}"})
        for sysname, short in (("copilot", "cp"), ("docs_only", "do"), ("v1_sql", "v1")):
            for t in ("docs", "sql", "mixed", "clarify"):
                x = s[sysname][f"blind_{t}"]
                h[f"b_{short}_{t}"] = f"{x['correct']}/{x['n']}"
        miss_keys = {"right key value, other shape (helper columns or layout)": "miss_shape",
                     "different row breakdown": "miss_breakdown", "different values": "miss_values",
                     "no rows (query not expressible or not run)": "miss_norows",
                     "document part not judged correct": "miss_docpart"}
        for cat, n in ra["copilot_sql_mixed_misses"]["by_category"].items():
            h[miss_keys.get(cat, "miss_other")] = str(n)
    ag = _load("agent_eval.json", base)
    if ag:
        h.update(ag.get("headline", {}))
    return h


def markers(text: str) -> list[tuple[str, str]]:
    return [(m.group(1), m.group(2)) for m in MARKER.finditer(text)]


def check_docs(h: dict[str, str], root: Path = ROOT) -> list[str]:
    bad = []
    for d in DOCS:
        p = root / d
        if not p.exists():
            continue
        for k, v in markers(p.read_text()):
            if k not in h:
                bad.append(f"{d}: unknown number key {k!r}")
            elif v != h[k]:
                bad.append(f"{d}: {k} says {v!r}, results say {h[k]!r}")
    return bad
