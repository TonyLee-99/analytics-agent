"""Per-request deadline and the retry policy shared by the LLM backends.

A request gets one Deadline; every model call takes min(step timeout, time left), and a retry is only
attempted when the error is retryable and the backoff still fits in the time left. Backoff is capped
exponential with full jitter; there is no sleep after the last attempt.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from analytics_agent.llm.base import LLMError

RETRYABLE_HTTP = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
FATAL_HTTP = frozenset({400, 401, 403, 404, 413, 422})


class DeadlineExceeded(LLMError):
    pass


@dataclass
class Deadline:
    seconds: float
    clock: Callable[[], float] = time.monotonic
    end: float = field(init=False)

    def __post_init__(self) -> None:
        self.end = self.clock() + self.seconds

    def remaining(self) -> float:
        return max(0.0, self.end - self.clock())

    def check(self, step: str) -> None:
        if self.remaining() <= 0:
            raise DeadlineExceeded(f"request deadline of {self.seconds:g} s passed before {step}")


def backoff(attempt: int, base: float = 2.0, cap: float = 30.0, rng: Callable[[], float] = random.random) -> float:
    """Full jitter: uniform in [0, min(cap, base * 2**attempt)]."""
    return rng() * min(cap, base * 2 ** attempt)
