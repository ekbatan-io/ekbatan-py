"""Two applications on one MySQL or MariaDB server, each naming its own schema for the event
tables, never see each other's events - the case ``eventlog_schema`` was made for.

There ``eventlog`` is a database the server shares, beside the applications' own, so a database
of its own per application is not enough: with the default name both would write into the same
two tables, and each one's fan-out would hand the other's events to its handlers. On PostgreSQL
the schema is in each application's own database already; on SQLite in its own file.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from ekbatan.action import ActionExecutor, ActionRegistry
from ekbatan.clock import VirtualClock
from ekbatan.events import EventFanout, EventHandlerRegistry
from ekbatan.persistence import DatabaseRegistry
from ekbatan.repository import RepositoryRegistry
from fixtures.actions import WalletCreateAction
from fixtures.domain import Wallet, WalletCreatedEvent
from fixtures.eventlog_schema import eventlog_statements, execute, renamed, scalar
from fixtures.executing import run
from fixtures.handlers import RecordingHandler
from fixtures.logins import single
from fixtures.repositories import WalletRepository
from fixtures.schema import WALLETS, metadata

#: Each application: its own database, and its own name for the event tables' schema.
APPLICATIONS = {
    "orders": ("ekbatan_orders_app", "orders_eventlog"),
    "wallets": ("ekbatan_wallets_app", "wallets_eventlog"),
}


@pytest.fixture
def applications(backend: Any, clock: VirtualClock) -> Iterator[dict[str, Any]]:
    """Each application's registry and executor, over its own database on the one server, with
    its event tables made under its own name by its own migration."""
    if backend.dialect not in ("mysql", "mariadb"):
        pytest.skip("MySQL and MariaDB: elsewhere the event tables are the database's own")
    built: dict[str, Any] = {}
    try:
        for application, (database, schema) in APPLICATIONS.items():
            backend.prepare(database, metadata)
            backend.truncate(database, metadata)
            url = backend.url(database)
            execute(
                url,
                f"DROP DATABASE IF EXISTS {schema}",
                *(renamed(s, schema) for s in eventlog_statements(backend.dialect)),
            )
            registry = DatabaseRegistry.from_config(
                replace(single(url, pool_size=3), eventlog_schema=schema)
            )
            executor = (
                ActionExecutor.builder()
                .namespace(f"example.{application}")
                .database_registry(registry)
                .repository_registry(
                    RepositoryRegistry.builder()
                    .with_model_repository(WalletRepository(Wallet, WALLETS, registry, clock=clock))
                    .build()
                )
                .action_registry(
                    ActionRegistry.builder().with_action(WalletCreateAction(clock)).build()
                )
                .clock(clock)
                .build()
            )
            built[application] = (url, registry, executor)
        yield built
    finally:
        for url, registry, _ in built.values():
            registry.close()
            schema = registry.eventlog_schema
            execute(url, f"DROP DATABASE IF EXISTS {schema}")


def wallets_created(executor: Any, count: int) -> None:
    for _ in range(count):
        run(
            executor,
            WalletCreateAction(executor.clock),
            WalletCreateAction.Params(
                owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1")
            ),
        )


def test_two_applications_on_one_server_keep_their_events_apart(
    applications: dict[str, Any], clock: VirtualClock
) -> None:
    orders_url, orders_registry, orders = applications["orders"]
    _, wallets_registry, wallets = applications["wallets"]

    wallets_created(orders, 1)
    wallets_created(wallets, 2)

    assert scalar(orders_url, "SELECT count(*) FROM orders_eventlog.events") == 1
    assert scalar(orders_url, "SELECT count(*) FROM wallets_eventlog.events") == 2
    assert (
        scalar(orders_url, "SELECT count(*) FROM eventlog.events WHERE event_type IS NOT NULL") == 0
    ), "nothing in the server's shared eventlog"

    for registry, expected, namespace in (
        (orders_registry, 1, "example.orders"),
        (wallets_registry, 2, "example.wallets"),
    ):
        handler = RecordingHandler("reader", WalletCreatedEvent)
        fanout = EventFanout(registry, EventHandlerRegistry([handler]), clock=clock)
        assert fanout.drain_once() == expected, "each fan-out sees its own application's only"
        schema = registry.eventlog_schema
        assert scalar(orders_url, f"SELECT count(*) FROM {schema}.event_notifications") == expected
        assert (
            scalar(
                orders_url, f"SELECT count(DISTINCT namespace) FROM {schema}.event_notifications"
            )
            == 1
        )
        assert (
            scalar(orders_url, f"SELECT min(namespace) FROM {schema}.event_notifications")
            == namespace
        )
