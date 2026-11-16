import pytest

from pulse_agent.buffer import MetricBuffer
from pulse_agent.metrics import Metric


class StubSender:
    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def send(self, metrics):
        self.calls.append(list(metrics))
        return self._results.pop(0)


def make_metric(name="cpu.usage"):
    return Metric(name=name, value=1.0, unit="percent")


def test_flush_with_empty_buffer_is_noop_success():
    buffer = MetricBuffer()
    sender = StubSender([])

    assert buffer.flush(sender) is True
    assert sender.calls == []


def test_flush_clears_buffer_on_success():
    buffer = MetricBuffer()
    buffer.add([make_metric()])
    sender = StubSender([True])

    assert buffer.flush(sender) is True
    assert len(buffer) == 0


def test_flush_keeps_metrics_and_backs_off_on_failure():
    buffer = MetricBuffer(base_backoff_seconds=1.0)
    buffer.add([make_metric()])
    sender = StubSender([False])

    assert buffer.flush(sender, now=0.0) is False
    assert len(buffer) == 1

    # Retrying immediately is suppressed by the backoff window.
    assert buffer.flush(sender, now=0.5) is False
    assert len(sender.calls) == 1

    # After the backoff window elapses, it retries and can succeed.
    sender._results = [True]
    assert buffer.flush(sender, now=2.0) is True
    assert len(buffer) == 0


def test_backoff_grows_exponentially_on_repeated_failure():
    buffer = MetricBuffer(base_backoff_seconds=1.0, max_backoff_seconds=100.0)
    buffer.add([make_metric()])
    sender = StubSender([False, False, False])

    buffer.flush(sender, now=0.0)
    assert buffer._next_attempt_time == 1.0

    buffer.flush(sender, now=1.0)
    assert buffer._next_attempt_time == 3.0

    buffer.flush(sender, now=3.0)
    assert buffer._next_attempt_time == 7.0


def test_sender_exception_is_treated_as_failure():
    class ExplodingSender:
        def send(self, metrics):
            raise RuntimeError("network down")

    buffer = MetricBuffer()
    buffer.add([make_metric()])

    assert buffer.flush(ExplodingSender(), now=0.0) is False
    assert len(buffer) == 1


def test_buffer_drops_the_oldest_batch_when_over_capacity():
    buffer = MetricBuffer(max_batches=2)
    for i in range(3):
        buffer.add([make_metric(name=f"cycle{i}-{j}") for j in range(3)])

    assert len(buffer) == 6
    names = [m.name for batch in buffer._batches for m in batch]
    assert names == ["cycle1-0", "cycle1-1", "cycle1-2", "cycle2-0", "cycle2-1", "cycle2-2"]


def test_capacity_is_counted_in_batches_not_metrics():
    # A real host reports ~90 metrics per cycle; 100 batches must hold 100
    # cycles of them, not 5,000 metrics' worth (the old per-metric cap, which
    # covered ~9 minutes of outage at a 10s interval instead of ~16).
    buffer = MetricBuffer(max_batches=100)
    for i in range(100):
        buffer.add([make_metric(name=f"m{i}") for _ in range(90)])

    assert len(buffer) == 9000
    buffer.add([make_metric(name="m100")])
    assert len(buffer) == 9000 - 90 + 1


def test_overflow_logs_how_many_metrics_were_dropped(caplog):
    buffer = MetricBuffer(max_batches=1)
    buffer.add([make_metric()] * 4)
    buffer.add([make_metric()])

    assert "Metric buffer full (1 batches), dropped 4 oldest metric(s)" in caplog.text


def test_flush_sends_every_buffered_batch_oldest_first():
    buffer = MetricBuffer()
    sender = StubSender([False, True])
    buffer.add([make_metric(name="a"), make_metric(name="b")])
    buffer.flush(sender, now=0.0)
    buffer.add([make_metric(name="c")])

    assert buffer.flush(sender, now=10.0) is True
    assert [m.name for m in sender.calls[-1]] == ["a", "b", "c"]
    assert len(buffer) == 0


def test_adding_an_empty_batch_uses_no_capacity():
    buffer = MetricBuffer(max_batches=1)
    buffer.add([make_metric(name="kept")])
    buffer.add([])

    assert [m.name for batch in buffer._batches for m in batch] == ["kept"]


def test_max_batches_must_be_at_least_one():
    with pytest.raises(ValueError):
        MetricBuffer(max_batches=0)
