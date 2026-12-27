"""Two services on one database, each with jobs of its own - the case ``JobsConfig.schema`` is for.

Both services write their events under event tables of their own (``orders_eventlog``,
``payments_eventlog``), as ``eventlog_schema`` lets them. Their jobs are another matter: the
scheduler's table is used without a schema, so it is whichever ``scheduled_tasks`` the
connection finds - on PostgreSQL the one in ``public``, on MySQL and MariaDB the one in the
database the URL names. Two services on one database therefore share one jobs table, and three
things follow, each shown here first with the setting left out:

- every job of both services is a row of that one table;
- the two event jobs have the same names in every service, so they are one row each: whichever
  service starts first runs its fan-out for the life of the process, and the other service's
  events are never handed to its handlers;
- a scheduler forgets, after fourteen days, every row whose job it does not know - so each
  service deletes the other's jobs.

Then the same with each service naming a schema of its own for its jobs (``orders_jobs``,
``payments_jobs``): each service's rows are in its own table, both services' events are handled,
and neither deletes the other's jobs. On SQLite the setting has no effect: there the table is the
file's own.
"""

from __future__ import annotations

import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from db_scheduler.clock import SettableClock
from db_scheduler.scheduler_name import Fixed
from db_scheduler.task import ExecutionContext
from db_scheduler.task.schedule import FixedDelay, Schedule

import ekbatan.persistence as persistence
from conftest import GLOBAL, _either_registry, of_mode
from ekbatan import HandlingConfig, LocalEventHandlerConfig
from ekbatan.distributedjobs import DistributedJob, JobRegistry, job_registry
from ekbatan.events import EventHandlerRegistry
from ekbatan.events.jobs import FANOUT_JOB_NAME, HANDLING_JOB_NAME, EventFanoutJob, EventHandlingJob
from fixtures.actions import WalletCreateAction
from fixtures.domain import Wallet, WalletCreatedEvent
from fixtures.eventlog_schema import eventlog_statements, execute, renamed, scalar
from fixtures.executing import run
from fixtures.handlers import RecordingHandler
from fixtures.jobs_schema import create_jobs_schema, drop_jobs_schema
from fixtures.logins import single
from fixtures.schema import WALLETS

#: The event is written through the sync executor and again through ``ekbatan.aio``'s - see
#: tests/modes.py. The jobs are sync either way, on a registry of their own, as an async
#: application runs them.
MODES = ("sync", "async")

#: The one database both services use.
SHARED = "ekbatan_jobs_shared"
#: Each service: its event tables' schema and its jobs' schema.
SERVICES = {
    "orders": ("orders_eventlog", "orders_jobs"),
    "payments": ("payments_eventlog", "payments_jobs"),
}
#: Where the schedulers' own clocks start, for the tests that move them by hand.
EPOCH = datetime(2026, 1, 1, 12, 0)

#: Each test three times: with the jobs table left as it is (``shared``), and with each service
#: naming a schema of its own for it, in code and in its config file.
APART = pytest.mark.parametrize(
    "apart", [None, "code", "file"], ids=["shared", "apart-by-code", "apart-by-file"]
)


class Report(DistributedJob):
    """A job of the service's own, under a name only that service knows."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.runs = 0

    def name(self) -> str:
        return self._name

    def schedule(self) -> Schedule:
        return FixedDelay.of(timedelta(hours=1))

    def execute(self, ctx: ExecutionContext) -> None:
        self.runs += 1


@dataclass
class Service:
    name: str
    eventlog: str
    jobs: str
    #: Writes the service's events: sync or async, as the test runs.
    executor: Any
    #: The sync registry its jobs read and write through.
    events: persistence.DatabaseRegistry
    handler: RecordingHandler

    def event_jobs(self, config: LocalEventHandlerConfig) -> list[DistributedJob]:
        handlers = EventHandlerRegistry([self.handler])
        clock = self.executor.clock
        return [
            EventFanoutJob.builder()
            .registry(self.events)
            .handlers(handlers)
            .config(config)
            .clock(clock)
            .build(),
            EventHandlingJob.builder()
            .registry(self.events)
            .handlers(handlers)
            .config(config)
            .clock(clock)
            .build(),
        ]

    def registry(self, jobs: list[DistributedJob], *, apart: str | None) -> Any:
        """The service's job registry: the jobs' schema left out, named in code, or named in
        the service's config file as ``ekbatan.jobs.schema``."""
        builder = (
            job_registry()
            .data_source(self.events.default.primary)
            .with_jobs(jobs)
            .poll_interval(timedelta(milliseconds=200))
            .register_shutdown_hook(False)
            .customize_scheduler(lambda b: b.scheduler_name(Fixed(self.name)))
        )
        if apart == "code":
            builder.schema(self.jobs)
        elif apart == "file":
            builder.with_config(self.config_file().jobs)
        return builder

    def config_file(self) -> Any:
        """The service's ``ekbatan.yaml``, naming its jobs' schema."""
        from ekbatan.config_files import load_ekbatan_config

        text = f"""
ekbatan:
  namespace: example.{self.name}
  jobs:
    schema: {self.jobs}
  sharding:
    defaultShard: {{group: 0, member: 0}}
    groups:
      - group: 0
        name: global
        members:
          - member: 0
            configs:
              primaryConfig: {{url: "sqlite:///unused.db"}}
"""
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "ekbatan.yaml"
            file.write_text(text)
            return load_ekbatan_config(file)

    def a_wallet_created(self) -> None:
        run(
            self.executor,
            WalletCreateAction(self.executor.clock),
            WalletCreateAction.Params(
                owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1")
            ),
        )


@pytest.fixture
def services(backend: Any, portal: Any, clock: Any, mode: str) -> Iterator[dict[str, Service]]:
    """Both services on the one database, each with its event tables under a name of its own
    and, empty, a jobs table in a schema of its own. The database's own ``scheduled_tasks`` -
    in ``public`` on PostgreSQL, in the database itself on MySQL and MariaDB - is the
    suite's."""
    # Imported here, not at the top: an async run rebinds the module's own names to their async
    # twins, and `of_mode` wants the sync ones.
    from ekbatan.action import ActionExecutor, ActionRegistry, SingleTableJsonEventPersister
    from ekbatan.repository import RepositoryRegistry
    from fixtures.actions import WalletCreateAction as CreateWallet
    from fixtures.repositories import WalletRepository

    dialect = backend.dialect
    if dialect == "sqlite":
        pytest.skip("SQLite: one service per file; the setting's effect there is tested below")
    url = backend.url(SHARED)
    built: dict[str, Service] = {}
    with ExitStack() as stack:
        for name, (eventlog, jobs) in SERVICES.items():
            writing = stack.enter_context(
                contextmanager(_either_registry)(
                    backend, {GLOBAL: SHARED}, portal, eventlog_schema=eventlog
                )
            )
            events = stack.enter_context(
                persistence.DatabaseRegistry.from_config(
                    replace(single(url, pool_size=6), eventlog_schema=eventlog)
                )
            )
            wallets = of_mode(mode, WalletRepository)(Wallet, WALLETS, writing, clock=clock)
            executor = (
                of_mode(mode, ActionExecutor)
                .builder()
                .namespace(f"example.{name}")
                .database_registry(writing)
                .repository_registry(
                    RepositoryRegistry.builder().with_model_repository(wallets).build()
                )
                .action_registry(
                    ActionRegistry.builder().with_action(of_mode(mode, CreateWallet)(clock)).build()
                )
                .event_persister(of_mode(mode, SingleTableJsonEventPersister)(writing))
                .clock(clock)
                .build()
            )
            built[name] = Service(
                name,
                eventlog,
                jobs,
                executor,
                events,
                RecordingHandler(f"{name}-reader", WalletCreatedEvent),
            )
        for service in built.values():
            if dialect == "postgres":
                execute(url, f"DROP SCHEMA IF EXISTS {service.eventlog} CASCADE")
            else:
                execute(url, f"DROP DATABASE IF EXISTS {service.eventlog}")
            execute(url, *(renamed(s, service.eventlog) for s in eventlog_statements(dialect)))
            create_jobs_schema(url, dialect, service.jobs)
        try:
            yield built
        finally:
            for service in built.values():
                drop_jobs_schema(url, dialect, service.jobs)
                if dialect == "postgres":
                    execute(url, f"DROP SCHEMA IF EXISTS {service.eventlog} CASCADE")
                else:
                    execute(url, f"DROP DATABASE IF EXISTS {service.eventlog}")


def jobs_in(backend: Any, table: str) -> list[str]:
    """The task names in ``table``, sorted."""
    from sqlalchemy import create_engine, text

    engine = create_engine(backend.url(SHARED))
    try:
        with engine.connect() as conn:
            return sorted(r[0] for r in conn.execute(text(f"SELECT task_name FROM {table}")))
    finally:
        engine.dispose()


def the_shared_table(backend: Any) -> str:
    """The table a jobs registry with no schema uses: the connection's own."""
    return "public.scheduled_tasks" if backend.dialect == "postgres" else "scheduled_tasks"


@contextmanager
def started(*registries: JobRegistry) -> Iterator[None]:
    try:
        yield
    finally:
        for registry in registries:
            registry.stop()


@APART
def test_every_job_is_a_row_of_one_table_unless_each_service_names_its_own(
    services: dict[str, Service], backend: Any, apart: str | None
) -> None:
    config = LocalEventHandlerConfig(handling=HandlingConfig(enabled=True))
    orders, payments = services["orders"], services["payments"]
    for service in (orders, payments):
        service.registry(
            [*service.event_jobs(config), Report(f"{service.name}-report")], apart=apart
        ).build_manual(SettableClock(EPOCH)).start()

    shared = jobs_in(backend, the_shared_table(backend))
    if not apart:
        assert shared == sorted(
            [FANOUT_JOB_NAME, HANDLING_JOB_NAME, "orders-report", "payments-report"]
        ), "both services' jobs in one table, the event jobs once for the two of them"
        return
    assert shared == [], "nothing in the database's own table"
    for service in (orders, payments):
        assert jobs_in(backend, f"{service.jobs}.scheduled_tasks") == sorted(
            [FANOUT_JOB_NAME, HANDLING_JOB_NAME, f"{service.name}-report"]
        )


@APART
def test_a_service_deletes_the_other_s_jobs_unless_each_names_its_own(
    services: dict[str, Service], backend: Any, apart: str | None
) -> None:
    """db-scheduler deletes the rows of a job it has not known for fourteen days, taking it for a
    job nobody deploys any more. In a shared table, the other service's jobs are such jobs."""
    orders, payments = services["orders"], services["payments"]
    orders_jobs = orders.registry([Report("orders-report")], apart=apart).build_manual(
        SettableClock(EPOCH)
    )
    payments_jobs = payments.registry([Report("payments-report")], apart=apart).build_manual(
        SettableClock(EPOCH)
    )
    orders_jobs.start()
    payments_jobs.start()
    payments_table = f"{payments.jobs}.scheduled_tasks" if apart else the_shared_table(backend)
    assert "payments-report" in jobs_in(backend, payments_table)

    orders_jobs.scheduler.run_any_due_executions()
    orders_jobs.scheduler.tick(timedelta(days=15))
    orders_jobs.scheduler.run_dead_execution_detection()

    left = jobs_in(backend, payments_table)
    if apart:
        assert left == ["payments-report"], "the orders service never saw it"
    else:
        assert "payments-report" not in left, "the orders service deleted the payments job"


@APART
def test_only_one_service_s_events_are_handled_unless_each_names_its_own(
    services: dict[str, Service], backend: Any, apart: str | None
) -> None:
    """With threads, as a deployment runs: the orders service starts first and claims the fan-out
    row; then the payments service starts. Each writes one event."""
    config = LocalEventHandlerConfig(
        fanout_poll_delay=timedelta(milliseconds=100),
        handling_poll_delay=timedelta(milliseconds=100),
        handling=HandlingConfig(enabled=True),
    )
    orders, payments = services["orders"], services["payments"]
    orders_jobs = orders.registry(orders.event_jobs(config), apart=apart).build()
    payments_jobs = payments.registry(payments.event_jobs(config), apart=apart).build()
    with started(orders_jobs, payments_jobs):
        orders_jobs.start()
        orders_table = f"{orders.jobs}.scheduled_tasks" if apart else the_shared_table(backend)
        until(
            lambda: (
                scalar(
                    backend.url(SHARED),
                    f"SELECT count(*) FROM {orders_table}"
                    f" WHERE task_name = '{FANOUT_JOB_NAME}' AND picked_by = 'orders'",
                )
                == 1
            ),
            "the orders service claims its fan-out",
        )
        payments_jobs.start()
        orders.a_wallet_created()
        payments.a_wallet_created()

        until(lambda: len(orders.handler.received) == 1, "the orders event is handled")
        if apart:
            until(lambda: len(payments.handler.received) == 1, "the payments event is handled")
        else:
            time.sleep(2)
            assert payments.handler.received == [], "nothing ran the payments service's fan-out"
            assert (
                scalar(
                    backend.url(SHARED),
                    f"SELECT count(*) FROM {payments.eventlog}.event_notifications",
                )
                == 0
            )
            assert (
                scalar(
                    backend.url(SHARED),
                    f"SELECT picked_by FROM {orders_table} WHERE task_name = '{FANOUT_JOB_NAME}'",
                )
                == "orders"
            ), "one fan-out row for both, held by the orders service"


def until(condition: Any, what: str, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"not within {seconds}s: {what}")
        time.sleep(0.05)


def test_on_sqlite_the_setting_has_no_effect(backend: Any) -> None:
    """A SQLite file has no schemas of its own to put the table in: with a schema named, the
    jobs are still rows of the file's ``scheduled_tasks``, and they run."""
    from db_scheduler.jdbc.schema import scheduled_tasks_table
    from sqlalchemy import MetaData, create_engine

    if backend.dialect != "sqlite":
        pytest.skip("the other databases have schemas; the tests above are theirs")
    url = backend.url(SHARED)
    engine = create_engine(url)
    table = scheduled_tasks_table(MetaData())
    table.metadata.drop_all(engine)
    table.metadata.create_all(engine)
    report = Report("orders-report")
    try:
        with persistence.DatabaseRegistry.from_config(single(url)) as events:
            registry = (
                job_registry()
                .data_source(events.default.primary)
                .with_job(report)
                .schema("orders_jobs")
                .register_shutdown_hook(False)
                .build_manual(SettableClock(EPOCH))
            )
            with started(registry):
                registry.start()
                registry.scheduler.run_any_due_executions()

            assert jobs_in(backend, "scheduled_tasks") == ["orders-report"]
            assert report.runs == 1
    finally:
        table.metadata.drop_all(engine)
        engine.dispose()


def test_emit_ddl_writes_a_migration_that_makes_the_jobs_schema(backend: Any) -> None:
    """``emit_ddl`` for the jobs table in a schema of its own, applied to an empty database,
    makes the schema - a database on MySQL and MariaDB - and the table in it, and the jobs run
    there."""
    from db_scheduler.clock import SettableClock
    from sqlalchemy import MetaData

    from ekbatan.migrations import emit_ddl
    from ekbatan.schema import scheduled_tasks_table

    if backend.dialect == "sqlite":
        pytest.skip("SQLite: the setting has no effect, so no schema to make")
    url = backend.url("ekbatan_jobs_emitted")
    drop_jobs_schema(url, backend.dialect, "emitted_jobs")
    metadata = MetaData()
    scheduled_tasks_table(metadata, schema="emitted_jobs")
    ddl = emit_ddl(metadata, backend.dialect)
    report = Report("orders-report")
    try:
        execute(url, *(s for s in ddl.split(";") if s.strip()))
        with persistence.DatabaseRegistry.from_config(single(url)) as events:
            registry = (
                job_registry()
                .data_source(events.default.primary)
                .with_job(report)
                .schema("emitted_jobs")
                .register_shutdown_hook(False)
                .build_manual(SettableClock(EPOCH))
            )
            with started(registry):
                registry.start()
                registry.scheduler.run_any_due_executions()

        assert report.runs == 1
        rows = scalar(url, "SELECT count(*) FROM emitted_jobs.scheduled_tasks")
        assert rows == 1, "the job's row is in the emitted table"
    finally:
        drop_jobs_schema(url, backend.dialect, "emitted_jobs")
