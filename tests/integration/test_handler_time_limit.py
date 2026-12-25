"""A handler call has a time limit, so one stuck handler no longer stops all local handling.

Before the limit, a handler that never returned held its batch for good: its siblings' outcomes
were never written, no later batch started on any shard, and nothing was logged. Each test here
holds a handler on a gate it cannot pass until the test opens it, bounded so that a failing test
cannot hang the suite, and opened in ``finally``.

The twin scenario writes the lines `docs/HANDLER-TIMEOUT-LEDGER.md` in ekbatan-rs compares across
the three ports to the file ``EKBATAN_TWIN_OUT`` names, and the metric test its metric lines to
``EKBATAN_TWIN_METRIC_OUT``; the metric test needs the ``tracing`` group's SDK.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from conftest import NOT_UNDER_GEVENT, under_gevent
from ekbatan.config_files import load_ekbatan_config
from ekbatan.events import (
    AsyncEventHandler,
    EventDispatch,
    EventEnvelope,
    EventFanout,
    EventHandlerRegistry,
    EventHandlingJob,
)
from fixtures.actions import WalletCreateAction, WalletDepositMoneyAction
from fixtures.domain import WalletMoneyDepositedEvent
from fixtures.executing import run
from fixtures.handlers import RecordingHandler, succeeding
from fixtures.schema import EVENT_NOTIFICATIONS

#: Every test that takes `pipeline` runs with sync handlers and again with async ones.
HANDLER_KINDS = ("sync", "async")

ONE_SECOND = timedelta(seconds=1)
#: The longest any gate is held, so a test that fails cannot hang the suite.
STUCK_FOR = 30.0
#: The logger Java's lines come from, and this port's.
JOB_LOG = "io.ekbatan.events.localeventhandler.job.EventHandlingJob"


def a_wallet(executor):
    return run(
        executor,
        WalletCreateAction(executor.clock),
        WalletCreateAction.Params(
            owner_id=uuid4(), currency="EUR", initial_balance=Decimal("100.00")
        ),
    )


def deposit(executor, wallet_repository, wallet):
    return run(
        executor,
        WalletDepositMoneyAction(wallet_repository, executor.clock),
        WalletDepositMoneyAction.Params(
            wallet_id=wallet.id, amount=Decimal("10.00"), recipient="ada@example.com"
        ),
    )


def held(name: str, gate: threading.Event, **options: Any) -> RecordingHandler:
    """A sync handler that waits at ``gate`` until the test opens it."""
    return RecordingHandler(
        name, WalletMoneyDepositedEvent, on_call=lambda: gate.wait(STUCK_FOR), **options
    )


@pytest.fixture
def rows(registry):
    """Each handler's notification rows: state, attempts, the retry delay written and event id,
    oldest first."""

    def read() -> dict[str, list[tuple[str, int, timedelta, str]]]:
        found: dict[str, list[tuple[Any, ...]]] = {}
        for shard in registry.shards:
            with registry.manager(shard).connection(readonly=True) as conn:
                for r in conn.execute(
                    select(
                        EVENT_NOTIFICATIONS.c.handler_name,
                        EVENT_NOTIFICATIONS.c.state,
                        EVENT_NOTIFICATIONS.c.attempts,
                        EVENT_NOTIFICATIONS.c.next_retry_at,
                        EVENT_NOTIFICATIONS.c.updated_date,
                        EVENT_NOTIFICATIONS.c.event_id,
                        EVENT_NOTIFICATIONS.c.created_date,
                    ).order_by(EVENT_NOTIFICATIONS.c.created_date, EVENT_NOTIFICATIONS.c.id)
                ):
                    found.setdefault(r.handler_name, []).append(
                        (r.state, r.attempts, r.next_retry_at - r.updated_date, str(r.event_id))
                    )
        return found

    return read


def timeouts_in(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == JOB_LOG and "timed out after" in r.getMessage()]


def timed(work) -> float:
    began = time.monotonic()
    work()
    return time.monotonic() - began


def wait_until(condition, *, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


# -- the limit ----------------------------------------------------------------------------------


def test_a_stuck_handler_is_given_up_on_and_its_batch_mates_are_saved(
    executor, wallet_repository, pipeline, rows, caplog
):
    gate = threading.Event()
    fanout, dispatch = pipeline(
        held("stuck", gate), succeeding("quick"), handler_timeout=ONE_SECOND
    )
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        fanout.drain_once()

        took = timed(dispatch.drain_once)

        assert 1.0 <= took < 5.0, f"the round took {took:.2f}s; the limit is one second"
        written = rows()
        assert written["stuck"] == [("FAILED", 1, timedelta(seconds=30), written["stuck"][0][3])]
        assert [r[:2] for r in written["quick"]] == [("SUCCEEDED", 1)], "its result was saved"
        (line,) = timeouts_in(caplog)
        assert line.levelno == logging.WARNING, "the level of a handler that threw"
        assert line.getMessage() == (
            f"Handler 'stuck' timed out after PT1S while processing event "
            f"{written['stuck'][0][3]} (attempts=0)"
        )
    finally:
        gate.set()


def test_a_handler_s_own_longer_limit_wins_over_the_job_s(
    executor, wallet_repository, pipeline, rows
):
    patient = RecordingHandler(
        "patient",
        WalletMoneyDepositedEvent,
        on_call=lambda: time.sleep(2),
        timeout=timedelta(seconds=5),
    )
    fanout, dispatch = pipeline(patient, handler_timeout=ONE_SECOND)
    deposit(executor, wallet_repository, a_wallet(executor))
    fanout.drain_once()

    took = timed(dispatch.drain_once)

    assert 2.0 <= took < 5.0
    assert [r[:2] for r in rows()["patient"]] == [("SUCCEEDED", 1)]


def test_a_handler_s_own_shorter_limit_wins_over_the_job_s(
    executor, wallet_repository, pipeline, rows
):
    gate = threading.Event()
    fanout, dispatch = pipeline(held("short", gate, timeout=ONE_SECOND))  # the job's: 1 minute
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        fanout.drain_once()

        took = timed(dispatch.drain_once)

        assert 1.0 <= took < 5.0, f"waited {took:.2f}s; its own limit is one second"
        assert [r[:2] for r in rows()["short"]] == [("FAILED", 1)]
    finally:
        gate.set()


def test_with_the_limit_off_the_batch_waits_for_the_stuck_handler_as_before(
    executor, wallet_repository, pipeline, rows
):
    """``handler_timeout_enabled=False`` turns every limit off, a handler's own included."""
    gate = threading.Event()
    fanout, dispatch = pipeline(
        held("stuck", gate, timeout=ONE_SECOND),
        succeeding("quick"),
        handler_timeout=ONE_SECOND,
        handler_timeout_enabled=False,
    )
    deposit(executor, wallet_repository, a_wallet(executor))
    fanout.drain_once()

    round_ = threading.Thread(target=dispatch.drain_once, daemon=True)
    round_.start()
    try:
        round_.join(3.0)
        assert round_.is_alive(), "the round returned; with the limit off it waits"
        assert {r[0] for r in rows()["quick"]} == {"PENDING"}, "nothing written before the end"
    finally:
        gate.set()
    round_.join(STUCK_FOR)
    assert not round_.is_alive()
    written = rows()
    assert [r[:2] for r in written["stuck"]] == [("SUCCEEDED", 1)]
    assert [r[:2] for r in written["quick"]] == [("SUCCEEDED", 1)]


def test_a_timed_out_row_whose_retry_would_pass_the_window_expires(
    executor, wallet_repository, pipeline, rows, caplog
):
    gate = threading.Event()
    fanout, dispatch = pipeline(
        held("stuck", gate), handler_timeout=ONE_SECOND, retention=timedelta(seconds=10)
    )
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        fanout.drain_once()
        dispatch.drain_once()
    finally:
        gate.set()

    assert [r[:2] for r in rows()["stuck"]] == [("EXPIRED", 1)], "the next retry, +30s, is late"
    assert any(
        r.getMessage().startswith("DISCARDED 1 event notification(s) for handler 'stuck'")
        for r in caplog.records
    )


def test_a_handler_that_returns_after_the_job_gave_up_changes_nothing(
    executor, wallet_repository, pipeline, rows, caplog, monkeypatch
):
    """One line per timeout, and nothing at all when the abandoned call ends later: no success
    written, logged or counted for a row already recorded as failed."""
    import ekbatan.events.dispatch as dispatch_module

    recorded: list[dict[str, str]] = []

    class Recording:
        def record(self, value: float, attributes: dict[str, str]) -> None:
            recorded.append(attributes)

        def add(self, value: int, attributes: dict[str, str]) -> None:
            recorded.append({**attributes, "counter": "handled"})

    monkeypatch.setattr(dispatch_module, "HANDLER_DURATION", Recording())
    monkeypatch.setattr(dispatch_module, "HANDLED", Recording())

    gate = threading.Event()
    stuck = held("stuck", gate)
    returned = threading.Event()
    stuck._on_call = lambda: (gate.wait(STUCK_FOR), returned.set())
    fanout, dispatch = pipeline(stuck, handler_timeout=ONE_SECOND)
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        fanout.drain_once()
        dispatch.drain_once()
    finally:
        gate.set()
    assert returned.wait(STUCK_FOR), "the stuck handler did not return once let go"
    time.sleep(0.5)  # time for anything the late return would wrongly do

    assert [r[:2] for r in rows()["stuck"]] == [("FAILED", 1)]
    assert len(timeouts_in(caplog)) == 1
    assert not [r for r in caplog.records if "threw" in r.getMessage()]
    assert [a["outcome"] for a in recorded if "counter" not in a] == ["timed_out"]
    assert [a["outcome"] for a in recorded if "counter" in a] == ["failed_retry"]


# -- the real job loop --------------------------------------------------------------------------


class _State:
    """db-scheduler's scheduler state, which is all the loop reads to know when to stop."""

    is_shutting_down = False


class _Ctx:
    def __init__(self, state: _State) -> None:
        self.scheduler_state = state


def test_a_later_event_is_handled_while_a_handler_is_stuck_in_the_job_loop(
    executor, wallet_repository, registry, clock, rows, handler_kind
):
    """Before the limit, the job's one execution sat in the stuck batch for good, and no later
    event was handled by anyone. Now each round ends within the limit."""
    from fixtures.handlers import of_kind

    gate = threading.Event()
    quick = succeeding("quick")
    both = (held("stuck", gate), quick)
    handlers = EventHandlerRegistry([of_kind(handler_kind, h) for h in both])
    fanout = EventFanout(registry, handlers, clock=clock)
    job = (
        EventHandlingJob.builder()
        .registry(registry)
        .handlers(handlers)
        .clock(clock)
        .handler_timeout(ONE_SECOND)
        .build()
    )
    state = _State()
    loop = threading.Thread(target=job.execute, args=(_Ctx(state),), daemon=True)
    wallet = a_wallet(executor)
    try:
        deposit(executor, wallet_repository, wallet)
        fanout.drain_once()
        loop.start()
        assert wait_until(lambda: quick.calls == 1), "the first event was not handled"

        deposit(executor, wallet_repository, wallet)  # a later event, the gate still shut
        fanout.drain_once()

        assert wait_until(lambda: quick.calls == 2), "the later event waited on the stuck one"
        assert not gate.is_set()
    finally:
        state.is_shutting_down = True
        gate.set()
        loop.join(STUCK_FOR)
        job.dispatch.close()
    assert not loop.is_alive(), "the job's execution did not end when told to stop"


# -- async handlers are cancelled; sync ones cannot be ------------------------------------------


class Asleep(AsyncEventHandler[WalletMoneyDepositedEvent]):
    """An async handler that awaits for ever, and notes whether it was cancelled."""

    def __init__(self, name: str = "asleep") -> None:
        self._name = name
        self.cancelled = threading.Event()

    def name(self) -> str:
        return self._name

    def event_type(self) -> type[WalletMoneyDepositedEvent]:
        return WalletMoneyDepositedEvent

    async def handle(self, envelope: EventEnvelope[WalletMoneyDepositedEvent]) -> None:
        try:
            await asyncio.sleep(STUCK_FOR)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


def a_pipeline(registry, clock, *handlers, **options):
    subscriptions = EventHandlerRegistry(list(handlers))
    return (
        EventFanout(registry, subscriptions, clock=clock),
        EventDispatch(registry, subscriptions, clock=clock, **options),
    )


@pytest.mark.skipif(under_gevent(), reason=NOT_UNDER_GEVENT)
def test_an_async_handler_is_cancelled_at_its_limit(
    executor, wallet_repository, registry, clock, rows, caplog
):
    asleep = Asleep()
    fanout, dispatch = a_pipeline(registry, clock, asleep, handler_timeout=ONE_SECOND)
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        fanout.drain_once()

        took = timed(dispatch.drain_once)

        assert 1.0 <= took < 5.0
        assert asleep.cancelled.wait(5.0), "its coroutine was not cancelled"
        assert [r[:2] for r in rows()["asleep"]] == [("FAILED", 1)]
        assert len(timeouts_in(caplog)) == 1
    finally:
        dispatch.close()


def test_a_sync_handler_cannot_be_stopped_and_runs_on_after_the_limit(
    executor, wallet_repository, registry, clock, rows
):
    gate = threading.Event()
    returned = threading.Event()
    stuck = held("stuck", gate)
    stuck._on_call = lambda: (gate.wait(STUCK_FOR), returned.set())
    fanout, dispatch = a_pipeline(registry, clock, stuck, handler_timeout=ONE_SECOND)
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        fanout.drain_once()
        dispatch.drain_once()

        assert [r[:2] for r in rows()["stuck"]] == [("FAILED", 1)]
        assert not returned.is_set(), "it is still running, on its own thread"
    finally:
        gate.set()
        dispatch.close()
    assert returned.wait(STUCK_FOR), "and returns once its gate opens"


# -- from a config file -------------------------------------------------------------------------


def a_config_file(tmp_path: Path, settings: str) -> Any:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(
        "ekbatan:\n"
        "  sharding:\n"
        "    default-shard: {group: 0, member: 0}\n"
        "    groups:\n"
        "      - group: 0\n"
        "        name: global\n"
        "        members:\n"
        "          - member: 0\n"
        "            configs:\n"
        "              primary-config: {url: 'sqlite:///unused.db'}\n"
        "  local-event-handler:\n" + settings
    )
    return load_ekbatan_config(file, environ={}).local_event_handler


def test_the_limit_written_in_a_config_file_reaches_the_job(
    executor, wallet_repository, registry, clock, rows, tmp_path
):
    tuning = a_config_file(tmp_path, "    handling-handler-timeout: PT1S\n")
    gate = threading.Event()
    handlers = EventHandlerRegistry([held("stuck", gate)])
    job = EventHandlingJob(registry, handlers, config=tuning, clock=clock)
    try:
        deposit(executor, wallet_repository, a_wallet(executor))
        EventFanout(registry, handlers, clock=clock).drain_once()

        took = timed(job.dispatch.drain_once)

        assert 1.0 <= took < 5.0
        assert [r[:2] for r in rows()["stuck"]] == [("FAILED", 1)]
    finally:
        gate.set()
        job.dispatch.close()


def test_the_switch_turned_off_in_a_config_file_reaches_the_job(
    executor, wallet_repository, registry, clock, rows, tmp_path
):
    tuning = a_config_file(
        tmp_path,
        "    handling-handler-timeout: PT1S\n    handling-handler-timeout-enabled: false\n",
    )
    gate = threading.Event()
    handlers = EventHandlerRegistry([held("stuck", gate)])
    job = EventHandlingJob(registry, handlers, config=tuning, clock=clock)
    deposit(executor, wallet_repository, a_wallet(executor))
    EventFanout(registry, handlers, clock=clock).drain_once()

    round_ = threading.Thread(target=job.dispatch.drain_once, daemon=True)
    round_.start()
    try:
        round_.join(2.5)
        assert round_.is_alive(), "the switch is off, so the round waits"
    finally:
        gate.set()
        round_.join(STUCK_FOR)
        job.dispatch.close()
    assert [r[:2] for r in rows()["stuck"]] == [("SUCCEEDED", 1)]


# -- the twin scenario --------------------------------------------------------------------------


def _probe(lines: list[str], key: str, value: object) -> None:
    lines.append(f"PROBE {key}: {value}")


@pytest.mark.skipif(under_gevent(), reason=NOT_UNDER_GEVENT)
def test_the_twin_scenario(executor, wallet_repository, registry, clock, rows, caplog):
    """The ledger's scenario, as Java and Rust run it: global limit 1s; `stuck` with no limit of
    its own, `quick`, and `patient` with 5s of its own that takes 2s; one round on one shard.

    Each port subscribes its three handlers to its own three event types; here all three take
    the one deposit event, which makes the same three rows in one batch. Each later part uses
    handler names of its own, so the rows an earlier part left behind are not in its way.
    """
    from ekbatan._logtext import java_duration
    from ekbatan.errors import ValidationError

    lines: list[str] = []

    # A blocking `stuck`, then an async one.
    for kind in ("blocking", "async"):
        suffix = "" if kind == "blocking" else "-async"
        gate = threading.Event()
        returned = threading.Event()
        stuck: Any
        if kind == "blocking":
            stuck = held("stuck", gate)
            stuck._on_call = lambda gate=gate, returned=returned: (
                gate.wait(STUCK_FOR),
                returned.set(),
            )
        else:
            stuck = Asleep("stuck-async")
        quick = succeeding(f"quick{suffix}")
        patient = RecordingHandler(
            f"patient{suffix}",
            WalletMoneyDepositedEvent,
            on_call=lambda: time.sleep(2),
            timeout=timedelta(seconds=5),
        )
        caplog.clear()
        fanout, dispatch = a_pipeline(
            registry, clock, stuck, quick, patient, handler_timeout=ONE_SECOND
        )
        try:
            deposit(executor, wallet_repository, a_wallet(executor))
            fanout.drain_once()
            took = timed(dispatch.drain_once)
            written = rows()
            if kind == "blocking":
                state, attempts, retry_in, event_id = written["stuck"][0]
                _probe(lines, "twin.round_seconds", int(took))
                _probe(
                    lines,
                    "twin.stuck",
                    f"{state} attempts={attempts} retry_in=PT{int(retry_in.total_seconds())}S",
                )
                for name in ("quick", "patient"):
                    s, a, _, _ = written[name][0]
                    _probe(lines, f"twin.{name}", f"{s} attempts={a}")
                (line,) = timeouts_in(caplog)
                _probe(lines, "twin.log", line.getMessage().replace(event_id, "<id>"))
                # A blocking handler is told nothing: it is still waiting at its gate.
                _probe(lines, "twin.stuck_stopped(blocking)", "yes" if returned.is_set() else "no")
            else:
                cancelled = stuck.cancelled.wait(5.0)
                _probe(lines, "twin.stuck_stopped(async)", "yes" if cancelled else "no")
        finally:
            gate.set()
            dispatch.close()

    # Off: the round waits for the stuck handler, as before.
    gate = threading.Event()
    fanout, dispatch = a_pipeline(
        registry,
        clock,
        held("off-stuck", gate),
        succeeding("off-quick"),
        handler_timeout=ONE_SECOND,
        handler_timeout_enabled=False,
    )
    deposit(executor, wallet_repository, a_wallet(executor))
    fanout.drain_once()
    round_ = threading.Thread(target=dispatch.drain_once, daemon=True)
    round_.start()
    try:
        round_.join(3.0)
        _probe(lines, "off.round_returned_before_release", "no" if round_.is_alive() else "yes")
    finally:
        gate.set()
    round_.join(STUCK_FOR)
    _probe(lines, "off.quick_after_release", rows()["off-quick"][0][0])
    dispatch.close()

    # The real job loop: a later event is handled while a handler is stuck.
    gate = threading.Event()
    quick = succeeding("loop-quick")
    handlers = EventHandlerRegistry([held("loop-stuck", gate), quick])
    fanout = EventFanout(registry, handlers, clock=clock)
    job = (
        EventHandlingJob.builder()
        .registry(registry)
        .handlers(handlers)
        .clock(clock)
        .handler_timeout(ONE_SECOND)
        .build()
    )
    state = _State()
    loop = threading.Thread(target=job.execute, args=(_Ctx(state),), daemon=True)
    wallet = a_wallet(executor)
    try:
        deposit(executor, wallet_repository, wallet)
        fanout.drain_once()
        loop.start()
        wait_until(lambda: quick.calls == 1)
        deposit(executor, wallet_repository, wallet)
        fanout.drain_once()
        handled = wait_until(lambda: quick.calls == 2)
        _probe(lines, "later.new_event_handled_while_stuck", "yes" if handled else "no")
    finally:
        state.is_shutting_down = True
        gate.set()
        loop.join(STUCK_FOR)
        job.dispatch.close()

    # The two refusals.
    with pytest.raises(ValidationError) as global_zero:
        EventDispatch(registry, EventHandlerRegistry(), handler_timeout=timedelta(0))
    _probe(lines, "validate.global_zero", global_zero.value)
    with pytest.raises(ValidationError) as handler_zero:
        EventHandlerRegistry(
            [RecordingHandler("stuck", WalletMoneyDepositedEvent, timeout=timedelta(0))]
        )
    _probe(lines, "validate.handler_zero", handler_zero.value)

    # From a config file.
    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        tuning = a_config_file(
            Path(scratch),
            "    handling-handler-timeout: PT2S\n    handling-handler-timeout-enabled: false\n",
        )
    assert tuning.handling_handler_timeout is not None
    _probe(lines, "config.timeout", java_duration(tuning.handling_handler_timeout))
    _probe(lines, "config.enabled", str(tuning.handling_handler_timeout_enabled).lower())

    out = os.environ.get("EKBATAN_TWIN_OUT")
    if out:
        Path(out).write_text("\n".join(lines) + "\n")
    assert lines == [
        "PROBE twin.round_seconds: 2",
        "PROBE twin.stuck: FAILED attempts=1 retry_in=PT30S",
        # A success counts as an attempt too, in Java as here.
        "PROBE twin.quick: SUCCEEDED attempts=1",
        "PROBE twin.patient: SUCCEEDED attempts=1",
        "PROBE twin.log: Handler 'stuck' timed out after PT1S while processing event <id> "
        "(attempts=0)",
        "PROBE twin.stuck_stopped(blocking): no",
        "PROBE twin.stuck_stopped(async): yes",
        "PROBE off.round_returned_before_release: no",
        "PROBE off.quick_after_release: SUCCEEDED",
        "PROBE later.new_event_handled_while_stuck: yes",
        "PROBE validate.global_zero: handler_timeout must be more than zero (left out, it is 1 "
        "minute); to turn the limit off, set handler_timeout_enabled to false",
        "PROBE validate.handler_zero: Handler 'stuck' returned a timeout() of PT0S; it must be "
        "more than zero, or None to use the job's handler_timeout",
        "PROBE config.timeout: PT2S",
        "PROBE config.enabled: false",
    ]


def test_the_metrics_say_timed_out_with_the_time_waited(
    executor, wallet_repository, registry, clock
):
    """Through the real OpenTelemetry SDK, as Java's are checked: the duration of a timed-out
    call is the time the job waited, under `outcome="timed_out"`, and the row counts in `handled`
    as the failure it is recorded as."""
    sdk = pytest.importorskip("opentelemetry.sdk.metrics")
    import importlib

    import opentelemetry.metrics._internal as metrics_internal
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    import ekbatan._metrics
    import ekbatan.events.dispatch

    reader = InMemoryMetricReader()
    previous = metrics_internal._METER_PROVIDER
    metrics_internal._METER_PROVIDER = sdk.MeterProvider(metric_readers=[reader])
    gate = threading.Event()
    try:
        # The instruments are module-level, built against the meter at import: rebuilt here.
        importlib.reload(ekbatan._metrics)
        dispatch_module = importlib.reload(ekbatan.events.dispatch)
        handlers = EventHandlerRegistry([held("stuck", gate), succeeding("quick")])
        dispatch = dispatch_module.EventDispatch(
            registry, handlers, clock=clock, handler_timeout=ONE_SECOND
        )
        try:
            deposit(executor, wallet_repository, a_wallet(executor))
            EventFanout(registry, handlers, clock=clock).drain_once()
            dispatch.drain_once()
        finally:
            gate.set()
            dispatch.close()
        collected = reader.get_metrics_data()
    finally:
        metrics_internal._METER_PROVIDER = previous
        for module in ("ekbatan._metrics", "ekbatan.events.dispatch"):
            importlib.reload(importlib.import_module(module))

    points: dict[tuple[str, str, str], Any] = {}
    for resource in collected.resource_metrics if collected else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name not in ("ekbatan.events.handler.duration", "ekbatan.events.handled"):
                    continue  # the delivery lag has no outcome
                for point in metric.data.data_points:
                    key = (metric.name, point.attributes["handler"], point.attributes["outcome"])
                    points[key] = point

    stuck = points[("ekbatan.events.handler.duration", "stuck", "timed_out")]
    assert stuck.count == 1
    assert 1.0 <= stuck.sum < 2.0, "the time waited, about the limit"
    assert points[("ekbatan.events.handler.duration", "quick", "succeeded")].count == 1
    assert points[("ekbatan.events.handled", "stuck", "failed_retry")].value == 1
    assert points[("ekbatan.events.handled", "quick", "succeeded")].value == 1
    assert not [k for k in points if k[1] == "stuck" and k[2] in ("failed", "succeeded")]

    out = os.environ.get("EKBATAN_TWIN_METRIC_OUT")
    if out:
        lines = []
        for (name, handler, outcome), point in sorted(points.items()):
            tags = f'{{handler="{handler}", outcome="{outcome}"}}'
            if name == "ekbatan.events.handler.duration":
                lines.append(f"METRIC {name} {tags} count={point.count} sum_s={point.sum:.2f}")
            elif name == "ekbatan.events.handled":
                lines.append(f"METRIC {name} {tags} value={point.value}")
        Path(out).write_text("\n".join(lines) + "\n")
