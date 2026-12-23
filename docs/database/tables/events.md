# `events`

The outbox table. Domain rows and their event rows commit in the same transaction, so this table
is the reliable record that in-process handlers, CDC connectors such as Debezium, and broker
publishers read *after* the commit.

**Needed when:** you use the default persister, which is the normal setup.
**Written by:** the executor, inside the action's transaction.
**Built by:** `ekbatan.schema.outbox_table(metadata)`.
**Where:** `eventlog.events`. On PostgreSQL `eventlog` is a schema in each database; on MySQL and
MariaDB it is a database of its own, one per server; on SQLite the table is plain `events`, in
the file. The place is fixed, because the framework names the table itself - see
[Framework tables](../tables.md).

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
where `eventlog` belongs to the whole server, that means a server each. What differs is on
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

## See also

- [The outbox](../../concepts/outbox.md) - why this table exists
- [`event_notifications`](event-notifications.md) - what fan-out produces from these rows
- [Framework tables](../tables.md) - the map
