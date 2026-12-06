"""OpenTelemetry export of copilot traces (GenAI semantic conventions)."""

import json

from analytics_agent.copilot.otel import to_otel

from .helpers import DOCS, mock_llm, small_copilot


def test_spans_follow_genai_conventions_and_hold_no_text(tmp_path, monkeypatch):
    out = tmp_path / "otel.jsonl"
    monkeypatch.setenv("AA_OTEL_JSONL", str(out))
    mq = {"metrics": ["requests"], "dimensions": [], "filters": []}
    cp = small_copilot(tmp_path, llm=mock_llm(route="both", metric_query=mq, answer="42 requests; see [S1]."))
    a = cp.ask("maria", "how many pothole requests and how are they fixed?")
    spans = [json.loads(x) for x in out.read_text().splitlines()]
    assert spans == to_otel(a.trace)
    root, kids = spans[0], spans[1:]
    assert root["parent_span_id"] is None and all(s["parent_span_id"] == root["span_id"] for s in kids)
    assert len({s["trace_id"] for s in spans}) == 1 and len({s["span_id"] for s in spans}) == len(spans)
    chats = [s for s in kids if s["attributes"].get("gen_ai.operation.name") == "chat"]
    assert len(chats) == 2 and all({"gen_ai.request.model", "gen_ai.usage.input_tokens",
                                    "gen_ai.usage.output_tokens", "gen_ai.provider.name"} <= set(c["attributes"])
                                   for c in chats)
    (sql,) = [s for s in kids if "db.system.name" in s["attributes"]]
    assert sql["attributes"]["copilot.db_role"] == "cu_maria"
    raw = out.read_text()
    assert not any(text in raw for _, text, _ in DOCS.values()) and "42 requests; see" not in raw
