"""The event pipeline as two distributed jobs.

Fan-out and handling are work a cluster does once per slot, not once per instance. Ten
instances each draining the same notifications would deliver every event ten times, so they
are claimed through `scheduled_tasks` like any other job.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from db_scheduler.clock import SettableClock
from db_scheduler.task.schedule import DisabledSchedule, FixedDelay
from sqlalchemy import select

from ekbatan import HandlingConfig, LocalEventHandlerConfig
from ekbatan.distributedjobs import job_registry
from ekbatan.errors import ValidationError
from ekbatan.events.jobs import (
    DEFAULT_FANOUT_BATCH_SIZE,
    DEFAULT_POLL_DELAY,
    FANOUT_JOB_NAME,
    HANDLING_JOB_NAME,
    EventFanoutJob,
    EventHandlingJob,
)
from fixtures.actions import (
    WalletCreateAction,
)
from fixtures.executing import run
from fixtures.handlers import RecordingHandler
from fixtures.schema import EVENT_NOTIFICATIONS, SCHEDULED_TASKS


@pytest.fixture
def recorder():
    from fixtures.domain import WalletCreatedEvent

    return RecordingHandler("recorder", WalletCreatedEvent)


@pytest.fixture
def handlers(recorder):
    from ekbatan.events import EventHandlerRegistry

    return EventHandlerRegistry([recorder])


def a_fanout(registry, handlers, clock, **kwargs):
    return EventFanoutJob(
        registry,
        handlers,
        clock=clock,
        **kwargs,
    )


def a_handling(registry, handlers, clock, **kwargs):
    return EventHandlingJob(registry, handlers, clock=clock, **kwargs)


# ------------------------------------------------------------------ what they are


def test_they_carry_the_names_the_java_implementation_uses(registry, handlers, clock):
    """The name is a primary key in `scheduled_tasks`. A mixed deployment coordinates on one
    row per job, so the two ports have to agree on what it is called."""
    assert a_fanout(registry, handlers, clock).name() == "ekbatan-event-fanout"
    assert a_handling(registry, handlers, clock).name() == "ekbatan-event-handling"


def test_they_are_scheduled_at_a_fixed_delay(registry, handlers, clock):
    assert a_fanout(registry, handlers, clock).schedule() == FixedDelay(DEFAULT_POLL_DELAY)
    assert a_handling(registry, handlers, clock).schedule() == FixedDelay(DEFAULT_POLL_DELAY)

    # A job switched off says so through its schedule rather than through a separate flag -
    # what db-scheduler reads to decide whether to run it at all.
    switched_off = a_handling(registry, handlers, clock, enabled=False)
    assert isinstance(switched_off.schedule(), DisabledSchedule)


def test_a_handling_job_built_by_hand_runs_as_java_s_does(registry, handlers, clock):
    """Java's `EventHandlingJob` always has a `FixedDelay` schedule; only its DI wiring reads
    `handling.enabled`, by not creating the job. So the job here does not read it either: a
    config with handling off, as the config's default is, still gives a job that runs."""
    off = LocalEventHandlerConfig(handling=HandlingConfig(enabled=False))
    for job in (
        a_handling(registry, handlers, clock),
        a_handling(registry, handlers, clock, config=off),
        EventHandlingJob.builder()
        .registry(registry)
        .handlers(handlers)
        .config(off)
        .clock(clock)
        .build(),
    ):
        assert job.enabled is True
        assert job.schedule() == FixedDelay(DEFAULT_POLL_DELAY)

    assert a_handling(registry, handlers, clock, enabled=False).enabled is False


def test_a_blank_name_is_refused(registry, handlers, clock):
    with pytest.raises(ValidationError, match="blank name"):
        a_fanout(registry, handlers, clock, name="  ")


# ------------------------------------------------------------------ configuration


def test_the_config_reaches_the_drainers(registry, handlers, clock):
    tuning = LocalEventHandlerConfig(
        fanout_poll_delay=timedelta(seconds=5),
        fanout_batch_size=17,
        handling_poll_delay=timedelta(seconds=9),
        handling_batch_size=23,
        handling_max_backoff_cap=timedelta(minutes=2),
        handling_retention_window=timedelta(days=3),
        handling_handler_timeout=timedelta(seconds=40),
        handling_handler_timeout_enabled=False,
        handling=HandlingConfig(enabled=True),
    )

    fanout = a_fanout(registry, handlers, clock, config=tuning)
    handling = a_handling(registry, handlers, clock, config=tuning)

    assert fanout.schedule() == FixedDelay(timedelta(seconds=5))
    assert fanout.fanout._batch == 17
    assert handling.schedule() == FixedDelay(timedelta(seconds=9))
    assert handling.dispatch._batch == 23
    assert handling.dispatch._max_backoff == timedelta(minutes=2)
    assert handling.dispatch._retention == timedelta(days=3)
    assert handling.dispatch._handler_timeout == timedelta(seconds=40)
    assert handling.dispatch._handler_timeout_enabled is False


def test_the_handler_time_limit_is_one_minute_and_on_unless_set(registry, handlers, clock):
    dispatch = a_handling(registry, handlers, clock).dispatch

    assert dispatch._handler_timeout == timedelta(minutes=1)
    assert dispatch._handler_timeout_enabled is True


def test_the_handler_time_limit_set_on_the_builder_wins_over_the_config(registry, handlers, clock):
    tuning = LocalEventHandlerConfig(
        handling_handler_timeout=timedelta(seconds=40), handling_handler_timeout_enabled=False
    )

    def built(**set_on_builder):
        builder = EventHandlingJob.builder().registry(registry).handlers(handlers).clock(clock)
        builder = builder.config(tuning)
        if "timeout" in set_on_builder:
            builder = builder.handler_timeout(set_on_builder["timeout"])
        if "enabled" in set_on_builder:
            builder = builder.handler_timeout_enabled(set_on_builder["enabled"])
        return builder.build().dispatch

    from_config = built()
    assert from_config._handler_timeout == timedelta(seconds=40)
    assert from_config._handler_timeout_enabled is False

    from_builder = built(timeout=timedelta(seconds=7), enabled=True)
    assert from_builder._handler_timeout == timedelta(seconds=7)
    assert from_builder._handler_timeout_enabled is True

    none_means_unset = built(timeout=None, enabled=None)
    assert none_means_unset._handler_timeout == timedelta(seconds=40)
    assert none_means_unset._handler_timeout_enabled is False


@pytest.mark.parametrize(
    ("given", "refusal"),
    [
        (
            {"handler_timeout": timedelta(0)},
            "handler_timeout must be more than zero (left out, it is 1 minute); to turn the "
            "limit off, set handler_timeout_enabled to false",
        ),
        (
            {"handler_timeout": timedelta(seconds=-3)},
            "handler_timeout must be more than zero (left out, it is 1 minute); to turn the "
            "limit off, set handler_timeout_enabled to false",
        ),
        (
            {"handler_timeout": 60},
            "handler_timeout must be a timedelta, got 60 (left out, it is 1 minute); to turn "
            "the limit off, set handler_timeout_enabled to false",
        ),
        (
            {"handler_timeout_enabled": "no"},
            "handler_timeout_enabled must be True or False, got 'no'",
        ),
    ],
)
def test_a_nonsense_handler_time_limit_is_refused(registry, handlers, clock, given, refusal):
    with pytest.raises(ValidationError) as refused:
        a_handling(registry, handlers, clock, **given)

    assert str(refused.value) == refusal


def test_a_handler_time_limit_of_nothing_in_the_config_is_refused():
    with pytest.raises(ValidationError) as refused:
        LocalEventHandlerConfig(handling_handler_timeout=timedelta(0))

    assert str(refused.value) == (
        "handling_handler_timeout must be more than zero (left out, it is 1 minute); to turn "
        "the limit off, set handling_handler_timeout_enabled to false"
    )


def test_an_unset_knob_falls_through_to_the_framework_default(registry, handlers, clock):
    partial = LocalEventHandlerConfig(fanout_poll_delay=timedelta(seconds=30))
    fanout = a_fanout(registry, handlers, clock, config=partial)

    assert fanout.schedule() == FixedDelay(timedelta(seconds=30))
    assert fanout.fanout._batch == DEFAULT_FANOUT_BATCH_SIZE, "the one that was not set"


def test_a_nonsense_knob_is_refused_at_configuration_time():
    with pytest.raises(ValidationError, match="fanout_poll_delay must be positive"):
        LocalEventHandlerConfig(fanout_poll_delay=timedelta(0))
    with pytest.raises(ValidationError, match="handling_batch_size must be at least 1"):
        LocalEventHandlerConfig(handling_batch_size=0)


def test_the_builder_reaches_the_same_place(registry, handlers, clock):
    built = (
        EventFanoutJob.builder()
        .registry(registry)
        .handlers(handlers)
        .config(LocalEventHandlerConfig(fanout_batch_size=7))
        .clock(clock)
        .build()
    )

    assert built.name() == FANOUT_JOB_NAME
    assert built.fanout._batch == 7


def test_the_builder_says_what_it_is_missing(registry):
    """Only its collaborators: the tables are its own, as Java's builder takes none."""
    with pytest.raises(ValidationError, match=r"needs \['handlers'\] - "):
        EventFanoutJob.builder().registry(registry).build()


# ------------------------------------------------------------------ as jobs


def a_job_registry(registry, jobs):
    """The two event jobs on a manual scheduler, so a test says when a round happens."""
    return (
        job_registry()
        .data_source(registry.default.primary)
        .with_jobs(jobs)
        .build_manual(SettableClock(datetime(2026, 1, 1, 12, 0)))
    )


def test_the_pipeline_runs_from_the_job_table(registry, executor, handlers, recorder, clock):
    """End to end: an action commits an event, and the two jobs - claimed from the table -
    turn it into a delivered notification."""
    tuning = LocalEventHandlerConfig(handling=HandlingConfig(enabled=True))
    fanout_job = a_fanout(registry, handlers, clock, config=tuning)
    handling_job = a_handling(registry, handlers, clock, config=tuning)
    jobs = a_job_registry(registry, [fanout_job, handling_job])
    jobs.start()

    with registry.default.connection(readonly=True) as conn:
        rows = {r[0] for r in conn.execute(select(SCHEDULED_TASKS.c.task_name))}
    assert rows == {FANOUT_JOB_NAME, HANDLING_JOB_NAME}, "both hold a row of their own"

    run(
        executor,
        WalletCreateAction(executor.clock),
        WalletCreateAction.Params(
            owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1.00")
        ),
    )

    # `drain_once()` rather than driving the scheduler, which is how Java's own integration
    # tests exercise these two - `fanoutJob.drainOneRound()`. `execute()` never returns: it is
    # one execution for the life of the process, so a test that ran it to completion would not
    # finish either.
    fanout_job.fanout.drain_once()
    handling_job.dispatch.drain_once()

    assert len(recorder.received) == 1, "fan-out materialised it and handling delivered it"


def test_a_disabled_handling_job_holds_its_row_and_does_nothing(
    registry, executor, handlers, recorder, clock
):
    fanout_job = a_fanout(registry, handlers, clock)
    off = a_handling(registry, handlers, clock, enabled=False)
    jobs = a_job_registry(registry, [fanout_job, off])
    jobs.start()

    run(
        executor,
        WalletCreateAction(executor.clock),
        WalletCreateAction.Params(
            owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1.00")
        ),
    )
    fanout_job.fanout.drain_once()  # handling is switched off, so only this one runs

    assert recorder.received == [], "the notification is waiting; nothing in process took it"
    with registry.default.connection(readonly=True) as conn:
        pending = conn.execute(select(EVENT_NOTIFICATIONS.c.state)).scalars().all()
    assert pending == ["PENDING"], "fan-out still ran; only delivery is switched off"


def test_the_metrics_are_the_ones_the_java_implementation_emits(
    registry, executor, handlers, recorder, clock
):
    """The instrument names are a cross-language contract, exactly as the span names are.

    A dashboard reading `ekbatan.events.handled{outcome="expired_postfailure"}` is reading
    across both ports, and a name invented here would quietly show only half the fleet.
    """
    sdk = pytest.importorskip("opentelemetry.sdk.metrics")
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    run(
        executor,
        WalletCreateAction(executor.clock),
        WalletCreateAction.Params(
            owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1.00")
        ),
    )

    # `metrics._METER_PROVIDER` does not exist - the global lives in `_internal`, unlike
    # tracing's. `set_meter_provider` would work once and then refuse, which is no good in a
    # suite, so the module attribute is set directly and restored afterwards.
    import opentelemetry.metrics._internal as metrics_internal

    reader = InMemoryMetricReader()
    previous = metrics_internal._METER_PROVIDER
    metrics_internal._METER_PROVIDER = sdk.MeterProvider(metric_readers=[reader])
    try:
        import importlib

        import ekbatan._metrics
        import ekbatan.events.dispatch
        import ekbatan.events.fanout

        # The instruments are module-level, so they were built against whatever meter existed
        # at import. Reloading rebuilds them against this test's reader.
        importlib.reload(ekbatan._metrics)
        fanout_module = importlib.reload(ekbatan.events.fanout)
        dispatch_module = importlib.reload(ekbatan.events.dispatch)

        fanned = fanout_module.EventFanout(
            registry,
            handlers,
            clock=clock,
        ).drain_once()
        handled = dispatch_module.EventDispatch(registry, handlers, clock=clock).drain_once()

        # Collected before the provider is swapped back; a reader detached from its provider
        # has nothing to report.
        collected = reader.get_metrics_data()
    finally:
        metrics_internal._METER_PROVIDER = previous
        for module in ("ekbatan._metrics", "ekbatan.events.fanout", "ekbatan.events.dispatch"):
            importlib.reload(importlib.import_module(module))

    emitted = {
        metric.name
        for resource in (collected.resource_metrics if collected else [])
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }

    assert fanned == 1 and handled == 1, "one event, fanned out and delivered"
    assert recorder.calls == 1, "and the handler actually ran"
    assert {
        "ekbatan.events.fanned_out",
        "ekbatan.events.notifications_created",
        "ekbatan.events.handled",
        "ekbatan.events.handler.duration",
        "ekbatan.events.delivery.lag",
    } <= emitted, f"missing instruments; got {sorted(emitted)}"
