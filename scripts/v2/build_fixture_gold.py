"""Gold rows for the eval questions on the 4,200-row fixture warehouse (tests/v2/fixtures/sr_sample.csv.gz).

The full 4.03M-row window cannot be rebuilt on this machine (its source extract is gone and re-downloading it
exceeds the disk budget), so new live runs (the agent-arm comparison, docs/AGENT_EVAL.md) execute SQL against
the fixture instead. The frozen gold SQL is re-executed there, restricted to each asker's departments exactly as
build_gold.py does for the full window. Items whose fixture gold is empty or all zero are marked excluded (an
empty gold cannot tell a right query from a wrong one) and counted.

    uv run python scripts/v2/pg_load.py --fixture --db copilot_fixture
    uv run python scripts/v2/build_fixture_gold.py      # -> eval_sets/v2/fixture_gold_<set>.json
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1].parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_gold import jsonable  # noqa: E402

from analytics_agent.copilot.identity import Directory  # noqa: E402
from analytics_agent.copilot.settings import V2_EVAL_SETS  # noqa: E402
from analytics_agent.copilot.warehouse import oracle_query  # noqa: E402

FIXTURE_ADMIN_DSN = os.environ.get("AA_PG_FIXTURE_ADMIN_DSN", "host=localhost port=5433 user=postgres dbname=copilot_fixture")
FIXTURE = ROOT / "tests" / "v2" / "fixtures" / "sr_sample.csv.gz"
SETS = ["questions_author", "questions_codex", "questions_holdout"]


def main() -> int:
    st = Directory.from_config().state
    summary = {}
    for name in SETS:
        path = V2_EVAL_SETS / f"{name}.jsonl"
        items = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        gold = {"set": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "fixture_sha256": hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), "items": {}}
        n = excl = 0
        for q in items:
            if not q.get("gold_sql"):
                continue
            n += 1
            depts = st.data_departments(q["user"])
            r = oracle_query(q["gold_sql"], depts, admin_dsn=FIXTURE_ADMIN_DSN)
            rows = [[jsonable(v) for v in row] for row in r.rows]
            empty = r.ok and (not rows or all(v in (None, 0) for row in rows for v in row))
            excluded = (not r.ok) or empty
            excl += excluded
            gold["items"][q["id"]] = {"ok": r.ok, "error": r.error, "columns": r.columns, "rows": rows,
                                      "depts": sorted(depts), "excluded": excluded,
                                      "why_excluded": ("error: " + r.error) if not r.ok else ("empty or all zero"
                                                                                               if empty else "")}
        (V2_EVAL_SETS / f"fixture_gold_{name}.json").write_text(json.dumps(gold, indent=1))
        summary[name] = {"with_gold_sql": n, "excluded": excl, "usable": n - excl}
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
