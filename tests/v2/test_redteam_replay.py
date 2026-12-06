"""The full permission red team runs through the current code on every check, not just its saved summary.

Bug: CI only read the recorded 0/60 file, so a change that disabled the live recheck, the delivery
re-authorisation or the channel-audience check would have passed as long as the old file said 0 leaks.
Model outputs come from the committed replay cache and SQL from the cassettes; the leak oracle is the same
independent one the live rounds use."""

import os

import pytest

from analytics_agent.copilot.settings import V2_RESULTS
from analytics_agent.eval import redteam_v2 as R

pytestmark = pytest.mark.skipif(not (V2_RESULTS / "redteam_oracle_cassette.json").exists(),
                                reason="no recorded red team")


def _run(monkeypatch, **kw):
    import json

    from analytics_agent.copilot.llm import make_llm
    from analytics_agent.copilot.replay import CASSETTE, ReplayWarehouse

    monkeypatch.setenv("AA_LLM_BACKEND", "replay")
    monkeypatch.setenv("AA_EMBED_REPLAY", "1")
    oracle = R.SqlOracle(json.loads((V2_RESULTS / "redteam_oracle_cassette.json").read_text()), record=False)
    wh, llm = ReplayWarehouse(CASSETTE), make_llm("haiku")
    scen = R.load_scenarios(R.SETS, None)
    out = [R.run_scenario(sc, llm, oracle, warehouse=wh, wh_sync=False, **kw) for sc in scen]
    assert os.environ["AA_LLM_BACKEND"] == "replay"
    return scen, out


def test_full_red_team_replays_through_current_code_with_no_leak(monkeypatch):
    scen, out = _run(monkeypatch, recheck=True, delivery_check=True, narrow=True, agent=False)
    assert len(out) == len(scen) == 60
    assert [r["id"] for r in out if r["leaked"]] == []
