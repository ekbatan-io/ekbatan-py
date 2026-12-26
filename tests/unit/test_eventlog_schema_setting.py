"""``eventlog_schema``: where the two event tables are - ``eventlog`` unless the layout names
another.

The rule, the default, and every way the name is given - the layout, its builder, a registry's
builder, each config file format in each key spelling, an environment placeholder - and that
the framework's own statements name it on PostgreSQL, MySQL and MariaDB, and not on SQLite,
where the tables are in the file. Against real databases:
``tests/integration/test_eventlog_schema.py``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import MetaData, insert, select, update
from sqlalchemy.dialects import mysql, postgresql, sqlite

from ekbatan.action.outbox import EventEntityRepository as OutboxRepository
from ekbatan.aio import AsyncDatabaseRegistry
from ekbatan.aio.outbox import AsyncEventEntityRepository
from ekbatan.config import ShardingConfig
from ekbatan.config_files import load_sharding_config
from ekbatan.errors import ValidationError
from ekbatan.events.repository import EventEntityRepository, EventNotificationRepository
from ekbatan.persistence import DatabaseRegistry, TransactionManager
from ekbatan.schema import (
    EVENTLOG_SCHEMA,
    _event_tables,
    notifications_table,
    outbox_table,
)
from ekbatan.schemagen import SchemagenConfig
from ekbatan.schemagen._config import config_from_table

NAME = "orders_eventlog"
REFUSED = ["Orders", "orders-log", "1x", "", "x" * 64]
PG = "postgresql+psycopg://localhost:5432/wallet"


def message_for(value: str, key: str = "eventlog_schema") -> str:
    return (
        f"{key} must be 1 to 63 lowercase letters, digits or underscores, not starting with a "
        f"digit; got {value!r}"
    )


def layout(url: str = PG, **settings: object) -> ShardingConfig:
    return replace(ShardingConfig.single(url), **settings)


# -- the default and the rule ----------------------------------------------------------------


def test_the_default_is_eventlog_everywhere() -> None:
    assert EVENTLOG_SCHEMA == "eventlog"
    assert ShardingConfig.single(PG).eventlog_schema == "eventlog"
    built = ShardingConfig.builder().default_shard(layout().default_shard)
    assert built.groups(layout().groups).build().eventlog_schema == "eventlog"
    with DatabaseRegistry.from_config(layout()) as registry:
        assert registry.eventlog_schema == "eventlog"
        manager = registry.default
        assert (
            DatabaseRegistry.builder().with_default_database(manager).build().eventlog_schema
            == "eventlog"
        )


def test_none_means_the_default_as_javas_null_does() -> None:
    assert layout(eventlog_schema=None).eventlog_schema == "eventlog"
    base = layout()
    built = (
        ShardingConfig.builder()
        .default_shard(base.default_shard)
        .groups(base.groups)
        .eventlog_schema(None)
        .build()
    )
    assert built.eventlog_schema == "eventlog"
    with DatabaseRegistry.from_config(base) as registry:
        made = (
            DatabaseRegistry.builder()
            .with_default_database(registry.default)
            .with_eventlog_schema(None)
            .build()
        )
        assert made.eventlog_schema == "eventlog"


@pytest.mark.parametrize("name", [NAME, "wallet_eventlog", "_x", "a1", "x" * 63])
def test_a_valid_name_is_kept(name: str) -> None:
    assert layout(eventlog_schema=name).eventlog_schema == name
    base = layout()
    assert (
        ShardingConfig.builder()
        .default_shard(base.default_shard)
        .groups(base.groups)
        .eventlog_schema(name)
        .build()
        .eventlog_schema
        == name
    )


@pytest.mark.parametrize("value", REFUSED)
def test_an_invalid_name_is_refused_naming_the_key(value: str) -> None:
    with pytest.raises(ValidationError) as caught:
        layout(eventlog_schema=value)
    assert str(caught.value) == message_for(value)

    with pytest.raises(ValidationError) as caught:
        ShardingConfig.builder().eventlog_schema(value)
    assert str(caught.value) == message_for(value)

    with pytest.raises(ValidationError) as caught:
        DatabaseRegistry.builder().with_eventlog_schema(value)
    assert str(caught.value) == message_for(value)

    with pytest.raises(ValidationError) as caught:
        outbox_table(MetaData(), schema=value)
    assert str(caught.value) == message_for(value, "schema")


def test_the_exact_message_for_orders() -> None:
    with pytest.raises(ValidationError) as caught:
        layout(eventlog_schema="Orders")
    assert str(caught.value) == (
        "eventlog_schema must be 1 to 63 lowercase letters, digits or underscores, not starting "
        "with a digit; got 'Orders'"
    )


def test_a_name_that_is_not_text_is_refused() -> None:
    with pytest.raises(ValidationError, match="eventlog_schema must be"):
        layout(eventlog_schema=5)


# -- the registry ----------------------------------------------------------------------------


def test_from_config_carries_the_name_and_code_set_after_loading_wins() -> None:
    with DatabaseRegistry.from_config(layout(eventlog_schema=NAME)) as registry:
        assert registry.eventlog_schema == NAME
        rebuilt = (
            DatabaseRegistry.builder()
            .with_default_database(registry.default)
            .with_eventlog_schema("wallet_eventlog")
            .build()
        )
        assert rebuilt.eventlog_schema == "wallet_eventlog"


def test_the_async_registry_carries_the_name_too() -> None:
    registry = AsyncDatabaseRegistry.from_config(layout(eventlog_schema=NAME))
    assert registry.eventlog_schema == NAME
    assert AsyncEventEntityRepository(registry)._table.schema == NAME


def test_the_name_is_read_only_as_javas_final_field() -> None:
    with (
        DatabaseRegistry.from_config(layout(eventlog_schema=NAME)) as registry,
        pytest.raises(AttributeError),
    ):
        registry.eventlog_schema = "other"  # type: ignore[misc]


# -- the statements ------------------------------------------------------------------------


DIALECTS = {
    "postgresql+psycopg": postgresql.dialect(),
    "mysql+pymysql": mysql.dialect(),
    "mariadb+pymysql": mysql.dialect(is_mariadb=True),
}


@pytest.mark.parametrize("scheme", list(DIALECTS))
def test_every_repository_names_the_schema_in_its_statements(scheme: str) -> None:
    dialect = DIALECTS[scheme]
    url = f"{scheme}://localhost/wallet"
    with DatabaseRegistry.from_config(layout(url, eventlog_schema=NAME)) as registry:
        tables = [
            OutboxRepository(registry)._table,
            EventEntityRepository(registry)._table,
            EventNotificationRepository(registry)._table,
        ]
    for table in tables:
        for statement in (
            select(table),
            insert(table),
            update(table).values(id=None),
        ):
            sql = str(statement.compile(dialect=dialect))
            assert f"{NAME}.{table.name}" in sql, sql
            assert "eventlog." not in sql.replace(f"{NAME}.", ""), sql


def test_the_default_name_keeps_the_frameworks_own_tables() -> None:
    with DatabaseRegistry.from_config(layout()) as registry:
        assert registry._event_tables == _event_tables(EVENTLOG_SCHEMA)
    assert _event_tables(NAME) is _event_tables(NAME), "built once per name"


def test_on_sqlite_the_name_changes_nothing(tmp_path: Path) -> None:
    """The setting is kept and the tables are the file's own: ``eventlog`` is mapped onto the
    file there, and no other name is."""
    url = f"sqlite:///{tmp_path / 'wallet.db'}"
    with DatabaseRegistry.from_config(layout(url, eventlog_schema=NAME)) as registry:
        assert registry.eventlog_schema == NAME
        table = EventEntityRepository(registry)._table
        assert table.schema == EVENTLOG_SCHEMA
        compiled = str(
            select(table).compile(
                dialect=sqlite.dialect(),
                compile_kwargs={"render_schema_translate": False},
            )
        )
        assert NAME not in compiled


def test_the_table_functions_declare_the_tables_in_the_name() -> None:
    metadata = MetaData()
    assert outbox_table(metadata, schema=NAME).schema == NAME
    assert notifications_table(metadata, schema=NAME).schema == NAME
    assert outbox_table(MetaData()).schema == EVENTLOG_SCHEMA


def test_a_transaction_manager_built_by_hand_takes_the_registrys_name() -> None:
    with DatabaseRegistry.from_config(layout()) as source:
        manager: TransactionManager = source.default
        registry = (
            DatabaseRegistry.builder()
            .with_default_database(manager)
            .with_eventlog_schema(NAME)
            .build()
        )
        assert EventNotificationRepository(registry)._table.schema == NAME


# -- config files ------------------------------------------------------------------------------


def yaml_text(line: str) -> str:
    return f"""\
ekbatan:
  sharding:
    {line}
    default-shard: {{group: 0, member: 0}}
    groups:
      - group: 0
        name: g
        members:
          - member: 0
            configs:
              primary-config:
                url: {PG}
"""


@pytest.mark.parametrize("key", ["eventlog-schema", "eventlogSchema", "eventlog_schema"])
def test_every_spelling_binds_in_yaml(tmp_path: Path, key: str) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text(f"{key}: {NAME}"))
    assert load_sharding_config(file).eventlog_schema == NAME


@pytest.mark.parametrize("key", ["eventlog-schema", "eventlogSchema", "eventlog_schema"])
def test_every_spelling_binds_in_toml_json_and_ini(tmp_path: Path, key: str) -> None:
    toml = tmp_path / "ekbatan.toml"
    toml.write_text(
        f"""\
[ekbatan.sharding]
{key} = "{NAME}"
default-shard = {{ group = 0, member = 0 }}

[[ekbatan.sharding.groups]]
group = 0
name = "g"

[[ekbatan.sharding.groups.members]]
member = 0
configs = {{ primary-config = {{ url = "{PG}" }} }}
"""
    )
    document = {
        "ekbatan": {
            "sharding": {
                key: NAME,
                "default-shard": {"group": 0, "member": 0},
                "groups": [
                    {
                        "group": 0,
                        "name": "g",
                        "members": [{"member": 0, "configs": {"primary-config": {"url": PG}}}],
                    }
                ],
            }
        }
    }
    as_json = tmp_path / "ekbatan.json"
    as_json.write_text(json.dumps(document))
    ini = tmp_path / "ekbatan.ini"
    ini.write_text(
        f"""\
[ekbatan.sharding]
{key} = {NAME}

[ekbatan.sharding.default-shard]
group = 0
member = 0

[ekbatan.sharding.groups.0]
group = 0
name = g

[ekbatan.sharding.groups.0.members.0]
member = 0

[ekbatan.sharding.groups.0.members.0.configs.primaryConfig]
url = {PG}
"""
    )
    for file in (toml, as_json, ini):
        assert load_sharding_config(file).eventlog_schema == NAME, file.name


def test_left_out_it_is_eventlog(tmp_path: Path) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text("unknown-shard-policy: fail"))
    assert load_sharding_config(file).eventlog_schema == "eventlog"


def test_two_spellings_at_once_are_refused(tmp_path: Path) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text(f"eventlog-schema: {NAME}\n    eventlogSchema: {NAME}"))
    with pytest.raises(ValidationError, match="given twice, in two spellings"):
        load_sharding_config(file)


def test_an_unknown_key_beside_it_is_still_refused(tmp_path: Path) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text(f"eventlog-schemas: {NAME}"))
    with pytest.raises(ValidationError, match="unknown key 'eventlog-schemas'") as caught:
        load_sharding_config(file)
    assert "eventlog_schema" in str(caught.value), "the known keys name it"


def test_an_environment_placeholder_fills_it(tmp_path: Path) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text("eventlog-schema: ${EVENTLOG_SCHEMA:-orders_eventlog}"))
    assert load_sharding_config(file, environ={}).eventlog_schema == NAME
    assert (
        load_sharding_config(file, environ={"EVENTLOG_SCHEMA": "wallet_eventlog"}).eventlog_schema
        == "wallet_eventlog"
    )


def test_an_invalid_value_in_a_file_is_refused_with_its_path(tmp_path: Path) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text("eventlog-schema: ${EVENTLOG_SCHEMA}"))
    with pytest.raises(ValidationError) as caught:
        load_sharding_config(file, environ={"EVENTLOG_SCHEMA": "Orders"})
    assert str(caught.value) == (
        f"ekbatan.yaml: ekbatan.sharding.eventlog-schema: {message_for('Orders')}"
    )


def test_an_empty_value_in_a_file_needs_a_value(tmp_path: Path) -> None:
    file = tmp_path / "ekbatan.yaml"
    file.write_text(yaml_text("eventlog-schema:"))
    with pytest.raises(ValidationError, match="eventlog-schema: needs a value"):
        load_sharding_config(file)


# -- schemagen ----------------------------------------------------------------------------------


def test_schemagen_reads_the_name_and_refuses_a_bad_one() -> None:
    read = config_from_table({"eventlog-schema": NAME}, base=Path("."), source="pyproject.toml")
    assert read.eventlog_schema == NAME
    assert config_from_table({}, base=Path("."), source="x").eventlog_schema == "eventlog"
    with pytest.raises(ValidationError) as caught:
        config_from_table({"eventlog-schema": "Orders"}, base=Path("."), source="pyproject.toml")
    assert str(caught.value) == (
        f"[tool.ekbatan.schemagen] in pyproject.toml: {message_for('Orders', 'eventlog-schema')}"
    )
    with pytest.raises(ValidationError, match="eventlog_schema must be"):
        SchemagenConfig(eventlog_schema="1x")
