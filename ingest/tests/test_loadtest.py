"""OPS-06: the load test's own logic. Running it is scripts/load-test.sh;
these keep its simulated traffic honest and its verdicts right."""

import json

import pytest

from pulse_ingest import loadtest
from pulse_ingest.schemas import MetricBatch


def test_a_simulated_host_reports_90_series_like_the_development_machine():
    assert len(loadtest.TEMPLATE) == 90
    keys = {(s.name, s.unit, tuple(sorted(s.tags.items()))) for s in loadtest.TEMPLATE}
    assert len(keys) == 90, "every series must be distinct, or the API would deduplicate them"


def test_a_simulated_batch_is_one_the_api_accepts():
    batch = MetricBatch.model_validate(json.loads(loadtest.build_batch("load-0001", 1789419042.0)))

    assert batch.host == "load-0001"
    assert len(batch.metrics) == 90
    assert all(m.tags["host"] == "load-0001" and m.tags["environment"] == "load" for m in batch.metrics)
    assert all(0 <= m.value <= 100 for m in batch.metrics if m.unit == "percent")


def test_samples_in_one_batch_have_distinct_timestamps_per_series():
    metrics = json.loads(loadtest.build_batch("load-0001", 1789419042.0))["metrics"]
    assert len({m["timestamp"] for m in metrics}) == len(metrics)


def test_percentile():
    values = [float(n) for n in range(1, 101)]
    assert loadtest.percentile(values, 50) == pytest.approx(50.0, abs=1)
    assert loadtest.percentile(values, 95) == pytest.approx(95.0, abs=1)
    assert loadtest.percentile(values, 100) == 100.0


def step(latency=0.01, completed=300, errors=0, lag=0.001, duration=30.0, hosts=100):
    result = loadtest.StepResult(hosts=hosts, duration=duration, offered_rps=hosts / 10)
    result.latencies = [latency] * completed
    result.errors = errors
    result.lags = [lag] * completed
    return result


def test_a_step_that_answers_everything_quickly_keeps_up():
    assert step().keeps_up


def test_a_slow_95th_percentile_falls_behind():
    assert not step(latency=1.5).keeps_up


def test_too_many_errors_falls_behind():
    assert not step(errors=3).keeps_up  # 1% of 300


def test_answering_too_few_requests_falls_behind():
    # 100 hosts every 10s for 30s offers 300 requests; 250 answered is 83%.
    assert not step(completed=250).keeps_up


def test_a_lagging_generator_is_flagged_rather_than_blamed_on_the_api():
    assert step(lag=2.0).generator_limited
    assert not step(lag=0.001).generator_limited
