from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from pulse_ingest.schemas import AlertRuleIn, MetricBatch

HostStatus = Literal["online", "offline"]

# A host is "online" if its last report is more recent than this. Fixed and
# generous rather than derived per-host from each agent's own interval
# (which would need tracking recent gaps per host): comfortably above the
# packaged agent's default 10s interval_seconds, while still flipping to
# offline within a demo-able amount of time if an agent is killed.
STALE_AFTER_SECONDS = 30
# GET /hosts/{host}/metrics/latest returns the series a host reported in this
# long before its newest sample: every series an agent is still sending, at
# any interval up to STALE_AFTER_SECONDS, many times over. A series that
# stopped longer ago than this (a closed port, an unmounted disk) is left out.
LATEST_WINDOW_SECONDS = 600
# A host-down rule (ALERT-06) stops watching a host that has been silent
# this long: it's taken to be retired rather than down, and any alert still
# firing on it closes as not evaluated. Without a cut-off, every host that
# was switched off for good, but never removed by hand (a SQL delete, see
# docs/runbook.md), would keep an alert firing forever. A week is well past
# the longest threshold a rule can have (a day, MAX_RULE_DURATION_SECONDS).
RETIRED_AFTER_SECONDS = 7 * 24 * 3600
# The unit of a host-down rule's value, host.silence.
HOST_DOWN_UNIT = "seconds"
# Postgres sort memory for the rule evaluator's query (see rule_series()).
EVALUATION_WORK_MEM = "64MB"

# xmax = 0 is the standard Postgres idiom for "this row was just inserted,
# not touched by the ON CONFLICT update branch" within the same command --
# that's how a host's first-ever contact (self-registration) is detected.
_UPSERT_HOST = """
INSERT INTO hosts (hostname) VALUES (%s)
ON CONFLICT (hostname) DO UPDATE SET last_seen_at = now()
RETURNING id, (xmax = 0) AS is_new
"""

# The no-op DO UPDATE makes RETURNING yield rows that already existed too.
_UPSERT_METRICS = """
INSERT INTO metrics (name, unit)
SELECT * FROM unnest(%s::text[], %s::text[])
ON CONFLICT (name, unit) DO UPDATE SET name = EXCLUDED.name
RETURNING id, name, unit
"""

# The whole batch in one statement, its columns passed as arrays (OPS-06):
# one round trip and one plan instead of one INSERT per sample, which
# executemany sent even when pipelined.
_INSERT_VALUES = """
INSERT INTO metric_values (host_id, metric_id, ts, value, tags)
SELECT %s, s.metric_id, to_timestamp(s.ts), s.value, s.tags
FROM unnest(%s::bigint[], %s::float8[], %s::float8[], %s::jsonb[]) AS s(metric_id, ts, value, tags)
ON CONFLICT DO NOTHING
"""

_HOST_EXISTS = "SELECT 1 FROM hosts WHERE hostname = %s"

# The "key metrics" a fleet overview shows at a glance: each host's overall
# cpu.usage and memory.used/memory.total. Each is the newest sample of that
# (host, metric), found by walking the natural-key index (host_id,
# metric_id, ts) backwards from the newest entry and stopping at the first
# match, so the cost doesn't grow with history. (The first version sorted
# every sample of these metrics ever stored, every time the fleet page
# polled; see docs/ops-06-load-test.md.) metrics is looked up by name in an
# outer LATERAL so the inner scan has a fixed metric_id to walk.
#
# cpu.usage fans out per-core (tagged with "core"); the overall reading is
# the one lacking that tag specifically -- NOT a requirement of zero tags
# altogether, since an agent's other configured tags (environment, say)
# land on every metric it reports, overall CPU included. memory.used/total
# never fan out at all, so any reading for those names is "the" one
# regardless of its tags.
_LIST_HOSTS = """
SELECT
    h.hostname,
    extract(epoch FROM h.first_seen_at),
    extract(epoch FROM h.last_seen_at),
    cpu.value,
    mem_used.value,
    mem_total.value
FROM hosts h
LEFT JOIN LATERAL (
    SELECT newest.value FROM metrics m
    CROSS JOIN LATERAL (
        SELECT v.value, v.ts FROM metric_values v
        WHERE v.host_id = h.id AND v.metric_id = m.id AND NOT (v.tags ? 'core')
        ORDER BY v.ts DESC LIMIT 1
    ) newest
    WHERE m.name = 'cpu.usage'
    ORDER BY newest.ts DESC LIMIT 1
) cpu ON true
LEFT JOIN LATERAL (
    SELECT newest.value FROM metrics m
    CROSS JOIN LATERAL (
        SELECT v.value, v.ts FROM metric_values v
        WHERE v.host_id = h.id AND v.metric_id = m.id
        ORDER BY v.ts DESC LIMIT 1
    ) newest
    WHERE m.name = 'memory.used'
    ORDER BY newest.ts DESC LIMIT 1
) mem_used ON true
LEFT JOIN LATERAL (
    SELECT newest.value FROM metrics m
    CROSS JOIN LATERAL (
        SELECT v.value, v.ts FROM metric_values v
        WHERE v.host_id = h.id AND v.metric_id = m.id
        ORDER BY v.ts DESC LIMIT 1
    ) newest
    WHERE m.name = 'memory.total'
    ORDER BY newest.ts DESC LIMIT 1
) mem_total ON true
ORDER BY h.last_seen_at DESC, h.hostname
"""

# The newest value of every series the host is still reporting: every
# series with a sample in the LATEST_WINDOW_SECONDS before the host's own
# newest sample (by the agent's clock, so clock skew can't empty it). The
# host's newest sample comes from one backwards index step per metric
# (newest), and each metric's recent samples from a range scan of the
# natural-key index, so the cost is a few minutes of samples however much
# history the host has. (The first version ran DISTINCT ON over all of it,
# every 5 seconds the host page polled; see docs/ops-06-load-test.md.)
# The DISTINCT ON belongs inside the LATERAL: it picks each tag set's newest
# sample within one metric, and it stops Postgres from flattening the
# subquery into a plain join, which it plans as one scan over every sample
# of the host instead of one index range scan per metric.
_LATEST_QUERY = """
WITH host AS (
    SELECT id FROM hosts WHERE hostname = %(host)s
),
newest AS (
    SELECT m.id AS metric_id, n.ts
    FROM host
    CROSS JOIN metrics m
    CROSS JOIN LATERAL (
        SELECT v.ts FROM metric_values v
        WHERE v.host_id = host.id AND v.metric_id = m.id
        ORDER BY v.ts DESC LIMIT 1
    ) n
),
bound AS (
    SELECT max(ts) - %(window)s * interval '1 second' AS since FROM newest
)
SELECT m.name, m.unit, r.tags, r.value, extract(epoch FROM r.ts)
FROM host
CROSS JOIN bound
CROSS JOIN newest
CROSS JOIN LATERAL (
    SELECT DISTINCT ON (v.tags) v.tags, v.value, v.ts FROM metric_values v
    WHERE v.host_id = host.id AND v.metric_id = newest.metric_id AND v.ts >= bound.since
    ORDER BY v.tags, v.ts DESC
) r
JOIN metrics m ON m.id = newest.metric_id
ORDER BY newest.metric_id, r.tags
"""

_HISTORY_QUERY = """
SELECT m.unit, v.tags, extract(epoch FROM v.ts), v.value
FROM metric_values v
JOIN hosts h ON h.id = v.host_id
JOIN metrics m ON m.id = v.metric_id
WHERE h.hostname = %s AND m.name = %s
  AND v.ts >= to_timestamp(%s) AND v.ts <= to_timestamp(%s)
ORDER BY m.unit, v.tags, v.ts
"""

# Every series each enabled rule watches whose latest sample is at or after
# `since`, with that series' samples from (duration_seconds + padding) before
# its latest sample onward: the sliding window ALERT-03's sustained-duration
# check walks back through. An anomaly rule's window reaches baseline_seconds
# further back, so every sample in it has its own full baseline behind it.
# A rule's tag_filter matches a series when its non-null values are
# contained in the series' tags and none of its null-valued keys are present
# at all (see migrations/003_alert_rules.sql).
#
# One row per (rule, series), its samples as two arrays in time order: the
# rows a large fleet's windows add up to (294,000 samples for 500 hosts and
# this project's test rule set) cost more to send and turn into Python
# objects, tags and all, than to find; as arrays, tags are decoded once per
# series (OPS-06). The scan's ts filter only bounds the scan: since a kept
# series' latest sample is >= since, none of its window starts earlier than
# that bound. Each series is then trimmed to its own window, from
# window_start, in rule_series().
# The scan itself is one range scan of metric_values_metric_ts_idx per rule
# (migration 006), made explicit with a LATERAL subquery; OFFSET 0 keeps
# Postgres from flattening it into a plain join, which it is free to plan as
# a scan of the whole table, and did. Each rule's tag filter is split once,
# in the MATERIALIZED rules CTE, into the tags a series must have and the
# keys it must not; written inline, Postgres rebuilt the key list for every
# sample it read (OPS-06).
_RULE_SERIES_QUERY = """
WITH rules AS MATERIALIZED (
    SELECT r.*,
           jsonb_strip_nulls(r.tag_filter) AS required_tags,
           ARRAY(SELECT key FROM jsonb_each(r.tag_filter) WHERE value = 'null'::jsonb) AS absent_keys
    FROM alert_rules r
    -- Host-down rules watch no stored series (see host_down_series()).
    WHERE r.enabled AND r.kind <> 'host_down'
),
matched AS (
    SELECT
        r.id AS rule_id,
        r.duration_seconds + coalesce(r.baseline_seconds, 0) AS reach_seconds,
        v.host_id, v.metric_id, v.tags, v.ts, v.value
    FROM rules r
    JOIN metrics m ON m.name = r.metric_name
    CROSS JOIN LATERAL (
        SELECT v.host_id, v.metric_id, v.tags, v.ts, v.value
        FROM metric_values v
        WHERE v.metric_id = m.id
          AND v.ts >= to_timestamp(%(since)s)
              - (r.duration_seconds + coalesce(r.baseline_seconds, 0) + %(padding)s) * interval '1 second'
          AND (r.host_id IS NULL OR r.host_id = v.host_id)
          AND v.tags @> r.required_tags
          AND NOT (v.tags ?| r.absent_keys)
        OFFSET 0
    ) v
),
series AS (
    SELECT
        rule_id, reach_seconds, host_id, metric_id, tags,
        extract(epoch FROM max(ts))::float8 AS latest,
        array_agg(extract(epoch FROM ts)::float8 ORDER BY ts) AS timestamps,
        array_agg(value ORDER BY ts) AS values
    FROM matched
    GROUP BY rule_id, reach_seconds, host_id, metric_id, tags
    HAVING max(ts) >= to_timestamp(%(since)s)
)
SELECT
    r.id, r.name, r.metric_name, r.operator, r.threshold, r.duration_seconds,
    r.kind, r.baseline_seconds, s.host_id, h.hostname, m.unit, s.tags,
    s.latest - (s.reach_seconds + %(padding)s) AS window_start, s.timestamps, s.values
FROM series s
JOIN rules r ON r.id = s.rule_id
JOIN hosts h ON h.id = s.host_id
JOIN metrics m ON m.id = s.metric_id
ORDER BY r.id, s.host_id, s.metric_id, s.tags
"""

# Every host each enabled host-down rule watches (its own host, or every
# host for a fleet-wide rule) with when the API last heard from it, leaving
# out hosts silent for longer than RETIRED_AFTER_SECONDS.
_HOST_DOWN_SERIES_QUERY = """
SELECT r.id, r.name, r.metric_name, r.operator, r.threshold, r.duration_seconds,
       h.id, h.hostname, extract(epoch FROM h.last_seen_at)::float8
FROM alert_rules r
JOIN hosts h ON r.host_id IS NULL OR r.host_id = h.id
WHERE r.enabled AND r.kind = 'host_down'
  AND h.last_seen_at >= to_timestamp(%(retired_before)s)
ORDER BY r.id, h.id
"""

_ALERT_SELECT = """
SELECT
    a.id, a.rule_id, a.host_id, h.hostname, a.unit, a.tags,
    a.rule_name, a.metric_name, a.operator, a.threshold, a.duration_seconds,
    a.state, extract(epoch FROM a.pending_since), extract(epoch FROM a.fired_at),
    extract(epoch FROM a.resolved_at), a.resolve_reason, a.last_value,
    extract(epoch FROM a.last_evaluated_at), a.kind, a.baseline_seconds,
    a.last_baseline_mean, a.last_baseline_stddev
FROM alerts a
JOIN hosts h ON h.id = a.host_id
"""

_OPEN_ALERTS = _ALERT_SELECT + "WHERE a.state <> 'resolved' ORDER BY a.id"

# The alert history: every alert that fired (pending ones haven't, and a
# pending alert that recovers is deleted, so it never shows up here).
# Still-firing alerts come first, then the rest by when they fired; id
# breaks ties, since alerts that fire in the same evaluation cycle share
# fired_at exactly.
_ALERT_HISTORY = _ALERT_SELECT + """
WHERE a.state <> 'pending'
  AND (%(host)s::text IS NULL OR h.hostname = %(host)s)
  AND (%(state)s::text IS NULL OR a.state = %(state)s)
ORDER BY a.state = 'firing' DESC, a.fired_at DESC, a.id DESC
LIMIT %(limit)s
"""

_FIRING_COUNT = """
SELECT count(*)
FROM alerts a
JOIN hosts h ON h.id = a.host_id
WHERE a.state = 'firing' AND (%(host)s::text IS NULL OR h.hostname = %(host)s)
"""

_INSERT_ALERT = """
INSERT INTO alerts (
    rule_id, host_id, unit, tags, rule_name, metric_name, operator, threshold,
    duration_seconds, state, pending_since, fired_at, resolved_at, resolve_reason,
    last_value, last_evaluated_at, kind, baseline_seconds, last_baseline_mean, last_baseline_stddev
) VALUES (
    %(rule_id)s, %(host_id)s, %(unit)s, %(tags)s, %(rule_name)s, %(metric_name)s,
    %(operator)s, %(threshold)s, %(duration_seconds)s, %(state)s,
    to_timestamp(%(pending_since)s), to_timestamp(%(fired_at)s), to_timestamp(%(resolved_at)s),
    %(resolve_reason)s, %(last_value)s, to_timestamp(%(last_evaluated_at)s),
    %(kind)s, %(baseline_seconds)s, %(last_baseline_mean)s, %(last_baseline_stddev)s
)
RETURNING id
"""

# The series identity (rule, host, unit, tags) never changes on an update.
_UPDATE_ALERT = """
UPDATE alerts SET
    rule_name = %(rule_name)s, metric_name = %(metric_name)s, operator = %(operator)s,
    threshold = %(threshold)s, duration_seconds = %(duration_seconds)s, state = %(state)s,
    pending_since = to_timestamp(%(pending_since)s), fired_at = to_timestamp(%(fired_at)s),
    resolved_at = to_timestamp(%(resolved_at)s), resolve_reason = %(resolve_reason)s,
    last_value = %(last_value)s, last_evaluated_at = to_timestamp(%(last_evaluated_at)s),
    kind = %(kind)s, baseline_seconds = %(baseline_seconds)s,
    last_baseline_mean = %(last_baseline_mean)s, last_baseline_stddev = %(last_baseline_stddev)s
WHERE id = %(id)s
"""

_DELETE_ALERT = "DELETE FROM alerts WHERE id = %s"

# A rule's host is exposed by hostname (NULL for fleet-wide), not host_id.
_RULE_SELECT = """
SELECT
    r.id, r.name, r.metric_name, r.operator, r.threshold, r.duration_seconds,
    h.hostname, r.tag_filter, r.enabled,
    extract(epoch FROM r.created_at), extract(epoch FROM r.updated_at), r.kind, r.baseline_seconds
FROM alert_rules r
LEFT JOIN hosts h ON h.id = r.host_id
"""

_INSERT_RULE = """
INSERT INTO alert_rules (
    name, metric_name, operator, threshold, duration_seconds, host_id, tag_filter, enabled, kind, baseline_seconds
)
VALUES (%(name)s, %(metric_name)s, %(operator)s, %(threshold)s, %(duration_seconds)s,
        %(host_id)s, %(tag_filter)s, %(enabled)s, %(kind)s, %(baseline_seconds)s)
RETURNING id
"""

_UPDATE_RULE = """
UPDATE alert_rules SET
    name = %(name)s, metric_name = %(metric_name)s, operator = %(operator)s,
    threshold = %(threshold)s, duration_seconds = %(duration_seconds)s,
    host_id = %(host_id)s, tag_filter = %(tag_filter)s, enabled = %(enabled)s,
    kind = %(kind)s, baseline_seconds = %(baseline_seconds)s, updated_at = now()
WHERE id = %(id)s
RETURNING id
"""

_DELETE_RULE = "DELETE FROM alert_rules WHERE id = %s"

_HOST_ID = "SELECT id FROM hosts WHERE hostname = %s"

_ENABLED_RULE_IDS = "SELECT id FROM alert_rules WHERE enabled"

# Retention (STORE-04). One batch of one metric's samples older than the
# cutoff: the oldest first, read in order from metric_values_metric_ts_idx
# (metric_id, ts), so a prune cut short leaves a clean cutoff rather than
# holes; then a delete by physical row address (a TID scan; `ctid IN (...)`
# would be planned as a join). Samples are never updated, so the addresses
# can't change in between.
_PRUNE_METRIC_IDS = "SELECT id FROM metrics ORDER BY id"

_PRUNE_BATCH = """
DELETE FROM metric_values
WHERE ctid = ANY (ARRAY(
    SELECT ctid FROM metric_values
    WHERE metric_id = %s AND ts < to_timestamp(%s)
    ORDER BY ts
    LIMIT %s
))
"""

_COUNT_BEFORE = "SELECT count(*) FROM metric_values WHERE ts < to_timestamp(%s)"


@dataclass(frozen=True)
class WriteResult:
    stored: int
    new_host: bool = False


@dataclass(frozen=True)
class LatestMetric:
    name: str
    unit: str
    tags: dict[str, str]
    value: float
    timestamp: float


@dataclass(frozen=True)
class HostSummary:
    hostname: str
    first_seen_at: float
    last_seen_at: float
    status: HostStatus
    cpu_usage: float | None = None
    memory_percent: float | None = None


@dataclass(frozen=True)
class HistoryPoint:
    timestamp: float
    value: float


@dataclass(frozen=True)
class HistorySeries:
    unit: str
    tags: dict[str, str]
    points: list[HistoryPoint] = field(default_factory=list)


RuleKind = Literal["threshold", "anomaly", "host_down"]


@dataclass(frozen=True)
class RuleSeries:
    """The recent samples of one series an alert rule watches, oldest first.
    For an anomaly rule they reach `baseline_seconds` further back, to give
    each sample in the sustained-duration window its own baseline.

    A host-down rule's series is one point, worked out rather than stored:
    at the evaluation time, the whole seconds since the host last reported
    (see host_down_series())."""

    rule_id: int
    rule_name: str
    metric_name: str
    operator: str
    threshold: float
    duration_seconds: int
    host_id: int
    hostname: str
    unit: str
    tags: dict[str, str]
    points: list[HistoryPoint] = field(default_factory=list)
    kind: RuleKind = "threshold"
    baseline_seconds: int | None = None


@dataclass(frozen=True)
class AlertRule:
    """One row of `alert_rules`, with `host` as a hostname (None = fleet-wide)."""

    id: int
    name: str
    metric_name: str
    operator: str
    threshold: float
    duration_seconds: int
    host: str | None
    tag_filter: dict[str, str | None]
    enabled: bool
    created_at: float
    updated_at: float
    kind: RuleKind = "threshold"
    # Anomaly rules only.
    baseline_seconds: int | None = None


class UnknownHostError(Exception):
    """A rule named a host that has never reported."""

    def __init__(self, host: str) -> None:
        super().__init__(f"Unknown host: {host}")
        self.host = host


AlertState = Literal["pending", "firing", "resolved"]
ResolveReason = Literal["recovered", "not_evaluated"]


@dataclass(frozen=True)
class Alert:
    """One row of `alerts`. `id` is None until it has been inserted."""

    id: int | None
    rule_id: int | None
    host_id: int
    hostname: str
    unit: str
    tags: dict[str, str]
    rule_name: str
    metric_name: str
    operator: str
    threshold: float
    duration_seconds: int
    state: AlertState
    pending_since: float
    last_value: float
    last_evaluated_at: float
    fired_at: float | None = None
    resolved_at: float | None = None
    resolve_reason: ResolveReason | None = None
    kind: RuleKind = "threshold"
    baseline_seconds: int | None = None
    # Anomaly alerts: the baseline the last evaluation compared against, with
    # the stddev as the spread the deviation was measured in (anomaly.spread).
    last_baseline_mean: float | None = None
    last_baseline_stddev: float | None = None


@dataclass(frozen=True)
class AlertHistory:
    """One page of the alert history (see QueryStore.list_alerts)."""

    alerts: list[Alert]
    # More alerts match than `limit` let through.
    has_more: bool
    # Alerts firing right now on the requested host(s), whatever `state` and
    # `limit` were.
    firing_count: int


@dataclass(frozen=True)
class AlertChange:
    """One alert transition to persist: `before` None inserts `after`,
    `after` None deletes `before`, and both present updates it."""

    kind: str
    before: Alert | None
    after: Alert | None


class MetricStore(Protocol):
    def write_batch(self, batch: MetricBatch) -> WriteResult:
        """Persist a batch atomically; already-stored samples are skipped."""


class QueryStore(Protocol):
    def host_exists(self, host: str) -> bool: ...

    def list_hosts(self, now: float | None = None) -> list[HostSummary]:
        """Every known host, most recently active first. `now` defaults to
        the real current time; overridable so online/offline is testable
        deterministically."""

    def get_host_summary(self, host: str, now: float | None = None) -> HostSummary | None:
        """One host's own summary, or None if unknown."""

    def get_latest(self, host: str) -> list[LatestMetric]:
        """The most recent value of every series (metric + tags) a host reports."""

    def get_history(self, host: str, name: str, start: float, end: float) -> list[HistorySeries]:
        """All samples for one metric name in [start, end], grouped into series by tags."""

    def list_alerts(self, host: str | None, state: str | None, limit: int) -> AlertHistory:
        """Up to `limit` alerts that fired (state "firing" or "resolved"),
        still-firing first, then newest first. `host` and `state` narrow it
        when given."""


class RuleStore(Protocol):
    def list_rules(self) -> list[AlertRule]: ...

    def get_rule(self, rule_id: int) -> AlertRule | None: ...

    def create_rule(self, rule: AlertRuleIn) -> AlertRule:
        """Raises UnknownHostError if `rule.host` has never reported."""

    def update_rule(self, rule_id: int, rule: AlertRuleIn) -> AlertRule | None:
        """Replace a rule entirely. None if it doesn't exist; raises
        UnknownHostError if `rule.host` has never reported."""

    def delete_rule(self, rule_id: int) -> bool:
        """False if it didn't exist. Its alerts are kept (rule_id SET NULL)."""


class PruneStore(Protocol):
    def prune_samples(
        self, before: float, batch_size: int, should_stop: Callable[[], bool] = lambda: False
    ) -> int:
        """Delete every sample older than `before`; returns how many."""
        ...

    def vacuum_samples(self) -> None: ...

    def count_samples_before(self, before: float) -> int: ...


class Store(MetricStore, QueryStore, RuleStore, Protocol):
    """Everything the API needs from a storage backend."""


class AlertStore(Protocol):
    def rule_series(self, since: float, padding: float) -> list[RuleSeries]:
        """For every enabled rule, each series it matches whose latest sample
        is at or after `since`, with its samples from `duration_seconds +
        padding` before that latest sample onward. Series with nothing that
        recent are omitted."""

    def host_down_series(self, now: float) -> list[RuleSeries]:
        """For every enabled host-down rule, each host it watches as a
        one-point series: the seconds from the host's last report to `now`.
        Hosts silent for over RETIRED_AFTER_SECONDS are omitted."""

    def open_alerts(self) -> list[Alert]:
        """Every pending or firing alert."""

    def enabled_rule_ids(self) -> set[int]: ...

    def apply_alert_changes(self, changes: list[AlertChange]) -> list[AlertChange]:
        """Persist the changes in one transaction. Returns them with inserted
        alerts' new ids filled in."""


def _configure_connection(conn: psycopg.Connection) -> None:
    # Postgres JIT-compiles a query whose estimated cost is high, as the rule
    # evaluator's and long history queries' are. For queries that finish in
    # well under a second and run every few seconds, compiling costs more
    # than it saves: about 150 ms of every evaluation pass (OPS-06).
    conn.execute("SET jit = off")
    conn.commit()


class PostgresMetricStore:
    def __init__(
        self,
        url: str,
        min_size: int = 1,
        max_size: int = 10,
        connect_timeout: float = 5.0,
    ) -> None:
        self._pool = ConnectionPool(
            url, min_size=min_size, max_size=max_size, timeout=connect_timeout, open=False,
            configure=_configure_connection,
        )

    def open(self) -> None:
        self._pool.open()

    def close(self) -> None:
        self._pool.close()

    def write_batch(self, batch: MetricBatch) -> WriteResult:
        # Sorted so concurrent batches lock shared metric rows in the same
        # order and cannot deadlock each other.
        pairs = sorted({(m.name, m.unit) for m in batch.metrics})

        with self._pool.connection() as conn, conn.cursor() as cur:
            host_id, is_new_host = cur.execute(_UPSERT_HOST, (batch.host,)).fetchone()

            cur.execute(_UPSERT_METRICS, ([p[0] for p in pairs], [p[1] for p in pairs]))
            metric_ids = {(name, unit): metric_id for metric_id, name, unit in cur.fetchall()}

            # host_id already identifies the host, so the agent's redundant
            # "host" tag is not stored on every row.
            cur.execute(
                _INSERT_VALUES,
                (
                    host_id,
                    [metric_ids[(m.name, m.unit)] for m in batch.metrics],
                    [m.timestamp for m in batch.metrics],
                    [m.value for m in batch.metrics],
                    [Jsonb({k: v for k, v in m.tags.items() if k != "host"}) for m in batch.metrics],
                ),
            )
            return WriteResult(stored=cur.rowcount, new_host=is_new_host)

    def host_exists(self, host: str) -> bool:
        with self._pool.connection() as conn:
            return conn.execute(_HOST_EXISTS, (host,)).fetchone() is not None

    def list_hosts(self, now: float | None = None) -> list[HostSummary]:
        now = time.time() if now is None else now
        with self._pool.connection() as conn:
            rows = conn.execute(_LIST_HOSTS).fetchall()
        return [
            HostSummary(
                hostname=hostname,
                first_seen_at=float(first),
                last_seen_at=float(last),
                status="online" if (now - float(last)) < STALE_AFTER_SECONDS else "offline",
                cpu_usage=cpu,
                memory_percent=(mem_used / mem_total * 100) if mem_used is not None and mem_total else None,
            )
            for hostname, first, last, cpu, mem_used, mem_total in rows
        ]

    def get_host_summary(self, host: str, now: float | None = None) -> HostSummary | None:
        # Reuses list_hosts() rather than a second copy of its query, so the
        # same key-metric tag-matching logic can't drift out of sync between
        # the two (a bug already hit once in the fleet-wide version).
        return next((h for h in self.list_hosts(now) if h.hostname == host), None)

    def get_latest(self, host: str) -> list[LatestMetric]:
        with self._pool.connection() as conn:
            rows = conn.execute(_LATEST_QUERY, {"host": host, "window": LATEST_WINDOW_SECONDS}).fetchall()
        return [
            LatestMetric(name=name, unit=unit, tags=tags, value=value, timestamp=float(ts))
            for name, unit, tags, value, ts in rows
        ]

    def get_history(self, host: str, name: str, start: float, end: float) -> list[HistorySeries]:
        with self._pool.connection() as conn:
            rows = conn.execute(_HISTORY_QUERY, (host, name, start, end)).fetchall()

        series_by_key: dict[str, HistorySeries] = {}
        order: list[str] = []
        for unit, tags, ts, value in rows:
            key = f"{unit}\x00{json.dumps(tags, sort_keys=True)}"
            if key not in series_by_key:
                series_by_key[key] = HistorySeries(unit=unit, tags=tags)
                order.append(key)
            series_by_key[key].points.append(HistoryPoint(timestamp=float(ts), value=value))
        return [series_by_key[key] for key in order]

    def rule_series(self, since: float, padding: float) -> list[RuleSeries]:
        with self._pool.connection() as conn:
            # Grouping a large fleet's windows sorts hundreds of thousands of
            # rows; with the default 4 MB that sort spilled to disk and took
            # half the evaluation pass (OPS-06). Only for this transaction.
            conn.execute(f"SET LOCAL work_mem = '{EVALUATION_WORK_MEM}'")
            rows = conn.execute(_RULE_SERIES_QUERY, {"since": since, "padding": padding}).fetchall()

        return [
            RuleSeries(
                rule_id=rule_id,
                rule_name=rule_name,
                metric_name=metric_name,
                operator=op,
                threshold=threshold,
                duration_seconds=duration,
                host_id=host_id,
                hostname=hostname,
                unit=unit,
                tags=tags,
                kind=kind,
                baseline_seconds=baseline,
                points=[
                    HistoryPoint(timestamp=ts, value=value)
                    for ts, value in zip(timestamps, values)
                    if ts >= window_start
                ],
            )
            for (
                rule_id, rule_name, metric_name, op, threshold, duration, kind, baseline, host_id, hostname, unit,
                tags, window_start, timestamps, values,
            ) in rows
        ]

    def host_down_series(self, now: float) -> list[RuleSeries]:
        with self._pool.connection() as conn:
            rows = conn.execute(_HOST_DOWN_SERIES_QUERY, {"retired_before": now - RETIRED_AFTER_SECONDS}).fetchall()
        # Each row is host_down_series()'s arguments up to last_seen_at.
        return [host_down_series(*row, now) for row in rows]

    def list_rules(self) -> list[AlertRule]:
        with self._pool.connection() as conn:
            rows = conn.execute(_RULE_SELECT + "ORDER BY r.id").fetchall()
        return [_rule_from_row(row) for row in rows]

    def get_rule(self, rule_id: int) -> AlertRule | None:
        with self._pool.connection() as conn:
            row = conn.execute(_RULE_SELECT + "WHERE r.id = %s", (rule_id,)).fetchone()
        return None if row is None else _rule_from_row(row)

    def create_rule(self, rule: AlertRuleIn) -> AlertRule:
        with self._pool.connection() as conn, conn.transaction():
            (rule_id,) = conn.execute(_INSERT_RULE, self._rule_params(conn, rule)).fetchone()
            return _rule_from_row(conn.execute(_RULE_SELECT + "WHERE r.id = %s", (rule_id,)).fetchone())

    def update_rule(self, rule_id: int, rule: AlertRuleIn) -> AlertRule | None:
        with self._pool.connection() as conn, conn.transaction():
            params = {**self._rule_params(conn, rule), "id": rule_id}
            if conn.execute(_UPDATE_RULE, params).fetchone() is None:
                return None
            return _rule_from_row(conn.execute(_RULE_SELECT + "WHERE r.id = %s", (rule_id,)).fetchone())

    def delete_rule(self, rule_id: int) -> bool:
        with self._pool.connection() as conn:
            return conn.execute(_DELETE_RULE, (rule_id,)).rowcount == 1

    @staticmethod
    def _rule_params(conn, rule: AlertRuleIn) -> dict:
        host_id = None
        if rule.host is not None:
            row = conn.execute(_HOST_ID, (rule.host,)).fetchone()
            if row is None:
                raise UnknownHostError(rule.host)
            host_id = row[0]
        return {
            "name": rule.name,
            "metric_name": rule.metric_name,
            "operator": rule.operator,
            "threshold": rule.threshold,
            "duration_seconds": rule.duration_seconds,
            "host_id": host_id,
            "tag_filter": Jsonb(rule.tag_filter),
            "enabled": rule.enabled,
            "kind": rule.kind,
            "baseline_seconds": rule.baseline_seconds,
        }

    def open_alerts(self) -> list[Alert]:
        with self._pool.connection() as conn:
            rows = conn.execute(_OPEN_ALERTS).fetchall()
        return [_alert_from_row(row) for row in rows]

    def enabled_rule_ids(self) -> set[int]:
        with self._pool.connection() as conn:
            return {rule_id for (rule_id,) in conn.execute(_ENABLED_RULE_IDS).fetchall()}

    def list_alerts(self, host: str | None, state: str | None, limit: int) -> AlertHistory:
        params = {"host": host, "state": state, "limit": limit + 1}
        with self._pool.connection() as conn:
            rows = conn.execute(_ALERT_HISTORY, params).fetchall()
            (firing_count,) = conn.execute(_FIRING_COUNT, params).fetchone()
        return AlertHistory(
            alerts=[_alert_from_row(row) for row in rows[:limit]],
            has_more=len(rows) > limit,
            firing_count=firing_count,
        )

    def apply_alert_changes(self, changes: list[AlertChange]) -> list[AlertChange]:
        applied: list[AlertChange] = []
        with self._pool.connection() as conn, conn.transaction():
            for change in changes:
                if change.after is None:
                    conn.execute(_DELETE_ALERT, (change.before.id,))
                elif change.before is None:
                    (alert_id,) = conn.execute(_INSERT_ALERT, _alert_params(change.after)).fetchone()
                    change = replace(change, after=replace(change.after, id=alert_id))
                else:
                    conn.execute(_UPDATE_ALERT, _alert_params(change.after))
                applied.append(change)
        return applied


    def prune_samples(
        self, before: float, batch_size: int = 10_000, should_stop: Callable[[], bool] = lambda: False
    ) -> int:
        """Delete every sample older than `before` (Unix seconds); returns
        how many. One metric at a time, `batch_size` rows per transaction,
        so ingestion and rule evaluation carry on in between and no single
        transaction holds a day's worth of deletions. Stops early, between
        batches, once `should_stop()` is true."""
        with self._pool.connection() as conn:
            metric_ids = [row[0] for row in conn.execute(_PRUNE_METRIC_IDS).fetchall()]
        deleted = 0
        for metric_id in metric_ids:
            while not should_stop():
                with self._pool.connection() as conn:
                    count = conn.execute(_PRUNE_BATCH, (metric_id, before, batch_size)).rowcount
                deleted += count
                if count < batch_size:
                    break
        return deleted

    def vacuum_samples(self) -> None:
        """VACUUM (ANALYZE) metric_values, so the space pruned samples took is
        reused by new ones instead of the table growing. It neither blocks
        nor waits for writes. VACUUM can't run inside a transaction, hence
        autocommit, put back before the connection returns to the pool."""
        with self._pool.connection() as conn:
            conn.autocommit = True
            try:
                conn.execute("VACUUM (ANALYZE) metric_values")
            finally:
                conn.autocommit = False

    def count_samples_before(self, before: float) -> int:
        with self._pool.connection() as conn:
            return conn.execute(_COUNT_BEFORE, (before,)).fetchone()[0]

def host_down_series(
    rule_id: int, rule_name: str, metric_name: str, operator: str, threshold: float, duration_seconds: int,
    host_id: int, hostname: str, last_seen_at: float, now: float,
) -> RuleSeries:
    """A host-down rule's one-point series for one host: its silence at `now`,
    in whole seconds (the evaluator runs every 10, so fractions are noise).
    Never negative, should the database's clock be slightly ahead of ours."""
    return RuleSeries(
        rule_id=rule_id,
        rule_name=rule_name,
        metric_name=metric_name,
        operator=operator,
        threshold=threshold,
        duration_seconds=duration_seconds,
        host_id=host_id,
        hostname=hostname,
        unit=HOST_DOWN_UNIT,
        tags={},
        points=[HistoryPoint(timestamp=now, value=float(max(0, round(now - last_seen_at))))],
        kind="host_down",
    )


def _rule_from_row(row) -> AlertRule:
    rule_id, name, metric_name, op, threshold, duration, host, tag_filter, enabled, created, updated, kind, baseline = row
    return AlertRule(
        id=rule_id,
        name=name,
        metric_name=metric_name,
        operator=op,
        threshold=threshold,
        duration_seconds=duration,
        host=host,
        tag_filter=tag_filter,
        enabled=enabled,
        created_at=float(created),
        updated_at=float(updated),
        kind=kind,
        baseline_seconds=baseline,
    )


def _alert_from_row(row) -> Alert:
    (
        alert_id, rule_id, host_id, hostname, unit, tags, rule_name, metric_name, op,
        threshold, duration, state, pending_since, fired_at, resolved_at, reason,
        last_value, evaluated_at, kind, baseline, baseline_mean, baseline_stddev,
    ) = row
    return Alert(
        id=alert_id,
        rule_id=rule_id,
        host_id=host_id,
        hostname=hostname,
        unit=unit,
        tags=tags,
        rule_name=rule_name,
        metric_name=metric_name,
        operator=op,
        threshold=threshold,
        duration_seconds=duration,
        state=state,
        pending_since=float(pending_since),
        fired_at=_epoch(fired_at),
        resolved_at=_epoch(resolved_at),
        resolve_reason=reason,
        last_value=last_value,
        last_evaluated_at=float(evaluated_at),
        kind=kind,
        baseline_seconds=baseline,
        last_baseline_mean=baseline_mean,
        last_baseline_stddev=baseline_stddev,
    )


def _epoch(value) -> float | None:
    return None if value is None else float(value)


def _alert_params(a: Alert) -> dict:
    return {
        "id": a.id,
        "rule_id": a.rule_id,
        "host_id": a.host_id,
        "unit": a.unit,
        "tags": Jsonb(a.tags),
        "rule_name": a.rule_name,
        "metric_name": a.metric_name,
        "operator": a.operator,
        "threshold": a.threshold,
        "duration_seconds": a.duration_seconds,
        "state": a.state,
        "pending_since": a.pending_since,
        "fired_at": a.fired_at,
        "resolved_at": a.resolved_at,
        "resolve_reason": a.resolve_reason,
        "last_value": a.last_value,
        "last_evaluated_at": a.last_evaluated_at,
        "kind": a.kind,
        "baseline_seconds": a.baseline_seconds,
        "last_baseline_mean": a.last_baseline_mean,
        "last_baseline_stddev": a.last_baseline_stddev,
    }
