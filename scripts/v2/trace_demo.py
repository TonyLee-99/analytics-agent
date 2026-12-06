"""Export three recorded copilot answers (one per route) as OpenTelemetry GenAI spans and print the span tree.

    make trace-demo      # -> results/v2/otel_demo.jsonl (no model calls, no database)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from analytics_agent.copilot.otel import to_otel  # noqa: E402

RUN = ROOT / "results" / "v2" / "runs" / "eval__copilot.jsonl"
OUT = ROOT / "results" / "v2" / "otel_demo.jsonl"


def main() -> int:
    picked: dict[str, dict] = {}
    for line in RUN.read_text().splitlines():
        r = json.loads(line)
        route = (r.get("trace") or {}).get("route")
        if route in ("docs", "sql", "both") and route not in picked:
            picked[route] = r["trace"]
    spans = [s for t in picked.values() for s in to_otel(t)]
    OUT.write_text("".join(json.dumps(s) + "\n" for s in spans))
    for s in spans:
        indent = "" if s["parent_span_id"] is None else "  "
        a = s["attributes"]
        extra = (f"in={a.get('gen_ai.usage.input_tokens')} out={a.get('gen_ai.usage.output_tokens')} "
                 f"live latency {a.get('copilot.llm.latency_s')} s (replayed from cache here)"
                 if "gen_ai.operation.name" in a else
                 f"role={a.get('copilot.db_role')} rows={a.get('db.response.returned_rows')}" if "db.system.name" in a
                 else f"route={a.get('copilot.route')} status={a.get('copilot.status')}" if indent == "" else "")
        ms = (s["end_time_unix_nano"] - s["start_time_unix_nano"]) / 1e6
        print(f"{indent}{s['name']:28s} {ms:9.1f} ms  {extra}")
    print(f"{len(spans)} spans -> {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
