"""The event tables under a schema the application names - ``ShardingConfig.eventlog_schema``.

Here ``orders_eventlog``, made by the test's own DDL: the suite's statements for the event tables
with the name written differently, as an application writes another name in its own migrations.
Beside it the application has an ``eventlog`` of its own holding a table ``events`` of another
shape - the clash the setting exists for - and nothing of Ekbatan's may touch it.

Each check asks the database itself, in hand-written SQL - which no ``schema_translate_map``
touches - where the rows are. On SQLite the setting has no effect: the rows are in the file's own
``events`` and ``event_notifications``, whatever the name says.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event

import ekbatan.persistence as persistence
from conftest import GLOBAL, _either_registry
from ekbatan.config import ShardGroupConfig, ShardingConfig, ShardMemberConfig
from ekbatan.events import EventDispatch, EventFanout, EventHandlerRegistry
from ekbatan.persistence import DatabaseRegistry
from fixtures import eventlog_schema
from fixtures.actions import WalletCreateAction
from fixtures.domain import WalletCreatedEvent
from fixtures.eventlog_schema import eventlog_statements, renamed
from fixtures.executing import run
from fixtures.handlers import RecordingHandler
from fixtures.logins import data_source

#: Each test writes through the sync executor and again through ``ekbatan.aio``'s - see
#: tests/modes.py. Fan-out and handling are sync either way, on a registry of their own, as an
#: async application runs them.
MODES = ("sync", "async")

CUSTOM = "orders_eventlog"
DATABASE = "ekbatan_eventlog_schema"
#: The application's own row in its own ``eventlog.events``.
APPS_OWN = "kept by the application"


def execute(backend: Any, *statements: str) -> None:
    eventlog_schema.execute(backend.url(DATABASE), *statements)


def scalar(backend: Any, sql: str) -> Any:
    return eventlog_schema.scalar(backend.url(DATABASE), sql)


def table(backend: Any, name: str) -> str:
    """Where a framework table's rows are: under ``orders_eventlog``, or the file's own on
    SQLite."""
    return name if backend.dialect == "sqlite" else f"{CUSTOM}.{name}"


@pytest.fixture
def registry(backend: Any, portal: Any) -> Iterator[Any]:
    """The suite's registry, on a database of these tests' own, with the event tables'
    schema named - every fixture built on ``registry``, the executor among them, uses it."""
    yield from _either_registry(backend, {GLOBAL: DATABASE}, portal, eventlog_schema=CUSTOM)


@pytest.fixture
def events_registry(backend: Any, registry: Any) -> Iterator[DatabaseRegistry]:
    """A sync registry over the same database for fan-out and handling, built from a layout as
    an application builds the one its jobs use."""
    layout = (
        ShardingConfig.builder()
        .default_shard(GLOBAL)
        .with_group(
            ShardGroupConfig.builder()
            .group(GLOBAL.group)
            .name("global")
            .with_member(
                ShardMemberConfig.builder()
                .member(GLOBAL.member)
                .name(DATABASE)
                .primary_config(data_source(backend.url(DATABASE), pool_size=3))
                .build()
            )
            .build()
        )
        .eventlog_schema(CUSTOM)
        .build()
    )
    # Through the module: an async run rebinds this module's own `DatabaseRegistry` to the async
    # one, and fan-out and handling run on a sync registry in both.
    with persistence.DatabaseRegistry.from_config(layout) as made:
        yield made


@pytest.fixture
def clash(backend: Any, events_registry: DatabaseRegistry) -> Iterator[None]:
    """``orders_eventlog`` made by the test's own DDL, and the application's own ``eventlog``
    holding a table ``events`` of another shape. Put back as the suite has it afterwards.

    PostgreSQL's ``eventlog`` is a schema of this database; MySQL's and MariaDB's is a database
    the server shares, which the suite builds again the next time a test prepares one."""
    dialect = backend.dialect
    if dialect == "sqlite":
        yield
        return
    statements = eventlog_statements(dialect)
    if dialect == "postgres":
        execute(
            backend,
            "DROP SCHEMA IF EXISTS eventlog CASCADE",
            f"DROP SCHEMA IF EXISTS {CUSTOM} CASCADE",
            *(renamed(s, CUSTOM) for s in statements),
            "CREATE SCHEMA eventlog",
        )
    else:
        backend.drop_eventlog(DATABASE)
        execute(
            backend,
            f"DROP DATABASE IF EXISTS {CUSTOM}",
            *(renamed(s, CUSTOM) for s in statements),
            "CREATE DATABASE eventlog",
        )
    execute(
        backend,
        "CREATE TABLE eventlog.events (id INTEGER PRIMARY KEY, note VARCHAR(40) NOT NULL)",
        f"INSERT INTO eventlog.events (id, note) VALUES (1, '{APPS_OWN}')",
    )
    try:
        yield
    finally:
        if dialect == "postgres":
            execute(
                backend,
                "DROP SCHEMA eventlog CASCADE",
                f"DROP SCHEMA {CUSTOM} CASCADE",
                *statements,
            )
        else:
            backend.drop_eventlog(DATABASE)
            execute(backend, f"DROP DATABASE {CUSTOM}")


def a_wallet_created(executor: Any) -> Any:
    return run(
        executor,
        WalletCreateAction(executor.clock),
        WalletCreateAction.Params(owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1")),
    )


def the_apps_own_eventlog_is_untouched(backend: Any) -> None:
    if backend.dialect == "sqlite":
        return
    assert scalar(backend, "SELECT count(*) FROM eventlog.events") == 1
    assert scalar(backend, "SELECT note FROM eventlog.events WHERE id = 1") == APPS_OWN
    assert (
        scalar(
            backend,
            "SELECT count(*) FROM information_schema.tables"
            " WHERE table_schema = 'eventlog' AND table_name <> 'events'",
        )
        == 0
    ), "nothing of Ekbatan's was made in the application's eventlog"


def test_the_registry_carries_the_name(registry: Any, events_registry: DatabaseRegistry) -> None:
    assert registry.eventlog_schema == CUSTOM
    assert events_registry.eventlog_schema == CUSTOM


def sync_engine_of(registry: Any) -> Any:
    """The engine to listen on: the sync one, or the one an async engine runs on."""
    engine = registry.default.primary.sqlalchemy_engine
    return getattr(engine, "sync_engine", engine)


def test_an_actions_event_row_is_under_the_named_schema(
    executor: Any, registry: Any, backend: Any, clash: None
) -> None:
    target = sync_engine_of(registry)
    sent: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        sent.append(statement)

    event.listen(target, "before_cursor_execute", record)
    try:
        a_wallet_created(executor)
    finally:
        event.remove(target, "before_cursor_execute", record)

    assert scalar(backend, f"SELECT count(*) FROM {table(backend, 'events')}") == 1
    the_apps_own_eventlog_is_untouched(backend)
    (insert,) = [s for s in sent if re.search(r"\bevents\b", s)]
    assert (CUSTOM in insert) is (backend.dialect != "sqlite"), insert


def test_on_sqlite_the_name_changes_nothing(executor: Any, backend: Any, registry: Any) -> None:
    """The setting is kept, and the rows are in the file's own tables: SQLite has no schema to
    put them in."""
    if backend.dialect != "sqlite":
        pytest.skip("SQLite only: elsewhere the name is a schema or a database")
    a_wallet_created(executor)

    assert registry.eventlog_schema == CUSTOM
    assert scalar(backend, "SELECT count(*) FROM events") == 1
    assert (
        scalar(
            backend,
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
            " AND name IN ('events', 'event_notifications')",
        )
        == 2
    ), "the file's own tables"


def test_a_rolled_back_action_leaves_no_event(
    executor: Any, registry: Any, backend: Any, clash: None
) -> None:
    """The event row is written, then the unit of work fails before it commits: the row goes
    with the rest of it."""
    target = sync_engine_of(registry)
    written: list[str] = []

    def fail_after_the_event_row(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if statement.lstrip().upper().startswith("INSERT") and re.search(r"\bevents\b", statement):
            written.append(statement)
            raise RuntimeError("failed after the event row was written")

    event.listen(target, "after_cursor_execute", fail_after_the_event_row)
    try:
        with pytest.raises(Exception, match="failed after the event row was written"):
            a_wallet_created(executor)
    finally:
        event.remove(target, "after_cursor_execute", fail_after_the_event_row)

    assert len(written) == 1, "the event row was written before the failure"
    assert scalar(backend, f"SELECT count(*) FROM {table(backend, 'events')}") == 0
    assert scalar(backend, "SELECT count(*) FROM wallets") == 0
    the_apps_own_eventlog_is_untouched(backend)


def test_fan_out_and_handling_read_and_write_under_the_named_schema(
    executor: Any, backend: Any, events_registry: DatabaseRegistry, clash: None
) -> None:
    """Every statement fan-out and handling send names the named schema, and none names
    ``eventlog``."""
    handler = RecordingHandler("orders-reader", WalletCreatedEvent)
    subscriptions = EventHandlerRegistry([handler])
    clock = executor.clock
    fanout = EventFanout(events_registry, subscriptions, clock=clock)
    dispatch = EventDispatch(events_registry, subscriptions, clock=clock)
    sent: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
        sent.append(statement)

    engine = events_registry.default.primary.sqlalchemy_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        a_wallet_created(executor)
        assert fanout.drain_once() == 1
        dispatch.drain_once()
    finally:
        event.remove(engine, "before_cursor_execute", record)
        dispatch.close()

    assert len(handler.received) == 1
    events, notifications = table(backend, "events"), table(backend, "event_notifications")
    assert scalar(backend, f"SELECT count(*) FROM {events} WHERE delivered = TRUE") == 1
    assert scalar(backend, f"SELECT count(*) FROM {notifications}") == 1
    assert scalar(backend, f"SELECT state FROM {notifications}") == "SUCCEEDED"
    the_apps_own_eventlog_is_untouched(backend)

    touching = [s for s in sent if re.search(r"\bevent(s|_notifications)\b", s)]
    assert touching, "fan-out and handling sent no statement for the event tables"
    if backend.dialect == "sqlite":
        assert not any(CUSTOM in s for s in touching)
    else:
        assert all(CUSTOM in s for s in touching), touching
        assert not any(re.search(r"(?<![\w])eventlog\.", s) for s in touching), touching
