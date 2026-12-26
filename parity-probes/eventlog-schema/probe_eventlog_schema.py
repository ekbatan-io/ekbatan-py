"""The event tables' schema setting: the Python twin of the Java and Rust probes.

Prints the `PROBE <key>: <value>` lines of the ledger's twin check
(ekbatan-rs `docs/EVENTLOG-SCHEMA-LEDGER.md`). The setting is `orders_eventlog`, and the
application's own `eventlog` holds a table `events` of another shape. Run with:

    uv run --no-sync python parity-probes/eventlog-schema/probe_eventlog_schema.py [DATABASE ...]

DATABASE is postgres, mysql, mariadb or sqlite; all four when none is named.

Starts one container per server database and stops it. On SQLite the setting has no effect, so
there the lines say where the rows are: the file's own `events` and `event_notifications`.
"""

from __future__ import annotations

import contextlib
import re
import sys
import tempfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from sqlalchemy import event  # noqa: E402

from backends import start  # noqa: E402
from ekbatan.action import ActionExecutor, ActionRegistry  # noqa: E402
from ekbatan.clock import VirtualClock  # noqa: E402
from ekbatan.config import ShardingConfig  # noqa: E402
from ekbatan.config_files import load_sharding_config  # noqa: E402
from ekbatan.errors import ValidationError  # noqa: E402
from ekbatan.events import EventDispatch, EventFanout, EventHandlerRegistry  # noqa: E402
from ekbatan.persistence import DatabaseRegistry  # noqa: E402
from ekbatan.repository import RepositoryRegistry  # noqa: E402
from fixtures.actions import WalletCreateAction  # noqa: E402
from fixtures.domain import Wallet, WalletCreatedEvent  # noqa: E402
from fixtures.eventlog_schema import eventlog_statements, execute, renamed, scalar  # noqa: E402
from fixtures.executing import run  # noqa: E402
from fixtures.handlers import RecordingHandler  # noqa: E402
from fixtures.logins import single  # noqa: E402
from fixtures.repositories import WalletRepository  # noqa: E402
from fixtures.schema import WALLETS, metadata  # noqa: E402

NAME = "orders_eventlog"
DATABASE = "probe_eventlog_schema"
SHORT = {"postgres": "pg", "mysql": "mysql", "mariadb": "mariadb", "sqlite": "sqlite"}
REFUSED = ["Orders", "orders-log", "1x", "", "x" * 64]
APPS_OWN = "kept by the application"


def probe(key: str, value: object) -> None:
    print(f"PROBE {key}: {value}", flush=True)


def shown(value: str) -> str:
    if not value:
        return "<empty>"
    return f"<{len(value)} chars>" if len(value) > 20 else value


def the_rules() -> None:
    try:
        ShardingConfig.builder().eventlog_schema("Orders")
    except ValidationError as refused:
        probe("validate.message", refused)
    refused = []
    for value in REFUSED:
        try:
            ShardingConfig.builder().eventlog_schema(value)
        except ValidationError:
            refused.append(shown(value))
    probe("validate.refused", ", ".join(refused))
    with tempfile.TemporaryDirectory() as directory:
        file = Path(directory) / "ekbatan.yaml"
        file.write_text(
            "ekbatan:\n"
            "  sharding:\n"
            f"    eventlog-schema: {NAME}\n"
            "    default-shard: {group: 0, member: 0}\n"
            "    groups:\n"
            "      - group: 0\n"
            "        name: g\n"
            "        members:\n"
            "          - member: 0\n"
            "            configs:\n"
            "              primary-config:\n"
            "                url: postgresql+psycopg://localhost:5432/wallet\n"
        )
        probe("config.eventlog_schema", load_sharding_config(file).eventlog_schema)
    default = ShardingConfig.single("postgresql+psycopg://localhost:5432/wallet")
    with DatabaseRegistry.from_config(default) as registry:
        assert registry.eventlog_schema == default.eventlog_schema
        probe("default.eventlog_schema", registry.eventlog_schema)


def the_clash(backend: Any, url: str) -> None:
    """`orders_eventlog` by the application's own DDL, and its own `eventlog.events` of another
    shape."""
    statements = [renamed(s, NAME) for s in eventlog_statements(backend.dialect)]
    if backend.dialect == "postgres":
        execute(
            url,
            "DROP SCHEMA IF EXISTS eventlog CASCADE",
            f"DROP SCHEMA IF EXISTS {NAME} CASCADE",
            *statements,
            "CREATE SCHEMA eventlog",
        )
    else:
        backend.drop_eventlog(DATABASE)
        execute(url, f"DROP DATABASE IF EXISTS {NAME}", *statements, "CREATE DATABASE eventlog")
    execute(
        url,
        "CREATE TABLE eventlog.events (id INTEGER PRIMARY KEY, note VARCHAR(40) NOT NULL)",
        f"INSERT INTO eventlog.events (id, note) VALUES (1, '{APPS_OWN}')",
    )


def scenario(dialect: str, root: Path) -> None:
    backend = start(dialect, root)
    db = SHORT[dialect]
    try:
        backend.prepare(DATABASE, metadata)
        backend.truncate(DATABASE, metadata)
        url = backend.url(DATABASE)
        if dialect != "sqlite":
            the_clash(backend, url)
        clock = VirtualClock()
        registry = DatabaseRegistry.from_config(
            replace(single(url, pool_size=3), eventlog_schema=NAME)
        )
        try:
            executor = (
                ActionExecutor.builder()
                .namespace("example.orders")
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

            def created() -> None:
                run(
                    executor,
                    WalletCreateAction(clock),
                    WalletCreateAction.Params(
                        owner_id=uuid4(), currency="EUR", initial_balance=Decimal("1")
                    ),
                )

            events = "events" if dialect == "sqlite" else f"{NAME}.events"
            notifications = (
                "event_notifications" if dialect == "sqlite" else f"{NAME}.event_notifications"
            )

            # A unit of work that fails after its event row is written.
            engine = registry.default.primary.sqlalchemy_engine

            def fail(conn: Any, cursor: Any, statement: str, *rest: Any) -> None:
                if statement.lstrip().upper().startswith("INSERT") and re.search(
                    r"\bevents\b", statement
                ):
                    raise RuntimeError("failed after the event row")

            event.listen(engine, "after_cursor_execute", fail)
            try:
                with contextlib.suppress(Exception):  # the failure is the point
                    created()
            finally:
                event.remove(engine, "after_cursor_execute", fail)
            rolled_back = scalar(url, f"SELECT count(*) FROM {events}")

            created()
            handler = RecordingHandler("orders-reader", WalletCreatedEvent)
            subscriptions = EventHandlerRegistry([handler])
            fanout = EventFanout(registry, subscriptions, clock=clock)
            dispatch = EventDispatch(registry, subscriptions, clock=clock)
            try:
                fanout.drain_once()
                dispatch.drain_once()
            finally:
                dispatch.close()
        finally:
            registry.close()

        where = "in_file_table" if dialect == "sqlite" else "in_custom"
        probe(f"{db}.events_{where}", scalar(url, f"SELECT count(*) FROM {events}"))
        if dialect == "sqlite":
            probe(f"{db}.events_in_eventlog_app_table_untouched", "n/a (SQLite has no eventlog)")
        else:
            untouched = (
                scalar(url, "SELECT count(*) FROM eventlog.events") == 1
                and scalar(url, "SELECT note FROM eventlog.events") == APPS_OWN
                and scalar(
                    url,
                    "SELECT count(*) FROM information_schema.tables"
                    " WHERE table_schema = 'eventlog' AND table_name <> 'events'",
                )
                == 0
            )
            probe(f"{db}.events_in_eventlog_app_table_untouched", "yes" if untouched else "no")
        probe(f"{db}.rolled_back_action_events", rolled_back)
        probe(f"{db}.notifications_{where}", scalar(url, f"SELECT count(*) FROM {notifications}"))
        probe(f"{db}.notification_state", scalar(url, f"SELECT state FROM {notifications}"))
    finally:
        backend.stop()


def main(argv: list[str]) -> None:
    dialects = argv or ["postgres", "mysql", "mariadb", "sqlite"]
    with tempfile.TemporaryDirectory() as root:
        for dialect in dialects:
            scenario(dialect, Path(root))
    the_rules()


if __name__ == "__main__":
    main(sys.argv[1:])
