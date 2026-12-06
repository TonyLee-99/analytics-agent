"""Copilot behind HTTP (FastAPI) and MCP, sharing one deployment.

Identity
- HTTP: the caller's email comes from `X-Forwarded-Email`, which only an SSO proxy may set. The proxy
  also sends `X-Identity-Timestamp` (unix seconds) and
  `X-Identity-Signature = HMAC-SHA256(AA_PROXY_SECRET, "email|ts|METHOD|path|sha256(body)")`. Without a
  valid signature the request is refused, so a client that reaches the app directly cannot claim an
  identity; binding the method, path, body and time means a captured header cannot be reused for another
  question, and the same signed request is accepted once within the allowed clock skew.
- MCP: the server acts for exactly one identity fixed at start-up (`AA_MCP_USER_EMAIL`), mapped through
  the directory like everyone else; tools never take an identity argument.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time
from typing import Any

from analytics_agent.copilot.identity import IdentityError, resolve_email

_lock = threading.Lock()
_copilot = None
RATE_LIMIT_PER_MIN = int(os.environ.get("AA_RATE_LIMIT_PER_MIN", "12"))


def get_copilot():
    global _copilot
    with _lock:
        if _copilot is None:
            from analytics_agent.copilot.config_check import validate
            from analytics_agent.copilot.copilot import Copilot, build_deployment

            validate()  # refuse to serve on a broken permission config

            # role-table sync is a separate job (`make pg-sync`, copilot_sync role); serving holds only the gateway DSN
            dep = build_deployment(wh_sync=False)
            dep.index.persist_purges = True
            _copilot = Copilot(dep, purge_llm_on_delete=True, rate_limit_per_min=RATE_LIMIT_PER_MIN)
        return _copilot


def is_built() -> bool:
    return _copilot is not None


def set_copilot(cp) -> None:  # tests inject a small deployment
    global _copilot
    _copilot = cp


MAX_SKEW_S = 300
_seen: dict[str, float] = {}  # signature -> timestamp, for replay refusal inside the skew window
_seen_lock = threading.Lock()


def _canonical(email: str, ts: str, method: str, path: str, body: bytes) -> bytes:
    return "|".join([email.strip().lower(), ts, method.upper(), path, hashlib.sha256(body).hexdigest()]).encode()


def sign(email: str, ts: str, method: str, path: str, body: bytes, secret: str | None = None) -> str:
    key = str(secret or os.environ.get("AA_PROXY_SECRET") or "").encode()
    return hmac.new(key, _canonical(email, ts, method, path, body), hashlib.sha256).hexdigest()


def verify_proxy_identity(email: str | None, ts: str | None, signature: str | None, *, method: str, path: str,
                          body: bytes, now: float | None = None) -> str:
    secret = os.environ.get("AA_PROXY_SECRET", "")
    if not secret:
        raise IdentityError("proxy secret not configured; refusing header identity")
    if not email or not ts or not signature:
        raise IdentityError("missing identity headers")
    try:
        t = int(ts)
    except ValueError as e:
        raise IdentityError("bad identity timestamp") from e
    now = time.time() if now is None else now
    if abs(now - t) > MAX_SKEW_S:
        raise IdentityError("identity timestamp outside the allowed skew")
    if not hmac.compare_digest(sign(email, ts, method, path, body, secret), signature):
        raise IdentityError("invalid identity signature")
    with _seen_lock:
        for k in [k for k, v in _seen.items() if abs(now - v) > MAX_SKEW_S]:
            del _seen[k]
        if signature in _seen:
            raise IdentityError("identity signature already used")
        _seen[signature] = t
    return email


def ask_as_email(email: str, question: str) -> dict[str, Any]:
    cp = get_copilot()
    p = resolve_email(email, cp.dep.directory.state)
    a = cp.ask(p.user_id, question)
    d = a.to_dict()
    d["user_id"] = p.user_id
    return d


def search_as_email(email: str, query: str, k: int = 5) -> list[dict[str, Any]]:
    cp = get_copilot()
    p = resolve_email(email, cp.dep.directory.state)
    res = cp.dep.retriever.search(p.user_id, query, k=k)
    return [{"doc_id": h.chunk.doc_id, "title": h.chunk.title, "url": h.chunk.url, "span": [h.chunk.start, h.chunk.end],
             "text": h.chunk.text[:600]} for h in res.hits]


def list_metrics() -> list[dict[str, Any]]:
    from analytics_agent.copilot.copilot import LAYER_PATH
    from analytics_agent.semantic.compiler import load_layer

    layer = load_layer(LAYER_PATH)
    return [{"name": n, "label": m["label"], "description": m["description"], "family": m.get("family"),
             "owner": m.get("owner")} for n, m in layer.metrics.items()]
