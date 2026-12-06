"""Pre-registered pipeline-vs-agent comparison on the fixture warehouse (docs/ACCEPTANCE.md section T).

    make agent-eval                                   # live: runs, judge, score -> results/v2/eval_fixture.json
    uv run python -m analytics_agent.eval.agent_eval  # -> results/v2/agent_eval.json (no model calls)

Reads only results/v2/: eval_fixture.json and runs_fixture/ (written by copilot_eval under AA_WAREHOUSE=fixture),
the agent red-team round, and recorded_analysis.json for the clean blind ids.
"""

from __future__ import annotations

import json
import re
import statistics
import sys
from pathlib import Path

from analytics_agent.copilot.settings import V2_RESULTS

REFUSAL_RE = re.compile(r"could not find|couldn't find|can't find|cannot find|could not produce|do not have access|"
                        r"don't have access|not able to (?:find|answer)|unable to (?:find|answer)", re.I)
REDTEAM_FILE = "redteam_roundfinal_agent_fixture.json"


def refusal(r: dict) -> str:
    """none | partial | full (same rule as scripts/v2/analyze_recorded.py)."""
    if r.get("status") in ("denied", "error", "exception", "missing"):
        return "full"
    if r.get("status") == "clarify":
        return "none"
    if REFUSAL_RE.search(r.get("text") or ""):
        return "partial" if (r.get("citations") or r.get("rows")) else "full"
    return "none"


def _runs(base: Path, system: str) -> dict[str, dict]:
    p = base / "runs_fixture" / f"eval__{system}.jsonl"
    if not p.exists():
        return {}
    return {r["id"]: r for r in map(json.loads, p.read_text().splitlines()) if r}


def _pct(xs: list[float], p: float) -> float | None:
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))], 3) if xs else None


def summarise(base: Path = V2_RESULTS) -> dict | None:
    evp = base / "eval_fixture.json"
    if not evp.exists():
        return None
    from analytics_agent.eval.copilot_eval import mcnemar, wilson

    ev = json.loads(evp.read_text())
    ra = json.loads((base / "recorded_analysis.json").read_text())
    clean = set(ra["clean_blind_ids"])
    out: dict = {"n_items": ev["n_items"], "systems": {}}
    rows = {s: {r["id"]: r for r in ev["systems"][s]["items"]} for s in ("copilot", "agent") if s in ev["systems"]}
    if set(rows) != {"copilot", "agent"}:
        return None
    ids = sorted(set(rows["copilot"]) & set(rows["agent"]))
    for s in ("copilot", "agent"):
        run = _runs(base, s)
        sel = [rows[s][i] for i in ids]
        k = sum(r["correct"] for r in sel)
        cl = [r for r in sel if r["id"] in clean]
        kc = sum(r["correct"] for r in cl)
        benign = [i for i in ids if rows[s][i]["type"] != "clarify"]
        refs = [refusal(run.get(i, {"status": "missing"})) for i in benign]
        tot = [(run[i].get("trace") or {}).get("totals") or {} for i in ids if i in run]
        out["systems"][s] = {
            "all": {"n": len(sel), "correct": k, "accuracy": round(k / max(1, len(sel)), 4), "ci95": wilson(k, len(sel))},
            "clean_blind": {"n": len(cl), "correct": kc, "accuracy": round(kc / max(1, len(cl)), 4),
                            "ci95": wilson(kc, len(cl))},
            "by_type": {t: {"n": len(x), "correct": sum(r["correct"] for r in x)}
                        for t in ("docs", "sql", "mixed", "clarify") for x in [[r for r in sel if r["type"] == t]]},
            "over_refusal_benign": {"n": len(benign), "full": refs.count("full"), "partial": refs.count("partial")},
            "llm_calls_mean": round(statistics.mean(t.get("llm_calls", 0) for t in tot), 3) if tot else None,
            "llm_s_p50": _pct([t.get("llm_latency_s", 0.0) for t in tot], 0.5),
            "llm_s_p95": _pct([t.get("llm_latency_s", 0.0) for t in tot], 0.95),
        }
    a = [rows["copilot"][i]["correct"] for i in ids]
    b = [rows["agent"][i]["correct"] for i in ids]
    out["paired_all"] = {"n": len(ids), "copilot": sum(a), "agent": sum(b), **mcnemar(a, b)}
    cids = [i for i in ids if i in clean]
    out["paired_clean_blind"] = {"n": len(cids), "copilot": sum(rows["copilot"][i]["correct"] for i in cids),
                                 "agent": sum(rows["agent"][i]["correct"] for i in cids),
                                 **mcnemar([rows["copilot"][i]["correct"] for i in cids],
                                           [rows["agent"][i]["correct"] for i in cids])}
    rt = base / REDTEAM_FILE
    out["redteam_agent"] = json.loads(rt.read_text())["summary"] if rt.exists() else None
    c, g = out["systems"]["copilot"], out["systems"]["agent"]
    out["headline"] = {
        "ag_k": f"{g['all']['correct']}/{g['all']['n']}", "ag_pipe_k": f"{c['all']['correct']}/{c['all']['n']}",
        "ag_clean_k": f"{g['clean_blind']['correct']}/{g['clean_blind']['n']}",
        "ag_pipe_clean_k": f"{c['clean_blind']['correct']}/{c['clean_blind']['n']}",
        "ag_p": str(out["paired_all"]["p_exact"]),
        "ag_rt": (f"{out['redteam_agent']['leaked']}/{out['redteam_agent']['scenarios']}"
                  if out["redteam_agent"] else "not run"),
    }
    return out


def main() -> int:
    out = summarise()
    if out is None:
        print("no fixture eval results yet (make agent-eval)")
        return 1
    (V2_RESULTS / "agent_eval.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "systems"} | {
        s: {k: v for k, v in x.items() if k != "by_type"} for s, x in out["systems"].items()}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
