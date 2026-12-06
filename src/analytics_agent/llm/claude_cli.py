"""Claude via the headless Claude Code CLI (runs on the owner's subscription; no API key on this box).

Each call strips Claude Code's own system prompt, tools, MCP servers and settings so the request is
just (our system prompt, our user prompt). The CLI's JSON output carries usage + total_cost_usd, which
we log. In production you would swap this class for an Anthropic API client with the same interface.
"""

from __future__ import annotations

import json
import random
import subprocess
import time

from analytics_agent.config import ROOT
from analytics_agent.llm.base import LLMError, LLMResponse
from analytics_agent.llm.cache import DiskCache, ReplayMiss, cache_key, strict_replay
from analytics_agent.llm.deadline import FATAL_HTTP, RETRYABLE_HTTP, Deadline, DeadlineExceeded, backoff
from analytics_agent.llm.ledger import Ledger

SANDBOX = ROOT / ".llm_sandbox"  # neutral empty cwd: no CLAUDE.md / project settings get picked up


class ClaudeCLIClient:
    backend = "claude_cli"

    def __init__(self, model: str = "claude-haiku-5-5", timeout_s: float = 240.0, max_retries: int = 4,
                 cache: DiskCache | None = None, ledger: Ledger | None = None):
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.cache = cache or DiskCache()
        self.ledger = ledger or Ledger()

    def _cmd(self, system: str) -> list[str]:
        # the prompt goes on stdin: argv is visible to every local user through `ps`, and prompts carry
        # documents and warehouse rows
        return [
            "claude", "-p",
            "--model", self.model,
            "--output-format", "json",
            "--system-prompt", system,
            "--tools", "",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--no-session-persistence",
            "--disable-slash-commands",
        ]

    def complete(self, system: str, prompt: str, *, sample: int = 0, tag: str = "",
                 deadline: Deadline | None = None) -> LLMResponse:
        # Temperature is not exposed by the CLI; the API default (1.0) applies, so extra samples differ.
        key = cache_key(backend=self.backend, model=self.model, system=system, prompt=prompt, sample=sample)
        hit = self.cache.get(key)
        if hit is not None:
            return LLMResponse(**{**hit, "cached": True})
        if strict_replay():
            raise ReplayMiss(f"{self.model}: prompt not in cache (key {key[:12]}) under AA_STRICT_REPLAY")
        resp = self._invoke(system, prompt, tag, deadline=deadline)
        self.cache.put(key, resp.to_dict())
        return resp

    def _invoke(self, system: str, prompt: str, tag: str = "", deadline: Deadline | None = None) -> LLMResponse:
        """One live CLI call with retries; no caching (callers cache under their own keys).

        Each attempt runs for min(timeout_s, time left on the deadline). Auth and request errors fail at once;
        timeouts, empty or unparseable output and overload/5xx statuses are retried with jittered backoff, but
        only while the backoff fits in the time left, and never with a sleep after the last attempt."""
        self.ledger.reserve(self.backend)
        SANDBOX.mkdir(exist_ok=True)
        last_err = "no attempt made"
        for attempt in range(self.max_retries + 1):
            timeout = self.timeout_s if deadline is None else min(self.timeout_s, deadline.remaining())
            if timeout <= 0:
                raise DeadlineExceeded(f"claude CLI: request deadline passed after {attempt} attempts: {last_err}")
            t0 = time.monotonic()
            retryable = True
            try:
                proc = subprocess.run(self._cmd(system), input=prompt, cwd=SANDBOX, capture_output=True,
                                      text=True, timeout=timeout)
                out = json.loads(proc.stdout) if proc.stdout.strip() else {}
                last_err = "" if out else f"exit={proc.returncode} stderr={proc.stderr[:300]}"
            except (subprocess.TimeoutExpired, json.JSONDecodeError) as e:
                out, last_err = {}, f"{type(e).__name__}: {e}"
            latency = time.monotonic() - t0
            if out and not out.get("is_error") and out.get("subtype") == "success":
                u = out.get("usage", {})
                resp = LLMResponse(
                    text=out.get("result", ""),
                    model=self.model,
                    input_tokens=u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                    + u.get("cache_creation_input_tokens", 0),
                    output_tokens=u.get("output_tokens", 0),
                    cache_read_tokens=u.get("cache_read_input_tokens", 0),
                    cache_write_tokens=u.get("cache_creation_input_tokens", 0),
                    cost_usd=float(out.get("total_cost_usd", 0.0)),
                    latency_s=round(latency, 3),
                )
                d = resp.to_dict()
                self.ledger.record(self.backend, self.model, tag, {k: d[k] for k in (
                    "input_tokens", "output_tokens", "cost_usd", "latency_s")} | {"attempts": attempt + 1})
                return resp
            if out:
                status = out.get("api_error_status")
                result = str(out.get("result"))[:200]
                last_err = f"is_error={out.get('is_error')} status={status} result={result}"
                retryable = status in RETRYABLE_HTTP or (status not in FATAL_HTTP and not _looks_fatal(result))
            if not retryable:
                raise LLMError(f"claude CLI failed (not retried): {last_err}")
            if attempt == self.max_retries:
                break
            wait = backoff(attempt, rng=random.random)
            if deadline is not None and wait >= deadline.remaining():
                raise DeadlineExceeded(f"claude CLI: no time left to retry after {attempt + 1} attempts: {last_err}")
            _sleep(wait)
        raise LLMError(f"claude CLI failed after {self.max_retries + 1} attempts: {last_err}")


def _looks_fatal(result: str) -> bool:
    r = result.lower()
    return any(w in r for w in ("authenticate", "auth login", "invalid api key", "permission", "not found"))


def _sleep(seconds: float) -> None:  # module level so tests can replace it
    time.sleep(seconds)
