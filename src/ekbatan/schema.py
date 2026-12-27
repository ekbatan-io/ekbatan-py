"""The framework's own tables, as SQLAlchemy metadata - **shape only, not physical design.**

Both shapes are contracts, not implementation details: a Debezium connector, a CDC pipeline, or
another language's Ekbatan service binds to these column names and types. Declaring them here
rather than asking every application to transcribe them means there is one definition to be
right about, and migrations can be generated from it.

This is what Java's framework does, and it declares no more than this. Its repositories reach
for the same tables through `DSL.table(DSL.name("eventlog", "events"))` and every column through
`DSL.field(...)` - hand-written references, so a query can be built. There is no `CREATE TABLE`
and no `CREATE INDEX` anywhere in `ekbatan-core`, `ekbatan-events` or `ekbatan-distributed-jobs`.

**So there are no indexes here either, as of `EKB-0215`.** There used to be three, and they were
the reason PostgreSQL went without the partial indexes Java gives it: one declaration cannot be
`WHERE delivered = FALSE` on PostgreSQL and a plain composite on MySQL, so it was the composite
everywhere - measured at 3,528 kB against Java's 56 kB on 500,000 rows with a 1% backlog.
Indexes belong to whoever creates the table, which is the application's migrations, where Java
puts them too: `V0001__eventlog.sql`.

**Where the two event tables live: ``eventlog``, unless the application names another
schema.** They are ``eventlog.events`` and ``eventlog.event_notifications`` by default, and
``<name>.events`` and ``<name>.event_notifications`` when the layout says
``eventlog_schema=<name>`` (:attr:`ekbatan.config.ShardingConfig.eventlog_schema`). The registry
carries the name, and the executor's default persister, the fan-out job and the handling job take
the tables from it. On PostgreSQL the schema is a schema of its own, in every database. On MySQL
and MariaDB a schema *is* a database, so it is a database of its own beside the application's,
created by the first migration (``CREATE DATABASE IF NOT EXISTS eventlog``) - and the server
shares it: two applications on one server that keep the default write into the same two tables,
so each sets a name of its own. SQLite has no schemas, so there the two tables live in its one
file whatever the setting says, and every connection ekbatan opens maps ``eventlog`` onto it -
:func:`eventlog_translation`.

Two rules that outlive any one dialect:

- **Timestamp columns carry no zone**, and hold exactly the value written: the framework
  never shifts a time or gives it a zone, on the way in or out.
- **``model_id`` is a string.** Not every model is keyed by a UUID; typing it as one would
  exclude every aggregate keyed by an account number or an ISIN.
"""

from __future__ import annotations

import functools
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Final, Protocol

from sqlalchemy import (
    CHAR,
    DDL,
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    event,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.types import TypeDecorator, TypeEngine, UserDefinedType

from .errors import ValidationError

__all__ = [
    "EVENTLOG_SCHEMA",
    "UNSET",
    "Converter",
    "JsonValue",
    "Unset",
    "converted",
    "eventlog_translation",
    "json_column",
    "notifications_table",
    "outbox_table",
    "scheduled_tasks_table",
    "sql_type",
    "timestamp_column",
    "uuid_column",
]


#: The schema the two event tables are in unless the application names another - Java's
#: ``eventlog``. See the module notes for where it is on each database.
EVENTLOG_SCHEMA: Final = "eventlog"

#: What another name for that schema may be: 1 to 63 lowercase letters, digits and underscores,
#: not starting with a digit.
_EVENTLOG_SCHEMA_NAME: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def _checked_eventlog_schema(value: object, label: str) -> str:
    """``value``, if it is a name the event tables' schema may have; refused, naming ``label``,
    if not.

    At most 63 characters, PostgreSQL's limit (MySQL's is 64). Lowercase, because the migrations
    that create the schema write its name unquoted while the framework's queries quote it: on
    PostgreSQL ``Orders`` would be created as ``orders`` and then not be found. And nothing but
    letters, digits and underscores, so configuration text never becomes part of a statement.
    """
    if isinstance(value, str) and _EVENTLOG_SCHEMA_NAME.fullmatch(value):
        return value
    raise ValidationError(
        f"{label} must be 1 to 63 lowercase letters, digits or underscores, not starting with a "
        f"digit; got {value!r}"
    )


def eventlog_translation(dialect: str) -> dict[str, str | None] | None:
    """The ``schema_translate_map`` a connection to ``dialect`` runs with, or ``None``.

    ``None`` on PostgreSQL, where ``eventlog`` is a schema in each database, and on MySQL and
    MariaDB, where it is a database of its own on the server: both are real, so nothing is
    mapped. Only SQLite has neither, so there ``eventlog`` is mapped onto the connection's own
    database - its one file. ``dialect`` is a SQLAlchemy dialect name (``postgresql``) or this
    framework's (``postgres``).
    """
    if dialect == "sqlite":
        return {EVENTLOG_SCHEMA: None}
    return None


#: What a JSON column reads back: an object, an array, text, a number, a boolean or ``None``.
#:
#: The type a generated record gives every ``json_column()`` (and every other JSON column). A
#: number with a fraction reads as a ``Decimal`` on an engine this framework built - its JSON is
#: read that way so nothing is lost - and as a ``float`` on one it did not, so both are here.
#: Objects and arrays are ``Mapping`` and ``Sequence`` rather than ``dict`` and ``list`` so that a
#: ``dict[str, Decimal]`` of your own can be written into one without a cast.
type JsonValue = (
    Mapping[str, JsonValue] | Sequence[JsonValue] | str | int | float | Decimal | bool | None
)


class Unset(Enum):
    """The type of :data:`UNSET`, and nothing else: a value no column holds."""

    UNSET = "UNSET"

    def __repr__(self) -> str:
        return "UNSET"


#: What a record's keyword argument defaults to for a column the database fills itself - a
#: server default, an identity, an auto-increment, a computed column. Left at ``UNSET``, the
#: key is not in the record at all, so an insert leaves the column out and the database fills
#: it: ``WalletsRecord(id=..., ...)`` without ``created_date=`` when the table defaults it.
UNSET: Final = Unset.UNSET


class _Timestamp(TypeDecorator[datetime]):
    """A zone-less timestamp column with microseconds, on every dialect.

    Nothing more: a value is handed to the driver exactly as given and read back exactly as the
    driver returns it. No zone is added, removed or moved.
    """

    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name in ("mysql", "mariadb"):
            from sqlalchemy.dialects import mysql

            # MySQL's bare DATETIME keeps whole seconds and silently drops the rest.
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))
        return dialect.type_descriptor(DateTime())


def timestamp_column() -> _Timestamp:
    """The type every timestamp column has: no zone, microsecond precision.

    What you write is what is stored and what you read back - the framework does not convert
    it. Write UTC (``SystemClock`` gives UTC with no zone attached) and keep the database
    session in UTC; see the "UTC everywhere" docs.

    The precision is not decoration. MySQL's bare ``DATETIME`` stores whole seconds and
    silently drops the rest, so a value written at 10:00:00.123456 reads back as 10:00:00 and
    every ordering derived from it is wrong in a way nothing reports.
    """
    return _Timestamp()


class _CanonicalUuid(TypeDecorator[uuid.UUID]):
    """A uuid stored as its canonical 36-character text, for dialects with no uuid type.

    SQLAlchemy's default for those is ``CHAR(32)`` - the hex digits with the hyphens stripped.
    That round-trips perfectly well within one application and is unreadable to everything
    else: a Java service writing ``d5143465-787a-...`` and a Python service writing
    ``d5143465787a...`` cannot join on ``model_id``, and neither notices, because both queries
    succeed and return nothing.
    """

    impl = CHAR(36)
    cache_ok = True

    def process_bind_param(self, value: object, dialect: object) -> str | None:
        return None if value is None else str(value)

    def process_result_value(self, value: object, dialect: object) -> uuid.UUID | None:
        if value is None:
            return None
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def uuid_column() -> Uuid[uuid.UUID]:
    """The type a uuid column has: native where the dialect has one, canonical text where not."""
    return Uuid().with_variant(_CanonicalUuid(), "mysql", "mariadb")


def json_column() -> JSON:
    """The type a JSON column of yours has: ``jsonb`` on Postgres, ``json`` elsewhere.

    The engine is given this library's serialiser, so what lands in it is the text Java's
    Ekbatan writes. MySQL's ``json`` keeps every number with a fraction as a double, though:
    ``120.50`` reads back as ``120.5``. The two event tables are text there for that reason - see
    :func:`outbox_table` - and a column of yours that must keep its digits can be text too.

    ``None`` is SQL ``NULL``, as Java leaves it - not the JSON value ``null``, which reads back as
    ``None`` just the same and which a consumer's ``WHERE payload IS NULL`` does not find.
    """
    from sqlalchemy.dialects.postgresql import JSONB

    return JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class _EventJson(JSON):
    """The event tables' ``action_params`` and ``payload``: :func:`json_column`, but text on
    MySQL and MariaDB.

    MySQL's ``JSON`` type keeps every number with a fraction as a double, so ``120.50`` reads
    back as ``120.5``, digits past about 17 are lost, and keys come back reordered. Debezium sends
    the stored double, and one of 10,000,000 or more, or below 0.001, in its full expansion:
    ``12345678.91`` reaches Kafka as ``12345678.9100000001490116119384765625``. A text column
    keeps the JSON exactly as written; ``utf8mb4`` keeps any text, as the ``JSON`` type did; and
    :func:`_holds_json` still refuses text that is not JSON. That is MariaDB's own ``JSON``.

    Only the DDL differs: values are written and read as through :func:`json_column`.
    """


@compiles(_EventJson, "mysql")
@compiles(_EventJson, "mariadb")
def _event_json_as_text(type_: _EventJson, compiler: object, **kw: object) -> str:
    return "LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"


def _event_json_column() -> JSON:
    from sqlalchemy.dialects.postgresql import JSONB

    return _EventJson(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


def _on_mysql_or_mariadb(compiler: Any) -> bool:
    return compiler.dialect.name in ("mysql", "mariadb")


def _holds_json(table: str, column: str) -> CheckConstraint:
    """MySQL and MariaDB refuse text in ``column`` that is not JSON, as their ``JSON`` type did.

    Named, so the error names it - and because a metadata whose naming convention uses
    ``%(constraint_name)s`` refuses an unnamed one. With the table in it: MySQL wants a check's
    name unique in the whole database, and both event tables are in ``eventlog``.
    """
    # A create rule, not `ddl_if()`: `Table.to_metadata()` drops `ddl_if()` and keeps this, and
    # `emit_ddl` copies the tables for SQLite, which would then be given MySQL's check.
    return CheckConstraint(
        f"JSON_VALID({column})",
        name=f"ck_{table}_{column}_json",
        _create_rule=_on_mysql_or_mariadb,
    )


class Converter[DbT, UserT](Protocol):
    """Turns a column's value into your own value and back. **Optional** - for type hints only.

    Any object with these two methods is a converter; it does not have to inherit from this.
    ``DbT`` is what the column gives (a ``Decimal`` from ``NUMERIC``, a ``str`` from text);
    ``UserT`` is your own class. ``None`` never reaches either method: a ``NULL`` stays ``None``.

        class MoneyConverter(Converter[Decimal, Money]):
            def from_db(self, value: Decimal) -> Money:
                return Money(value)

            def to_db(self, value: Money) -> Decimal:
                return value.amount
    """

    def from_db(self, value: DbT) -> UserT:
        """The column's value, as your own value."""
        ...

    def to_db(self, value: UserT) -> DbT:
        """Your own value, as the column's value."""
        ...


class _Same:
    """A cache-key part that is equal only to itself: the converter, by identity.

    Used for a converter that cannot be hashed (a plain ``@dataclass`` is one). It holds the
    converter, so the id cannot be reused while a cache entry still refers to it.
    """

    __slots__ = ("value",)

    def __init__(self, value: object) -> None:
        self.value = value

    def __hash__(self) -> int:
        return id(self.value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Same) and other.value is self.value


class Converted[DbT, UserT](TypeDecorator[UserT]):
    """A column of type ``impl`` whose values pass through ``converter``. Built by
    :func:`converted`; see there."""

    impl: TypeEngine[Any] | type[TypeEngine[Any]] = TypeEngine  # replaced in __init__
    cache_ok = True

    def __init__(
        self, impl: TypeEngine[DbT] | type[TypeEngine[DbT]], converter: Converter[DbT, UserT]
    ) -> None:
        for method in ("from_db", "to_db"):
            if not callable(getattr(converter, method, None)):
                raise TypeError(
                    f"{converter!r} is not a converter: it has no {method}() method. A converter "
                    "is any object with from_db(value) and to_db(value)"
                )
        super().__init__()
        self.impl = impl() if isinstance(impl, type) else impl
        self._converter = converter
        # SQLAlchemy keys its statement cache on the attributes named after `__init__`'s
        # parameters (`cache_ok`'s documented rule): `impl`, and this. The converter itself when it
        # can be hashed - a plain class compares by identity, so two instances never share a
        # cached statement whatever state they hold - and by identity when it cannot (a plain
        # `@dataclass`). Keying on the converter's class alone would be wrong: `Scaled(2)` and
        # `Scaled(4)` would share one statement's bind processing.
        try:
            hash(converter)
            self.converter: object = converter
        except TypeError:
            self.converter = _Same(converter)

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else self._converter.to_db(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else self._converter.from_db(value)

    def __repr__(self) -> str:
        return f"converted({self.impl_instance!r}, {self._converter!r})"


def converted[DbT, UserT](
    impl: TypeEngine[DbT] | type[TypeEngine[DbT]], converter: Converter[DbT, UserT]
) -> Converted[DbT, UserT]:
    """A column type that keeps the database type ``impl`` and hands you your own values.

    ``converter`` is any object with ``from_db`` and ``to_db``; ``None`` (SQL ``NULL``) is
    passed through and never reaches it. Comparisons convert too: ``column == Money("9.99")``
    and ``column.op("<->")(value)`` send ``to_db(value)``.

        sqlalchemy.Column("amount", converted(sqlalchemy.NUMERIC(19, 4), MoneyConverter()))
        sqlalchemy.Column("embedding", converted(sql_type("vector(3)"), VectorConverter()))
    """
    return Converted(impl, converter)


class _SqlType(UserDefinedType[Any]):
    """A column type given as the database spells it - ``vector(3)``, ``xml``, ``inet6``."""

    cache_ok = True

    def __init__(self, spelling: str) -> None:
        self.spelling = spelling

    def get_col_spec(self, **kw: Any) -> str:
        return self.spelling

    def __repr__(self) -> str:
        return f"sql_type({self.spelling!r})"


def sql_type(spelling: str) -> TypeEngine[Any]:
    """A column type SQLAlchemy has no class for, written as the database spells it.

    ``create_all`` builds the column with exactly this text, so ``sql_type("vector(3)")`` makes a
    ``vector(3)`` column. Values go in and come out as the database driver gives them - usually
    text; wrap it in :func:`converted` to get your own class.
    """
    return _SqlType(spelling)


def _eventlog_creates(name: str) -> dict[str, str]:
    """What makes the schema ``name`` exist before a table is created in it, by SQLAlchemy
    dialect name: a schema on PostgreSQL, a database on MySQL and MariaDB (Java's
    ``V0000__create_eventlog_database.sql``). SQLite has nothing to make."""
    return {
        "postgresql": f"CREATE SCHEMA IF NOT EXISTS {name}",
        "mysql": f"CREATE DATABASE IF NOT EXISTS {name}",
        "mariadb": f"CREATE DATABASE IF NOT EXISTS {name}",
    }


#: What makes ``eventlog`` itself exist, by SQLAlchemy dialect name.
_EVENTLOG_CREATES: Final = _eventlog_creates(EVENTLOG_SCHEMA)

#: The key in ``Table.info`` that marks one of the two event tables, whatever schema it is in.
_EVENT_TABLE: Final = "ekbatan_event_table"


def _creates_eventlog(table: Table) -> Table:
    """``create_all`` makes the table's schema before the table - it creates no schema, and no
    database, by itself: the schema on PostgreSQL, the database on MySQL and MariaDB."""
    table.info[_EVENT_TABLE] = True
    for dialect, statement in _eventlog_creates(str(table.schema)).items():
        event.listen(
            table,
            "before_create",
            # SQLAlchemy's DDL() carries no annotations.
            DDL(statement).execute_if(dialect=dialect),  # type: ignore[no-untyped-call]
        )
    return table


def outbox_table(metadata: MetaData, *, schema: str = EVENTLOG_SCHEMA) -> Table:
    """``eventlog.events``: one row per emitted event, plus one per unit of work that emitted
    none.

    The table's name is fixed, as Java's is: the framework reads and writes exactly this table.
    Its schema is ``eventlog`` unless ``schema`` names another - the one the layout's
    ``eventlog_schema`` names, for the framework to find it there. ``eventlog`` is a schema on
    PostgreSQL, a database of its own on MySQL and MariaDB, and the file itself on SQLite - see
    :func:`eventlog_translation`. On SQLite declare it with the default: there the framework
    uses the file's own tables whatever the layout says.

    On MySQL and MariaDB ``action_params`` and ``payload`` are text that must be JSON
    (``LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin`` with a ``JSON_VALID`` check), not
    MySQL's ``JSON`` type, which keeps every number with a fraction as a double: ``120.50`` would
    read back, and reach Debezium, as ``120.5``. MariaDB's own ``JSON`` is that same text column.
    """
    return _creates_eventlog(
        Table(
            "events",
            metadata,
            Column("id", uuid_column(), primary_key=True),
            Column("namespace", String(255), nullable=False),
            Column("action_id", uuid_column(), nullable=False),
            Column("action_name", String(255), nullable=False),
            # Not null: every row carries the full input of the unit of work that produced it, so
            # one row is a complete audit record without a join - and so a consumer can read a
            # value the domain event deliberately does not carry.
            Column("action_params", _event_json_column(), nullable=False),
            Column("started_date", timestamp_column(), nullable=False),
            Column("completion_date", timestamp_column(), nullable=False),
            Column("model_id", String(255)),
            Column("model_type", String(255)),
            Column("event_type", String(255)),
            Column("payload", _event_json_column()),
            Column("event_date", timestamp_column(), nullable=False),
            # The outbox's only mutable column, and it belongs to the consumer. A producer that
            # flips it loses the event for every consumer that had not yet read it.
            Column("delivered", Boolean, nullable=False),
            _holds_json("events", "action_params"),
            _holds_json("events", "payload"),
            schema=_checked_eventlog_schema(schema, "schema"),
        )
    )


def notifications_table(metadata: MetaData, *, schema: str = EVENTLOG_SCHEMA) -> Table:
    """``eventlog.event_notifications``: one row per (event, subscriber). Its name is fixed and
    its schema is ``eventlog`` unless ``schema`` names another, as :func:`outbox_table`'s.

    The event's context is denormalised onto it so that dispatch never has to read the events
    table again - and so a handler's envelope is one row.

    Uniqueness on ``(event_id, handler_name)`` is what makes fan-out safe to re-run. Fan-out is
    not transactional with dispatch, so it will pass over rows it has already seen; the
    constraint is what stops that from doubling the work, and it belongs in the schema rather
    than in a fan-out that tries to remember.
    """
    return _creates_eventlog(
        Table(
            "event_notifications",
            metadata,
            Column("id", uuid_column(), primary_key=True),
            Column("event_id", uuid_column(), nullable=False),
            Column("handler_name", String(255), nullable=False),
            Column("namespace", String(255), nullable=False),
            Column("action_id", uuid_column(), nullable=False),
            Column("action_name", String(255), nullable=False),
            Column("action_params", _event_json_column(), nullable=False),
            Column("started_date", timestamp_column(), nullable=False),
            Column("completion_date", timestamp_column(), nullable=False),
            Column("model_id", String(255)),
            Column("model_type", String(255)),
            Column("event_type", String(255), nullable=False),
            Column("payload", _event_json_column()),
            Column("event_date", timestamp_column(), nullable=False),
            Column("state", String(24), nullable=False),
            Column("attempts", Integer, nullable=False, default=0),
            Column("next_retry_at", timestamp_column(), nullable=False),
            Column("created_date", timestamp_column(), nullable=False),
            Column("updated_date", timestamp_column(), nullable=False),
            UniqueConstraint(
                "event_id", "handler_name", name="uq_event_notifications_event_handler"
            ),
            _holds_json("event_notifications", "action_params"),
            _holds_json("event_notifications", "payload"),
            schema=_checked_eventlog_schema(schema, "schema"),
        )
    )


def scheduled_tasks_table(
    metadata: MetaData, *, name: str = "scheduled_tasks", schema: str | None = None
) -> Table:
    """``scheduled_tasks``: db-scheduler's table, defined by db-scheduler.

    This used to be a second, hand-written definition of the same table, and the two had already
    drifted: it declared ``varchar(255)`` keys where db-scheduler uses 100, and it had no
    ``priority`` column at all - which db-scheduler writes on every insert. A row could not have
    been written into it.

    So it delegates. One definition, in the module that owns the table, and a Java service and a
    Python service still coordinate through one shape.

    ``schema`` is applied afterwards because db-scheduler's builder does not take one: Ekbatan
    supports schema-qualified tables and db-scheduler has no need to.
    """
    from db_scheduler.jdbc import scheduled_tasks_table as db_scheduler_table

    table = db_scheduler_table(metadata, name)
    if schema is not None:
        table.schema = schema
    # `emit_ddl` creates a named schema before the table, as for the event tables.
    table.info[_JOBS_TABLE] = True
    return table


#: Marks db-scheduler's table, for `emit_ddl`.
_JOBS_TABLE: Final = "ekbatan_jobs_table"


#: The two event tables as the framework itself reads and writes them, on a metadata of their own,
#: so that no application has to declare them for the framework to work - Java's repositories
#: name ``eventlog.events`` and ``eventlog.event_notifications`` the same way.
_FRAMEWORK_METADATA = MetaData()
_EVENTS: Final = outbox_table(_FRAMEWORK_METADATA)
_EVENT_NOTIFICATIONS: Final = notifications_table(_FRAMEWORK_METADATA)


@functools.cache
def _event_tables(schema: str) -> tuple[Table, Table]:
    """``events`` and ``event_notifications`` in ``schema``, as the framework reads and writes
    them - built once per name, each pair on a metadata of its own. ``eventlog``'s are the two
    above."""
    if schema == EVENTLOG_SCHEMA:
        return _EVENTS, _EVENT_NOTIFICATIONS
    metadata = MetaData()
    return outbox_table(metadata, schema=schema), notifications_table(metadata, schema=schema)
