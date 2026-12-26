# Framework tables

The tables the framework itself reads and writes: which ones you need, where they live, and how
they get into your database.

An application has two kinds of table:

- **yours** - `wallets`, `orders`, `notifications`;
- **the framework's** - written by the framework or one of its runtime helpers.

This page is the map of the framework's tables. Each one also has a page of its own, with the
full DDL for each database, column by column.

| table | needed when | written by | built by |
| --- | --- | --- | --- |
| [`events`](tables/events.md) | you use the default outbox persister, which is the normal setup | the executor, inside the action's transaction | `outbox_table()` |
| [`event_notifications`](tables/event-notifications.md) | optional - only with the in-process event handler | the fan-out job creates rows, the dispatch job updates them | `notifications_table()` |
| [`scheduled_tasks`](tables/scheduled-tasks.md) | optional - only with distributed jobs, or anything built on them | db-scheduler | `scheduled_tasks_table()` |

The in-process event handler is built on distributed jobs - fan-out and dispatch *are* jobs - so
using it means all three tables.

## Do I need each table?

| what you are doing | `events` | `event_notifications` | `scheduled_tasks` |
| --- | :---: | :---: | :---: |
| action persistence only | yes | no | no |
| Debezium or CDC reading committed events | yes | no | no |
| in-process fan-out and handling | yes | yes | yes |
| distributed jobs only | no | no | yes |
| a custom `EventPersister` that writes somewhere else | up to you | no, unless you also handle in-process | only if you use distributed jobs |

The last row surprises people. The `events` table belongs to the default persister, not to the
framework. Write your own persister and the table is yours to shape: a different retention, a
partitioned table, an extra column your consumers need. What you cannot change is *when* the
events are written - inside the action's transaction - because that is what makes the rows and
their events commit together.

## Table pages

- [`events`](tables/events.md) — the committed action and event rows the default
  persister writes. Every deployment has this one
- [`event_notifications`](tables/event-notifications.md) — one row per (event, handler),
  holding what the in-process pipeline has delivered and what it has not
- [`scheduled_tasks`](tables/scheduled-tasks.md) — the scheduler's own table, used by
  distributed jobs and, through them, by the in-process handlers

## Getting them into your database

They are SQLAlchemy `Table` objects, not DDL you copy. Build them into your own metadata:

```python
from sqlalchemy import MetaData
from ekbatan.schema import notifications_table, outbox_table, scheduled_tasks_table

metadata = MetaData()
EVENTS = outbox_table(metadata)
EVENT_NOTIFICATIONS = notifications_table(metadata)
SCHEDULED_TASKS = scheduled_tasks_table(metadata)
```

**The two event tables have fixed names, in `eventlog` unless you name another schema.** You
never pass them to the framework: the executor's default event writer, the fan-out job and the
dispatch job name them themselves, in the schema the layout names with `eventlog-schema` - see
[Naming the schema](tables/events.md#naming-the-schema). `outbox_table()` and
`notifications_table()` describe exactly those tables; give them the same name with `schema=`
when you set one. By default:

| database | the two event tables |
| --- | --- |
| PostgreSQL | `eventlog.events`, `eventlog.event_notifications` - a schema of their own, in each database |
| MySQL, MariaDB | `eventlog.events`, `eventlog.event_notifications` - a database of their own, shared by the server |
| SQLite | `events`, `event_notifications` - in the file |

On MySQL and MariaDB a schema *is* a database, so `eventlog` is a database of its own, beside
yours. Your first migration creates it with `CREATE DATABASE IF NOT EXISTS eventlog;`, and the
login needs the right to create it and to use it. It is shared by every database on the server,
so a separate application database is not enough: **give every application on a server its own
name**, such as `wallet_eventlog`. Shards of one application share its name; a shard on a server
of its own has its own copy.

SQLite has no schemas, and the `eventlog-schema` setting has no effect there. Every data
source maps `eventlog` onto the database file, and so
does a connection you open from its `sqlalchemy_engine`. An engine you build yourself with
SQLAlchemy needs the same mapping before you read these tables through it:

```python
from sqlalchemy import create_engine
from ekbatan.schema import eventlog_translation

engine = create_engine(url, execution_options={"schema_translate_map": eventlog_translation("sqlite")})
```

In practice you rarely write these tables by hand. `migrate()` creates them from your migration
files, and `schemagen` emits them alongside your own tables - see [Migrations](migrations.md)
and [schemagen](schemagen.md). If you use `create_all` instead, it makes `eventlog`
before the two tables: the schema on PostgreSQL, the database on MySQL and MariaDB.

In a sharded application every shard gets its own copy of all three tables. The exception is
MySQL and MariaDB, where shards on one server share its `eventlog`, or the name you set.
`migrate()` applies the same migration files to each shard.

If an existing database keeps the two event tables somewhere else, move them in your next
migration, as below.

### Tables already in PostgreSQL's default schema

A PostgreSQL database that has the two event tables in its default schema moves them into
`eventlog`. Rows, keys and indexes go with each table:

```sql
CREATE SCHEMA IF NOT EXISTS eventlog;
ALTER TABLE events SET SCHEMA eventlog;
ALTER TABLE event_notifications SET SCHEMA eventlog;
```

### Tables already in your own database on MySQL and MariaDB

A MySQL or MariaDB database that has the two event tables beside its own moves them into
`eventlog`. Rows and indexes go with each table:

```sql
CREATE DATABASE IF NOT EXISTS eventlog;
RENAME TABLE events TO eventlog.events, event_notifications TO eventlog.event_notifications;
```

Nothing to move on SQLite.

To move them from `eventlog` to a name of your own, see
[Moving an existing log to a new name](tables/events.md#moving-an-existing-log-to-a-new-name).

## See also

- [The outbox](../concepts/outbox.md) - why `events` exists
- [Migrations](migrations.md) - how they get created
- [Multiple dialects](multi-database.md) - where the dialects disagree
