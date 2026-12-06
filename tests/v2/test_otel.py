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


# Reviewed bug (round 3): every child span was exported as OK, so a failed warehouse call or model call looked
# like a successful step in a trace viewer.
def _spans(tmp_path, monkeypatch, cp, q="how many pothole requests?"):
    out = tmp_path / "otel.jsonl"
    monkeypatch.setenv("AA_OTEL_JSONL", str(out))
    try:
        cp.ask("maria", q)
    except Exception:  # noqa: BLE001 - the export happens either way
        pass
    return [json.loads(x) for x in out.read_text().splitlines()]


def test_trace_status_marks_a_failed_warehouse_span_as_error(tmp_path, monkeypatch):
    from analytics_agent.copilot.warehouse import QueryResult

    mq = {"metrics": ["requests"], "dimensions": [], "filters": []}
    cp = small_copilot(tmp_path, llm=mock_llm(route="sql", metric_query=mq, answer="The query failed."))
    cp.dep.warehouse.query = lambda u, d, s: QueryResult(False, [], [], error="OperationalError: timeout",
                                                         role="cu_maria", live_depts=tuple(sorted(d)))
    spans = _spans(tmp_path, monkeypatch, cp)
    (sql,) = [s for s in spans if s["attributes"].get("db.system.name")]
    assert sql["status"]["code"] == "ERROR" and "timeout" in sql["status"]["message"]
    assert all(s["status"]["code"] == "OK" for s in spans if s is not sql)


def test_trace_status_marks_a_model_call_that_raised_as_error(tmp_path, monkeypatch):
    from analytics_agent.copilot import prompts as P
    from analytics_agent.llm.mock import MockLLM

    def responder(system, prompt, sample):
        if system == P.PLAN_SYSTEM:
            raise TimeoutError("provider timed out")
        return "x"
    cp = small_copilot(tmp_path, llm=MockLLM(responder))
    spans = _spans(tmp_path, monkeypatch, cp)
    failed = [s for s in spans[1:] if s["status"]["code"] == "ERROR"]
    assert failed and failed[0]["events"][0]["attributes"]["exception.type"] == "TimeoutError"
    assert spans[0]["status"]["code"] == "ERROR"


def test_trace_status_marks_a_guard_rejection_as_error():
    from analytics_agent.copilot.otel import span_status

    assert span_status({"name": "sql", "guard_ok": False, "guard_errors": ["DELETE not allowed"]})["code"] == "ERROR"
    assert span_status({"name": "sql", "guard_ok": True, "ok": True}) == {"code": "OK"}
