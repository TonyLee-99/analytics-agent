"""Reviewed bug: no request deadline (one step could retry for ~17 minutes), every error retried alike, a sleep
after the last attempt, Retry-After ignored, network errors not retried, the prompt visible in `ps`."""

import json
import subprocess

import httpx
import pytest

from analytics_agent.llm import claude_cli
from analytics_agent.llm.base import LLMError
from analytics_agent.llm.deadline import Deadline, DeadlineExceeded


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


@pytest.fixture()
def cli(tmp_path, monkeypatch):
    from analytics_agent.llm.cache import DiskCache
    from analytics_agent.llm.ledger import Ledger

    clock, sleeps, calls = FakeClock(), [], []
    monkeypatch.setattr("analytics_agent.llm.ledger.MAX_CLAUDE_CALLS", 10)  # `make check` sets it to 0
    monkeypatch.setattr(claude_cli, "_sleep", lambda s: (sleeps.append(s), setattr(clock, "t", clock.t + s)))
    monkeypatch.setattr(claude_cli.random, "random", lambda: 1.0)
    c = claude_cli.ClaudeCLIClient(timeout_s=240, max_retries=3, cache=DiskCache(tmp_path / "c"),
                                   ledger=Ledger(tmp_path / "l.jsonl"))
    return c, clock, sleeps, calls


def _run_with(monkeypatch, clock, calls, outcome):
    def fake_run(cmd, **kw):
        calls.append({"cmd": cmd, **kw})
        return outcome(cmd, kw)
    monkeypatch.setattr(claude_cli.subprocess, "run", fake_run)


def ok_json(text="hi"):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                       "usage": {"input_tokens": 3, "output_tokens": 1}, "total_cost_usd": 0.0001})


def test_prompt_goes_on_stdin_not_argv(cli, monkeypatch):
    c, clock, sleeps, calls = cli
    _run_with(monkeypatch, clock, calls, lambda cmd, kw: subprocess.CompletedProcess(cmd, 0, ok_json(), ""))
    assert c._invoke("sys", "SECRET DOCUMENT TEXT").text == "hi"
    assert all("SECRET" not in part for part in calls[0]["cmd"]) and calls[0]["input"] == "SECRET DOCUMENT TEXT"


def test_deadline_bounds_a_hanging_model(cli, monkeypatch):
    c, clock, sleeps, calls = cli

    def hang(cmd, kw):
        clock.t += kw["timeout"]
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    _run_with(monkeypatch, clock, calls, hang)
    d = Deadline(45, clock=clock)
    with pytest.raises(LLMError):
        c._invoke("s", "p", deadline=d)
    assert clock.t <= 45 + 1e-9, "gave up within the request deadline"
    assert all(k["timeout"] <= 45 for k in calls) and len(calls) <= 4


def test_fatal_error_is_not_retried(cli, monkeypatch):
    c, clock, sleeps, calls = cli
    out = json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 401,
                      "result": "Failed to authenticate"})
    _run_with(monkeypatch, clock, calls, lambda cmd, kw: subprocess.CompletedProcess(cmd, 0, out, ""))
    with pytest.raises(LLMError, match="authenticate"):
        c._invoke("s", "p")
    assert len(calls) == 1 and sleeps == []


def test_overload_is_retried_without_sleep_after_last_attempt(cli, monkeypatch):
    c, clock, sleeps, calls = cli
    out = json.dumps({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 529,
                      "result": "Overloaded"})
    _run_with(monkeypatch, clock, calls, lambda cmd, kw: subprocess.CompletedProcess(cmd, 0, out, ""))
    with pytest.raises(LLMError, match="Overloaded"):
        c._invoke("s", "p")
    assert len(calls) == 4 and len(sleeps) == 3


def test_last_error_describes_the_last_attempt(cli, monkeypatch):
    c, clock, sleeps, calls = cli
    outs = iter([subprocess.TimeoutExpired("claude", 1), subprocess.CompletedProcess("claude", 1, "", "boom")] * 2)

    def step(cmd, kw):
        o = next(outs)
        if isinstance(o, Exception):
            raise o
        return o
    _run_with(monkeypatch, clock, calls, step)
    with pytest.raises(LLMError) as e:
        c._invoke("s", "p")
    assert "boom" in str(e.value) and "Timeout" not in str(e.value)


def test_anthropic_honours_retry_after_and_retries_network_errors(tmp_path, monkeypatch):
    from analytics_agent.copilot import llm as L
    from analytics_agent.llm.cache import DiskCache
    from analytics_agent.llm.ledger import Ledger

    seq = iter(["connect", 529, 200])
    sleeps = []

    def handler(request):
        s = next(seq)
        if s == "connect":
            raise httpx.ConnectError("down", request=request)
        if s == 529:
            return httpx.Response(529, headers={"retry-after": "2"}, json={"error": "overloaded"})
        return httpx.Response(200, json={"content": [{"text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1}})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(L, "_sleep", sleeps.append)
    c = L.AnthropicClient("claude-haiku-5-5", DiskCache(tmp_path / "c"), Ledger(tmp_path / "l.jsonl"),
                          transport=httpx.MockTransport(handler))
    assert c.complete("s", "p").text == "ok"
    assert sleeps[1] == 2.0


def test_copilot_stops_at_the_request_deadline(tmp_path):
    from .helpers import mock_llm, small_copilot

    clock = FakeClock()
    llm = mock_llm()
    inner = llm.complete

    def slow(system, prompt, **kw):
        clock.t += 40
        return inner(system, prompt, **kw)
    llm.complete = slow
    cp = small_copilot(tmp_path, llm=llm, deadline_s=60, deadline_clock=clock)
    a = cp.ask("maria", "how are potholes fixed?")
    assert a.status == "error" and a.trace["error_type"] == DeadlineExceeded.__name__
    assert len([s for s in a.trace["spans"] if s["name"] in ("plan", "answer")]) == 2  # no third call started
