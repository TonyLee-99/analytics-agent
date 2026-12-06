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
