# Config files

Load Ekbatan's settings - the databases, the namespace, the jobs and the event handler - from a
YAML, TOML, JSON or INI file. You get the same objects you would build in code, with environment
variables filled in, and no error ever shows a value.

There are two loaders:

- `load_sharding_config` reads only the *layout*: the shards and their connection settings. It
  returns a `ShardingConfig`, the same object you would build in code.
- `load_ekbatan_config` reads the whole `ekbatan` section: the layout, plus the namespace, the
  jobs and the local event handler.

A file gets the same checks as code. A url with a login in it, a blank username, or a driver
setting named `password` is refused exactly as it is when you build the config in code.

**Sync**

```python
from ekbatan import DatabaseRegistry
from ekbatan.config_files import load_sharding_config

layout = load_sharding_config("ekbatan.yaml")
registry = DatabaseRegistry.from_config(layout)
```

**Async**

```python
from ekbatan.aio import AsyncDatabaseRegistry
from ekbatan.config_files import load_sharding_config

layout = load_sharding_config("ekbatan.yaml")
registry = AsyncDatabaseRegistry.from_config(layout)    # the same file, the async driver
```

The format comes from the file's extension: `.yaml` or `.yml`, `.toml`, `.json`, or `.ini`. No
library beyond PyYAML is involved: TOML, JSON and INI are read by Python's own `tomllib`, `json` and
`configparser`.

## The layout

The databases sit under `ekbatan.sharding`, as a list of groups of shards. Each shard is a
*member* of a group, with one or more named connection settings.

```yaml
ekbatan:
  sharding:
    default-shard: {group: 0, member: 0}
    groups:
      - group: 0
        name: global
        members:
          - member: 0
            configs:
              primary-config:
                url: postgresql+psycopg://db:5432/wallet
                username: app
                password: ${DB_PASSWORD}
                pool-size: 20
                data-source-properties:
                  sslmode: require
              jobs-config:
                url: postgresql+psycopg://db:5432/wallet
                username: app
                password: ${DB_PASSWORD}
                pool-size: 8
```

- Keys may be kebab-case or camelCase: `default-shard` or `defaultShard`, `primary-config` or
  `primaryConfig`. The keys of one connection's settings (`url`, `pool-size` and the rest) may
  also be snake_case, as they are named in code: `pool_size`.
- `data-source-properties` holds extra settings for the database driver, here PostgreSQL's
  `sslmode`. Its names are the driver's own, and are kept exactly as written.
- `eventlog-schema`, beside `default-shard`, names the schema of the two event tables, `eventlog`
  when left out. On MySQL and MariaDB every application on a server needs its own; see
  [Naming the schema](tables/events.md#naming-the-schema).
- Anything outside `ekbatan.sharding` is left alone, so the file can hold your own settings too.
  A key under it that means nothing is refused, and the error gives its path.

The same layout in TOML, JSON and INI. (INI writes an environment variable differently; see
[Environment variables](#environment-variables).)

```toml
[ekbatan.sharding]
default-shard = { group = 0, member = 0 }

[[ekbatan.sharding.groups]]
group = 0
name = "global"

[[ekbatan.sharding.groups.members]]
member = 0

[ekbatan.sharding.groups.members.configs.primary-config]
url = "postgresql+psycopg://db:5432/wallet"
username = "app"
password = "${DB_PASSWORD}"
pool-size = 20
```

```json
{"ekbatan": {"sharding": {
  "defaultShard": {"group": 0, "member": 0},
  "groups": [{"group": 0, "name": "global", "members": [{"member": 0, "configs": {
    "primaryConfig": {"url": "postgresql+psycopg://db:5432/wallet", "username": "app",
                      "password": "${DB_PASSWORD}", "poolSize": 20}}}]}]}}}
```

```ini
[ekbatan.sharding.default-shard]
group = 0
member = 0

[ekbatan.sharding.groups.0]
group = 0
name = global

[ekbatan.sharding.groups.0.members.0]
member = 0

[ekbatan.sharding.groups.0.members.0.configs.primaryConfig]
url = postgresql+psycopg://db:5432/wallet
username = app
password = %(ENV_DB_PASSWORD)s
pool_size = 20

[ekbatan.sharding.groups.0.members.0.configs.primaryConfig.data-source-properties]
sslmode = require
```

INI has only one level of sections. So nesting is written as a dotted section name, and a list
item as a number: `groups.0`, `groups.1`, counted from 0 with no gaps. Keys keep their case, and
an INI `[DEFAULT]` section is not copied into the other sections.

## The whole `ekbatan` section

`load_ekbatan_config` reads everything under `ekbatan` - the namespace, the shard layout, the jobs
and the local event handler - and returns one `EkbatanConfig`:

**Sync**

```python
from ekbatan.config_files import load_ekbatan_config

ekbatan = load_ekbatan_config("ekbatan.yaml")

registry = DatabaseRegistry.from_config(ekbatan.sharding)
executor_builder = ActionExecutor.builder().namespace(ekbatan.namespace)
jobs_builder = job_registry().with_config(ekbatan.jobs)
handling_builder = (
    EventHandlingJob.builder()
    .config(ekbatan.local_event_handler)
    # The job does not read the switch itself; the wiring does.
    .enabled(ekbatan.local_event_handler.handling.enabled)
)
```

**Async**

```python
from ekbatan.config_files import load_ekbatan_config

ekbatan = load_ekbatan_config("ekbatan.yaml")

registry = AsyncDatabaseRegistry.from_config(ekbatan.sharding)
executor_builder = AsyncActionExecutor.builder().namespace(ekbatan.namespace)
# The jobs, fan-out and dispatch stay sync, over a sync registry from the same layout.
events_registry = DatabaseRegistry.from_config(ekbatan.sharding)
jobs_builder = job_registry().with_config(ekbatan.jobs)
handling_builder = (
    EventHandlingJob.builder()
    .registry(events_registry)
    .config(ekbatan.local_event_handler)
    # The job does not read the switch itself; the wiring does.
    .enabled(ekbatan.local_event_handler.handling.enabled)
)
```

```yaml
ekbatan:
  namespace: example.wallet
  sharding:
    # ... as above
  jobs:
    pollingInterval: PT10S
  local-event-handler:
    handling:
      enabled: true
```

| Key | Becomes | When the file has none |
|---|---|---|
| `namespace` | `ekbatan.namespace` | `default` |
| `sharding` | `ShardingConfig` | refused: it is required |
| `jobs` | `JobsConfig`: `polling-interval`, `heartbeat-interval`, `shutdown-max-wait`, `schema` | framework defaults; no schema: the jobs table is used without one |
| `local-event-handler` | `LocalEventHandlerConfig`: `fanout-poll-delay`, `fanout-batch-size`, `handling-poll-delay`, `handling-batch-size`, `handling-max-backoff-cap`, `handling-retention-window`, `handling-handler-timeout`, `handling-handler-timeout-enabled`, `handling.enabled` | framework defaults; handling off; the handler time limit 1 minute and on |

- **Durations are ISO-8601 text**: `PT10S` (10 seconds), `PT0.5S`, `PT5M` (5 minutes), `P1DT2H`
  (1 day and 2 hours). A bare number or a short form such as `10s` is refused; see
  [Durations](#durations).
- **A key under `ekbatan` that means nothing is refused**, with its path, so a misspelt
  `local-event-handler.handling.enable` fails at startup instead of leaving handling off. Keys
  outside `ekbatan` are left alone, so the file can hold the application's own settings too.
- Every example in `ekbatan-py-examples` reads its settings this way, from an `ekbatan.yaml` beside
  its `app.py`.

### One application per process

A config file holds one `ekbatan` section, for one Ekbatan application: one namespace, one
layout, one set of jobs. Several applications can't be nested in one file, and a process runs
one of them. A second application runs in a process of its own and reads its own file. Modules
that share one database and one namespace are one application, wired once. Nothing checks this;
it is how the parts are meant to fit together.

## Environment variables

Each format uses its own style:

| Format | Placeholder | With a default |
|---|---|---|
| YAML, TOML, JSON | `${DB_PASSWORD}` | `${DB_PORT:-5432}`; `${DB_PASSWORD:-}` for an empty one |
| INI | `%(ENV_DB_PASSWORD)s` - Supervisor's convention | none - INI's syntax has no default |

- **YAML, TOML and JSON use the shell's form**, as Docker Compose reads it. The default is used
  when the variable is not set or is empty, as in the shell. `${DB_PASSWORD}` alone keeps an
  empty value, so an empty password is a valid one.
- **Only these forms.** Spring's `${NAME:default}` is refused, with a message saying to write
  `${NAME:-default}`. So are the shell's other forms (`${NAME-x}`, `${NAME:-?x}`, `${NAME:-+x}`,
  `${NAME:-=x}`) and a name that is not letters, digits and `_`. No message shows the default,
  which may be a password.
- **A default that starts with `-`** keeps it after the `:-`, as in the shell:
  `${PG_OPTIONS:--c statement_timeout=5000}`.
- **A default is plain text.** `${A:-${B}}` does not nest as in Docker Compose: with `A` unset it
  gives the text `${B}`.
- **Each variable is read by its name, as its placeholder is filled in.** The loader never holds
  the whole environment, so nothing it raises or keeps can show another variable's value, a
  password among them. To look variables up in a mapping of your own instead, pass `environ=` to
  either loader, as in `load_ekbatan_config(path, environ=...)`. It is read the same way, one
  name at a time.
- **A variable that is not set, with no default, stops the load**, naming the variable. Nothing
  quietly becomes the empty string.
- **A filled-in value is inserted as it is** and never read again, so a password holding `%`, `$`
  or `$$` works.
- **Escapes.** In INI, `%(name)s` keeps its standard meaning (another key in the same section),
  and `%%` is a literal `%`. In YAML, TOML and JSON, `$$` is one literal `$`: `pa$$word` is
  `pa$word`, and `$${HOST}` is the text `${HOST}`.
- **The other format's style is refused**, with a hint: `${DB_PASSWORD}` in an INI file, or
  `%(ENV_DB_PASSWORD)s` in a YAML one. Otherwise it would be taken as a literal password.

## Types

YAML, TOML and JSON say what kind each value is, and a value of the wrong kind is refused, not
guessed at. `pool-size: "20"` is text, not a number, and `username: 1234` must be quoted.

INI holds only text, so:

- a connection setting's own keys become their declared types: `pool_size = 20` is the number
  20, and `pool_pre_ping = false` is false. `pool_pre_ping = yes` is refused. A duration is
  ISO-8601 text here too: `pool_timeout = PT30S`.
- inside `data-source-properties`, a quoted value is text, while an unquoted number or
  `true`/`false` gets that type: `connect_timeout = 10` is a number, `application_name = "10"` is
  text, and `sslmode = require` is text. Only lowercase `true` and `false` count; `yes` stays
  text.

**Values from environment variables.** A connection setting's own keys turn a filled-in value
into their type, in every format: `pool-size: ${POOL:-10}` gives the number 10, and
`pool-timeout: ${POOL_TIMEOUT:-PT30S}` gives 30 seconds.

Inside `data-source-properties`, a filled-in value follows the same quote rule as above:

- In YAML or INI, written without quotes, a number or `true`/`false` gets its type.
  `connect_timeout: ${CONNECT_TIMEOUT:-10}` and `connect_timeout = %(ENV_CONNECT_TIMEOUT)s` both
  give the number 10, which PyMySQL needs.
- Written in quotes, it stays text: `application_name: "${APP}"` keeps `123` as `"123"`, just as
  `10` and `"10"` differ in YAML itself.
- TOML and JSON allow a placeholder only inside a quoted string, so there a filled-in value is
  always text. When a driver setting must be a number and come from the environment, use YAML or
  INI; otherwise write the number itself.

## Durations

Every Ekbatan duration in the file is an ISO-8601 duration, written the same way in YAML, TOML,
JSON and INI, and in an environment variable:

| Written | Means |
| --- | --- |
| `PT30S` | 30 seconds |
| `PT0.5S` | half a second |
| `PT10M` | 10 minutes |
| `PT1H30M` | an hour and a half |
| `P7D` | 7 days |

That covers a connection's `pool-timeout` and `max-lifetime`, the jobs' `polling-interval`,
`heartbeat-interval` and `shutdown-max-wait`, and the local event handler's delays.

```yaml
primary-config:
  url: postgresql+psycopg://db:5432/wallet
  pool-timeout: PT10S      # wait at most 10 seconds for a connection
  max-lifetime: PT30M      # retire a connection after 30 minutes
  data-source-properties:
    connect_timeout: 5     # the driver's own setting, in its own unit: seconds
```

- **A bare number is refused**, quoted or not: `pool-timeout: 30` and `pool-timeout: "30"` both
  stop the load, naming the key. A number says nothing about its unit. A short form such as `30s`
  is refused too.
- The letters may be lowercase (`pt30s`), and a fraction may follow a comma (`PT0,5S`).
- **`max-lifetime` must be more than zero.** It is handed to SQLAlchemy as `pool_recycle`, which
  reads zero as "open a new connection for every use" and a negative time as "never replace one",
  so both stop the load. For practically no limit, write a long duration, such as `P30D`.
- **Nothing is rounded.** `max-lifetime` is kept in whole seconds, so `PT1.5S` there is refused.
  The jobs' and the event handler's durations are kept to the microsecond, so a finer fraction is
  refused too.
- **Driver settings keep the driver's own unit.** Nothing inside `data-source-properties` is read
  as a duration: `connect_timeout: 5` stays the number 5, which libpq and PyMySQL read as seconds.

In code nothing changes: `DataSourceConfig` takes `pool_timeout` and `max_lifetime` in seconds,
and `JobsConfig` and `LocalEventHandlerConfig` take a `timedelta`.

**Older files.** Up to 0.3.0, `max-lifetime` was called `pool-recycle`. A file that still says
`pool-recycle`, in any spelling, stops at startup, and the message gives the new name in the
spelling the file used: `poolRecycle` becomes `maxLifetime`.

Before 0.3.0, `pool-timeout` and the old `pool-recycle` were a bare number of seconds.
Write the same time as a duration: `30` is `PT30S`, and `1800` is `PT30M`. A file that still holds the
number stops at startup, and the message says what the number meant: "it used to mean seconds:
30 is PT30S".

## Errors

Every error names the key's path, or the variable's name, and never a value. For example:

```
ekbatan.yaml: ekbatan.sharding.groups[0].members[0].configs.primary-config.pool-size: must be a whole number
```

The YAML, INI and JSON readers quote the offending line in their own messages, and that line may
hold a secret. So a broken file is reported by its line and column only.
