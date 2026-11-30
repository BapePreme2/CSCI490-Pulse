"""The alert state machine against real Postgres: persistence and full cycles."""

from dataclasses import replace

import psycopg
import pytest

from pulse_ingest.alerts import CATCH_UP_SECONDS, AlertTracker, RuleEvaluator
from pulse_ingest.migrate import apply_migrations
from pulse_ingest.schemas import AlertRuleIn, MetricBatch
from pulse_ingest.store import RETIRED_AFTER_SECONDS, Alert, AlertChange, AlertHistory, PostgresMetricStore

pytestmark = pytest.mark.integration

TS = 1789419042.0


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


def report(store, value, ts, host="web-1", **tags):
    store.write_batch(
        MetricBatch(
            host=host,
            metrics=[{"name": "cpu.usage", "unit": "percent", "value": value, "timestamp": ts, "tags": tags}],
        )
    )


def add_rule(db_url, duration=30, threshold=80.0):
    return query(
        db_url,
        "INSERT INTO alert_rules (name, metric_name, operator, threshold, duration_seconds) "
        "VALUES ('High CPU', 'cpu.usage', '>', %s, %s) RETURNING id",
        (threshold, duration),
    )[0][0]


def host_id(db_url, host="web-1"):
    return query(db_url, "SELECT id FROM hosts WHERE hostname = %s", (host,))[0][0]


def new_alert(db_url, rule_id, **overrides):
    fields = dict(
        id=None, rule_id=rule_id, host_id=host_id(db_url), hostname="web-1", unit="percent",
        tags={"core": "0"}, rule_name="High CPU", metric_name="cpu.usage", operator=">",
        threshold=80.0, duration_seconds=30, state="pending", pending_since=TS - 20,
        last_value=91.5, last_evaluated_at=TS,
    )
    fields.update(overrides)
    return Alert(**fields)


def test_inserted_alert_round_trips_through_open_alerts(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)

    (applied,) = store.apply_alert_changes([AlertChange("pending", None, new_alert(db_url, rule_id))])

    assert applied.after.id is not None
    assert store.open_alerts() == [applied.after]


def test_update_and_delete_apply_to_the_right_row(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    (a,) = store.apply_alert_changes([AlertChange("pending", None, new_alert(db_url, rule_id))])
    (b,) = store.apply_alert_changes(
        [AlertChange("pending", None, new_alert(db_url, rule_id, tags={"core": "1"}))]
    )
    fired = new_alert(db_url, rule_id, id=a.after.id, state="firing", fired_at=TS + 10, last_value=99.0)

    store.apply_alert_changes([AlertChange("fired", a.after, fired), AlertChange("cancelled", b.after, None)])

    assert store.open_alerts() == [fired]


def test_resolved_alerts_are_not_open(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    (a,) = store.apply_alert_changes(
        [AlertChange("fired", None, new_alert(db_url, rule_id, state="firing", fired_at=TS))]
    )
    resolved = new_alert(
        db_url, rule_id, id=a.after.id, state="resolved", fired_at=TS, resolved_at=TS + 60,
        resolve_reason="recovered",
    )

    store.apply_alert_changes([AlertChange("resolved", a.after, resolved)])

    assert store.open_alerts() == []
    assert query(db_url, "SELECT state, resolve_reason FROM alerts") == [("resolved", "recovered")]


def test_a_failing_change_rolls_back_the_whole_cycle(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    ok = AlertChange("pending", None, new_alert(db_url, rule_id))
    duplicate_open = AlertChange("pending", None, new_alert(db_url, rule_id))

    with pytest.raises(psycopg.errors.UniqueViolation):
        store.apply_alert_changes([ok, duplicate_open])

    assert store.open_alerts() == []


def test_open_alert_survives_its_rule_being_deleted(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    store.apply_alert_changes([AlertChange("fired", None, new_alert(db_url, rule_id, state="firing", fired_at=TS))])
    query(db_url, "DELETE FROM alert_rules WHERE id = %s RETURNING id", (rule_id,))

    (a,) = store.open_alerts()

    assert (a.rule_id, a.rule_name, a.state) == (None, "High CPU", "firing")


# --- full cycles: real samples -> RuleEvaluator -> AlertTracker -> Postgres ---


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def alert_rows(db_url):
    return query(
        db_url,
        "SELECT state, extract(epoch FROM pending_since), extract(epoch FROM fired_at), "
        "extract(epoch FROM resolved_at), resolve_reason, last_value FROM alerts ORDER BY id",
    )


def run_cycles(store, db_url, clock, samples, tracker=None):
    """Report each (offset, value) sample, then evaluate once at that time.

    With no catch-up window: these are about an API that has been running a
    while. The restart tests below set up their own evaluator."""
    tracker = tracker or AlertTracker(store)
    evaluator = RuleEvaluator(store, tracker, clock=clock, catch_up=0)
    for offset, value in samples:
        clock.now = TS + offset
        if value is not None:
            report(store, value, clock.now)
        evaluator.evaluate_once()


def test_full_lifecycle_pending_firing_resolved(store, db_url):
    add_rule(db_url, duration=30)
    clock = Clock(TS)

    run_cycles(store, db_url, clock, [(0, 95.0), (10, 96.0), (20, 97.0)])
    assert alert_rows(db_url) == [("pending", TS, None, None, None, 97.0)]

    run_cycles(store, db_url, clock, [(30, 98.0)])
    assert alert_rows(db_url) == [("firing", TS, TS + 30, None, None, 98.0)]

    run_cycles(store, db_url, clock, [(40, 99.0), (50, 40.0)])
    assert alert_rows(db_url) == [("resolved", TS, TS + 30, TS + 50, "recovered", 40.0)]


def test_a_breach_that_ends_before_its_duration_leaves_no_history(store, db_url):
    add_rule(db_url, duration=30)
    clock = Clock(TS)

    run_cycles(store, db_url, clock, [(0, 95.0), (10, 96.0), (20, 50.0)])

    assert alert_rows(db_url) == []


def test_a_host_that_stops_reporting_resolves_as_not_evaluated(store, db_url):
    add_rule(db_url, duration=0)
    clock = Clock(TS)

    # Fires at 0; silent after 10; at 41 the last sample is over 30s old.
    run_cycles(store, db_url, clock, [(0, 95.0), (10, 95.0), (30, None), (41, None)])

    assert alert_rows(db_url) == [("resolved", TS, TS, TS + 41, "not_evaluated", 95.0)]


def test_a_restarted_api_continues_open_alerts_instead_of_refiring(store, db_url):
    add_rule(db_url, duration=0)
    clock = Clock(TS)
    run_cycles(store, db_url, clock, [(0, 95.0)])

    # A fresh tracker and evaluator, as after an API restart.
    run_cycles(store, db_url, clock, [(10, 96.0)], tracker=AlertTracker(store))

    assert alert_rows(db_url) == [("firing", TS, TS, None, None, 96.0)]


def restarted_evaluator(store, clock):
    """The evaluator a freshly started API runs, catch-up window included."""
    return RuleEvaluator(store, AlertTracker(store), clock=clock)


def evaluate_at(evaluator, clock, offset):
    clock.now = TS + offset
    evaluator.evaluate_once()


def test_a_restart_that_leaves_a_gap_keeps_firing_alerts_until_the_backlog_lands(store, db_url):
    # Found running the MVP against a test fleet (OPS-03): with the API down
    # long enough that the last stored sample went stale, the restarted API
    # resolved the alert as "not evaluated", then fired a new one when the
    # agents' buffered samples arrived seconds later.
    add_rule(db_url, duration=0)
    clock = Clock(TS)
    run_cycles(store, db_url, clock, [(0, 95.0), (10, 95.0)])

    # Down from 10 to 50; the agent keeps collecting and backs off.
    evaluator = restarted_evaluator(store, clock)
    evaluate_at(evaluator, clock, 50)
    evaluate_at(evaluator, clock, 60)
    assert alert_rows(db_url) == [("firing", TS, TS, None, None, 95.0)]

    for offset in (20, 30, 40, 50, 60):
        report(store, 95.0, TS + offset)
    evaluate_at(evaluator, clock, 65)

    assert alert_rows(db_url) == [("firing", TS, TS, None, None, 95.0)]


def test_a_host_that_stays_silent_after_a_restart_resolves_once_caught_up(store, db_url):
    add_rule(db_url, duration=0)
    clock = Clock(TS)
    run_cycles(store, db_url, clock, [(0, 95.0)])

    evaluator = restarted_evaluator(store, clock)
    evaluate_at(evaluator, clock, 50)
    evaluate_at(evaluator, clock, 50 + CATCH_UP_SECONDS - 1)
    assert [row[0] for row in alert_rows(db_url)] == ["firing"]

    evaluate_at(evaluator, clock, 50 + CATCH_UP_SECONDS)
    assert alert_rows(db_url) == [("resolved", TS, TS, TS + 50 + CATCH_UP_SECONDS, "not_evaluated", 95.0)]


def test_disabling_a_rule_right_after_a_restart_still_resolves_its_alerts_at_once(store, db_url):
    add_rule(db_url, duration=0)
    clock = Clock(TS)
    run_cycles(store, db_url, clock, [(0, 95.0)])
    query(db_url, "UPDATE alert_rules SET enabled = false RETURNING id")

    evaluate_at(restarted_evaluator(store, clock), clock, 5)

    assert alert_rows(db_url) == [("resolved", TS, TS, TS + 5, "not_evaluated", 95.0)]


def test_a_new_breach_after_resolving_opens_a_new_alert(store, db_url):
    add_rule(db_url, duration=0)
    clock = Clock(TS)

    run_cycles(store, db_url, clock, [(0, 95.0), (10, 40.0), (20, 95.0)])

    assert [row[0] for row in alert_rows(db_url)] == ["resolved", "firing"]


# --- the alert history (DASH-09) ---


def insert(store, db_url, rule_id, **overrides):
    (applied,) = store.apply_alert_changes([AlertChange("inserted", None, new_alert(db_url, rule_id, **overrides))])
    return applied.after


def firing_alert(store, db_url, rule_id, fired_at, core, **overrides):
    return insert(store, db_url, rule_id, state="firing", fired_at=fired_at, tags={"core": core}, **overrides)


def resolved_alert(store, db_url, rule_id, fired_at, reason="recovered", **overrides):
    return insert(
        store, db_url, rule_id, state="resolved", fired_at=fired_at, resolved_at=fired_at + 60,
        resolve_reason=reason, **overrides,
    )


def test_history_lists_fired_alerts_firing_first_then_newest_first(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    insert(store, db_url, rule_id, tags={"core": "9"})  # pending: it hasn't fired, so it isn't history
    old = resolved_alert(store, db_url, rule_id, fired_at=TS - 3000)
    recent = resolved_alert(store, db_url, rule_id, fired_at=TS - 100, reason="not_evaluated")
    firing = firing_alert(store, db_url, rule_id, fired_at=TS - 5000, core="1")
    # Fired in the same evaluation cycle as `recent`, so the same fired_at.
    same_cycle = resolved_alert(store, db_url, rule_id, fired_at=TS - 100)

    history = store.list_alerts(None, None, 100)

    assert history.alerts == [firing, same_cycle, recent, old]
    assert (history.has_more, history.firing_count) == (False, 1)


def test_history_filters_by_host_and_state(store, db_url):
    report(store, 91.5, TS, core="0")
    report(store, 91.5, TS, host="db-1", core="0")
    rule_id = add_rule(db_url)
    web_firing = firing_alert(store, db_url, rule_id, fired_at=TS, core="0")
    web_resolved = resolved_alert(store, db_url, rule_id, fired_at=TS - 600)
    firing_alert(store, db_url, rule_id, fired_at=TS, core="0", host_id=host_id(db_url, "db-1"), hostname="db-1")

    assert store.list_alerts("web-1", None, 100).alerts == [web_firing, web_resolved]
    assert store.list_alerts(None, "resolved", 100).alerts == [web_resolved]
    # The firing count ignores the state filter, so a page showing only
    # resolved alerts can still say how many are firing.
    assert store.list_alerts("db-1", "resolved", 100) == AlertHistory([], has_more=False, firing_count=1)
    assert store.list_alerts(None, "firing", 100).firing_count == 2
    assert store.list_alerts("ghost", None, 100) == AlertHistory([], has_more=False, firing_count=0)


def test_history_is_limited_and_says_when_there_is_more(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    alerts = [resolved_alert(store, db_url, rule_id, fired_at=TS - i) for i in range(3)]

    two, three = store.list_alerts(None, None, 2), store.list_alerts(None, None, 3)

    assert (two.alerts, two.has_more) == (alerts[:2], True)
    assert (three.alerts, three.has_more) == (alerts, False)


def test_history_keeps_alerts_whose_rule_was_deleted(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    alert = resolved_alert(store, db_url, rule_id, fired_at=TS - 600)

    query(db_url, "DELETE FROM alert_rules WHERE id = %s RETURNING id", (rule_id,))

    assert store.list_alerts(None, None, 100).alerts == [replace(alert, rule_id=None)]


def test_anomaly_alert_fields_round_trip(store, db_url):
    report(store, 91.5, TS, core="0")
    rule_id = add_rule(db_url)
    alert = new_alert(
        db_url, rule_id, kind="anomaly", baseline_seconds=600, threshold=3.0,
        last_baseline_mean=40.25, last_baseline_stddev=6.5,
    )

    (applied,) = store.apply_alert_changes([AlertChange("pending", None, alert)])
    (opened,) = store.open_alerts()
    fired = replace(opened, state="firing", fired_at=TS + 10, last_baseline_mean=41.0, last_baseline_stddev=7.0)
    store.apply_alert_changes([AlertChange("fired", opened, fired)])

    assert opened == applied.after
    assert store.list_alerts(None, None, 10).alerts == [fired]


# --- host-down rules (ALERT-06) ---


def add_host_down_rule(store, threshold=60, host=None, enabled=True):
    rule = AlertRuleIn(name="Host down", kind="host_down", threshold=threshold, host=host, enabled=enabled)
    return store.create_rule(rule).id


def last_heard(db_url, offset, host="web-1"):
    """Set when the API last heard from `host` to TS + offset. Reports set
    it to the database's real clock, which the tests' clock isn't."""
    query(db_url, "UPDATE hosts SET last_seen_at = to_timestamp(%s) WHERE hostname = %s RETURNING id", (TS + offset, host))


def watched(store, now):
    return [(s.rule_id, s.hostname, s.points[-1].value) for s in store.host_down_series(now)]


def test_a_silent_host_fires_a_host_down_alert_and_resolves_when_it_reports_again(store, db_url):
    add_host_down_rule(store, threshold=60)
    report(store, 50.0, TS)
    last_heard(db_url, 0)
    clock = Clock(TS)
    evaluator = RuleEvaluator(store, AlertTracker(store), clock=clock, catch_up=0)

    evaluate_at(evaluator, clock, 59)
    assert alert_rows(db_url) == []

    evaluate_at(evaluator, clock, 60)
    assert alert_rows(db_url) == [("firing", TS, TS + 60, None, None, 60.0)]

    evaluate_at(evaluator, clock, 90)
    assert alert_rows(db_url) == [("firing", TS, TS + 60, None, None, 90.0)]

    last_heard(db_url, 95)
    evaluate_at(evaluator, clock, 100)
    assert alert_rows(db_url) == [("resolved", TS, TS + 60, TS + 100, "recovered", 5.0)]


def test_host_down_alerts_record_the_rule_and_host(store, db_url):
    rule_id = add_host_down_rule(store, threshold=30)
    report(store, 50.0, TS)
    last_heard(db_url, 0)
    clock = Clock(TS + 45)

    RuleEvaluator(store, AlertTracker(store), clock=clock, catch_up=0).evaluate_once()

    (a,) = store.open_alerts()
    assert (a.rule_id, a.hostname, a.kind, a.metric_name, a.operator, a.threshold) == (
        rule_id, "web-1", "host_down", "host.silence", ">=", 30.0,
    )
    assert (a.unit, a.tags, a.duration_seconds, a.last_value) == ("seconds", {}, 0, 45.0)


def test_a_fleet_wide_host_down_rule_watches_every_host_and_a_host_rule_only_its_own(store, db_url):
    report(store, 50.0, TS, host="web-1")
    report(store, 50.0, TS, host="web-2")
    last_heard(db_url, 0, host="web-1")
    last_heard(db_url, -10, host="web-2")
    fleet = add_host_down_rule(store)
    own = add_host_down_rule(store, host="web-2")

    assert watched(store, TS + 5) == [(fleet, "web-1", 5.0), (fleet, "web-2", 15.0), (own, "web-2", 15.0)]


def test_disabled_host_down_rules_watch_nothing(store, db_url):
    report(store, 50.0, TS)
    add_host_down_rule(store, enabled=False)

    assert watched(store, TS) == []


def test_a_host_silent_for_over_a_week_is_treated_as_retired(store, db_url):
    report(store, 50.0, TS, host="old")
    report(store, 50.0, TS, host="web-1")
    last_heard(db_url, -RETIRED_AFTER_SECONDS - 1, host="old")
    last_heard(db_url, -RETIRED_AFTER_SECONDS, host="web-1")
    rule_id = add_host_down_rule(store)

    assert watched(store, TS) == [(rule_id, "web-1", float(RETIRED_AFTER_SECONDS))]


def test_host_down_rules_are_not_matched_against_stored_samples(store, db_url):
    # Even if an agent sent a metric by that name.
    store.write_batch(
        MetricBatch(host="web-1", metrics=[{"name": "host.silence", "unit": "seconds", "value": 999, "timestamp": TS}])
    )
    add_host_down_rule(store)

    assert store.rule_series(since=TS - 30, padding=30) == []


def test_a_restart_fires_no_host_down_alert_for_silence_the_outage_caused(store, db_url):
    add_host_down_rule(store, threshold=60)
    report(store, 50.0, TS)
    last_heard(db_url, 0)
    clock = Clock(TS)

    # The API comes back at 100 to a host last heard from at 0; its agent's
    # buffered reports land at 150, inside the catch-up window.
    evaluator = restarted_evaluator(store, clock)
    evaluate_at(evaluator, clock, 100)
    last_heard(db_url, 150)
    evaluate_at(evaluator, clock, 100 + CATCH_UP_SECONDS)

    assert alert_rows(db_url) == []


def test_a_host_still_silent_after_catching_up_fires(store, db_url):
    add_host_down_rule(store, threshold=60)
    report(store, 50.0, TS)
    last_heard(db_url, 0)
    clock = Clock(TS)

    evaluator = restarted_evaluator(store, clock)
    evaluate_at(evaluator, clock, 100)
    evaluate_at(evaluator, clock, 100 + CATCH_UP_SECONDS)

    assert alert_rows(db_url) == [("firing", TS, TS + 100 + CATCH_UP_SECONDS, None, None, 100 + CATCH_UP_SECONDS)]


@pytest.mark.parametrize(
    "column, value",
    [("metric_name", "cpu.usage"), ("operator", ">"), ("threshold", 10), ("duration_seconds", 60)],
)
def test_the_database_rejects_a_malformed_host_down_rule(db_url, column, value):
    row = {"metric_name": "host.silence", "operator": ">=", "threshold": 60, "duration_seconds": 0, column: value}

    with pytest.raises(psycopg.errors.CheckViolation):
        query(
            db_url,
            "INSERT INTO alert_rules (name, kind, metric_name, operator, threshold, duration_seconds) "
            "VALUES ('Host down', 'host_down', %(metric_name)s, %(operator)s, %(threshold)s, %(duration_seconds)s) "
            "RETURNING id",
            row,
        )
