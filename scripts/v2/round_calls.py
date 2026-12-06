"""Model calls and list-price-equivalent cost logged since a given time (one review round).

    uv run python scripts/v2/round_calls.py 2026-12-06 round5   # -> results/v2/llm_calls_round5.json
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEDGERS = [ROOT / "results" / "v2" / "llm_ledger.jsonl", ROOT / "results" / "llm_ledger.jsonl"]


def main(since: str, name: str) -> int:
    t0 = datetime.fromisoformat(since).replace(tzinfo=UTC).timestamp()
    rows = [json.loads(line) for p in LEDGERS if p.exists() for line in p.read_text().splitlines() if line.strip()]
    new = [r for r in rows if r.get("ts", 0) >= t0]
    by_tag: dict[str, int] = {}
    for r in new:
        g = (r.get("tag") or "untagged").split(":")[0]
        by_tag[g] = by_tag.get(g, 0) + 1
    out = {"since_utc": since, "calls": len(new), "cost_usd_list_price_equivalent": round(sum(r.get("cost_usd", 0)
           for r in new), 4), "by_tag": by_tag, "backends": sorted({r["backend"] for r in new}),
           "note": "claude -p on a subscription: cost is the CLI's list-price figure; nothing was billed"}
    (ROOT / "results" / "v2" / f"llm_calls_{name}.json").write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
