"""Copilot traces as OpenTelemetry spans (GenAI semantic conventions), written as JSON lines.

`to_otel(trace)` turns one trace dict (Trace.to_dict) into a root span `copilot.ask` plus one child per step.
Model steps carry gen_ai.* attributes (operation, provider, model, token usage), the SQL step carries
db.* attributes and the asker's database role, retrieval carries the allowed/total chunk counts. Like the
trace itself, no span holds document or answer text. Set AA_OTEL_JSONL=<path> to append every answer's
spans there; an OTLP exporter or collector can ingest the same records.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

SERVICE = "analytics-agent-copilot"


def _id(seed: str, n: int) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[:n]


def _ns(t: float) -> int:
    return int(t * 1e9)


def span_status(s: dict[str, Any]) -> dict[str, Any]:
    """ERROR when the step raised, the warehouse reported a failure, or the SQL guard rejected the query;
    a step that ran as designed is OK even if the answer was later refused (that is the root's status)."""
    exc = s.get("exception")
    if exc:
        return {"code": "ERROR", "message": f"{exc.get('type')}: {exc.get('message')}"[:300]}
    if s.get("name") == "sql":
        if s.get("guard_ok") is False:
            return {"code": "ERROR", "message": "sql guard rejected: " + "; ".join(s.get("guard_errors") or [])[:250]}
        if s.get("ok") is False:
            return {"code": "ERROR", "message": f"warehouse error: {s.get('error') or 'unknown'}"[:300]}
    return {"code": "OK"}


def to_otel(t: dict[str, Any]) -> list[dict[str, Any]]:
    trace_id = _id(t["trace_id"], 32)
    root_id = _id(t["trace_id"] + ":root", 16)
    start = t.get("start", 0.0)
    root = {"trace_id": trace_id, "span_id": root_id, "parent_span_id": None, "name": "copilot.ask",
            "kind": "SERVER", "start_time_unix_nano": _ns(start),
            "end_time_unix_nano": _ns(start + float(t.get("latency_s") or 0.0)),
            "status": {"code": "ERROR", "message": str(t.get("error_type") or "error")} if t.get("status") == "error"
            else {"code": "OK"},
            "resource": {"service.name": SERVICE},
            "attributes": {k: v for k, v in {
                "enduser.id": t.get("user"), "copilot.route": t.get("route"), "copilot.status": t.get("status"),
                "copilot.db_role": t.get("db_role"), "copilot.cache": t.get("cache"),
                "copilot.delivery_check": t.get("delivery_check"), "error.type": t.get("error_type"),
                "gen_ai.usage.input_tokens": (t.get("totals") or {}).get("input_tokens"),
                "gen_ai.usage.output_tokens": (t.get("totals") or {}).get("output_tokens"),
            }.items() if v is not None}}
    out = [root]
    for i, s in enumerate(t.get("spans", [])):
        attrs: dict[str, Any] = {}
        name, kind = s["name"], "INTERNAL"
        llm = s.get("llm")
        if llm:
            name, kind = f"chat {llm.get('model')}", "CLIENT"
            attrs = {"gen_ai.operation.name": "chat", "gen_ai.provider.name": "anthropic",
                     "gen_ai.request.model": llm.get("model"), "gen_ai.response.model": llm.get("model"),
                     "gen_ai.usage.input_tokens": llm.get("input_tokens"),
                     "gen_ai.usage.output_tokens": llm.get("output_tokens"),
                     "copilot.step": s["name"], "copilot.llm.cached": llm.get("cached"),
                     "copilot.llm.cost_usd": llm.get("cost_usd"), "copilot.llm.latency_s": llm.get("latency_s")}
        elif s["name"] == "sql":
            name, kind = "SELECT wh", "CLIENT"
            attrs = {"db.system.name": "postgresql", "db.operation.name": "SELECT", "db.query.text": s.get("sql"),
                     "copilot.db_role": s.get("role"), "copilot.guard_ok": s.get("guard_ok"),
                     "db.response.returned_rows": s.get("row_count"), "copilot.live_depts": s.get("live_depts")}
        elif s["name"] == "retrieve":
            attrs = {"copilot.allowed_chunks": s.get("n_allowed_chunks"), "copilot.total_chunks": s.get("n_total_chunks"),
                     "copilot.dropped_by_recheck": len(s.get("dropped_by_recheck") or []),
                     "copilot.hit_doc_ids": [h["doc_id"] for h in s.get("hits", [])]}
        span: dict[str, Any] = {
            "trace_id": trace_id, "span_id": _id(f"{t['trace_id']}:{i}", 16), "parent_span_id": root_id,
            "name": name, "kind": kind, "start_time_unix_nano": _ns(s["start"]),
            "end_time_unix_nano": _ns(s["start"] + s.get("duration_s", 0.0)),
            "status": span_status(s), "resource": {"service.name": SERVICE},
            "attributes": {k: v for k, v in attrs.items() if v is not None}}
        if s.get("exception"):
            span["events"] = [{"name": "exception", "attributes": {
                "exception.type": s["exception"].get("type"), "exception.message": s["exception"].get("message")}}]
        out.append(span)
    return out


def export(t: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        for span in to_otel(t):
            f.write(json.dumps(span, default=str) + "\n")
