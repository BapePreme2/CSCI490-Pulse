"""Retention (STORE-04): settings, the nightly schedule, the pruner thread,
the Postgres pruning queries, and the command-line tool."""

import datetime as dt
import logging
import threading
import time
from zoneinfo import ZoneInfo

import psycopg
import pytest

from pulse_ingest import retention
from pulse_ingest.app import create_app
from pulse_ingest.migrate import apply_migrations
from pulse_ingest.retention import (
    DAY_SECONDS,
    DEFAULT_BATCH_SIZE,
    Pruner,
    RetentionConfig,
    describe_time,
    next_prune_time,
    parse_prune_time,
    parse_retention_days,
)
from pulse_ingest.schemas import AlertRuleIn, MetricBatch
from pulse_ingest.store import PostgresMetricStore
from tests.fakes import FakeStore

UTC = dt.timezone.utc
LA = ZoneInfo("America/Los_Angeles")


def utc(*args) -> float:
    return dt.datetime(*args, tzinfo=UTC).timestamp()


def la(*args) -> float:
    return dt.datetime(*args, tzinfo=LA).timestamp()


# --- settings ---------------------------------------------------------------


def test_defaults_keep_seven_days_and_prune_at_three():
    config = RetentionConfig.from_env()

    assert config == RetentionConfig(days=7, prune_at=dt.time(3, 0))
    assert config.enabled


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", " 30 ")
    monkeypatch.setenv("PULSE_PRUNE_TIME", "4:30")

    assert RetentionConfig.from_env() == RetentionConfig(days=30, prune_at=dt.time(4, 30))


def test_zero_days_turns_pruning_off(monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", "0")

    config = RetentionConfig.from_env()

    assert config.days is None
    assert not config.enabled


@pytest.mark.parametrize("raw", ["1", "-3"])
def test_retention_shorter_than_the_rules_look_back_is_refused(raw):
    with pytest.raises(ValueError, match="at least 2 .*rules look back up to 2 days.*or 0 to keep everything"):
        parse_retention_days(raw)


def test_two_days_is_the_shortest_allowed():
    assert parse_retention_days("2") == 2


@pytest.mark.parametrize("raw", ["7.5", "week", "7d"])
def test_retention_must_be_a_whole_number_of_days(raw):
    with pytest.raises(ValueError, match="whole number of days"):
        parse_retention_days(raw)


@pytest.mark.parametrize(
    "raw, expected",
    [("03:00", dt.time(3)), ("3:00", dt.time(3)), ("00:00", dt.time(0)), ("23:59", dt.time(23, 59)), (" 12:05 ", dt.time(12, 5))],
)
def test_prune_time_is_a_24_hour_clock_time(raw, expected):
    assert parse_prune_time(raw) == expected


def test_prune_time_defaults_to_three():
    assert parse_prune_time("") == dt.time(3, 0)


@pytest.mark.parametrize("raw", ["24:00", "03:60", "3", "3pm", "03:5", "003:00", "-1:00", "03:00:00", "aa:bb"])
def test_a_malformed_prune_time_is_refused(raw):
    with pytest.raises(ValueError, match="24-hour time like 03:00"):
        parse_prune_time(raw)


# --- the schedule -----------------------------------------------------------


def test_next_run_is_today_if_the_time_hasnt_come_yet():
    assert next_prune_time(utc(2026, 12, 6, 2, 59, 59), dt.time(3), UTC) == utc(2026, 12, 6, 3)


def test_next_run_is_tomorrow_once_the_time_has_passed():
    assert next_prune_time(utc(2026, 12, 6, 3, 0, 1), dt.time(3), UTC) == utc(2026, 12, 7, 3)


def test_next_run_is_strictly_later_than_the_given_time():
    assert next_prune_time(utc(2026, 12, 6, 3), dt.time(3), UTC) == utc(2026, 12, 7, 3)


def test_runs_follow_the_wall_clock_across_the_end_of_daylight_saving():
    # 2026-11-01: Los Angeles goes from PDT (UTC-7) back to PST (UTC-8).
    first = la(2026, 10, 31, 3)
    second = next_prune_time(first, dt.time(3), LA)

    assert second == la(2026, 11, 1, 3)
    assert dt.datetime.fromtimestamp(second, LA).strftime("%H:%M %Z") == "03:00 PST"
    assert second - first == 25 * 3600


def test_runs_follow_the_wall_clock_across_the_start_of_daylight_saving():
    # 2026-03-08: PST to PDT; the night is an hour shorter.
    first = la(2026, 3, 7, 3)
    second = next_prune_time(first, dt.time(3), LA)

    assert dt.datetime.fromtimestamp(second, LA).strftime("%Y-%m-%d %H:%M %Z") == "2026-03-08 03:00 PDT"
    assert second - first == 23 * 3600


def test_a_time_the_clock_skips_still_runs_that_day():
    # 02:30 doesn't exist in Los Angeles on 2026-03-08.
    after = la(2026, 3, 8, 0, 0)
    run = next_prune_time(after, dt.time(2, 30), LA)

    assert run > after
    assert dt.datetime.fromtimestamp(run, LA).date() == dt.date(2026, 3, 8)


def test_without_a_zone_it_uses_the_machines_local_time():
    run = next_prune_time(time.time(), dt.time(3, 0))

    assert dt.datetime.fromtimestamp(run).time() == dt.time(3, 0)
    assert 0 < run - time.time() <= 25 * 3600


def test_describe_time():
    assert describe_time(utc(2026, 12, 7, 3), UTC) == "2026-12-07 03:00 UTC"
    assert describe_time(la(2026, 12, 7, 3), LA) == "2026-12-07 03:00 PST"


# --- the pruner -------------------------------------------------------------


class FakePruneStore:
    def __init__(self, deleted=0, errors=()):
        self.deleted = deleted
        self.errors = list(errors)
        self.prunes = []
        self.should_stop = None
        self.vacuums = 0
        self.called = threading.Event()

    def prune_samples(self, before, batch_size, should_stop=lambda: False):
        self.prunes.append((before, batch_size))
        self.should_stop = should_stop
        self.called.set()
        if self.errors:
            raise self.errors.pop(0)
        return self.deleted

    def vacuum_samples(self):
        self.vacuums += 1

    def count_samples_before(self, before):
        return self.deleted


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


NOW = utc(2026, 12, 6, 12)
SEVEN_DAYS = RetentionConfig(days=7, prune_at=dt.time(3, 0))


def test_prune_once_deletes_everything_older_than_the_retention_period(caplog):
    store = FakePruneStore(deleted=5)
    pruner = Pruner(store, SEVEN_DAYS, clock=Clock(NOW), tz=UTC)

    with caplog.at_level(logging.INFO, logger="pulse_ingest.retention"):
        result = pruner.prune_once()

    assert store.prunes == [(NOW - 7 * DAY_SECONDS, DEFAULT_BATCH_SIZE)]
    assert (result.cutoff, result.deleted) == (NOW - 7 * DAY_SECONDS, 5)
    assert store.vacuums == 1
    assert any(
        r.getMessage().startswith("Pruned 5 sample(s) older than 7 days (before 2026-11-29 12:00 UTC) in ")
        for r in caplog.records
    )


def test_nothing_deleted_means_no_vacuum():
    store = FakePruneStore(deleted=0)

    Pruner(store, SEVEN_DAYS, clock=Clock(NOW), tz=UTC).prune_once()

    assert store.vacuums == 0


def test_a_prune_cut_short_by_shutdown_skips_the_vacuum():
    store = FakePruneStore(deleted=5)
    pruner = Pruner(store, SEVEN_DAYS, clock=Clock(NOW), tz=UTC)
    pruner.stop()

    pruner.prune_once()

    assert store.should_stop() is True
    assert store.vacuums == 0


def test_the_batch_size_is_passed_through():
    store = FakePruneStore()

    Pruner(store, SEVEN_DAYS, batch_size=500, clock=Clock(NOW), tz=UTC).prune_once()

    assert store.prunes[0][1] == 500


def test_a_pruner_needs_a_retention_period():
    with pytest.raises(ValueError, match="pruning is off"):
        Pruner(FakePruneStore(), RetentionConfig(days=None))


def test_the_first_run_is_the_next_prune_time_not_startup():
    pruner = Pruner(FakePruneStore(), SEVEN_DAYS, clock=Clock(NOW), tz=UTC)

    assert pruner.next_run == utc(2026, 12, 7, 3)


def test_the_thread_prunes_at_the_scheduled_time_once_then_waits_a_day():
    clock = Clock(utc(2026, 12, 6, 2, 59))
    store = FakePruneStore(deleted=3)
    pruner = Pruner(store, SEVEN_DAYS, clock=clock, tz=UTC, max_wait=0.01)
    scheduled = pruner.next_run

    pruner.start()
    try:
        time.sleep(0.05)
        assert store.prunes == [], "pruned before its time"
        # Exactly the scheduled time: the run must not repeat within it.
        clock.now = scheduled
        assert store.called.wait(5)
        time.sleep(0.1)
    finally:
        pruner.stop()

    assert store.prunes == [(scheduled - 7 * DAY_SECONDS, DEFAULT_BATCH_SIZE)]
    assert pruner.next_run == scheduled + DAY_SECONDS


def test_a_database_outage_skips_the_night_without_retrying_in_a_loop(caplog):
    clock = Clock(utc(2026, 12, 6, 3))
    store = FakePruneStore(errors=[psycopg.OperationalError("connection refused")])
    pruner = Pruner(store, SEVEN_DAYS, clock=clock, tz=UTC, max_wait=0.01)
    pruner.next_run = clock.now

    pruner.start()
    try:
        assert store.called.wait(5)
        time.sleep(0.1)
    finally:
        pruner.stop()

    assert len(store.prunes) == 1
    assert pruner.next_run == utc(2026, 12, 7, 3)
    assert any(
        r.levelno == logging.WARNING
        and r.getMessage() == "Sample pruning skipped, database unavailable: connection refused"
        for r in caplog.records
    )


def test_an_unexpected_error_is_logged_with_its_traceback_and_the_thread_carries_on(caplog):
    clock = Clock(utc(2026, 12, 6, 3))
    store = FakePruneStore(errors=[RuntimeError("bug")])
    pruner = Pruner(store, SEVEN_DAYS, clock=clock, tz=UTC, max_wait=0.01)
    pruner.next_run = clock.now

    pruner.start()
    try:
        assert store.called.wait(5)
        time.sleep(0.05)
        assert pruner._thread.is_alive()
    finally:
        pruner.stop()

    failures = [r for r in caplog.records if r.getMessage() == "Sample pruning failed"]
    assert failures and failures[0].exc_info is not None
    assert pruner.next_run == utc(2026, 12, 7, 3)


def test_stop_doesnt_wait_out_the_night():
    pruner = Pruner(FakePruneStore(), SEVEN_DAYS)
    pruner.start()

    started = time.monotonic()
    pruner.stop()

    assert time.monotonic() - started < 1


def test_a_wall_clock_jump_is_noticed_without_waiting_for_the_old_deadline():
    # The thread re-reads the clock every max_wait seconds, so a clock that
    # jumps past the run (an NTP correction, a resumed laptop) triggers it.
    clock = Clock(utc(2026, 12, 6, 12))
    store = FakePruneStore()
    pruner = Pruner(store, SEVEN_DAYS, clock=clock, tz=UTC, max_wait=0.02)

    pruner.start()
    try:
        clock.now = utc(2026, 12, 7, 3, 0, 5)
        assert store.called.wait(5)
    finally:
        pruner.stop()


# --- in the API -------------------------------------------------------------


def pruning_logs(caplog):
    return [r.getMessage() for r in caplog.records if "pruning" in r.getMessage()]


def test_the_api_logs_its_retention_at_startup(caplog):
    with caplog.at_level(logging.INFO, logger="pulse_ingest.app"):
        create_app(api_keys=[])

    [line] = pruning_logs(caplog)
    assert line.startswith("Sample pruning on: keeping 7 days of samples, pruned nightly at 03:00 (next ")


def test_the_api_says_when_pruning_is_off(caplog, monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", "0")

    with caplog.at_level(logging.INFO, logger="pulse_ingest.app"):
        create_app(api_keys=[])

    assert pruning_logs(caplog) == ["Sample pruning off (PULSE_RETENTION_DAYS=0): metric samples are kept forever"]


def test_the_api_refuses_to_start_with_a_bad_retention_setting(monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", "1")

    with pytest.raises(ValueError, match="PULSE_RETENTION_DAYS must be at least 2"):
        create_app(api_keys=[])


def test_an_api_with_an_injected_store_doesnt_prune(caplog):
    # Like the rule evaluator, only the app's own Postgres store is pruned.
    with caplog.at_level(logging.INFO, logger="pulse_ingest.app"):
        create_app(api_keys=[], store=FakeStore())

    assert pruning_logs(caplog) == []


# --- Postgres ---------------------------------------------------------------

TS = 1789419042.579  # 2026-09-14 21:30:42.579 UTC
CUTOFF = TS - 7 * DAY_SECONDS


@pytest.fixture
def db_url(scratch_db_url):
    apply_migrations(scratch_db_url)
    return scratch_db_url


@pytest.fixture
def store(db_url):
    s = PostgresMetricStore(db_url, min_size=1, max_size=2)
    s.open()
    yield s
    s.close()


def query(db_url, sql, params=()):
    with psycopg.connect(db_url) as conn:
        return conn.execute(sql, params).fetchall()


def write(store, host, name, *timestamps, **tags):
    store.write_batch(
        MetricBatch(
            host=host,
            metrics=[{"name": name, "unit": "percent", "value": 1.0, "timestamp": t, "tags": tags} for t in timestamps],
        )
    )


def remaining(db_url):
    rows = query(
        db_url,
        """SELECT h.hostname, m.name, extract(epoch FROM v.ts)::float8 FROM metric_values v
           JOIN hosts h ON h.id = v.host_id JOIN metrics m ON m.id = v.metric_id ORDER BY 1, 2, 3""",
    )
    return [(host, name, round(ts, 3)) for host, name, ts in rows]


@pytest.mark.integration
def test_prune_deletes_only_samples_older_than_the_cutoff(store, db_url):
    old = [CUTOFF - 3 * DAY_SECONDS, CUTOFF - 1]
    new = [CUTOFF + 1, TS]
    write(store, "web-1", "cpu.usage", *old, *new, core="0")
    write(store, "web-1", "cpu.usage", *old, *new, core="1")
    write(store, "web-2", "memory.used", *old, *new)

    deleted = store.prune_samples(CUTOFF)

    assert deleted == 6
    assert remaining(db_url) == [
        ("web-1", "cpu.usage", round(CUTOFF + 1, 3)),
        ("web-1", "cpu.usage", round(CUTOFF + 1, 3)),
        ("web-1", "cpu.usage", round(TS, 3)),
        ("web-1", "cpu.usage", round(TS, 3)),
        ("web-2", "memory.used", round(CUTOFF + 1, 3)),
        ("web-2", "memory.used", round(TS, 3)),
    ]


@pytest.mark.integration
def test_a_sample_exactly_at_the_cutoff_is_kept(store, db_url):
    write(store, "web-1", "cpu.usage", CUTOFF)

    assert store.prune_samples(CUTOFF) == 0
    assert remaining(db_url) == [("web-1", "cpu.usage", round(CUTOFF, 3))]


@pytest.mark.integration
def test_prune_works_through_every_metric_in_batches(store, db_url):
    write(store, "web-1", "cpu.usage", *[CUTOFF - 60 * i for i in range(1, 6)])
    write(store, "web-1", "load.avg", *[CUTOFF - 60 * i for i in range(1, 4)])
    write(store, "web-1", "load.avg", TS)

    deleted = store.prune_samples(CUTOFF, batch_size=2)

    assert deleted == 8
    assert remaining(db_url) == [("web-1", "load.avg", round(TS, 3))]


@pytest.mark.integration
def test_prune_stops_between_batches_when_asked(store, db_url):
    write(store, "web-1", "cpu.usage", *[CUTOFF - 60 * i for i in range(1, 6)])
    checks = iter([False, True])

    deleted = store.prune_samples(CUTOFF, batch_size=2, should_stop=lambda: next(checks, True))

    assert deleted == 2
    assert store.count_samples_before(CUTOFF) == 3


@pytest.mark.integration
def test_prune_deletes_the_oldest_samples_first(store, db_url):
    write(store, "web-1", "cpu.usage", *[CUTOFF - 60 * i for i in range(1, 6)])
    checks = iter([False, True])

    store.prune_samples(CUTOFF, batch_size=2, should_stop=lambda: next(checks, True))

    assert [ts for _, _, ts in remaining(db_url)] == [round(CUTOFF - 60 * i, 3) for i in (3, 2, 1)]


@pytest.mark.integration
def test_prune_leaves_hosts_metrics_rules_and_alert_history_alone(store, db_url):
    write(store, "web-1", "cpu.usage", CUTOFF - 60)
    store.create_rule(
        AlertRuleIn(name="High CPU", metric_name="cpu.usage", operator=">", threshold=80, duration_seconds=60)
    )
    with psycopg.connect(db_url) as conn:
        conn.execute(
            """INSERT INTO alerts (rule_id, host_id, unit, rule_name, metric_name, operator, threshold,
                                   duration_seconds, state, pending_since, fired_at, resolved_at,
                                   resolve_reason, last_value, last_evaluated_at)
               SELECT r.id, h.id, 'percent', r.name, 'cpu.usage', '>', 80, 60, 'resolved',
                      to_timestamp(%s), to_timestamp(%s), to_timestamp(%s), 'recovered', 95, to_timestamp(%s)
               FROM alert_rules r, hosts h""",
            (CUTOFF - 600, CUTOFF - 540, CUTOFF - 60, CUTOFF - 60),
        )
    before = {t: query(db_url, f"SELECT count(*) FROM {t}")[0][0] for t in ("hosts", "metrics", "alert_rules", "alerts")}

    assert store.prune_samples(CUTOFF) == 1

    after = {t: query(db_url, f"SELECT count(*) FROM {t}")[0][0] for t in before}
    assert after == before == {"hosts": 1, "metrics": 1, "alert_rules": 1, "alerts": 1}


@pytest.mark.integration
def test_pruning_twice_deletes_nothing_the_second_time(store):
    write(store, "web-1", "cpu.usage", CUTOFF - 60, TS)

    assert store.prune_samples(CUTOFF) == 1
    assert store.prune_samples(CUTOFF) == 0


@pytest.mark.integration
def test_prune_with_no_samples_at_all(store):
    assert store.prune_samples(CUTOFF) == 0


@pytest.mark.integration
def test_count_samples_before_counts_what_prune_would_delete(store):
    write(store, "web-1", "cpu.usage", CUTOFF - 120, CUTOFF - 60, CUTOFF, TS)

    assert store.count_samples_before(CUTOFF) == 2
    assert store.prune_samples(CUTOFF) == 2


@pytest.mark.integration
def test_vacuum_runs_and_hands_back_a_transactional_connection(db_url):
    s = PostgresMetricStore(db_url, min_size=1, max_size=1)
    s.open()
    try:
        write(s, "web-1", "cpu.usage", CUTOFF - 60, TS)
        s.prune_samples(CUTOFF)

        s.vacuum_samples()

        with s._pool.connection() as conn:
            assert conn.autocommit is False
        write(s, "web-1", "cpu.usage", TS + 10)
        assert query(db_url, "SELECT count(*) FROM metric_values") == [(2,)]
        [(last_vacuum,)] = query(db_url, "SELECT last_vacuum FROM pg_stat_user_tables WHERE relname = 'metric_values'")
        assert last_vacuum is not None
    finally:
        s.close()


@pytest.mark.integration
def test_the_pruner_against_postgres(store, db_url):
    write(store, "web-1", "cpu.usage", NOW - 8 * DAY_SECONDS, NOW - 6 * DAY_SECONDS, NOW)

    result = Pruner(store, SEVEN_DAYS, batch_size=1, clock=Clock(NOW), tz=UTC).prune_once()

    assert result.deleted == 1
    assert [ts for _, _, ts in remaining(db_url)] == [round(NOW - 6 * DAY_SECONDS, 3), round(NOW, 3)]


# --- the command-line tool --------------------------------------------------


@pytest.fixture
def seeded(db_url, store, monkeypatch):
    """Two samples older than 7 days, two newer, against PULSE_DATABASE_URL."""
    monkeypatch.setenv("PULSE_DATABASE_URL", db_url)
    now = time.time()
    write(store, "web-1", "cpu.usage", now - 9 * DAY_SECONDS, now - 8 * DAY_SECONDS, now - 3 * DAY_SECONDS, now)
    return db_url


@pytest.mark.integration
def test_cli_dry_run_counts_without_deleting(seeded, capsys):
    assert retention.main(["--dry-run"]) == 0

    out = capsys.readouterr().out
    assert out.startswith("Would delete 2 sample(s) older than 7 days (before ")
    assert query(seeded, "SELECT count(*) FROM metric_values") == [(4,)]


@pytest.mark.integration
def test_cli_prunes_with_the_apis_setting(seeded, capsys, monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", "5")

    assert retention.main([]) == 0

    assert capsys.readouterr().out.startswith("Deleted 2 sample(s) older than 5 days (before ")
    assert query(seeded, "SELECT count(*) FROM metric_values") == [(2,)]


@pytest.mark.integration
def test_cli_days_overrides_the_setting(seeded, capsys, monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", "0")

    assert retention.main(["--days", "2"]) == 0

    assert capsys.readouterr().out.startswith("Deleted 3 sample(s) older than 2 days")
    assert query(seeded, "SELECT count(*) FROM metric_values") == [(1,)]


def test_cli_refuses_fewer_than_two_days(capsys):
    with pytest.raises(SystemExit) as exc:
        retention.main(["--days", "1"])

    assert exc.value.code == 2
    assert "--days must be at least 2" in capsys.readouterr().err


def test_cli_says_how_to_prune_when_pruning_is_off(capsys, monkeypatch):
    monkeypatch.setenv("PULSE_RETENTION_DAYS", "0")

    with pytest.raises(SystemExit) as exc:
        retention.main([])

    assert exc.value.code == 2
    assert "pruning is off (PULSE_RETENTION_DAYS=0); pass --days N to prune anyway" in capsys.readouterr().err


def test_cli_reports_an_unreachable_database(capsys, monkeypatch):
    class Unreachable:
        def __init__(self, *args, **kwargs):
            pass

        def open(self):
            pass

        def close(self):
            pass

        def prune_samples(self, *args, **kwargs):
            raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr("pulse_ingest.store.PostgresMetricStore", Unreachable)

    assert retention.main([]) == 1
    assert "error: can't reach the database: connection refused" in capsys.readouterr().err
