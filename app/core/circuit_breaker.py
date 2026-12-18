"""Small in-process circuit breaker for synchronous external dependencies."""

from __future__ import annotations

import threading
import time

import structlog

logger = structlog.get_logger(__name__)


class CircuitOpenError(RuntimeError):
    """Raised when a dependency is skipped because its circuit is open."""


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int = 5,
        recovery_seconds: float = 30.0,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be positive")
        if recovery_seconds <= 0:
            raise ValueError("recovery_seconds must be positive")
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self._failures = 0
        self._opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._is_open_locked(time.monotonic())

    def _is_open_locked(self, now: float) -> bool:
        if self._opened_at is None:
            return False
        return now - self._opened_at < self.recovery_seconds

    def allow(self, *, now: float | None = None) -> bool:
        moment = time.monotonic() if now is None else now
        with self._lock:
            return not self._is_open_locked(moment)

    def record_success(self) -> None:
        with self._lock:
            if self._opened_at is not None:
                logger.info("circuit_breaker_closed", breaker=self.name)
            self._failures = 0
            self._opened_at = None

    def record_failure(self, *, now: float | None = None) -> None:
        moment = time.monotonic() if now is None else now
        with self._lock:
            if self._opened_at is not None:
                # A probe after the cooldown failed: restart the open window.
                if moment - self._opened_at >= self.recovery_seconds:
                    self._opened_at = moment
                return
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._opened_at = moment
                logger.warning(
                    "circuit_breaker_opened",
                    breaker=self.name,
                    failures=self._failures,
                    recovery_seconds=self.recovery_seconds,
                )
