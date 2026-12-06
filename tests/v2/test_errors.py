"""Reviewed bug: any exception inside Copilot.ask escaped with no reply to the user and no trace, and MCP
reported an outage as "denied". Every failure now returns an error answer with a trace id and a trace line."""

import json

import pytest

from analytics_agent.copilot import serving as v2
from analytics_agent.llm.base import LLMError
from analytics_agent.serving import mcp_server

from .helpers import small_copilot


class Boom:
    backend, model = "mock", "mock"

    def complete(self, system, prompt, *, sample=0, tag=""):
        raise LLMError("upstream 529")


def test_llm_failure_returns_error_answer_with_trace(tmp_path):
    cp = small_copilot(tmp_path, llm=Boom())
    a = cp.ask("maria", "how are potholes fixed?")
    assert a.status == "error" and a.trace_id in a.text
    lines = [json.loads(x) for x in (tmp_path / "trace.jsonl").read_text().splitlines()]
    assert lines[-1]["status"] == "error" and lines[-1]["error_type"] == "LLMError"
    assert "upstream 529" in lines[-1]["error"]
    assert cp.cache.get("maria", "how are potholes fixed?") is None  # errors are never cached


def test_warehouse_failure_returns_error_answer(tmp_path):
    from .helpers import mock_llm

    cp = small_copilot(tmp_path, llm=mock_llm(route="sql", metric_query={"metrics": ["requests"], "filters": []}))

    def down(*a, **k):
        raise OSError("connection refused")
    cp.dep.warehouse.query = down
    a = cp.ask("maria", "how many requests?")
    assert a.status == "error"


def test_slack_user_gets_a_reply_when_the_model_fails(tmp_path):
    from slack_sdk import WebClient

    from analytics_agent.copilot.slack_app import SlackCopilot
    from analytics_agent.copilot.slack_emulator import SlackEmulator

    emu = SlackEmulator()
    base = emu.start()
    try:
        cp = small_copilot(tmp_path, llm=Boom())
        emu.add_user("UMARIA", "maria.chen@cityops.example", "Maria")
        core = SlackCopilot(cp, WebClient(token="xoxb-test", base_url=base), emu.team_id,
                            feedback_path=tmp_path / "fb.jsonl", bot_user_id=emu.bot_user)
        rec = core.handle_message(emu.team_id, {"type": "message", "channel": "D0UMARIA", "user": "UMARIA",
                                                "text": "potholes?", "ts": "1.1"}, "Ev1")
        assert rec["delivery"] == "error"
        (msg,) = emu.posted
        assert msg["kind"] == "ephemeral" and rec["trace_id"] in msg["text"]
    finally:
        emu.stop()


def test_mcp_reports_errors_as_error_not_denied(tmp_path, monkeypatch):
    v2.set_copilot(small_copilot(tmp_path, llm=Boom()))
    try:
        monkeypatch.setenv("AA_MCP_USER_EMAIL", "dev.patel@cityops.example")
        out = json.loads(mcp_server.ask_copilot("potholes?"))
        assert out["status"] == "error" and "upstream 529" not in json.dumps(out)
        monkeypatch.delenv("AA_MCP_USER_EMAIL")
        assert json.loads(mcp_server.ask_copilot("potholes?"))["status"] == "denied"
    finally:
        v2.set_copilot(None)


@pytest.mark.parametrize("exc", [RuntimeError("bug"), KeyError("x")])
def test_any_exception_is_contained(tmp_path, exc):
    cp = small_copilot(tmp_path)

    def broken(*a, **k):
        raise exc
    cp.dep.retriever.search = broken
    assert cp.ask("maria", "how are potholes fixed?").status == "error"


def test_warehouse_failure_result_is_not_cached(tmp_path):
    """Reviewed bug (round 2): the real Warehouse returns ok=False instead of raising, and that degraded
    reply was cached as answered, so the question kept failing after the database came back."""
    from analytics_agent.copilot.warehouse import QueryResult

    from .helpers import mock_llm

    cp = small_copilot(tmp_path, llm=mock_llm(route="sql", metric_query={"metrics": ["requests"], "filters": []},
                                              answer="I could not find it in the data you can access."))
    real = cp.dep.warehouse.query
    cp.dep.warehouse.query = lambda *a, **k: QueryResult(False, error="QueryCanceled: statement timeout")
    a = cp.ask("maria", "how many requests?")
    assert a.trace["degraded"] == "warehouse_failed" and "The warehouse query failed." in a.notices
    cp.dep.warehouse.query = real
    b = cp.ask("maria", "how many requests?")
    assert not b.cached and b.rows == [[42]]


def test_guard_rejection_is_not_cached(tmp_path):
    import json as _json

    from analytics_agent.copilot import prompts as P
    from analytics_agent.llm.mock import MockLLM

    def responder(system, prompt, sample):
        if system == P.PLAN_SYSTEM:
            return "```json\n" + _json.dumps({"route": "sql", "metric_query": None, "raw_sql": "DELETE FROM wh.x",
                                               "departments_requested": []}) + "\n```"
        return "I could not find it."
    cp = small_copilot(tmp_path, llm=MockLLM(responder))
    cp.ask("maria", "delete")
    assert not cp.ask("maria", "delete").cached


def test_trace_write_failure_does_not_raise(tmp_path, monkeypatch):
    """Reviewed bug (round 2): ask() 'never raises', but an OSError writing the trace escaped from _finish."""
    from analytics_agent.tracing import Trace

    def full(self, path):
        raise OSError("No space left on device")
    monkeypatch.setattr(Trace, "write", full)
    cp = small_copilot(tmp_path)
    a = cp.ask("maria", "how are potholes fixed?")
    assert a.status == "answered" and a.trace["trace_write_error"] == "OSError"
    b = small_copilot(tmp_path, llm=Boom()).ask("maria", "how are potholes fixed?")
    assert b.status == "error"
