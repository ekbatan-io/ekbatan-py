# `events`

The outbox table. Domain rows and their event rows commit in the same transaction, so this table
is the reliable record that in-process handlers, CDC connectors such as Debezium, and broker
publishers read *after* the commit.

**Needed when:** you use the default persister, which is the normal setup.
**Written by:** the executor, inside the action's transaction.
**Built by:** `ekbatan.schema.outbox_table(metadata)`, given `schema=` under
[another name](#naming-the-schema).
**Where:** `eventlog.events`, unless the layout [names another schema](#naming-the-schema). On
PostgreSQL `eventlog` is a schema in each database; on MySQL and MariaDB it is a database of its
own, shared by every database on the server; on SQLite the table is plain `events`, in the file.
The framework names the table itself - see [Framework tables](../tables.md).

It is not a `Model` or an `Entity`: it has no version and no soft-delete state. Nothing updates
a committed event row except the `delivered` flag, and that flag belongs to the consumer.

## DDL

You do not write this by hand: `outbox_table()` describes it, and your migration creates it.
Below is the DDL SQLAlchemy emits for it, plus the two indexes the examples' migrations add. The
indexes are yours to choose - see [Indexes](#indexes).

### PostgreSQL

```sql
CREATE SCHEMA IF NOT EXISTS eventlog;

CREATE TABLE eventlog.events (
    id              UUID         NOT NULL,
    namespace       VARCHAR(255) NOT NULL,
    action_id       UUID         NOT NULL,
    action_name     VARCHAR(255) NOT NULL,
    action_params   JSONB        NOT NULL,
    started_date    TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    completion_date TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    model_id        VARCHAR(255),
    model_type      VARCHAR(255),
    event_type      VARCHAR(255),
    payload         JSONB,
    event_date      TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    delivered       BOOLEAN      NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_events_action_id ON eventlog.events (action_id);
CREATE INDEX ix_events_undelivered ON eventlog.events (event_type, event_date)
    WHERE delivered = FALSE;
```

### MySQL and MariaDB

```sql
CREATE DATABASE IF NOT EXISTS eventlog;

CREATE TABLE eventlog.events (
    id              CHAR(36)     NOT NULL,
    namespace       VARCHAR(255) NOT NULL,
    action_id       CHAR(36)     NOT NULL,
    action_name     VARCHAR(255) NOT NULL,
    action_params   LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    started_date    DATETIME(6)  NOT NULL,
    completion_date DATETIME(6)  NOT NULL,
    model_id        VARCHAR(255),
    model_type      VARCHAR(255),
    event_type      VARCHAR(255),
    payload         LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin,
    event_date      DATETIME(6)  NOT NULL,
    delivered       BOOL         NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_events_action_params_json CHECK (JSON_VALID(action_params)),
    CONSTRAINT ck_events_payload_json CHECK (JSON_VALID(payload))
);

CREATE INDEX ix_events_action_id ON eventlog.events (action_id);
CREATE INDEX ix_events_undelivered ON eventlog.events (delivered, event_type, event_date);
```

`DATETIME(6)`, not a bare `DATETIME`: MySQL's default silently cuts times to whole seconds, and
an outbox whose only ordering key is a timestamp orders badly at one-second resolution.

## Naming the schema

The two event tables don't have to live in `eventlog`. Name another schema in the layout, and the
executor's event writer, the fan-out job and the dispatch job use it, on every shard:

```yaml
ekbatan:
  sharding:
    eventlog-schema: orders_eventlog
```

In code it is `eventlog_schema` on `ShardingConfig` and its builder, or `with_eventlog_schema` on
the `DatabaseRegistry` builder. A value set in code after the file is read wins over the file:

```python
from dataclasses import replace

from ekbatan.config_files import load_sharding_config

layout = replace(load_sharding_config("ekbatan.yaml"), eventlog_schema="orders_eventlog")
```

- The name is 1 to 63 lowercase letters, digits or underscores, not starting with a digit.
  Anything else stops startup:
  `eventlog_schema must be 1 to 63 lowercase letters, digits or underscores, not starting with a digit; got 'Orders'`.
- Ekbatan creates nothing. Write the name in your own migrations
  ([below](#writing-the-name-in-your-migrations)), and choose it before the first one runs.
- A registry built from the layout with `from_config` carries the name. One you build with
  `DatabaseRegistry.builder()` uses `eventlog` unless you give it the same name:
  `.with_eventlog_schema(layout.eventlog_schema)`. Every registry over the same databases needs
  the same name.
- Only Ekbatan's own reads and writes of its two tables change. Your own SQL that names
  `eventlog` still means `eventlog`. [schemagen](../schemagen.md#settings) reads the two tables
  from the new name when its own `eventlog-schema` setting says so.
- On SQLite the setting has no effect: the tables are plain `events` and `event_notifications`
  in the file.

**On MySQL and MariaDB, give every application on a server its own name.** There `eventlog` is a
database of its own beside the application databases, so a separate application database is not
enough: two applications that keep the default share one `eventlog.events` and one
`eventlog.event_notifications`, and where they use the same event name, each one's jobs take the
other's events. The `namespace` doesn't keep them apart; the jobs don't read it. Give each
application its own name, such as `wallet_eventlog` and `orders_eventlog`, and grant its login
that database. On PostgreSQL `eventlog` is a schema inside each application's own database, so
applications with databases of their own are already apart; applications that share one
database each need a name of their own.

### Writing the name in your migrations

Write the name wherever your migrations say `eventlog`:

```sql
CREATE SCHEMA IF NOT EXISTS orders_eventlog;

CREATE TABLE orders_eventlog.events (
    -- the columns above
);

CREATE INDEX ix_events_action_id ON orders_eventlog.events (action_id);
```

On MySQL and MariaDB the first migration creates the database,
`CREATE DATABASE IF NOT EXISTS orders_eventlog;`, and a login other than root needs
`GRANT ALL PRIVILEGES ON orders_eventlog.* TO 'wallet'@'%';`. The same goes for
[`event_notifications`](event-notifications.md) and its index, and for a streaming connector's
include lists. `emit_ddl` writes the statements for tables declared under the name, the schema
or database first:

```python
from sqlalchemy import MetaData

from ekbatan.migrations import emit_ddl
from ekbatan.schema import notifications_table, outbox_table

metadata = MetaData()
outbox_table(metadata, schema="orders_eventlog")
notifications_table(metadata, schema="orders_eventlog")
print(emit_ddl(metadata, "postgresql"))  # starts with CREATE SCHEMA IF NOT EXISTS orders_eventlog;
```

### Moving an existing log to a new name

Changing the setting doesn't move tables that already exist. To move them:

1. Let a streaming connector and the local event handler finish what is waiting. A Debezium
   topic's name follows the schema: `<prefix>.eventlog.events` becomes
   `<prefix>.orders_eventlog.events`.
2. Stop every running copy of the application; a copy left running would go on using `eventlog`
   after the move.
3. Move the two tables in a new migration of your own, not by hand, so a database your
   migrations build later - a new environment, CI, a test - ends up the same. On PostgreSQL:
   ```sql
   CREATE SCHEMA IF NOT EXISTS orders_eventlog;
   ALTER TABLE eventlog.events SET SCHEMA orders_eventlog;
   ALTER TABLE eventlog.event_notifications SET SCHEMA orders_eventlog;
   ```
   On MySQL and MariaDB:
   ```sql
   CREATE DATABASE IF NOT EXISTS orders_eventlog;
   RENAME TABLE eventlog.events TO orders_eventlog.events,
                eventlog.event_notifications TO orders_eventlog.event_notifications;
   ```
   Their rows and indexes move with them, and anything else of yours in `eventlog` stays where it
   is. `IF NOT EXISTS` is there because MySQL and MariaDB can't roll back a schema change, so the
   migration can run again after a failed rename, once
   [repaired](../migrations.md#a-migration-that-failed-half-way-repair).
4. In the same release, set the new name in the config and update the streaming connector's
   include lists. On MySQL and MariaDB, grant the application's login the new database before the
   migration runs. Then start the application.

Ekbatan has no tool for this.

## Why the JSON columns are text on MySQL

On MySQL and MariaDB, `action_params` and `payload` are text that must be JSON, not MySQL's `JSON`
type.

MySQL's `JSON` type keeps every number with a fraction as a double. So `120.50` comes back as
`120.5`, digits past about the 17th are lost, and the keys come back in another order. Debezium
reads the stored double, and sends a number of 10,000,000 or more, or below 0.001, as the
double's full expansion: `12345678.91` arrives as `12345678.9100000001490116119384765625`. That
was seen with Debezium 3.7.0's binlog reader.

A text column keeps the JSON exactly as Ekbatan wrote it, and the `JSON_VALID` check refuses
anything that is not JSON, as the `JSON` type did. `utf8mb4` keeps any text: a plain `LONGTEXT`
takes the database's character set, and on a database whose default was `latin1` it refused
Persian text. On MariaDB nothing changes: this is what MariaDB itself makes of `JSON`.

It is cheaper, too. On MySQL 8.4 with 200,000 rows, writes were about 20% faster, reads about
3 times faster, and the table 10% smaller than with `JSON`.

## Upgrading an existing MySQL database

Tables made with MySQL's `JSON` type move to text with this, as a migration of its own. It leaves
both tables the same as new ones:

```sql
ALTER TABLE eventlog.events
    MODIFY action_params LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    MODIFY payload       LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin,
    ADD CONSTRAINT ck_events_action_params_json CHECK (JSON_VALID(action_params)),
    ADD CONSTRAINT ck_events_payload_json CHECK (JSON_VALID(payload));
ALTER TABLE eventlog.event_notifications
    MODIFY action_params LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
    MODIFY payload       LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin,
    ADD CONSTRAINT ck_event_notifications_action_params_json CHECK (JSON_VALID(action_params)),
    ADD CONSTRAINT ck_event_notifications_payload_json CHECK (JSON_VALID(payload));
```

- MySQL copies the table to do it, so writes to it wait while it runs. `ALGORITHM=INPLACE` is
  refused.
- Rows already there keep the text MySQL made of them:
  `{"amount": 19.99, ..., "newBalance": 120.5}`. Rows written after it are exact.
- Nothing else changes: Ekbatan already writes plain JSON text, so the ALTER alone is enough.
- Debezium keeps streaming through it. The column's type in its messages changes from
  `io.debezium.data.Json` to a plain string, and the Debezium transforms from Ekbatan for Java
  accept both.
- MariaDB needs nothing: its `JSON` already is this text column.

## What each database keeps

Every number reaches a handler and a streaming reader as Ekbatan wrote it, on every database:
`120.50` stays `120.50`, and a decimal keeps every digit - see
[Numbers arrive exactly](../../events/event-streaming.md#numbers-arrive-exactly). The text each database keeps differs:

- **MySQL, MariaDB and SQLite** keep the text Ekbatan wrote, byte for byte.
- **PostgreSQL's `jsonb`** keeps every digit, but puts the keys in its own order, adds spaces,
  and writes an exponent out: `1E-7` is stored as `0.0000001`, which reads back as the same
  `Decimal`.
- **PostgreSQL's `jsonb` refuses the character `\u0000`** inside text. An action whose event or
  params hold one fails, and nothing is saved. The other databases keep it.

## Columns

| column | null | meaning |
| --- | :---: | --- |
| `id` | no | this row. For a cross-shard action, every shard receives rows with the same ids, so each holds a self-contained picture |
| `namespace` | no | the producing service. Dot-separated identifiers, validated at startup |
| `action_id` | no | one uuid per execution. Every row from one action shares it |
| `action_name` | no | the action class's name, e.g. `WalletDepositMoneyAction` |
| `action_params` | no | the parameters, as JSON. A consumer can understand the command without joining to your tables - and can read a value the event deliberately does not carry |
| `started_date` | no | when `perform()` began, UTC |
| `completion_date` | no | when the persist phase finished, UTC |
| `model_id` | yes | the affected aggregate. Null only on a sentinel row |
| `model_type` | yes | its class name, e.g. `Wallet`. Null only on a sentinel row |
| `event_type` | yes | the event class's name. Null on a sentinel row. Two event classes may not share one |
| `payload` | yes | the event as JSON. Null on a sentinel row |
| `event_date` | no | when the event was produced, UTC. **The only ordering key** |
| `delivered` | no | false on every insert; the fan-out job flips it. A CDC-only deployment ignores it |

If you stream this table with the Debezium transforms from Ekbatan for Java, these are the
columns they read, and they line up with the Java framework's `events` table. A Java service and
a Python service never share one table, though. Each keeps its own, and on MySQL and MariaDB,
where `eventlog` belongs to the whole server, that means a [schema name](#naming-the-schema)
each. What differs is on
[Running beside a Java service](../../beside-java.md#the-events-table).

## Sentinel rows

An action that emits no events still writes **one row**, called a sentinel row, with
`model_id`, `model_type`, `event_type` and `payload` all null. The action happened, and that is a
fact worth keeping.

A consumer skips them with `event_type IS NULL`. The Debezium transforms already do.

## Two things about this table specifically

**`action_params` is not null, deliberately.** Every row carries the full input of the unit of
work that produced it, so one row is a complete audit record without a join.

**`delivered` is the only mutable column, and it belongs to the consumer.** A producer that flips
it loses the event for every consumer that had not yet read it.

## Ordering

`event_date` is the only ordering key; there is no sequence-number column. With a real clock
that is fine. With a **frozen** clock, as in tests, every row of a run has the same time, and the
order falls back to a random uuid. So in tests, assert on `action_name` or `action_id`, not on a
row's position.

## Dialect types

The columns, their order and nullability are the same on every database. Where the types differ:

| | PostgreSQL | MySQL and MariaDB |
| --- | --- | --- |
| `id`, `action_id` | `UUID` | `CHAR(36)`, the hyphenated text |
| `action_params`, `payload` | `JSONB` | `LONGTEXT` in `utf8mb4` with a `JSON_VALID` check - [why](#why-the-json-columns-are-text-on-mysql) |
| the three times | `TIMESTAMP WITHOUT TIME ZONE` | `DATETIME(6)` |

### MariaDB's native UUID type

MariaDB 10.7 and later have a native 16-byte `UUID` type. SQLAlchemy does not emit it, so the
table here says `CHAR(36)`: 36 bytes a value instead of 16. That matters at outbox scale and
nowhere else. A table created with the native type works too: a uuid written to it reads back the
same, and `CAST(id AS CHAR)` gives the usual hyphenated text. So if your migration says `UUID`,
nothing in your service changes.

## Indexes

`outbox_table()` declares no indexes. Your migration creates them, because the right ones depend
on the database: one declaration cannot be a partial index on PostgreSQL and a composite one on
MySQL. The examples create two: one on `action_id`, to find every row of one action, and the
undelivered index below.

### The undelivered index, and what it costs

The fan-out job and a polling consumer look for rows not yet delivered. On PostgreSQL that index
is **partial** - it holds only the rows still waiting:

```sql
CREATE INDEX ix_events_undelivered ON eventlog.events (event_type, event_date)
    WHERE delivered = FALSE;
```

MySQL and MariaDB have no partial indexes, so their migrations use a composite one, with the flag
as its first column:

```sql
CREATE INDEX ix_events_undelivered ON eventlog.events (delivered, event_type, event_date);
```

The difference in size is large. Measured on PostgreSQL 17, with 500,000 rows and a 1% backlog -
an outbox that CDC is keeping up with:

| index | size |
| --- | --- |
| `(delivered, event_type, event_date)` - the composite form | **3,528 kB** |
| `(event_type, event_date) WHERE delivered = FALSE` - the partial form | **56 kB** |

Sixty-three times smaller, because the composite holds every row ever written and the partial one
only the backlog. Every insert pays to keep the index up to date, on the hot path.

**The index is yours, not the framework's.** `ekbatan.schema` declares the table's *shape* - the
columns a CDC connector reads - and nothing about its physical design. So write the index in your
migration, the way every example here does.

## Nothing deletes old rows

The table grows with every action: nothing in Ekbatan deletes a row, delivered or not. Removing
delivered rows you no longer need is up to you.

## See also

- [The outbox](../../concepts/outbox.md) - why this table exists
- [`event_notifications`](event-notifications.md) - what fan-out produces from these rows
- [Framework tables](../tables.md) - the map
