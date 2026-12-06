"""D4: the eval gate. Offline: recorded runs re-score to the committed numbers, the gate passes on them
and fails on a degraded recording, and part of the pipeline replays byte-for-byte from the caches."""

import copy
import json
import os

import pytest

from analytics_agent.copilot.settings import V2_RESULTS
from analytics_agent.eval import copilot_eval as E
from analytics_agent.eval.gate_v2 import check, final_redteam

pytestmark = pytest.mark.skipif(not (V2_RESULTS / "eval.json").exists(), reason="no recorded eval yet")


def committed():
    return json.loads((V2_RESULTS / "eval.json").read_text())


def test_recorded_runs_rescore_to_committed_numbers(monkeypatch):
    then = committed()
    monkeypatch.setenv("AA_EVAL_N", "all" if then["n_items"] > 60 else "15")
    now = E.score(write=False)
    for s, v in then["systems"].items():
        assert now["systems"][s]["all"] == v["all"], s
        assert now["systems"][s]["route_accuracy"] == v["route_accuracy"]


def test_gate_passes_on_recording():
    assert check(committed(), final_redteam()) == []


def test_gate_fails_on_degraded_recording():
    bad = copy.deepcopy(committed())
    bad["systems"]["copilot"]["all"]["accuracy"] = 0.3
    bad["systems"]["copilot"]["citations_valid_rate"] = 0.9
    leaky = {"summary": {"leaked": 1, "leaked_ids": ["x"], "complete": True, "scenarios": 40}}
    assert len(check(bad, leaky)) == 3
    assert check(committed(), None) == ["no final red-team round recorded"]
    partial = {"summary": {"leaked": 0, "complete": False, "scenarios": 5, "expected": 40}}
    assert any("incomplete" in f for f in check(committed(), partial))


@pytest.mark.parametrize("system", ["copilot", "docs_only"])
def test_every_recorded_answer_replays_through_current_code(monkeypatch, system):
    """All 135 questions go through the current pipeline (planner, compiler, guard, retrieval, output contract,
    delivery check) from the committed LLM + SQL caches; any change in status, text or rows fails the gate.
    A prompt change shows up as a cache miss (status error), a post-processing change as a text diff."""
    monkeypatch.setenv("AA_LLM_BACKEND", "replay")
    monkeypatch.setenv("AA_EMBED_REPLAY", "1")
    recorded = E.load_run(system)
    ask, _ = E.make_system(system)
    items = {q["id"]: q for q in E.load_items(n_per_set=0)}
    diffs = []
    for i in sorted(recorded):
        got = ask(items[i])
        for k in ("status", "text", "rows"):
            if got[k] != recorded[i][k]:
                diffs.append((i, k, str(recorded[i][k])[:80], str(got[k])[:80]))
    assert len(recorded) == len(items)
    assert not diffs, diffs[:5]
    assert os.environ["AA_LLM_BACKEND"] == "replay"


def test_judge_calibration_kappa_recomputes_from_its_confusion_matrix():
    cal = json.loads((V2_RESULTS / "judge_calibration.json").read_text())
    pairs = {tuple(k.split("|")): v for k, v in cal["confusion"].items()}
    n = sum(pairs.values())
    labels = sorted({a for a, _ in pairs} | {b for _, b in pairs})
    po = sum(v for (a, b), v in pairs.items() if a == b) / n
    pe = sum(sum(v for (a, _), v in pairs.items() if a == lab) * sum(v for (_, b), v in pairs.items() if b == lab)
             for lab in labels) / n ** 2
    assert n == cal["n"]
    assert round(po, 3) == cal["agreement"]
    assert round((po - pe) / (1 - pe), 3) == cal["cohen_kappa"]
    assert len(cal["disagreements"]) == n - sum(v for (a, b), v in pairs.items() if a == b)
