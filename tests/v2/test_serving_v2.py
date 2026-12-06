"""D2: HTTP and MCP entry points go through the same copilot and enforce identity."""

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from analytics_agent.copilot import serving as v2
from analytics_agent.serving import mcp_server
from analytics_agent.serving.api import app

from .helpers import small_copilot


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("AA_PROXY_SECRET", "s3cret")
    monkeypatch.setattr(v2, "_seen", {})  # replay memory is per process; tests sign identical requests
    v2.set_copilot(small_copilot(tmp_path))
    yield TestClient(app)
    v2.set_copilot(None)


def signed(email, question, ts=None, path="/v2/ask", sign_body=None):
    body = json.dumps({"question": question}).encode()
    ts = str(int(time.time()) if ts is None else ts)
    sig = v2.sign(email, ts, "POST", path, body if sign_body is None else sign_body, "s3cret")
    return body, {"X-Forwarded-Email": email, "X-Identity-Timestamp": ts, "X-Identity-Signature": sig,
                  "content-type": "application/json"}


def test_signed_identity_answers(client):
    body, h = signed("maria.chen@cityops.example", "how are potholes fixed?")
    r = client.post("/v2/ask", content=body, headers=h)
    assert r.status_code == 200 and r.json()["user_id"] == "maria" and r.json()["citations"]


@pytest.mark.parametrize("headers", [
    {}, {"X-Forwarded-Email": "maria.chen@cityops.example"},
    {"X-Forwarded-Email": "maria.chen@cityops.example", "X-Identity-Timestamp": "1", "X-Identity-Signature": "forged"},
])
def test_unsigned_or_forged_identity_refused(client, headers):
    assert client.post("/v2/ask", json={"question": "how are potholes fixed?"}, headers=headers).status_code == 403


def test_signed_but_unmappable_identity_refused(client):
    body, h = signed("pat.lee@cityops.example", "potholes?")  # ambiguous in the directory
    assert client.post("/v2/ask", content=body, headers=h).status_code == 403


def test_signature_cannot_be_reused(client):
    """Bug: the signature covered only the email, so one captured header worked forever, for any
    question, on any endpoint."""
    body, h = signed("maria.chen@cityops.example", "how are potholes fixed?")
    assert client.post("/v2/ask", content=body, headers=h).status_code == 200
    assert client.post("/v2/ask", content=body, headers=h).status_code == 403  # replay
    other = json.dumps({"question": "how many rodent complaints?"}).encode()
    _, h2 = signed("maria.chen@cityops.example", "how are potholes fixed?")
    assert client.post("/v2/ask", content=other, headers=h2).status_code == 403  # body swapped
    _, h3 = signed("maria.chen@cityops.example", "how are potholes fixed?", path="/v2/other")
    assert client.post("/v2/ask", content=body, headers=h3).status_code == 403  # signed for another path
    body4, h4 = signed("maria.chen@cityops.example", "how are potholes fixed?", ts=int(time.time()) - 301)
    assert client.post("/v2/ask", content=body4, headers=h4).status_code == 403  # stale


def test_metrics_catalog(client):
    names = {m["name"] for m in client.get("/v2/metrics").json()}
    assert {"median_days_to_close_completed", "median_days_to_close_all_closed"} <= names


def test_mcp_tools_use_configured_identity(tmp_path, monkeypatch):
    v2.set_copilot(small_copilot(tmp_path))
    try:
        monkeypatch.delenv("AA_MCP_USER_EMAIL", raising=False)
        assert json.loads(mcp_server.ask_copilot("potholes?"))["status"] == "denied"
        monkeypatch.setenv("AA_MCP_USER_EMAIL", "dev.patel@cityops.example")
        docs = {d["doc_id"] for d in json.loads(mcp_server.search_documents("pothole crews target"))}
        assert "cdot-1" not in docs  # dev cannot read the CDOT-restricted doc
        assert json.loads(mcp_server.ask_copilot("potholes?"))["user_id"] == "dev"
        tools = asyncio.run(mcp_server.server.list_tools())
        assert {"ask_copilot", "search_documents", "list_metrics"} <= {t.name for t in tools}
    finally:
        v2.set_copilot(None)


def test_serving_builds_without_warehouse_sync(monkeypatch):
    """Bug: the API and Slack processes ran the role sync, so they held the superuser DSN."""
    import analytics_agent.copilot.copilot as C

    seen = {}

    def fake_build(**kw):
        seen.update(kw)
        raise RuntimeError("stop")
    monkeypatch.setattr(C, "build_deployment", fake_build)
    v2.set_copilot(None)
    with pytest.raises(RuntimeError):
        v2.get_copilot()
    assert seen.get("wh_sync") is False
    src = (v2.__file__.replace("serving.py", "slack_app.py"))
    assert "build_deployment(wh_sync=False)" in open(src).read()


def test_overload_is_refused_at_once_not_queued(client, monkeypatch):
    """Bug: only a per-user rate limit existed, so many users together could hold every worker thread, model
    slot and database connection; requests queued without bound."""
    import threading as th

    from analytics_agent.serving import api

    gate, entered = th.Event(), []

    def slow(email, question):
        entered.append(1)
        gate.wait(5)
        return {"ok": True}
    monkeypatch.setattr(v2, "ask_as_email", slow)
    monkeypatch.setattr(api, "_V2_SLOTS", th.BoundedSemaphore(2))
    codes, retry = [], []

    def one(i):
        body, h = signed("maria.chen@cityops.example", f"how are potholes fixed? {i}")
        r = client.post("/v2/ask", content=body, headers=h)
        codes.append(r.status_code)
        retry.append(r.headers.get("retry-after"))
    ts = [th.Thread(target=one, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for _ in range(100):
        if len(entered) == 2 and len(codes) == 4:
            break
        th.Event().wait(0.05)
    gate.set()
    for t in ts:
        t.join()
    assert len(entered) == 2 and sorted(codes) == [200, 200, 503, 503, 503, 503]
    assert retry.count("5") == 4
    assert api._V2_SLOTS.acquire(blocking=False) and api._V2_SLOTS.acquire(blocking=False)  # slots released
