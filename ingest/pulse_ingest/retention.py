"""Retention (STORE-04): delete metric samples older than a set number of
days, once a night, so the database stops growing.

At 90 series every 10 seconds one host adds about 270 MB a day (OPS-06).
The default, 7 days, is the dashboard's longest chart range, and keeps a
host to about 2 GB: a few hosts fit on a small VM's disk. Rules never look
back more than 2 days (a duration and a baseline of up to 24 hours each),
so retention can't be set shorter than that.

The API runs a Pruner thread alongside the rule evaluator. Run by hand:

    python -m pulse_ingest.retention [--days N] [--dry-run]
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import psycopg
from psycopg_pool import PoolTimeout

from pulse_ingest.store import PruneStore

logger = logging.getLogger(__name__)

DAY_SECONDS = 24 * 3600
DEFAULT_RETENTION_DAYS = 7
# The longest a rule looks back: duration_seconds plus baseline_seconds, at
# most a day each (schemas.MAX_RULE_DURATION_SECONDS, MAX_BASELINE_SECONDS).
MIN_RETENTION_DAYS = 2
DEFAULT_PRUNE_TIME = dt.time(3, 0)
# Rows deleted per transaction. A batch takes tens of milliseconds, so other
# writers never wait long, and a night's pruning of one host (about 780,000
# samples) is under a hundred transactions.
DEFAULT_BATCH_SIZE = 10_000
# The thread re-checks the wall clock at least this often while waiting for
# the next run, so a clock change or a suspended machine can't push the run
# far past its time.
MAX_WAIT_SECONDS = 60.0


@dataclass(frozen=True)
class RetentionConfig:
    days: int | None  # None: keep everything, never prune
    prune_at: dt.time = DEFAULT_PRUNE_TIME

    @property
    def enabled(self) -> bool:
        return self.days is not None

    @classmethod
    def from_env(cls) -> RetentionConfig:
        """`PULSE_RETENTION_DAYS` (default 7; 0 turns pruning off) and
        `PULSE_PRUNE_TIME` (default 03:00, the API's local time; set `TZ` to
        choose the zone)."""
        return cls(
            days=parse_retention_days(os.environ.get("PULSE_RETENTION_DAYS", "")),
            prune_at=parse_prune_time(os.environ.get("PULSE_PRUNE_TIME", "")),
        )


def parse_retention_days(raw: str) -> int | None:
    """PULSE_RETENTION_DAYS: the default when empty, None (keep everything)
    for 0."""
    raw = raw.strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError:
        raise ValueError(f"PULSE_RETENTION_DAYS must be a whole number of days, not {raw!r}") from None
    if days == 0:
        return None
    if days < MIN_RETENTION_DAYS:
        raise ValueError(
            f"PULSE_RETENTION_DAYS must be at least {MIN_RETENTION_DAYS} (rules look back up to 2 days), "
            f"or 0 to keep everything; not {days}"
        )
    return days


def parse_prune_time(raw: str) -> dt.time:
    raw = raw.strip()
    if not raw:
        return DEFAULT_PRUNE_TIME
    hours, sep, minutes = raw.partition(":")
    if sep and hours.isdigit() and minutes.isdigit() and len(minutes) == 2 and len(hours) <= 2:
        if int(hours) < 24 and int(minutes) < 60:
            return dt.time(int(hours), int(minutes))
    raise ValueError(f"PULSE_PRUNE_TIME must be a 24-hour time like 03:00, not {raw!r}")


def next_prune_time(after: float, at: dt.time, tz: dt.tzinfo | None = None) -> float:
    """The first time strictly after `after` (Unix seconds) that the clock
    in `tz` reads `at`; with no `tz`, the machine's local time zone. It's a
    wall-clock time, so across a daylight-saving change the gap between runs
    is 23 or 25 hours."""
    current = dt.datetime.fromtimestamp(after, tz)
    for days_ahead in range(3):
        candidate = dt.datetime.combine(current.date() + dt.timedelta(days=days_ahead), at, tzinfo=tz)
        if candidate.timestamp() > after:
            return candidate.timestamp()
    raise AssertionError("unreachable: a clock reads every time of day within 3 days")


def describe_time(when: float, tz: dt.tzinfo | None = None) -> str:
    """`2026-12-07 03:00 PST`: a time for a log line, in the zone the
    schedule uses."""
    moment = dt.datetime.fromtimestamp(when, tz) if tz else dt.datetime.fromtimestamp(when).astimezone()
    return moment.strftime("%Y-%m-%d %H:%M %Z").strip()


@dataclass(frozen=True)
class PruneResult:
    cutoff: float
    deleted: int
    seconds: float


class Pruner:
    """Deletes samples older than `config.days` once a night, at
    `config.prune_at`, in a background thread, then vacuums the table so new
    samples reuse the space. Nothing is pruned at startup: an API restarted
    in the evening doesn't start deleting while it's being used."""

    def __init__(
        self,
        store: PruneStore,
        config: RetentionConfig,
        batch_size: int = DEFAULT_BATCH_SIZE,
        clock: Callable[[], float] = time.time,
        tz: dt.tzinfo | None = None,
        max_wait: float = MAX_WAIT_SECONDS,
    ) -> None:
        if config.days is None:
            raise ValueError("Pruner needs a retention period; pruning is off")
        self._store = store
        self._days = config.days
        self._at = config.prune_at
        self._batch_size = batch_size
        self._clock = clock
        self._tz = tz
        self._max_wait = max_wait
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.next_run = next_prune_time(clock(), self._at, tz)

    def prune_once(self) -> PruneResult:
        """Prune now: delete every sample older than the retention period."""
        cutoff = self._clock() - self._days * DAY_SECONDS
        started = time.monotonic()
        deleted = self._store.prune_samples(cutoff, self._batch_size, should_stop=self._stop.is_set)
        if deleted and not self._stop.is_set():
            self._store.vacuum_samples()
        result = PruneResult(cutoff=cutoff, deleted=deleted, seconds=time.monotonic() - started)
        logger.info(
            "Pruned %d sample(s) older than %d days (before %s) in %.1fs",
            result.deleted, self._days, describe_time(cutoff, self._tz), result.seconds,
        )
        return result

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pulse-pruner", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stops waiting, or stops pruning after the current batch."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            remaining = self.next_run - self._clock()
            if remaining > 0:
                self._stop.wait(min(remaining, self._max_wait))
                continue
            scheduled = self.next_run
            try:
                self.prune_once()
            except (psycopg.OperationalError, PoolTimeout) as exc:
                # Tomorrow's run deletes today's share too; nothing is lost
                # by waiting a night, and nothing retries in a tight loop.
                logger.warning("Sample pruning skipped, database unavailable: %s", exc)
            except Exception:
                logger.exception("Sample pruning failed")
            # Never earlier than the run just done, even if the clock was set
            # back meanwhile: the same night isn't pruned twice.
            self.next_run = next_prune_time(max(scheduled, self._clock()), self._at, self._tz)


def main(argv: list[str] | None = None) -> int:
    """Prune now, against PULSE_DATABASE_URL, with the API's retention
    settings or --days. --dry-run only counts."""
    from pulse_ingest.migrate import database_url
    from pulse_ingest.store import PostgresMetricStore

    parser = argparse.ArgumentParser(
        prog="python -m pulse_ingest.retention",
        description="Delete metric samples older than the retention period (PULSE_RETENTION_DAYS, default 7).",
    )
    parser.add_argument("--days", type=int, help="keep this many days instead of PULSE_RETENTION_DAYS")
    parser.add_argument("--dry-run", action="store_true", help="count what would be deleted; delete nothing")
    args = parser.parse_args(argv)

    if args.days is not None:
        if args.days < MIN_RETENTION_DAYS:
            parser.error(f"--days must be at least {MIN_RETENTION_DAYS} (rules look back up to 2 days)")
        days: int | None = args.days
    else:
        try:
            days = parse_retention_days(os.environ.get("PULSE_RETENTION_DAYS", ""))
        except ValueError as exc:
            parser.error(str(exc))
        if days is None:
            parser.error("pruning is off (PULSE_RETENTION_DAYS=0); pass --days N to prune anyway")

    store = PostgresMetricStore(database_url(), max_size=1)
    store.open()
    try:
        cutoff = time.time() - days * DAY_SECONDS
        when = describe_time(cutoff)
        if args.dry_run:
            count = store.count_samples_before(cutoff)
            print(f"Would delete {count:,} sample(s) older than {days} days (before {when}).")
            return 0
        started = time.monotonic()
        deleted = store.prune_samples(cutoff)
        if deleted:
            store.vacuum_samples()
        print(f"Deleted {deleted:,} sample(s) older than {days} days (before {when}) in {time.monotonic() - started:.1f}s.")
        return 0
    except (psycopg.OperationalError, PoolTimeout) as exc:
        print(f"error: can't reach the database: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    sys.exit(main())
