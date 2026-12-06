"""Start-up and probe behaviour of the serving process: config validation, /healthz, /readyz, CORS."""

import pytest
import yaml
from fastapi.testclient import TestClient

from analytics_agent.copilot.config_check import ConfigError, problems, validate
from analytics_agent.copilot.settings import CONFIG
from analytics_agent.serving.api import app


def test_shipped_config_is_valid():
    assert problems(env={}) == []


def _write(tmp_path, org_edit=None, acl_edit=None):
    org = yaml.safe_load((CONFIG / "org.yaml").read_text())
    acl = yaml.safe_load((CONFIG / "doc_acl.yaml").read_text())
    if org_edit:
        org_edit(org)
    if acl_edit:
        acl_edit(acl)
    (tmp_path / "org.yaml").write_text(yaml.safe_dump(org))
    (tmp_path / "acl.yaml").write_text(yaml.safe_dump(acl))
    return {"org_path": tmp_path / "org.yaml", "acl_path": tmp_path / "acl.yaml", "env": {}}


@pytest.mark.parametrize("org_edit,acl_edit,needle", [
    (lambda o: o["users"][1]["groups"].append("dept-cdott"), None, "unknown group 'dept-cdott'"),
    (lambda o: o["groups"]["dept-cdot"].update(data=["CDTO"]), None, "unknown department 'CDTO'"),
    (lambda o: o["groups"]["all-staff"]["members"].append("nobody"), None, "unknown member 'nobody'"),
    (lambda o: o["users"].append(dict(o["users"][0])), None, "duplicate user id"),
    (None, lambda a: a["rules"][0].update(acl=["group:dept-dsss"]), "unknown principal 'group:dept-dsss'"),
    (None, lambda a: a["rules"][0].update(acl=[]), "readable by nobody"),
    (None, lambda a: a["rules"][0]["match"].update(titel="x"), "unknown match key 'titel'"),
])
def test_config_typos_refuse_to_start(tmp_path, org_edit, acl_edit, needle):
    kw = _write(tmp_path, org_edit, acl_edit)
    with pytest.raises(ConfigError, match=needle.replace("(", r"\(")):
        validate(**kw)


def test_prod_refuses_laptop_settings():
    bad = problems(env={"AA_ENV": "prod", "AA_PG_DSN": "host=db user=copilot_gateway dbname=copilot"})
    assert any("AA_PROXY_SECRET" in b for b in bad) and any("password" in b for b in bad) and any("TLS" in b for b in bad)
    ok = problems(env={"AA_ENV": "prod", "AA_PROXY_SECRET": "x" * 40,
                       "AA_PG_DSN": "host=db user=copilot_gateway password=p dbname=copilot sslmode=verify-full"})
    assert ok == []


def test_healthz_and_readyz(monkeypatch):
    c = TestClient(app)
    assert c.get("/healthz").json() == {"ok": True}
    monkeypatch.delenv("AA_PROXY_SECRET", raising=False)
    r = c.get("/readyz")
    assert r.status_code == 503 and r.json()["checks"]["proxy_secret"] == "missing"


def test_cors_closed_by_default():
    c = TestClient(app)
    r = c.options("/v2/ask", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}
    r = c.get("/v2/metrics", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


def test_readyz_is_503_not_500_when_config_is_missing(monkeypatch):
    """Reviewed bug (round 2): in the container config/ was absent and /readyz raised (500)."""
    import analytics_agent.copilot.config_check as cc

    def missing(*a, **k):
        raise FileNotFoundError("config/org.yaml")
    monkeypatch.setattr(cc, "problems", missing)
    r = TestClient(app).get("/readyz")
    assert r.status_code == 503 and r.json()["checks"]["config"] == "FileNotFoundError"


def test_readyz_waits_for_the_copilot(monkeypatch, tmp_path):
    from analytics_agent.copilot import serving as v2

    monkeypatch.setenv("AA_PROXY_SECRET", "s")
    v2.set_copilot(None)
    assert TestClient(app).get("/readyz").json()["checks"]["copilot"] == "not built"


def test_eager_build_fails_start_up_on_bad_config(monkeypatch):
    from analytics_agent.copilot import serving as v2

    def broken():
        raise ConfigError("unknown group")
    monkeypatch.setenv("AA_EAGER_BUILD", "1")
    monkeypatch.setattr(v2, "get_copilot", broken)
    with pytest.raises(ConfigError), TestClient(app):
        pass


def test_v1_endpoints_off_in_prod(monkeypatch):
    """Reviewed bug (round 2): the v1 /ask endpoint has no identity and spends up to 8 model calls."""
    monkeypatch.setenv("AA_ENV", "prod")
    c = TestClient(app)
    assert c.post("/ask", json={"question": "how many orders?"}).status_code == 404
    assert c.get("/tables").status_code == 404 and c.get("/").status_code == 404


def test_v1_ask_concurrency_cap(monkeypatch):
    import threading as th

    from analytics_agent.serving import api

    gate, entered = th.Event(), []

    def slow(q, db, n):
        entered.append(1)
        gate.wait(5)
        return {"ok": True}
    monkeypatch.setattr(api.service, "ask", slow)
    monkeypatch.setattr(api, "_V1_SLOTS", th.BoundedSemaphore(2))
    c = TestClient(app)
    codes = []
    ts = [th.Thread(target=lambda: codes.append(c.post("/ask", json={"question": "how many orders?"}).status_code))
          for _ in range(6)]
    for t in ts:
        t.start()
    for _ in range(50):
        if len(entered) == 2 and len(codes) == 4:
            break
        th.Event().wait(0.05)
    gate.set()
    for t in ts:
        t.join()
    assert len(entered) == 2 and sorted(codes) == [200, 200, 429, 429, 429, 429]
