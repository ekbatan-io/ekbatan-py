# Upgrading

What to do when you move an existing service to a newer version of the framework. A new service
needs none of this: start from [Getting started](getting-started.md).

Each section names the version you are coming from. Go through every section from yours onward.

## From 0.3.x

### Handler calls have a time limit

There was no limit before: a stuck handler silently stopped all local event handling. Now a
handler that normally takes more than a minute is cut off and retried. Give it a longer
`timeout()`, raise `handling_handler_timeout`, or switch the limit off.

See [Handler time limit](events/local-event-handler.md#handler-time-limit).

### MySQL: the event tables' JSON columns become text

On MySQL, 0.3.x made the two event tables' `action_params` and `payload` with MySQL's `JSON`
type. Move them to text with this, as a migration of its own. It leaves both tables the same as
new ones:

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

Why the columns are text: [`events`](database/tables/events.md#why-the-json-columns-are-text-on-mysql).

## From before 0.1.0

### The event tables move into `eventlog`

Since the first release the two event tables live in `eventlog`: a schema on PostgreSQL, a
database of its own on MySQL and MariaDB. A database made before that keeps them somewhere else;
move them in your next migration. Nothing to move on SQLite.

A PostgreSQL database that has the two event tables in its default schema moves them into
`eventlog`. Rows, keys and indexes go with each table:

```sql
CREATE SCHEMA IF NOT EXISTS eventlog;
ALTER TABLE events SET SCHEMA eventlog;
ALTER TABLE event_notifications SET SCHEMA eventlog;
```

A MySQL or MariaDB database that has the two event tables beside its own moves them into
`eventlog`. Rows and indexes go with each table:

```sql
CREATE DATABASE IF NOT EXISTS eventlog;
RENAME TABLE events TO eventlog.events, event_notifications TO eventlog.event_notifications;
```

## See also

- [Framework tables](database/tables.md) - where each table lives
- [Migrations](database/migrations.md) - how to add the migration that does the move
