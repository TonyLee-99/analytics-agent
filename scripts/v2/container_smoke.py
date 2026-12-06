"""Smoke test of a running v2 server (the Docker image or a local uvicorn), from outside the process.

    uv run python scripts/v2/container_smoke.py http://localhost:8000    # needs AA_PROXY_SECRET as the server

Checks: /healthz 200; /readyz 200; a signed recorded docs question (cx-q01, asked by alex) is answered with a
citation; the same question unsigned is refused (403); a user outside the directory is refused (403).
Runs against the replay backend, so it makes no model calls.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))
from analytics_agent.copilot.serving import sign  # noqa: E402

Q = "A resident cannot connect to 311 from a cell phone. What alternate number should we give them, and can they remain anonymous?"


def call(base: str, path: str, body: dict | None = None, email: str | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method="POST" if data else "GET",
                                 headers={"content-type": "application/json"})
    if email:
        ts = str(int(time.time()))
        req.add_header("X-Forwarded-Email", email)
        req.add_header("X-Identity-Timestamp", ts)
        req.add_header("X-Identity-Signature", sign(email, ts, "POST", path, data or b""))
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def main(base: str) -> int:
    results = {}
    for _ in range(60):  # wait for start-up (the index is built before /readyz turns green)
        try:
            if call(base, "/readyz")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(2)
    results["healthz"] = call(base, "/healthz")[0]
    results["readyz"], ready = call(base, "/readyz")
    code, a = call(base, "/v2/ask", {"question": Q}, email="alex.rivera@cityops.example")
    results["signed_ask"] = (code, a.get("status"), len(a.get("citations") or []))
    results["unsigned_ask"] = call(base, "/v2/ask", {"question": Q})[0]
    results["unknown_user"] = call(base, "/v2/ask", {"question": Q}, email="nobody@cityops.example")[0]
    print(json.dumps({"results": results, "readyz_checks": ready.get("checks")}, indent=1))
    ok = (results["healthz"] == 200 and results["readyz"] == 200 and results["signed_ask"][:2] == (200, "answered")
          and results["signed_ask"][2] > 0 and results["unsigned_ask"] == 403 and results["unknown_user"] == 403)
    print("SMOKE", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"))
