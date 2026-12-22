"""Small, dependency-free resilience primitives shared by the Radar worker."""
from __future__ import annotations

import random
import time
from collections.abc import Callable


class CircuitBreakerRegistry:
    """Process-local circuit breakers keyed by provider/model.

    A breaker is opened only after the caller has exhausted its bounded retries.
    It is intentionally local to one worker/Edge Function isolate; the shared
    Supabase request gate remains the cross-process concurrency control.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._open_until: dict[str, float] = {}

    def remaining(self, key: str) -> float:
        until = self._open_until.get(key, 0.0)
        remaining = until - self._clock()
        if remaining <= 0:
            self._open_until.pop(key, None)
            return 0.0
        return remaining

    def is_open(self, key: str) -> bool:
        return self.remaining(key) > 0

    def trip(self, key: str, seconds: float) -> None:
        if seconds > 0:
            self._open_until[key] = max(
                self._open_until.get(key, 0.0),
                self._clock() + seconds,
            )

    def reset(self, key: str) -> None:
        self._open_until.pop(key, None)

    def clear(self) -> None:
        self._open_until.clear()


def jittered_backoff(
    attempt: int,
    *,
    base_seconds: float = 10.0,
    max_seconds: float = 90.0,
    retry_after_seconds: float | None = None,
    jitter_ratio: float = 0.2,
) -> float:
    """Exponential backoff with bounded jitter and optional Retry-After."""
    if retry_after_seconds is not None and retry_after_seconds >= 0:
        base = min(max_seconds, max(base_seconds, retry_after_seconds))
    else:
        exponent = max(0, attempt - 1)
        base = min(max_seconds, base_seconds * (2 ** exponent))
    lower = max(0.0, 1.0 - jitter_ratio)
    upper = max(lower, 1.0 + jitter_ratio)
    return min(max_seconds, base * random.uniform(lower, upper))


AI_CIRCUITS = CircuitBreakerRegistry()
