import logging
import threading
import time
from dataclasses import replace

import psycopg
import pytest

from pulse_ingest.alerts import CATCH_UP_SECONDS, OPERATORS, AlertTracker, RuleEvaluator, evaluate, plan_transitions
from pulse_ingest.schemas import Operator
from pulse_ingest.store import STALE_AFTER_SECONDS, Alert, HistoryPoint, RuleSeries, host_down_series

NOW = 1789419042.0


def rule_series(
    *values, every=10.0, operator=">", threshold=80.0, duration=0, rule_id=1, hostname="web-1", rule_name="High CPU",
    **tags,
):
    """A series whose values are `every` seconds apart, the last one at NOW.

    A value of None leaves a gap: no sample at that slot.
    """
    count = len(values)
    points = [
        HistoryPoint(timestamp=NOW - (count - 1 - i) * every, value=v)
        for i, v in enumerate(values)
        if v is not None
    ]
    return RuleSeries(
        rule_id=rule_id,
        rule_name=rule_name,
        metric_name="cpu.usage",
        operator=operator,
        threshold=threshold,
        duration_seconds=duration,
        host_id=7,
        hostname=hostname,
        unit="percent",
        tags=tags,
        points=points,
    )


def verdict(series, max_gap=STALE_AFTER_SECONDS):
    (e,) = evaluate([series], max_gap)
    return e


def silent_host(silence, threshold=60.0, rule_id=2, hostname="web-1", now=NOW):
    """A host-down rule's series for a host last heard from `silence` seconds
    before `now`."""
    return host_down_series(rule_id, "Host down", "host.silence", ">=", threshold, 0, 7, hostname, now - silence, now)


class FakeAlertStore:
    def __init__(self, series=(), errors=(), host_series=()):
        self.series = list(series)
        self.errors = list(errors)
        self.host_series = list(host_series)
        self.calls = []
        # The `now` of each host_down_series call.
        self.host_calls = []
        self.called = threading.Event()

    def rule_series(self, since, padding):
        self.calls.append((since, padding))
        self.called.set()
        if self.errors:
            raise self.errors.pop(0)
        return self.series

    def host_down_series(self, now):
        self.host_calls.append(now)
        return self.host_series


def test_operators_match_the_schema():
    assert set(OPERATORS) == set(Operator.__args__)


@pytest.mark.parametrize(
    "operator, value, breaching",
    [
        (">", 80.0, False), (">", 80.1, True),
        (">=", 80.0, True), (">=", 79.9, False),
        ("<", 80.0, False), ("<", 79.9, True),
        ("<=", 80.0, True), ("<=", 80.1, False),
    ],
)
def test_latest_sample_is_compared_to_the_threshold(operator, value, breaching):
    assert verdict(rule_series(value, operator=operator)).breaching is breaching


def test_zero_duration_is_sustained_on_the_first_breaching_sample():
    e = verdict(rule_series(95.0, duration=0))

    assert (e.breaching, e.sustained, e.breaching_since) == (True, True, NOW)


def test_breach_shorter_than_the_duration_is_breaching_but_not_sustained():
    # 30 samples, 10s apart, all breaching: held for 290s of a 300s rule.
    e = verdict(rule_series(*[95.0] * 30, duration=300))

    assert (e.breaching, e.sustained) == (True, False)
    assert e.breaching_since == NOW - 290


def test_breach_that_holds_for_the_full_duration_is_sustained():
    e = verdict(rule_series(*[95.0] * 31, duration=300))

    assert (e.breaching, e.sustained, e.breaching_since) == (True, True, NOW - 300)


def test_a_dip_back_within_the_threshold_restarts_the_run():
    e = verdict(rule_series(*[95.0] * 20, 50.0, *[95.0] * 15, duration=300))

    assert (e.breaching, e.sustained, e.breaching_since) == (True, False, NOW - 140)


def test_a_latest_sample_within_the_threshold_is_ok_regardless_of_history():
    e = verdict(rule_series(*[95.0] * 40, 50.0, duration=300))

    assert (e.breaching, e.sustained, e.breaching_since) == (False, False, None)


def test_a_gap_longer_than_max_gap_breaks_the_run():
    # Samples every 10s with three missing slots: a 40s silence.
    e = verdict(rule_series(*[95.0] * 20, None, None, None, *[95.0] * 15, duration=300), max_gap=30)

    assert (e.sustained, e.breaching_since) == (False, NOW - 140)


def test_a_gap_of_exactly_max_gap_does_not_break_the_run():
    e = verdict(rule_series(*[95.0] * 20, None, None, *[95.0] * 15, duration=300), max_gap=30)

    assert (e.sustained, e.breaching_since) == (True, NOW - 360)


def test_a_run_reaching_the_start_of_the_window_is_sustained():
    # Everything fetched breaches: the run started at or before the window.
    e = verdict(rule_series(*[95.0] * 34, duration=300))

    assert e.sustained
    assert e.breaching_since == NOW - 330


def test_series_key_distinguishes_rule_host_and_tags_but_not_tag_order():
    def key(**kw):
        return verdict(rule_series(95.0, **kw)).series_key

    assert key(core="0", environment="dev") == key(environment="dev", core="0")
    assert len({key(), key(core="0"), key(hostname="web-2"), key(rule_id=2)}) == 4


def test_evaluate_once_asks_for_recent_series_with_gap_padding_and_hands_off_results():
    store = FakeAlertStore([rule_series(95.0), rule_series(10.0, core="0")])
    handled = []
    evaluator = RuleEvaluator(store, lambda *args: handled.append(args), max_age=30, max_gap=25, clock=lambda: NOW)

    results = evaluator.evaluate_once()

    assert store.calls == [(NOW - 30, 25)]
    # The first cycle is always catching up.
    assert handled == [(results, NOW, True)]
    assert [r.breaching for r in results] == [True, False]


def test_catching_up_lasts_catch_up_seconds_from_the_first_cycle():
    clock = [NOW]
    flags = []
    evaluator = RuleEvaluator(FakeAlertStore(), lambda e, now, catching_up: flags.append(catching_up), clock=lambda: clock[0])

    for offset in (0, 60, CATCH_UP_SECONDS - 1, CATCH_UP_SECONDS, 500):
        clock[0] = NOW + offset
        evaluator.evaluate_once()

    assert flags == [True, True, True, False, False]


def test_a_database_outage_starts_catching_up_again():
    # Cycle times 0, 100, 200, ...; the first one fails. Without the reset,
    # the cycle at 100 would already be past the catch-up window.
    times = iter(range(0, 10_000, 100))
    flags = []
    done = threading.Event()

    def handle(evaluations, now, catching_up):
        flags.append((now, catching_up))
        if len(flags) == 2:
            done.set()

    store = FakeAlertStore(errors=[psycopg.OperationalError("db down")])
    evaluator = RuleEvaluator(store, handle, interval=0.01, clock=lambda: next(times))
    evaluator.start()
    try:
        assert done.wait(5)
    finally:
        evaluator.stop()

    # The window restarts at the first cycle after the outage (100), and
    # lasts the usual CATCH_UP_SECONDS from there.
    assert flags[:2] == [(100, True), (200, False)]


def test_host_down_series_is_whole_seconds_of_silence_and_never_negative():
    def silence(last_seen):
        return host_down_series(2, "Host down", "host.silence", ">=", 60.0, 0, 7, "web-1", last_seen, NOW).points

    assert silence(NOW - 95.4) == [HistoryPoint(timestamp=NOW, value=95.0)]
    # The database's clock a little ahead of the evaluator's.
    assert silence(NOW + 0.3) == [HistoryPoint(timestamp=NOW, value=0.0)]


@pytest.mark.parametrize("silence, breaching", [(0, False), (59, False), (60, True), (3600, True)])
def test_a_host_is_down_once_silent_for_the_threshold(silence, breaching):
    e = verdict(silent_host(silence, threshold=60.0))

    assert (e.breaching, e.sustained) == (breaching, breaching)


def test_a_down_host_has_been_breaching_since_its_last_report():
    e = verdict(silent_host(95.0))

    assert e.breaching_since == NOW - 95


def test_host_down_rules_are_evaluated_once_caught_up_and_not_before():
    store = FakeAlertStore([rule_series(95.0)], host_series=[silent_host(95.0)])
    clock = [NOW]
    handled = []
    evaluator = RuleEvaluator(store, lambda *args: handled.append(args), clock=lambda: clock[0])

    # Catching up: a host may only look silent because the API was down.
    first = evaluator.evaluate_once()
    clock[0] = NOW + CATCH_UP_SECONDS
    second = evaluator.evaluate_once()

    assert store.host_calls == [NOW + CATCH_UP_SECONDS]
    assert [e.series.kind for e in first] == ["threshold"]
    assert [e.series.kind for e in second] == ["threshold", "host_down"]
    assert [catching_up for _, _, catching_up in handled] == [True, False]


def test_rejects_non_positive_interval():
    with pytest.raises(ValueError):
        RuleEvaluator(FakeAlertStore(), lambda *_: None, interval=0)


def test_loop_survives_errors_and_keeps_evaluating(caplog):
    store = FakeAlertStore(errors=[psycopg.OperationalError("db down"), RuntimeError("bug")])
    handled = threading.Event()
    evaluator = RuleEvaluator(store, lambda *_: handled.set(), interval=0.01)

    evaluator.start()
    try:
        assert handled.wait(5), "evaluator stopped after an error"
    finally:
        evaluator.stop()

    assert len(store.calls) >= 3
    messages = [r.getMessage() for r in caplog.records]
    assert any("database unavailable" in m for m in messages)
    assert any(m == "Alert evaluation failed" for m in messages)


def test_a_cycle_slower_than_the_interval_is_logged(caplog):
    handled = threading.Event()

    def slow_handler(*_):
        time.sleep(0.05)
        handled.set()

    evaluator = RuleEvaluator(FakeAlertStore(), slow_handler, interval=0.01)
    evaluator.start()
    try:
        assert handled.wait(5)
        deadline = time.monotonic() + 5
        while not any("longer than its 0.01s interval" in r.getMessage() for r in caplog.records):
            assert time.monotonic() < deadline, "no slow-cycle warning"
            time.sleep(0.01)
    finally:
        evaluator.stop()


def test_a_cycle_within_the_interval_is_not_logged(caplog):
    store = FakeAlertStore()
    evaluator = RuleEvaluator(store, lambda *_: None, interval=0.2)
    evaluator.start()
    try:
        assert store.called.wait(5)
        time.sleep(0.1)
    finally:
        evaluator.stop()

    assert not any("longer than" in r.getMessage() for r in caplog.records)


def test_stop_ends_the_thread_without_waiting_out_the_interval():
    store = FakeAlertStore()
    evaluator = RuleEvaluator(store, lambda *_: None, interval=60)

    evaluator.start()
    assert store.called.wait(5)
    thread = evaluator._thread
    evaluator.stop(timeout=2)

    assert not thread.is_alive()


# --- the alert state machine (ALERT-04) ---

LATER = NOW + 100


def alert(state="pending", alert_id=5, rule_id=1, pending_since=NOW - 50, fired_at=None, **tags):
    return Alert(
        id=alert_id,
        rule_id=rule_id,
        host_id=7,
        hostname="web-1",
        unit="percent",
        tags=tags,
        rule_name="High CPU",
        metric_name="cpu.usage",
        operator=">",
        threshold=80.0,
        duration_seconds=300,
        state=state,
        pending_since=pending_since,
        last_value=91.0,
        last_evaluated_at=NOW - 10,
        fired_at=fired_at if fired_at is not None or state != "firing" else NOW - 20,
    )


def step(open_alerts, *series, now=LATER):
    return plan_transitions(list(open_alerts), evaluate(series), now)


def pending_series(**kw):
    """Breaching for 100s of a 300s rule."""
    return rule_series(*[95.0] * 11, duration=300, **kw)


def sustained_series(**kw):
    return rule_series(*[95.0] * 31, duration=300, **kw)


def ok_series(**kw):
    return rule_series(*[95.0] * 10, 50.0, duration=300, **kw)


def test_nothing_happens_for_a_series_that_is_ok_with_no_alert():
    assert step([], ok_series()) == []


def test_a_new_breach_opens_a_pending_alert():
    (change,) = step([], pending_series())

    assert (change.kind, change.before) == ("pending", None)
    a = change.after
    assert (a.id, a.state, a.rule_id, a.host_id, a.hostname, a.unit, a.tags) == (
        None, "pending", 1, 7, "web-1", "percent", {}
    )
    assert (a.pending_since, a.fired_at, a.last_value, a.last_evaluated_at) == (NOW - 100, None, 95.0, LATER)
    assert (a.rule_name, a.metric_name, a.operator, a.threshold, a.duration_seconds) == (
        "High CPU", "cpu.usage", ">", 80.0, 300
    )


def test_an_already_sustained_breach_with_no_alert_fires_immediately():
    (change,) = step([], rule_series(95.0, duration=0))

    assert change.kind == "fired"
    assert (change.after.state, change.after.fired_at, change.after.pending_since) == ("firing", LATER, NOW)


def test_pending_alert_that_is_still_breaching_stays_pending_with_its_run_start_refreshed():
    before = alert("pending", pending_since=NOW - 300)

    (change,) = step([before], pending_series())

    assert change.kind == "updated"
    assert (change.after.id, change.after.state, change.after.pending_since) == (5, "pending", NOW - 100)
    assert (change.after.last_value, change.after.last_evaluated_at) == (95.0, LATER)


def test_pending_alert_fires_once_sustained():
    (change,) = step([alert("pending")], sustained_series())

    assert (change.kind, change.before.state) == ("fired", "pending")
    assert (change.after.id, change.after.state, change.after.fired_at) == (5, "firing", LATER)


@pytest.mark.parametrize("series", [[ok_series()], []], ids=["recovered", "not-evaluated"])
def test_pending_alert_is_cancelled_if_it_ends_before_firing(series):
    before = alert("pending")

    (change,) = step([before], *series)

    assert (change.kind, change.before, change.after) == ("cancelled", before, None)


def test_firing_alert_stays_firing_while_breaching_even_if_the_run_restarted():
    before = alert("firing", fired_at=NOW - 20, pending_since=NOW - 400)

    (change,) = step([before], pending_series())

    assert change.kind == "updated"
    assert (change.after.state, change.after.fired_at, change.after.pending_since) == ("firing", NOW - 20, NOW - 400)


def test_firing_alert_resolves_as_recovered_when_back_within_threshold():
    (change,) = step([alert("firing")], ok_series())

    assert change.kind == "resolved"
    a = change.after
    assert (a.id, a.state, a.resolved_at, a.resolve_reason, a.last_value) == (5, "resolved", LATER, "recovered", 50.0)


def test_firing_alert_resolves_as_not_evaluated_when_its_series_disappears():
    (change,) = step([alert("firing")])

    a = change.after
    assert (change.kind, a.state, a.resolved_at, a.resolve_reason) == ("resolved", "resolved", LATER, "not_evaluated")
    assert a.last_value == 91.0, "keeps the last value actually seen"


def test_open_alerts_reflect_the_rules_current_condition():
    (change,) = step([alert("pending")], rule_series(*[95.0] * 11, duration=600, threshold=90.0, rule_name="Hot"))

    a = change.after
    assert (a.rule_name, a.threshold, a.duration_seconds) == ("Hot", 90.0, 600)


def test_alerts_whose_rule_was_deleted_are_all_closed_even_on_the_same_series():
    firing = alert("firing", alert_id=1, rule_id=None)
    pending = alert("pending", alert_id=2, rule_id=None)
    other_firing = alert("firing", alert_id=3, rule_id=None)

    changes = step([firing, pending, other_firing])

    assert sorted((c.before.id, c.kind) for c in changes) == [(1, "resolved"), (2, "cancelled"), (3, "resolved")]


def host_down_alert(**overrides):
    fields = dict(state="firing", alert_id=9, rule_id=2, pending_since=NOW - 95, fired_at=NOW)
    fields.update(overrides)
    return replace(
        alert(**fields),
        rule_name="Host down", metric_name="host.silence", operator=">=", threshold=60.0,
        duration_seconds=0, unit="seconds", tags={}, kind="host_down", last_value=95.0,
    )


def test_a_host_down_alert_fires_at_once_dated_from_the_last_report():
    (change,) = step([], silent_host(95.0, now=LATER))

    assert change.kind == "fired"
    a = change.after
    assert (a.state, a.pending_since, a.fired_at, a.last_value) == ("firing", LATER - 95, LATER, 95.0)
    assert (a.kind, a.metric_name, a.unit, a.tags, a.duration_seconds) == ("host_down", "host.silence", "seconds", {}, 0)


def test_a_host_down_alert_tracks_the_silence_while_the_host_stays_down():
    (change,) = step([host_down_alert()], silent_host(105.0, now=LATER))

    assert change.kind == "updated"
    assert (change.after.state, change.after.last_value) == ("firing", 105.0)


def test_a_host_down_alert_resolves_as_recovered_when_the_host_reports_again():
    (change,) = step([host_down_alert()], silent_host(4.0, now=LATER))

    assert change.kind == "resolved"
    assert (change.after.resolve_reason, change.after.resolved_at, change.after.last_value) == ("recovered", LATER, 4.0)


def test_each_series_has_its_own_alert():
    open_alerts = [alert("firing", alert_id=1, core="0"), alert("pending", alert_id=2, core="1")]

    changes = step(open_alerts, ok_series(core="0"), sustained_series(core="1"), pending_series(core="2"))

    assert sorted((c.kind, c.after.tags["core"]) for c in changes) == [
        ("fired", "1"), ("pending", "2"), ("resolved", "0"),
    ]


def test_alert_matches_its_series_regardless_of_tag_order():
    before = alert("pending", core="0", environment="dev")

    (change,) = step([before], pending_series(environment="dev", core="0"))

    assert change.kind == "updated"


class FakeAlertTrackerStore:
    def __init__(self, open_alerts=(), enabled_rules=(1,)):
        self.open = list(open_alerts)
        self.applied = []
        self.enabled = set(enabled_rules)

    def enabled_rule_ids(self):
        return self.enabled

    def open_alerts(self):
        return self.open

    def apply_alert_changes(self, changes):
        self.applied.append(changes)
        return [
            c if c.after is None or c.after.id is not None else type(c)(c.kind, c.before, replace(c.after, id=42))
            for c in changes
        ]


def track(caplog, store, *series, now=LATER):
    with caplog.at_level(logging.INFO, logger="pulse_ingest.alerts"):
        changes = AlertTracker(store)(evaluate(series), now)
    return changes, [r.getMessage() for r in caplog.records]


def test_tracker_persists_changes_and_logs_with_the_new_id(caplog):
    store = FakeAlertTrackerStore()

    changes, messages = track(caplog, store, sustained_series(core="0"))

    ((sent,),) = store.applied
    assert (sent.kind, sent.before, sent.after.id) == ("fired", None, None)
    assert changes[0].after.id == 42
    assert messages == ["Alert 42 FIRING: #1 'High CPU' on web-1: cpu.usage{core=0} = 95 percent (> 80)"]


def test_tracker_logs_pending_resolved_and_cancelled(caplog):
    store = FakeAlertTrackerStore([alert("firing", alert_id=1, fired_at=LATER - 90), alert("pending", alert_id=2, core="1")])

    _, messages = track(caplog, store, ok_series(), pending_series(core="2"))

    assert sorted(messages) == [
        "Alert 1 resolved (recovered) after 90s firing: #1 'High CPU' on web-1: cpu.usage = 50 percent (> 80)",
        "Alert 2 cancelled, recovered before firing: #1 'High CPU' on web-1: cpu.usage{core=1} = 91 percent (> 80)",
        "Alert 42 pending, fires if sustained for 300s: #1 'High CPU' on web-1: cpu.usage{core=2} = 95 percent (> 80)",
    ]


def test_tracker_writes_nothing_when_nothing_is_open_or_breaching(caplog):
    store = FakeAlertTrackerStore()

    changes, messages = track(caplog, store, ok_series())

    assert (changes, messages, store.applied) == ([], [], [])


def test_updates_are_persisted_but_not_logged(caplog):
    store = FakeAlertTrackerStore([alert("firing")])

    changes, messages = track(caplog, store, sustained_series())

    assert [c.kind for c in changes] == ["updated"]
    assert messages == []


def test_tracker_hands_each_change_to_notify_after_it_is_stored():
    store = FakeAlertTrackerStore([alert("pending", alert_id=2, core="1")])
    seen = []

    def notify(change):
        alert_id = (change.after or change.before).id
        seen.append((change.kind, alert_id, len(store.applied)))

    AlertTracker(store, notify)(evaluate([sustained_series(core="0"), ok_series(core="1")]), LATER)

    # Ids are the stored ones, and the store had already been written to.
    assert sorted(seen) == [("cancelled", 2, 1), ("fired", 42, 1)]


def test_tracker_notifies_nothing_if_storing_fails():
    class FailingStore(FakeAlertTrackerStore):
        def apply_alert_changes(self, changes):
            raise psycopg.OperationalError("connection lost")

    seen = []

    with pytest.raises(psycopg.OperationalError):
        AlertTracker(FailingStore(), seen.append)(evaluate([sustained_series()]), LATER)

    assert seen == []


# --- catching up after a restart or a database outage ---


def test_held_rules_alerts_stay_as_they_are_when_not_evaluated():
    firing = alert("firing", alert_id=1, fired_at=NOW - 60, core="0")
    pending = alert("pending", alert_id=2, core="1")
    other_rule = alert("firing", alert_id=3, rule_id=2, fired_at=NOW - 60)
    orphaned = alert("firing", alert_id=4, rule_id=None, fired_at=NOW - 60)

    changes = plan_transitions([firing, pending, other_rule, orphaned], [], LATER, hold_rule_ids={1})

    assert sorted((c.kind, c.before.id) for c in changes) == [("resolved", 3), ("resolved", 4)]


def test_held_rules_alerts_still_move_on_when_they_are_evaluated():
    firing = alert("firing", alert_id=1, fired_at=NOW - 60)

    (change,) = plan_transitions([firing], evaluate([ok_series()]), LATER, hold_rule_ids={1})

    assert (change.kind, change.after.resolve_reason) == ("resolved", "recovered")


def test_tracker_holds_only_enabled_rules_alerts_while_catching_up():
    store = FakeAlertTrackerStore(
        [alert("firing", alert_id=1, fired_at=NOW - 60), alert("firing", alert_id=2, rule_id=2, fired_at=NOW - 60)],
        enabled_rules={1},
    )

    changes = AlertTracker(store)([], LATER, True)

    # Rule 2 was disabled or deleted: that's an answer, not a data gap.
    assert [(c.kind, c.before.id) for c in changes] == [("resolved", 2)]


def test_tracker_resolves_unevaluated_alerts_once_caught_up():
    store = FakeAlertTrackerStore([alert("firing", alert_id=1, fired_at=NOW - 60)])

    (change,) = AlertTracker(store)([], LATER, False)

    assert change.after.resolve_reason == "not_evaluated"


# --- anomaly rules (ANOM-02) ---

# Alternating 48/52: a baseline of mean 50, stddev just over 2.
STEADY = [48.0, 52.0] * 20


def anomaly_series(*values, operator=">", threshold=3.0, duration=0, baseline=600, **kwargs):
    return replace(
        rule_series(*values, operator=operator, threshold=threshold, duration=duration, **kwargs),
        kind="anomaly",
        baseline_seconds=baseline,
    )


def test_anomaly_rule_breaches_when_the_latest_sample_is_far_above_its_baseline():
    e = verdict(anomaly_series(*STEADY, 70.0))

    assert (e.breaching, e.sustained, e.breaching_since) == (True, True, NOW)
    assert e.baseline_mean == pytest.approx(50.0)
    assert e.baseline_stddev == pytest.approx(2.0, abs=0.1)


def test_anomaly_rule_is_ok_within_n_sigma_and_still_reports_the_baseline():
    e = verdict(anomaly_series(*STEADY, 54.0))

    assert e.breaching is False
    assert e.baseline_mean == pytest.approx(50.0)


def test_anomaly_rule_with_a_high_absolute_value_is_ok_if_that_is_normal_for_the_series():
    # 95% CPU would breach a "> 80" threshold rule, but it's this series' norm.
    assert verdict(anomaly_series(*[94.0, 96.0] * 20, 95.5)).breaching is False


def test_above_rule_ignores_a_drop_and_below_rule_catches_it():
    drop = (*STEADY, 30.0)

    assert verdict(anomaly_series(*drop)).breaching is False
    assert verdict(anomaly_series(*drop, operator="<", threshold=-3.0)).breaching is True


def test_anomaly_series_without_a_baseline_yet_is_not_evaluated():
    # 29 earlier samples: one short of MIN_BASELINE_SAMPLES.
    series = anomaly_series(*[50.0] * 29, 500.0)

    assert evaluate([series]) == []


def test_anomaly_run_must_hold_for_the_duration():
    short = verdict(anomaly_series(*STEADY, 70.0, 71.0, duration=30))
    held = verdict(anomaly_series(*STEADY, 70.0, 71.0, 69.0, 72.0, duration=30))

    assert (short.breaching, short.sustained, short.breaching_since) == (True, False, NOW - 10)
    assert (held.sustained, held.breaching_since) == (True, NOW - 30)


def test_a_lasting_jump_is_judged_against_the_baseline_from_before_it():
    # 7 samples at 70 over 60s. Each one's own rolling baseline would soak up
    # the earlier 70s and stop calling it unusual within a few samples, so
    # the whole run is judged against the baseline before the 60s.
    e = verdict(anomaly_series(*STEADY, *[70.0] * 7, duration=60))

    assert (e.breaching, e.sustained, e.breaching_since) == (True, True, NOW - 60)
    assert e.baseline_mean == pytest.approx(50.0)


def test_a_shift_that_lasts_becomes_the_new_baseline():
    # Once a whole window of samples sits at the new level, it is the norm.
    e = verdict(anomaly_series(*STEADY, *[70.0, 71.0] * 40, 70.5, baseline=600))

    assert e.breaching is False
    assert e.baseline_mean == pytest.approx(70.5, abs=0.1)


def test_a_near_constant_series_needs_a_change_of_at_least_n_percent_of_its_mean():
    # A stddev of 0 would make any change infinitely unusual; the spread is
    # floored at 1% of the mean (0.5 here), so 3 sigma is 1.5.
    flat = [50.0] * 40

    assert verdict(anomaly_series(*flat, 51.0)).breaching is False
    assert verdict(anomaly_series(*flat, 52.0)).breaching is True
    assert verdict(anomaly_series(*flat, 52.0)).baseline_stddev == pytest.approx(0.5)


def test_any_value_breaks_a_baseline_that_was_constantly_zero():
    e = verdict(anomaly_series(*[0.0] * 40, 1.0))

    assert e.breaching is True
    assert (e.baseline_mean, e.baseline_stddev) == (0.0, 0.0)
    assert verdict(anomaly_series(*[0.0] * 40, 0.0)).breaching is False


def test_new_anomaly_alert_copies_the_rule_kind_and_its_baseline():
    (change,) = plan_transitions([], evaluate([anomaly_series(*STEADY, 70.0)]), NOW)

    a = change.after
    assert (change.kind, a.kind, a.baseline_seconds, a.threshold) == ("fired", "anomaly", 600, 3.0)
    assert a.last_baseline_mean == pytest.approx(50.0)
    assert a.last_baseline_stddev > 0


def open_anomaly_alert(*values, **kwargs):
    """The alert a rule opened on this series, as stored (with an id)."""
    (opened,) = plan_transitions([], evaluate([anomaly_series(*values, **kwargs)]), NOW)
    return replace(opened.after, id=1)


def test_open_anomaly_alert_keeps_the_baseline_it_opened_with():
    alert = open_anomaly_alert(*STEADY, 70.0)

    (change,) = plan_transitions([alert], evaluate([anomaly_series(*STEADY, 70.0, 75.0)]), NOW + 10)

    assert (change.kind, change.after.last_value) == ("updated", 75.0)
    assert (change.after.last_baseline_mean, change.after.last_baseline_stddev) == (
        alert.last_baseline_mean, alert.last_baseline_stddev
    )


def test_firing_anomaly_alert_stays_firing_while_a_lasting_jump_lasts():
    # 40 samples at 70 after 40 around 50: by now the moving baseline has
    # absorbed the jump and a fresh evaluation calls 70 normal...
    alert = open_anomaly_alert(*STEADY, 70.0)
    lasting = anomaly_series(*STEADY, *[70.0] * 40)
    assert verdict(lasting).breaching is False

    # ...but the alert is still judged against the baseline from before it.
    (change,) = plan_transitions([alert], evaluate([lasting]), NOW + 400)

    assert (change.kind, change.after.state) == ("updated", "firing")
    assert change.after.last_baseline_mean == pytest.approx(50.0)


def test_pending_anomaly_alert_is_judged_against_its_own_baseline():
    alert = replace(open_anomaly_alert(*STEADY, 70.0, duration=30), state="pending", fired_at=None)
    later = anomaly_series(*STEADY, *[70.0] * 40, duration=30)

    (change,) = plan_transitions([alert], evaluate([later]), NOW + 400)

    assert change.kind == "fired"


def test_alert_of_a_rule_changed_to_a_threshold_rule_is_judged_as_one():
    alert = open_anomaly_alert(*STEADY, 70.0)

    (change,) = plan_transitions([alert], evaluate([rule_series(*STEADY, 70.0, threshold=80.0)]), NOW + 10)

    assert (change.kind, change.after.resolve_reason) == ("resolved", "recovered")
    assert (change.after.kind, change.after.last_baseline_mean) == ("threshold", None)


def test_anomaly_alert_resolves_as_recovered_once_back_within_n_sigma_of_its_baseline():
    alert = open_anomaly_alert(*STEADY, 70.0)

    (change,) = plan_transitions([alert], evaluate([anomaly_series(*STEADY, *[70.0] * 40, 53.0)]), NOW + 410)

    assert (change.kind, change.after.resolve_reason) == ("resolved", "recovered")


def test_tracker_log_describes_an_anomaly_alert(caplog):
    _, messages = track(caplog, FakeAlertTrackerStore(), anomaly_series(*STEADY, 70.0))

    (message,) = messages
    assert message.startswith("Alert 42 FIRING: #1 'High CPU' on web-1: cpu.usage = 70 percent (> baseline +3σ, ")
    assert ", baseline 50 ± 2." in message
