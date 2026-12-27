"""The jobs table's schema setting: the Python twin of the Java and Rust probes.

Prints the `PROBE <key>: <value>` lines of the ledger's twin check (ekbatan-rs
`docs/JOBS-SCHEMA-LEDGER.md`, "Twin keys"). Two services, `orders` and `billing`, share one
database, each with event tables of its own. Left out, their jobs share one `scheduled_tasks`;
set, each service's are in `orders_jobs` or `billing_jobs`. `orders` names its schema in its
config file and `billing` in code, so both paths are on every line marked `with`. Run with:

    uv run --no-sync python parity-probes/jobs-schema/probe_jobs_schema.py [DATABASE ...]

DATABASE is postgres, mysql, mariadb or sqlite; all four when none is named. Starts one container
per server database and stops it. Takes about a minute per server database: the cleanup case
waits ten seconds to see that a row is kept.
"""

from __future__ import annotations

import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from db_scheduler.scheduler_name import Fixed  # noqa: E402
from db_scheduler.task import ExecutionContext  # noqa: E402
from db_scheduler.task.schedule import FixedDelay, Schedule  # noqa: E402

from backends import start  # noqa: E402
from ekbatan import HandlingConfig, LocalEventHandlerConfig  # noqa: E402
from ekbatan.action import (  # noqa: E402
    ActionExecutor,
    ActionRegistry,
    SingleTableJsonEventPersister,
)
from ekbatan.clock import VirtualClock  # noqa: E402
from ekbatan.config_files import load_ekbatan_config  # noqa: E402
from ekbatan.distributedjobs import DistributedJob, JobRegistry, job_registry  # noqa: E402
from ekbatan.errors import ValidationError  # noqa: E402
from ekbatan.events import EventHandlerRegistry  # noqa: E402
from ekbatan.events.jobs import FANOUT_JOB_NAME, HANDLING_JOB_NAME, EventFanoutJob, EventHandlingJob  # noqa: E402  # noqa: E402
from ekbatan.persistence import DatabaseRegistry  # noqa: E402
from ekbatan.repository import RepositoryRegistry  # noqa: E402
from fixtures.actions import WalletCreateAction  # noqa: E402
from fixtures.domain import Wallet, WalletCreatedEvent  # noqa: E402
from fixtures.eventlog_schema import eventlog_statements, execute, renamed, scalar  # noqa: E402
from fixtures.executing import run  # noqa: E402
from fixtures.handlers import RecordingHandler  # noqa: E402
from fixtures.jobs_schema import create_jobs_schema, drop_jobs_schema  # noqa: E402
from fixtures.logins import single  # noqa: E402
from fixtures.repositories import WalletRepository  # noqa: E402
from fixtures.schema import WALLETS, metadata  # noqa: E402

DATABASE = "probe_jobs_schema"
#: Reached by `only_named`: its default place has no `scheduled_tasks`.
PAYMENTS_APP = "payments_app"
SHORT = {"postgres": "pg", "mysql": "mysql", "mariadb": "mariadb", "sqlite": "sqlite"}
EVENTS = LocalEventHandlerConfig(
    fanout_poll_delay=timedelta(milliseconds=100),
    handling_poll_delay=timedelta(milliseconds=100),
    handling=HandlingConfig(enabled=True),
)
#: How long a service's event may go unhandled before the line says `no`.
UNHANDLED_AFTER = 5.0
#: How long `orders-report` must survive `billing` before the line says it is kept.
KEPT_FOR = 10.0


def probe(key: str, value: object) -> None:
    print(f"PROBE {key}: {value}", flush=True)


def yes_no(value: bool) -> str:
    return "yes" if value else "no"


def listed(names: list[str]) -> str:
    return ",".join(sorted(names)) or "-"


class Report(DistributedJob):
    """A job only its own service knows, run every 200 ms."""

    def __init__(self, name: str) -> None:
        self._name = name
        self.runs = 0

    def name(self) -> str:
        return self._name

    def schedule(self) -> Schedule:
        return FixedDelay.of(timedelta(milliseconds=200))

    def execute(self, ctx: ExecutionContext) -> None:
        self.runs += 1


@dataclass
class Service:
    name: str
    eventlog: str
    jobs: str
    registry: DatabaseRegistry
    executor: ActionExecutor
    handler: RecordingHandler

    def event_jobs(self) -> list[DistributedJob]:
        handlers = EventHandlerRegistry([self.handler])
        clock = self.executor.clock
        return [
            EventFanoutJob.builder()
            .registry(self.registry)
            .handlers(handlers)
            .config(EVENTS)
            .clock(clock)
            .build(),
            EventHandlingJob.builder()
            .registry(self.registry)
            .handlers(handlers)
            .config(EVENTS)
            .clock(clock)
            .build(),
        ]

    def jobs_registry(
        self,
        jobs: list[DistributedJob],
        *,
        named: bool,
        data_source: Any = None,
        customize: Callable[[Any], Any] | None = None,
        heartbeat: timedelta | None = None,
    ) -> Any:
        """The service's job registry; ``named``: `orders` names its jobs' schema in its config
        file, `billing` in code."""

        def scheduler(builder: Any) -> None:
            builder.scheduler_name(Fixed(self.name))
            if customize is not None:
                customize(builder)

        builder = (
            job_registry()
            .data_source(data_source or self.registry.default.primary)
            .with_jobs(jobs)
            .poll_interval(timedelta(milliseconds=200))
            .register_shutdown_hook(False)
            .customize_scheduler(scheduler)
        )
        if heartbeat is not None:
            builder.heartbeat_interval(heartbeat)
        if named and self.name == "orders":
            builder.with_config(config_file(self.name, self.jobs).jobs)
        elif named:
            builder.schema(self.jobs)
        return builder

    def a_wallet_created(self) -> None:
        run(
            self.executor,
            WalletCreateAction(self.executor.clock),
            WalletCreateAction.Params(
                owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1")
            ),
        )


def config_file(name: str, schema: str) -> Any:
    """The service's ``ekbatan.yaml`` naming its jobs' schema, as a service would write it."""
    text = f"""
ekbatan:
  namespace: example.{name}
  jobs:
    schema: {schema}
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


@contextmanager
def services(backend: Any, names: list[str], *, own_eventlogs: bool) -> Iterator[dict[str, Any]]:
    """The services on the one database, with event tables of their own where the database has
    schemas, and empty jobs schemas."""
    url = backend.url(DATABASE)
    clock = VirtualClock(datetime(2026, 1, 1, 10, 0))
    built: dict[str, Service] = {}
    with ExitStack() as stack:
        for name in names:
            eventlog = f"{name}_eventlog"
            jobs = f"{name}_jobs"
            config = single(url, pool_size=10)
            if own_eventlogs:
                config = replace(config, eventlog_schema=eventlog)
            registry = stack.enter_context(DatabaseRegistry.from_config(config))
            wallets = WalletRepository(Wallet, WALLETS, registry, clock=clock)
            executor = (
                ActionExecutor.builder()
                .namespace(f"example.{name}")
                .database_registry(registry)
                .repository_registry(
                    RepositoryRegistry.builder().with_model_repository(wallets).build()
                )
                .action_registry(
                    ActionRegistry.builder().with_action(WalletCreateAction(clock)).build()
                )
                .event_persister(SingleTableJsonEventPersister(registry))
                .clock(clock)
                .build()
            )
            built[name] = Service(
                name,
                eventlog,
                jobs,
                registry,
                executor,
                RecordingHandler(f"{name}-reader", WalletCreatedEvent),
            )
        if own_eventlogs:
            for service in built.values():
                drop_eventlog(backend, url, service.eventlog)
                statements = eventlog_statements(backend.dialect)
                execute(url, *(renamed(s, service.eventlog) for s in statements))
                create_jobs_schema(url, backend.dialect, service.jobs)
        try:
            yield built
        finally:
            if own_eventlogs:
                for service in built.values():
                    drop_jobs_schema(url, backend.dialect, service.jobs)
                    drop_eventlog(backend, url, service.eventlog)


def drop_eventlog(backend: Any, url: str, name: str) -> None:
    if backend.dialect == "postgres":
        execute(url, f"DROP SCHEMA IF EXISTS {name} CASCADE")
    else:
        execute(url, f"DROP DATABASE IF EXISTS {name}")


def rows_in(url: str, table: str) -> list[str]:
    from sqlalchemy import create_engine, text

    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return [r[0] for r in conn.execute(text(f"SELECT task_name FROM {table}"))]
    finally:
        engine.dispose()


def until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def picked_by(url: str, table: str, name: str) -> bool:
    names = f"'{FANOUT_JOB_NAME}', '{HANDLING_JOB_NAME}'"
    sql = f"SELECT count(*) FROM {table} WHERE task_name IN ({names}) AND picked_by = '{name}'"
    return bool(scalar(url, sql) == 2)


@contextmanager
def started(*registries: JobRegistry) -> Iterator[None]:
    try:
        yield
    finally:
        for registry in registries:
            registry.stop()


def default_table(backend: Any) -> str:
    return "public.scheduled_tasks" if backend.dialect == "postgres" else "scheduled_tasks"


def emptied(backend: Any) -> None:
    execute(backend.url(DATABASE), f"DELETE FROM {default_table(backend)}")


# -- the cases -------------------------------------------------------------------------------


def event_jobs(backend: Any, db: str, *, named: bool) -> None:
    """`orders` starts first and takes its two event-job rows; then `billing` starts; each
    writes one event."""
    url = backend.url(DATABASE)
    side = "with" if named else "without"
    emptied(backend)
    with services(backend, ["orders", "billing"], own_eventlogs=True) as built:
        orders, billing = built["orders"], built["billing"]
        orders_jobs = orders.jobs_registry(orders.event_jobs(), named=named).build()
        billing_jobs = billing.jobs_registry(billing.event_jobs(), named=named).build()
        table = default_table(backend)
        with started(orders_jobs, billing_jobs):
            orders_jobs.start()
            orders_table = "orders_jobs.scheduled_tasks" if named else table
            until(lambda: picked_by(url, orders_table, "orders"), 15)
            billing_jobs.start()
            if named:
                until(lambda: picked_by(url, "billing_jobs.scheduled_tasks", "billing"), 15)
            orders.a_wallet_created()
            billing.a_wallet_created()
            orders_handled = until(lambda: len(orders.handler.received) == 1, 15)
            wait = 15 if named else UNHANDLED_AFTER
            billing_handled = until(lambda: len(billing.handler.received) == 1, wait)

            probe(f"{db}.{side}.rows_in_default", listed(rows_in(url, table)))
            if named:
                for name in ("orders", "billing"):
                    rows = rows_in(url, f"{name}_jobs.scheduled_tasks")
                    probe(f"{db}.with.rows_in_{name}_jobs", listed(rows))
            probe(f"{db}.{side}.orders_event_handled", yes_no(orders_handled))
            probe(f"{db}.{side}.billing_event_handled", yes_no(billing_handled))


def cleanup(backend: Any, db: str, *, named: bool) -> None:
    """`orders` runs `orders-report`; `billing` runs `billing-report`, forgetting unknown tasks
    after 1 second and with a 1-second heartbeat, so it looks every 2 seconds."""
    url = backend.url(DATABASE)
    emptied(backend)
    with services(backend, ["orders", "billing"], own_eventlogs=True) as built:
        orders, billing = built["orders"], built["billing"]
        orders_report, billing_report = Report("orders-report"), Report("billing-report")
        orders_jobs = orders.jobs_registry([orders_report], named=named).build()
        billing_jobs = billing.jobs_registry(
            [billing_report],
            named=named,
            heartbeat=timedelta(seconds=1),
            customize=lambda b: b.delete_unresolved_after(timedelta(seconds=1)),
        ).build()
        table = "orders_jobs.scheduled_tasks" if named else default_table(backend)
        with started(orders_jobs, billing_jobs):
            orders_jobs.start()
            until(lambda: orders_report.runs > 0, 15)
            billing_jobs.start()
            if named:
                time.sleep(KEPT_FOR)
                runs = orders_report.runs
                kept = "orders-report" in rows_in(url, table) and until(
                    lambda: orders_report.runs > runs, 5
                )
                probe(f"{db}.with.orders_report_kept", yes_no(kept))
            else:
                deleted = until(lambda: "orders-report" not in rows_in(url, table), KEPT_FOR)
                probe(f"{db}.without.orders_report_deleted_by_billing", yes_no(deleted))


def only_named(backend: Any, db: str) -> None:
    """The jobs table only under `payments_jobs`, reached from `payments_app`, whose default
    place has no `scheduled_tasks`."""
    url = backend.url(PAYMENTS_APP)
    create_jobs_schema(url, backend.dialect, "payments_jobs")
    try:
        with DatabaseRegistry.from_config(single(url)) as registry:
            for named, key in ((False, "start_without_setting"), (True, "start_with_setting")):
                builder = (
                    job_registry()
                    .data_source(registry.default.primary)
                    .with_job(Report("payments-report"))
                    .register_shutdown_hook(False)
                )
                if named:
                    builder.schema("payments_jobs")
                jobs = builder.build()
                try:
                    jobs.start()
                    outcome = "ok"
                except Exception:  # the failure is the point
                    outcome = "fails"
                finally:
                    jobs.stop()
                probe(f"{db}.only_named.{key}", outcome)
    finally:
        drop_jobs_schema(url, backend.dialect, "payments_jobs")


def the_rule(db: str) -> None:
    try:
        job_registry().schema("Orders")
        message = "accepted"
    except ValidationError as refused:
        message = str(refused)
    probe(f"{db}.rule.message", message)


def on_sqlite(backend: Any) -> None:
    """The setting has no effect: only `orders`, with `orders_jobs` named, on the app's file."""
    url = backend.url(DATABASE)
    emptied(backend)
    with services(backend, ["orders"], own_eventlogs=False) as built:
        orders = built["orders"]
        jobs = orders.jobs_registry(orders.event_jobs(), named=True).build()
        with started(jobs):
            jobs.start()
            orders.a_wallet_created()
            handled = until(lambda: len(orders.handler.received) == 1, 15)
            probe("sqlite.with.rows_in_default", listed(rows_in(url, "scheduled_tasks")))
            probe("sqlite.with.orders_event_handled", yes_no(handled))


def scenario(dialect: str, root: Path) -> None:
    backend = start(dialect, root)
    try:
        backend.prepare(DATABASE, metadata)
        backend.truncate(DATABASE, metadata)
        if dialect == "sqlite":
            on_sqlite(backend)
            return
        db = SHORT[dialect]
        event_jobs(backend, db, named=False)
        event_jobs(backend, db, named=True)
        cleanup(backend, db, named=False)
        cleanup(backend, db, named=True)
        only_named(backend, db)
        the_rule(db)
    finally:
        backend.stop()


def main(argv: list[str]) -> None:
    chosen = argv or ["postgres", "mysql", "mariadb", "sqlite"]
    with tempfile.TemporaryDirectory() as root:
        for dialect in chosen:
            scenario(dialect, Path(root))


if __name__ == "__main__":
    main(sys.argv[1:])
