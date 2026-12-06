"""Start-up validation of the permission configuration and the deployment settings.

A typo in config/org.yaml or config/doc_acl.yaml would otherwise fail silently: a document ACL naming a group
that does not exist is readable by nobody, a member naming an unknown user or group grants nothing, and a
department code outside the warehouse's list never matches a row. Every serving entry point calls
`validate()` and refuses to start on any error. With AA_ENV=prod it also refuses settings that are only
acceptable on a laptop (no proxy secret, a passwordless or non-TLS database DSN).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from analytics_agent.copilot.identity import ALL_DEPTS
from analytics_agent.copilot.settings import CONFIG, PG_GATEWAY_DSN

USER_KEYS = {"id", "name", "email", "aliases", "title", "active", "groups"}
GROUP_KEYS = {"description", "data", "members"}


class ConfigError(ValueError):
    pass


def problems(org_path: Path = CONFIG / "org.yaml", acl_path: Path = CONFIG / "doc_acl.yaml",
             env: dict[str, str] | None = None) -> list[str]:
    env = dict(os.environ) if env is None else env
    org: dict[str, Any] = yaml.safe_load(Path(org_path).read_text()) or {}
    acl: dict[str, Any] = yaml.safe_load(Path(acl_path).read_text()) or {}
    out: list[str] = []
    groups = org.get("groups") or {}
    users = org.get("users") or []
    ids = [u.get("id") for u in users]
    user_ids = set(ids)
    out += [f"duplicate user id {i!r}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    out += [f"user id {i!r} is also a group id" for i in sorted(user_ids & set(groups))]
    # a shared email is allowed on purpose: identity resolution refuses an ambiguous email (fail closed)
    for u in users:
        if not u.get("id") or not u.get("email"):
            out.append(f"user without id or email: {u}")
        out += [f"user {u.get('id')!r}: unknown key {k!r}" for k in sorted(set(u) - USER_KEYS)]
        out += [f"user {u.get('id')!r}: unknown group {g!r}" for g in u.get("groups", []) if g not in groups]
    for gid, g in groups.items():
        g = g or {}
        out += [f"group {gid!r}: unknown key {k!r}" for k in sorted(set(g) - GROUP_KEYS)]
        out += [f"group {gid!r}: unknown member {m!r}" for m in g.get("members", [])
                if m not in groups and m not in user_ids]
        out += [f"group {gid!r}: unknown department {d!r}" for d in g.get("data", []) if d != "*" and d not in ALL_DEPTS]

    def principal_ok(p: str) -> bool:
        kind, _, name = p.partition(":")
        return (kind == "group" and name in groups) or (kind == "user" and name in user_ids)
    out += [f"doc_acl default: unknown principal {p!r}" for p in acl.get("default", []) if not principal_ok(p)]
    for i, r in enumerate(acl.get("rules", [])):
        out += [f"doc_acl rule {i}: unknown principal {p!r}" for p in r.get("acl", []) if not principal_ok(p)]
        out += [f"doc_acl rule {i}: unknown match key {k!r}" for k in r.get("match", {})
                if k not in ("doc_id", "title", "dept_hint", "source_type")]
        if not r.get("acl"):
            out.append(f"doc_acl rule {i}: empty acl (the documents would be readable by nobody)")

    if env.get("AA_ENV") == "prod":
        if not env.get("AA_PROXY_SECRET") or len(env["AA_PROXY_SECRET"]) < 32:
            out.append("AA_ENV=prod: AA_PROXY_SECRET missing or shorter than 32 characters")
        dsn = env.get("AA_PG_DSN", PG_GATEWAY_DSN)
        if "password=" not in dsn and "passfile=" not in dsn:
            out.append("AA_ENV=prod: database DSN has no password (trust auth is for local development only)")
        if "sslmode=verify-full" not in dsn and "sslmode=require" not in dsn:
            out.append("AA_ENV=prod: database DSN does not require TLS")
    return out


def validate(**kw: Any) -> None:
    bad = problems(**kw)
    if bad:
        raise ConfigError("refusing to start; configuration problems:\n- " + "\n- ".join(bad))
