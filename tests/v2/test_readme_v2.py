"""Every v2 number quoted in the README and docs is a marker that equals results/v2 (eval/headline.py)."""

import json
import re

from analytics_agent.copilot.settings import ROOT, V2_RESULTS
from analytics_agent.eval.headline import MARKER, build, check_docs

README_REQUIRED = {"blind_acc", "blind_ci", "clean_acc", "rt_final", "rt_final_upper", "overref_full",
                   "overref_docs_only_n", "lag_off", "lag_on", "lat_p50", "lat_p95", "cost_per_answer",
                   "acc_all", "acc_author", "rows"}


def test_headline_json_is_fresh():
    assert json.loads((V2_RESULTS / "headline.json").read_text()) == build(), \
        "results changed: run scripts/v2/build_headline.py"


def test_doc_markers_match_results():
    assert check_docs(build()) == []


def test_readme_quotes_the_headline_numbers():
    keys = {m.group(1) for m in MARKER.finditer((ROOT / "README.md").read_text())}
    assert README_REQUIRED <= keys, README_REQUIRED - keys


def _unmarked_numbers(text: str) -> list[str]:
    text = MARKER.sub("", text)
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"`[^`]*`", "", text)
    text = re.sub(r"\(?https?://\S+", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\b95% (?=upper|lower|interval|confidence|CI)", "", text)  # a confidence level, not a result
    return re.findall(r"\b\d+(?:\.\d+)?%|\b\d+/\d+\b|\b\d{1,3}(?:,\d{3})+\b|\$\d+(?:\.\d+)?", text)


def test_readme_has_no_unmarked_result_numbers():
    """A percentage, a k/n count or a large count in the README must come from a marker."""
    assert _unmarked_numbers((ROOT / "README.md").read_text()) == []


def test_unmarked_number_ruler():
    assert _unmarked_numbers("we got 67% and 0/60") == ["67%", "0/60"]
    assert _unmarked_numbers("we got <!--n:x-->67%<!--/n--> and `0/60`") == []
    assert _unmarked_numbers("a 95% upper bound of 6%") == ["6%"]
    assert _unmarked_numbers("costs $0.0020 per answer") == ["$0.0020"]


def _tracked_docs():
    import subprocess

    out = subprocess.run(["git", "ls-files", "README.md", "docs/*.md", "docs/decisions/*.md"], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout.split()
    return [ROOT / p for p in out if not p.startswith("docs/v1/")]


def test_every_results_path_in_the_docs_exists():
    """Reviewed drift (round 2): ACCEPTANCE pointed to results/v2/redteam.json, which never existed."""
    import glob
    import re

    from analytics_agent.eval.acceptance import statuses

    st = statuses()  # outputs of a pre-registered run may be named before it exists, only while it is NOT RUN
    pending = {"results/v2/agent_eval.json": st["T2"], "results/v2/redteam_roundfinal_agent_fixture.json": st["T1"]}
    missing = []
    for p in _tracked_docs():
        for ref in set(re.findall(r"results/v2/[\w./*\-]+[\w*]", p.read_text())):
            if pending.get(ref) == "NOT RUN":
                continue
            if not glob.glob(str(ROOT / ref)) and not (ROOT / ref).exists():
                missing.append(f"{p.relative_to(ROOT)}: {ref}")
    assert not missing, missing


def test_design_restates_no_eval_sizes():
    """Reviewed drift (round 2): DESIGN section 4 kept old counts (120 questions, 40 scenarios, an adjudication)
    after EVAL moved on. Sizes and results live in docs/EVAL.md and are marker-checked there."""
    import re

    text = (ROOT / "docs" / "DESIGN.md").read_text()
    sec = text[text.index("## 4."):text.index("## 5.")]
    assert not re.findall(r"\b\d+\s+(?:questions|scenarios|answers|attacks)\b", sec)
    assert "adjudicat" not in sec.replace("not adjudicated", "")
