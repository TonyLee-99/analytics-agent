"""Every v2 number quoted in the README and docs is a marker that equals results/v2 (eval/headline.py)."""

import json
import re

from analytics_agent.copilot.settings import ROOT, V2_RESULTS
from analytics_agent.eval.headline import MARKER, build, check_docs

README_REQUIRED = {"blind_acc", "blind_ci", "clean_acc", "rt_final", "rt_final_upper", "overref_full", "lag_off",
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
    return re.findall(r"\b\d+(?:\.\d+)?%|\b\d+/\d+\b|\b\d{1,3}(?:,\d{3})+\b", text)


def test_readme_has_no_unmarked_result_numbers():
    """A percentage, a k/n count or a large count in the README must come from a marker."""
    assert _unmarked_numbers((ROOT / "README.md").read_text()) == []


def test_unmarked_number_ruler():
    assert _unmarked_numbers("we got 67% and 0/60") == ["67%", "0/60"]
    assert _unmarked_numbers("we got <!--n:x-->67%<!--/n--> and `0/60`") == []
    assert _unmarked_numbers("a 95% upper bound of 6%") == ["6%"]
