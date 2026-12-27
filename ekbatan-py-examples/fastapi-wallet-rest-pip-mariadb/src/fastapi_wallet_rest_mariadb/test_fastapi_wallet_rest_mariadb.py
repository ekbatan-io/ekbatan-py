"""The example's own test, against two real MariaDB servers - the global shard and the Mexico
shard, as the service runs in production.

    make

It asks what the Java example's test asks: each wallet lands on the shard its country names, a
deposit's event reaches the handler and leaves a notification, closing a wallet closes it, and
the driver settings in `ekbatan.yaml` reach the database. Three checks are its own: the events go to
the database `ekbatan.yaml` names, no object of the service shows the database password, and the
migration files pass the checks a deploy runs.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from testcontainers.community.mysql import MySqlContainer

from ekbatan.config import split_login
from ekbatan.migrations import validate_scripts

from .actions import WalletCreateAction
from .app import MIGRATIONS, Settings, WalletService
from .model import NotificationKind

GLOBAL_SHARD = WalletCreateAction.GLOBAL_SHARD
MEXICO_SHARD = WalletCreateAction.MEXICO_SHARD
#: The service's own login, `wallet`, has this password: a marker no object of the service may
#: show.
SECRET = "Mk-7f3a-SECRET"
#: root's password. Only the server uses root, to run `init.sql` when it is first made, and so do
#: the checks below that look at the whole server; the service never does.
ROOT_PASSWORD = "root-only-to-set-up"
#: What the server runs once as root when it is first made: `wallet` gets `wallet_eventlog` too.
INIT_SQL = str(Path(__file__).with_name("init.sql"))
#: The command-line client inside the image, for the checks that look at the whole server.
CLIENT = "mariadb"


def server() -> MySqlContainer:
    """One server, as compose.yaml describes it. The image makes the service's own login,
    `wallet`, with its own database; `init.sql` gives it `wallet_eventlog` too, which the first
    migration creates. The service never logs in as root."""
    # There is no MariaDB container class, so the MySQL one drives it given the right image - and
    # then hands back a url saying `mysql+pymysql`. That is not cosmetic: SQLAlchemy picks DDL
    # and `SKIP LOCKED` support off the scheme, and the framework picks its lock provider off
    # the dialect, so the url is made to say `mariadb`.
    return MySqlContainer(
        "mariadb:11.4",
        dialect="pymysql",
        username="wallet",
        password=SECRET,
        root_password=ROOT_PASSWORD,
        dbname="wallet",
    ).with_volume_mapping(INIT_SQL, "/docker-entrypoint-initdb.d/init.sql", "ro")


@pytest.fixture(scope="module")
def servers() -> Iterator[tuple[MySqlContainer, MySqlContainer]]:
    """Two servers, one per shard: global and Mexico."""
    with server() as global_server, server() as mexico_server:
        yield global_server, mexico_server


@pytest.fixture(scope="module")
def databases(servers: tuple[MySqlContainer, MySqlContainer]) -> dict[str, str]:
    """What fills `ekbatan.yaml`'s placeholders from the two servers."""
    global_server, mexico_server = servers
    global_url, username, password = split_login(as_mariadb(global_server))
    mexico_url, _, _ = split_login(as_mariadb(mexico_server))
    return {
        "WALLET_GLOBAL_URL": global_url,
        "WALLET_MEXICO_URL": mexico_url,
        "WALLET_DATABASE_USERNAME": username or "",
        "WALLET_DATABASE_PASSWORD": password or "",
    }


def as_root(server: MySqlContainer, sql: str) -> list[str]:
    """`sql` run as root inside the server, one line per row: for the checks that look at the
    whole server, which the service's own login cannot see."""
    code, output = server.exec([CLIENT, "-uroot", f"-p{ROOT_PASSWORD}", "-N", "-e", sql])
    assert code == 0, "the check could not run as root"
    return [line for line in output.decode().splitlines() if "[Warning]" not in line]


def grants_of_wallet(server: MySqlContainer) -> dict[str, str]:
    """What the service's login may do, as the server lists it: privileges by what they are on.
    Only the two parts are kept, never the whole line, which on MariaDB holds a password hash."""
    grants = {}
    for line in as_root(server, "SHOW GRANTS FOR 'wallet'@'%'"):
        match = re.match(r"GRANT (.+?) ON (\S+) TO ", line)
        if match:
            grants[match.group(2)] = match.group(1)
    return grants


def as_mariadb(server: MySqlContainer) -> str:
    _, _, rest = server.get_connection_url().partition("://")
    return f"mariadb+pymysql://{rest}"


def use(monkeypatch: pytest.MonkeyPatch, databases: dict[str, str]) -> None:
    """Put the placeholders in the process environment, as a deployment does; `monkeypatch`
    puts each variable back when the test is done."""
    for name, value in databases.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def client(databases: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from .api import create_app

    use(monkeypatch, databases)
    # `with TestClient(...)` is what runs the lifespan - the migrations, the pools and the
    # scheduler. Without the `with`, none of that happens.
    with TestClient(create_app(Settings(job_workers=3))) as running:
        yield running


def service_of(client: TestClient) -> WalletService:
    service: WalletService = cast(Any, client.app).state.service
    return service


def create_wallet(
    client: TestClient, country_code: str, currency: str, initial_balance: str
) -> dict[str, Any]:
    response = client.post(
        "/wallets",
        json={
            "countryCode": country_code,
            "ownerId": str(uuid4()),
            "currency": currency,
            "initialBalance": initial_balance,
        },
    )
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created


def deposit(client: TestClient, wallet_id: UUID, amount: str, recipient: str) -> Any:
    return client.post(
        f"/wallets/{wallet_id}/deposits", json={"amount": amount, "recipient": recipient}
    )


def eventually[T](read: Callable[[], T], within: float = 30.0) -> T:
    """Polled rather than asserted at once: fan-out and dispatch are real background jobs on a
    real schedule, and a background job finishes when it finishes."""
    deadline = time.monotonic() + within
    while True:
        found = read()
        if found or time.monotonic() > deadline:
            return found
        time.sleep(0.2)


def test_separate_wallets_route_to_their_own_shards(client: TestClient) -> None:
    global_wallet = create_wallet(client, "US", "USD", "10.00")
    mexico_wallet = create_wallet(client, "MX", "MXN", "20.00")
    global_id = UUID(global_wallet["id"])
    mexico_id = UUID(mexico_wallet["id"])

    assert (global_wallet["shardGroup"], global_wallet["shardMember"]) == (0, 0)
    assert (mexico_wallet["shardGroup"], mexico_wallet["shardMember"]) == (1, 0)

    global_deposit = deposit(client, global_id, "5.00", "global@example.com").json()
    mexico_deposit = deposit(client, mexico_id, "7.00", "mexico@example.com").json()
    assert Decimal(global_deposit["balance"]) == Decimal("15.00")
    assert Decimal(mexico_deposit["balance"]) == Decimal("27.00")

    wallet_repository = service_of(client).wallet_repository
    assert wallet_repository.exists_on_shard(GLOBAL_SHARD, global_id)
    assert not wallet_repository.exists_on_shard(MEXICO_SHARD, global_id)
    assert wallet_repository.exists_on_shard(MEXICO_SHARD, mexico_id)
    assert not wallet_repository.exists_on_shard(GLOBAL_SHARD, mexico_id)


def test_deposit_emits_event_and_handler_creates_notification(client: TestClient) -> None:
    wallet_id = UUID(create_wallet(client, "US", "USD", "0.00")["id"])

    response = deposit(client, wallet_id, "100.00", "alice@example.com")
    assert response.status_code == 200
    assert Decimal(response.json()["balance"]) == Decimal("100.00")

    notification_repository = service_of(client).notification_repository
    notifications = eventually(lambda: notification_repository.find_all_by_wallet_id(wallet_id))
    assert len(notifications) == 1, "the handler never ran; fan-out or dispatch is not running"
    assert notifications[0].kind is NotificationKind.MONEY_DEPOSITED
    assert notifications[0].recipient == "alice@example.com"
    assert "100" in notifications[0].message


def test_close_transitions_wallet_to_closed_state(client: TestClient) -> None:
    wallet_id = create_wallet(client, "US", "EUR", "0.00")["id"]

    response = client.post(f"/wallets/{wallet_id}/close")

    assert response.status_code == 200
    assert client.get(f"/wallets/{wallet_id}").json()["state"] == "CLOSED"


def test_driver_settings_from_the_configuration_reach_the_database(client: TestClient) -> None:
    """`ekbatan.yaml` gives every primaryConfig a dataSourceProperties entry; each shard's
    primary pool must have handed it to the driver."""
    database_registry = service_of(client).database_registry
    for shard in (GLOBAL_SHARD, MEXICO_SHARD):
        with database_registry.manager(shard).connection() as connection:
            wait = connection.execute(text("SELECT @@session.innodb_lock_wait_timeout"))
            assert wait.scalar() == 10, shard


def test_the_events_go_to_the_database_ekbatan_yaml_names(
    client: TestClient, servers: tuple[MySqlContainer, MySqlContainer]
) -> None:
    """`ekbatan.yaml` names the event tables' database, `wallet_eventlog`: on MariaDB it sits on the
    server beside `wallet`, shared by every database there, so each service names its own. A
    deposit's event lands in it, written by the service's own login, `wallet`, and the server has
    no `eventlog` database at all."""
    wallet_id = UUID(create_wallet(client, "US", "USD", "0.00")["id"])
    assert deposit(client, wallet_id, "1.00", "bob@example.com").status_code == 200
    database_registry = service_of(client).database_registry
    assert database_registry.eventlog_schema == "wallet_eventlog"

    with database_registry.manager(GLOBAL_SHARD).connection() as connection:
        event_types = (
            connection.execute(
                text("SELECT event_type FROM wallet_eventlog.events WHERE model_id = :id"),
                {"id": str(wallet_id)},
            )
            .scalars()
            .all()
        )
        login = connection.execute(text("SELECT CURRENT_USER()")).scalar()
    assert "WalletMoneyDepositedEvent" in event_types
    assert login == "wallet@%"
    assert "eventlog" not in as_root(servers[0], "SHOW DATABASES")


def test_the_service_login_has_its_own_database_and_wallet_eventlog_and_nothing_more(
    servers: tuple[MySqlContainer, MySqlContainer],
) -> None:
    """`wallet` may do anything in `wallet` and `wallet_eventlog`, and nothing anywhere else: on
    every other database it has no right at all, so it cannot create one."""
    for shard_server in servers:
        assert grants_of_wallet(shard_server) == {
            "*.*": "USAGE",
            "`wallet`.*": "ALL PRIVILEGES",
            "`wallet_eventlog`.*": "ALL PRIVILEGES",
        }
        refused, _ = shard_server.exec(
            [CLIENT, "-uwallet", f"-p{SECRET}", "-e", "CREATE DATABASE another_service"]
        )
        assert refused != 0


def test_no_service_object_shows_the_password(
    databases: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The containers' password is the marker `SECRET`. The service is built from the
    environment and really connects with it - and not one object it holds shows it: not the
    settings, the service, its registry, its executor, nor any data source, engine or pool."""
    from .app import build

    use(monkeypatch, databases)
    settings = Settings()
    service = build(settings)
    try:
        with service.database_registry.default.connection() as connection:
            assert connection.execute(text("SELECT 1")).scalar() == 1, "connected with it"
        sources = [
            *(
                service.database_registry.manager(shard).primary
                for shard in service.database_registry.shards
            ),
            service.lock_data_source,
            service.jobs_data_source,
        ]
        shown = [
            settings,
            service,
            service.database_registry,
            service.executor,
            service.lock_provider,
            service.job_registry,
            *sources,
            *(source.sqlalchemy_engine for source in sources),
            *(source.sqlalchemy_engine.pool for source in sources),
        ]
        for thing in shown:
            assert SECRET not in repr(thing), type(thing).__name__
            assert SECRET not in str(thing), type(thing).__name__
    finally:
        service.close()


def test_the_migration_files_pass_the_checks_a_deploy_runs() -> None:
    """No database needed, so CI catches it: two files with one version, a file whose name would
    be skipped without a word, a rollback file. Each is refused here rather than at startup."""
    assert [script.script for script in validate_scripts(MIGRATIONS)] == [
        "V0000__create_eventlog_database.sql",
        "V0001__eventlog.sql",
        "V0002__scheduled_tasks.sql",
        "V0003__wallets.sql",
        "V0004__notifications.sql",
    ]
