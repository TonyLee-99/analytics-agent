"""docs/ACCEPTANCE.md labels (PASS / PARTIAL / FAIL) equal the labels computed from results/v2."""

import re

from analytics_agent.copilot.settings import ROOT
from analytics_agent.eval.acceptance import statuses

ROW = re.compile(r"^\|\s*([A-Z]+\d+)\s*\|.*\|\s*\**(PASS|PARTIAL|FAIL|NOT RUN)\b", re.M)


def doc_labels() -> dict[str, str]:
    return {m.group(1): m.group(2) for m in ROW.finditer((ROOT / "docs" / "ACCEPTANCE.md").read_text())}


def test_acceptance_labels_match_results():
    docs, computed = doc_labels(), statuses()
    wrong = {k: (docs.get(k), v) for k, v in computed.items() if docs.get(k) != v}
    assert not wrong, f"(doc label, computed label): {wrong}"


def test_every_criterion_has_a_label():
    text = (ROOT / "docs" / "ACCEPTANCE.md").read_text()
    ids = re.findall(r"^\|\s*([A-Z]+\d+)\s*\|", text, re.M)
    assert ids and set(ids) == set(doc_labels()), set(ids) - set(doc_labels())
