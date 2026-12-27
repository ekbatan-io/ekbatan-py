# `scheduled_tasks`

The table distributed jobs run on. Optional: needed only if you use distributed jobs - or the
in-process event handler, whose fan-out and dispatch *are* jobs too.

**Needed when:** you use distributed jobs, or the in-process event handler.
**Written by:** db-scheduler.
**Built by:** `ekbatan.schema.scheduled_tasks_table(metadata, name="scheduled_tasks", schema=None)`.
**Where:** used without a schema, unless `ekbatan.jobs.schema` names one; see
[Services sharing one database](#services-sharing-one-database).

This table is **owned by [db-scheduler](https://github.com/kagkarlsson/db-scheduler)**, the
scheduling library the jobs run on, not by this framework. The job registry is a thin layer over
db-scheduler and does not wrap the table in a model. The schema here is db-scheduler's own,
unchanged.

The scheduler comes with `ekbatan` as a dependency: `ekbatan-py-db-scheduler`, a Python version
of db-scheduler, published by this project, released together with `ekbatan` and pinned to the
matching version.

## DDL

### PostgreSQL

```sql
CREATE TABLE scheduled_tasks (
    task_name            VARCHAR(100) NOT NULL,
    task_instance        VARCHAR(100) NOT NULL,
    task_data            BYTEA,
    execution_time       TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    picked               BOOLEAN      NOT NULL,
    picked_by            VARCHAR(50),
    last_success         TIMESTAMP WITHOUT TIME ZONE,
    last_failure         TIMESTAMP WITHOUT TIME ZONE,
    consecutive_failures INTEGER,
    last_heartbeat       TIMESTAMP WITHOUT TIME ZONE,
    version              BIGINT       NOT NULL,
    priority             SMALLINT,
    PRIMARY KEY (task_name, task_instance)
);

CREATE INDEX scheduled_tasks_execution_time_idx ON scheduled_tasks (execution_time);
CREATE INDEX scheduled_tasks_last_heartbeat_idx ON scheduled_tasks (last_heartbeat);
CREATE INDEX scheduled_tasks_priority_execution_time_idx
    ON scheduled_tasks (priority, execution_time);
```

### MySQL and MariaDB

The same table, with `BLOB` for `BYTEA` and `DATETIME(6)` for the timestamps:

```sql
CREATE TABLE scheduled_tasks (
    task_name            VARCHAR(100) NOT NULL,
    task_instance        VARCHAR(100) NOT NULL,
    task_data            BLOB,
    execution_time       DATETIME(6)  NOT NULL,
    picked               BOOL         NOT NULL,
    picked_by            VARCHAR(50),
    last_success         DATETIME(6),
    last_failure         DATETIME(6),
    consecutive_failures INTEGER,
    last_heartbeat       DATETIME(6),
    version              BIGINT       NOT NULL,
    priority             SMALLINT,
    PRIMARY KEY (task_name, task_instance)
);

CREATE INDEX scheduled_tasks_execution_time_idx ON scheduled_tasks (execution_time);
CREATE INDEX scheduled_tasks_last_heartbeat_idx ON scheduled_tasks (last_heartbeat);
CREATE INDEX scheduled_tasks_priority_execution_time_idx
    ON scheduled_tasks (priority, execution_time);
```

`DATETIME(6)` is the thing to get right here: the scheduler compares `execution_time` and
`last_heartbeat` against times that are not whole seconds, and a bare `DATETIME` cuts them to
whole seconds.

The three indexes are the same on every database; [Indexes](#indexes) says what the priority one
is for.

## Services sharing one database

By default the table is used without a schema, so it is whichever `scheduled_tasks` the jobs
pool's connection finds: on PostgreSQL the one in `public` (the connection's search path), on
MySQL and MariaDB the one in the database the URL names. One service per database needs nothing
more.

Several services that share one database need a table each. Set `schema` when:

- several services share one PostgreSQL database, each in a schema of its own;
- several services share one MySQL or MariaDB database.

In one shared table, each service's scheduler meets the other services' rows, and three things go
wrong:

- Ekbatan's two event jobs, `ekbatan-event-fanout` and `ekbatan-event-handling`, have the same
  names in every service, so all the services share one row of each. The service that starts
  first runs them, and the other services' events are never handed to their handlers.
- A scheduler that meets a row of a job it doesn't know deletes it after 14 days, so each service
  deletes the other services' jobs.
- Every service's jobs are mixed in one table.

Name the schema in the config file:

```yaml
ekbatan:
  jobs:
    schema: orders_jobs
```

and give the registry the jobs settings, as for the other jobs settings:

```python
from ekbatan.config_files import load_ekbatan_config
from ekbatan.distributedjobs import job_registry

ekbatan = load_ekbatan_config("ekbatan.yaml")
jobs = job_registry().with_config(ekbatan.jobs).data_source(jobs_data_source)
```

Or set it in code, on the registry's builder or on `JobsConfig`:

```python
from ekbatan.distributedjobs import JobsConfig, job_registry

jobs = job_registry().schema("orders_jobs").data_source(jobs_data_source)
config = JobsConfig.builder().schema("orders_jobs").build()
```

Whichever the builder is given last wins, as for the other jobs settings. Every job of the service
then uses `orders_jobs.scheduled_tasks`, the event jobs included.

- The name is 1 to 63 lowercase letters, digits or underscores, not starting with a digit.
  Anything else stops startup:
  `schema must be 1 to 63 lowercase letters, digits or underscores, not starting with a digit; got 'Orders'`.
  From a config file, the message starts with the file and the key, `ekbatan.jobs.schema`.
- Ekbatan creates nothing. Your own migration creates the schema and the table
  ([below](#creating-it-in-your-migrations)).
- Left out, nothing changes: the table is used without a schema, as above.
- On SQLite the setting has no effect: the table is plain `scheduled_tasks` in the file.
- [schemagen](../schemagen.md) builds the table in the schema when the schema is listed in its
  `schemas` setting.

### Creating it in your migrations

On PostgreSQL:

```sql
CREATE SCHEMA IF NOT EXISTS orders_jobs;

CREATE TABLE orders_jobs.scheduled_tasks (
    -- the columns above
);

CREATE INDEX scheduled_tasks_execution_time_idx ON orders_jobs.scheduled_tasks (execution_time);
CREATE INDEX scheduled_tasks_last_heartbeat_idx ON orders_jobs.scheduled_tasks (last_heartbeat);
CREATE INDEX scheduled_tasks_priority_execution_time_idx
    ON orders_jobs.scheduled_tasks (priority, execution_time);
```

On MySQL and MariaDB the schema is a database: the migration starts with
`CREATE DATABASE IF NOT EXISTS orders_jobs;`, and a login other than root needs
`GRANT ALL PRIVILEGES ON orders_jobs.* TO 'orders'@'%';`. The table and its indexes are the same
as above, with `orders_jobs.` in front of the table's name.

`emit_ddl` writes the table and its indexes for a table declared in the schema; the
`CREATE SCHEMA` or `CREATE DATABASE` line is yours to add:

```python
from sqlalchemy import MetaData

from ekbatan.migrations import emit_ddl
from ekbatan.schema import scheduled_tasks_table

metadata = MetaData()
scheduled_tasks_table(metadata, schema="orders_jobs")
print(emit_ddl(metadata, "postgresql"))  # CREATE TABLE orders_jobs.scheduled_tasks (...
```

### Moving an existing table

If the service already runs its jobs on a shared `scheduled_tasks`, it moves to a table of its own
in a new migration, shipped together with the setting.

- **Other services still use the old table:** create the new one, as above, and leave the old one
  to them. The new table can start empty: the registry writes each recurring job's row when it
  starts. One-time executions still waiting in the old table are not moved; copy them across first
  if you need them.
- **No other service uses it:** stop every running copy of the service, then move the table. On
  PostgreSQL:

  ```sql
  CREATE SCHEMA IF NOT EXISTS orders_jobs;
  ALTER TABLE scheduled_tasks SET SCHEMA orders_jobs;
  ```

  On MySQL and MariaDB:

  ```sql
  CREATE DATABASE IF NOT EXISTS orders_jobs;
  RENAME TABLE scheduled_tasks TO orders_jobs.scheduled_tasks;
  ```

  Rows and indexes move with the table, and the registry carries on from the rows it finds there.

## Columns

| column | null | meaning |
| --- | :---: | --- |
| `task_name` | no | which job |
| `task_instance` | no | which instance of it. For a recurring job there is exactly one, named `recurring` |
| `task_data` | yes | the serialised payload, for a job that carries one |
| `execution_time` | no | when it is next due |
| `picked` | no | whether some instance has claimed it |
| `picked_by` | yes | which one |
| `last_success`, `last_failure` | yes | the last outcomes |
| `consecutive_failures` | yes | how many runs in a row have failed; the backoff is based on it |
| `last_heartbeat` | yes | **the liveness signal.** An execution whose heartbeat stops is declared dead and run again elsewhere |
| `version` | no | optimistic locking, the same idea as everywhere else |
| `priority` | yes | which due execution to take first |

`task_name` plus `task_instance` is the primary key, and that key is all it takes to run each job
on only one instance across the cluster: a recurring job is one row, so only one instance can
hold it.

## The heartbeat is why the jobs pool is separate

`last_heartbeat` is written by a background thread, over and over, for every execution this
instance holds. If that thread cannot get a connection, the heartbeat stops, and the execution is
declared dead and **run again somewhere else** - while it is still running here.

That is why jobs get a pool of their own (see [Wiring](../../wiring.md)), with **at least
`workers + 3` connections**: one for each worker, plus one for each of the scheduler's three
loops - polling for due work, writing heartbeats, and finding dead executions. A job body holding
the last connection starves the heartbeat.
db-scheduler warns at startup when the pool is too small.

## Dialect types

The columns, their order, nullability and the primary key are db-scheduler's, on every database.
The time columns are `TIMESTAMP WITHOUT TIME ZONE` on PostgreSQL and `DATETIME(6)` on MySQL and
MariaDB.

### If the time columns are `timestamptz`

An edge case. The scheduler writes and reads its times exactly as it is given them, as the rest
of the framework does. Its default clock gives the current UTC time with no zone attached - the
right kind for the `TIMESTAMP` columns above. But a table created by some other migration may
declare the PostgreSQL time columns `timestamptz` instead. Those hand back times *with* a zone,
so give the scheduler a clock that has one too:

```python
from datetime import UTC, datetime


class AwareUtcClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


registry = (
    job_registry()
    .data_source(jobs_data_source)
    .with_job(job)
    .customize_scheduler(lambda scheduler: scheduler.clock(AwareUtcClock()))
    .build()
)
```

This is the scheduler's own clock, from db-scheduler, not Ekbatan's `Clock`. That is why its one
method is `now()`, where Ekbatan's `Clock` has `instant()`.

Without it, the scheduler compares its zone-less clock with the zoned times PostgreSQL hands back,
and Python refuses. Tried with a one-second job on a `timestamptz` table: the job still ran, but
every restart logged `TypeError: can't compare offset-naive and offset-aware datetimes` while
matching the recurring job to its row. The scheduler's other comparisons of a stored time with
the clock - purging rows of unknown tasks, for one - fail the same way. With the clock above,
there is no error.

Keep the database session in UTC either way. A **naive** datetime - one with no zone - written
into a `timestamptz` column is read by PostgreSQL in the *session's* time zone. Measured, writing
`2026-09-15 12:00:00`:

| session timezone | naive value lands as | aware value lands as |
| --- | --- | --- |
| `UTC` | `12:00:00 UTC` | `12:00:00 UTC` |
| `America/New_York` | **`16:00:00 UTC`** | `12:00:00 UTC` |

Four hours off, silently, and every execution fires at the wrong time. This is why the framework's
tables use `TIMESTAMP` without a zone everywhere else. If you write to this table yourself, write
the same kind of time the scheduler's clock gives.

## Indexes

### Index names and the priority ordering

Each index name starts with the table's name - `scheduled_tasks_execution_time_idx` and so on -
so the names stay unique when one schema holds two schedulers, each with its own table.

The scheduler takes due executions highest priority first, then oldest first
(`priority DESC, execution_time ASC`). The index is `(priority, execution_time)`, with no
direction: at this table's size the difference could not be measured.

## See also

- [Framework tables](../tables.md) - the map
- [Wiring](../../wiring.md) - the three pools, and why this one is separate
