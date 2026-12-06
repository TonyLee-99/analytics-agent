"""HTTP API.   uv run uvicorn analytics_agent.serving.api:app --port 8000

POST /ask        {"question": "...", "db_id": "olist"} -> SQL, rows, summary, confidence, clarification
GET  /tables     ?db_id=olist                          -> catalog (with PII flags)
GET  /health
GET  /           minimal chat UI
POST /v2/ask     {"question": "..."} + SSO proxy headers -> copilot answer (docs + warehouse, permission-aware)
GET  /v2/metrics governed 311 metric catalog
"""

from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from analytics_agent.serving import service


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Build the copilot before serving (AA_EAGER_BUILD=1, set in the image): a broken permission config stops
    start-up instead of failing the first request, and /readyz turns green only once the index is loaded."""
    import os

    if os.environ.get("AA_EAGER_BUILD") == "1":
        from analytics_agent.copilot import serving as v2

        await run_in_threadpool(v2.get_copilot)
    yield


app = FastAPI(title="analytics-agent", version="0.1.0", lifespan=lifespan)
_V1_SLOTS = threading.BoundedSemaphore(int(os.environ.get("AA_V1_MAX_CONCURRENT", "2")))
# Process-wide bound on copilot questions in flight (each holds model calls and a database connection).
# Over it the request is refused at once with 503 + Retry-After instead of queueing behind the others.
_V2_SLOTS = threading.BoundedSemaphore(int(os.environ.get("AA_V2_MAX_CONCURRENT", "4")))


def v1_enabled() -> None:
    """The v1 text-to-SQL endpoints have no identity and spend model calls: off in production
    (AA_ENV=prod) or with AA_V1_API=0, and capped at AA_V1_MAX_CONCURRENT concurrent /ask calls."""
    if os.environ.get("AA_ENV") == "prod" or os.environ.get("AA_V1_API") == "0":
        raise HTTPException(404, "not found")
STATIC = Path(__file__).parent / "static"


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    db_id: str = "olist"
    n_samples: int | None = Field(default=None, ge=1, le=8, description="self-consistency samples (default 5)")


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.get("/healthz")
def healthz() -> dict:
    """Liveness: the process answers. Never touches the database or the model."""
    return {"ok": True}


@app.get("/readyz")
def readyz() -> JSONResponse:
    """Readiness for /v2/ask: permission config valid, proxy secret set, copilot built (index loaded at
    start-up), warehouse reachable as the gateway. 503 with the failing checks otherwise, never 500."""
    import os

    from analytics_agent.copilot import serving as v2
    from analytics_agent.copilot.config_check import problems

    checks: dict[str, str] = {}
    try:
        bad = problems()
        checks["config"] = "ok" if not bad else f"{len(bad)} problems"
    except Exception as e:  # noqa: BLE001 - e.g. config/ missing from the image: report it, do not 500
        checks["config"] = type(e).__name__
    checks["proxy_secret"] = "ok" if os.environ.get("AA_PROXY_SECRET") else "missing"
    checks["copilot"] = "ok" if v2.is_built() else "not built"
    try:
        import psycopg

        from analytics_agent.copilot.settings import PG_GATEWAY_DSN

        with psycopg.connect(PG_GATEWAY_DSN, connect_timeout=3) as c:
            c.execute("SELECT 1")
        checks["warehouse"] = "ok"
    except Exception as e:  # noqa: BLE001 - readiness reports, it does not raise
        checks["warehouse"] = type(e).__name__
    ok = all(v == "ok" for v in checks.values())
    return JSONResponse({"ok": ok, "checks": checks}, status_code=200 if ok else 503)


@app.post("/ask", dependencies=[Depends(v1_enabled)])
def ask(req: AskRequest) -> dict:
    if not _V1_SLOTS.acquire(blocking=False):
        raise HTTPException(429, "too many concurrent requests")
    try:
        return service.ask(req.question, req.db_id, req.n_samples)
    except FileNotFoundError as e:
        raise HTTPException(404, f"database not available: {e}") from e
    finally:
        _V1_SLOTS.release()


@app.get("/tables", dependencies=[Depends(v1_enabled)])
def tables(db_id: str = "olist") -> list[dict]:
    try:
        return service.list_tables(db_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(404, str(e)) from e


class CopilotRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


@app.post("/v2/ask")
async def ask_v2(req: CopilotRequest, request: Request, x_forwarded_email: str | None = Header(default=None),
                 x_identity_timestamp: str | None = Header(default=None),
                 x_identity_signature: str | None = Header(default=None)) -> dict:
    from analytics_agent.copilot import serving as v2
    from analytics_agent.copilot.identity import IdentityError

    try:
        email = v2.verify_proxy_identity(x_forwarded_email, x_identity_timestamp, x_identity_signature,
                                         method=request.method, path=request.url.path, body=await request.body())
    except IdentityError as e:
        raise HTTPException(403, f"identity not accepted: {e}") from e
    if not _V2_SLOTS.acquire(blocking=False):
        raise HTTPException(503, "overloaded: too many questions in flight, retry shortly",
                            headers={"Retry-After": "5"})
    try:
        return await run_in_threadpool(v2.ask_as_email, email, req.question)
    except IdentityError as e:
        raise HTTPException(403, f"identity not accepted: {e}") from e
    finally:
        _V2_SLOTS.release()


@app.get("/v2/metrics")
def metrics_v2() -> list[dict]:
    from analytics_agent.copilot import serving as v2

    return v2.list_metrics()


@app.get("/", dependencies=[Depends(v1_enabled)])
def ui() -> FileResponse:
    return FileResponse(STATIC / "index.html")
