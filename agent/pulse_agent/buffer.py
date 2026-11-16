from __future__ import annotations

import logging
import time
from collections import deque
from typing import Protocol

from pulse_agent.metrics import Metric

logger = logging.getLogger(__name__)


class Sender(Protocol):
    def send(self, metrics: list[Metric]) -> bool:
        """Attempt to deliver a batch of metrics. Returns True on success."""


class MetricBuffer:
    """Batches collected metrics and retries failed sends with exponential
    backoff, so a temporarily unreachable ingestion API doesn't lose data
    or spam it with retries.

    Capacity is counted in batches, one per collection cycle, so
    `max_batches` is a length of outage the agent rides out (100 batches at
    a 10s interval is about 16 minutes) however many metrics a host
    reports. Once a prolonged outage exceeds it, the oldest batch is dropped
    for each new one, which keeps the agent's own memory bounded.
    """

    def __init__(
        self,
        max_batches: int = 100,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
    ) -> None:
        if max_batches < 1:
            raise ValueError("max_batches must be at least 1")
        self._batches: deque[list[Metric]] = deque()
        self._count = 0
        self._max_batches = max_batches
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds
        self._consecutive_failures = 0
        self._next_attempt_time = 0.0

    def add(self, metrics: list[Metric]) -> None:
        if not metrics:
            return
        self._batches.append(list(metrics))
        self._count += len(metrics)
        dropped = 0
        while len(self._batches) > self._max_batches:
            dropped += len(self._batches.popleft())
        if dropped:
            self._count -= dropped
            logger.warning(
                "Metric buffer full (%d batches), dropped %d oldest metric(s)", self._max_batches, dropped
            )

    def flush(self, sender: Sender, now: float | None = None) -> bool:
        """Attempt to send everything currently buffered as one batch.

        Returns True if there was nothing to send or the send succeeded;
        False if a send was skipped (still in backoff) or failed.
        """
        now = time.time() if now is None else now
        if not self._batches:
            return True
        if now < self._next_attempt_time:
            return False

        batch = [metric for pending in self._batches for metric in pending]
        try:
            success = sender.send(batch)
        except Exception:
            logger.exception("Sender raised while flushing metric buffer")
            success = False

        if success:
            self._batches.clear()
            self._count = 0
            self._consecutive_failures = 0
            self._next_attempt_time = 0.0
            return True

        self._consecutive_failures += 1
        delay = min(self._base_backoff * (2 ** (self._consecutive_failures - 1)), self._max_backoff)
        self._next_attempt_time = now + delay
        logger.warning(
            "Failed to send %d metric(s), retrying in %.1fs (failure #%d)",
            len(batch), delay, self._consecutive_failures,
        )
        return False

    def __len__(self) -> int:
        """Buffered metrics (not batches)."""
        return self._count
