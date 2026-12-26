# Sharding

How to lay out your shards, give a model an id that says which shard it lives on, and route
repositories, actions and migrations by it.

This is the reference. Why there are two axes, and when to reach for each, is in
[Concepts → Sharding](../concepts/sharding.md) - read that first.

## Two axes: group + member

A `ShardIdentifier` is a pair of numbers, `(group, member)`. The two answer different questions:

- **Group** is the **policy** axis: boundaries forced on you from outside. Data residency
  ("Mexico data stays in Mexico"), a tenant isolation contract, a separate business domain. Those
  constraints decide how many groups you have, not you. **8 bits, up to 256.**
- **Member** is the **capacity** axis: more databases inside one policy boundary. You add a
  member when one database cannot take the writes. How many is capacity planning. **6 bits, up to
  64 per group.**

```python
from ekbatan.sharding import DEFAULT_SHARD, ShardIdentifier

GLOBAL_SHARD = ShardIdentifier(0, 0)   # prints as "0:0"; DEFAULT_SHARD is this one
MEXICO_SHARD = ShardIdentifier(1, 0)
MEXICO_2 = ShardIdentifier(1, 1)       # a second database inside the same policy boundary
```

That is 16,384 possible shards. The numbers travel **inside each id**, not in a lookup table -
see [Self-describing IDs](#self-describing-ids-shardedid).

The members of one group are expected to sit close together: same region, same VPC, same
availability zone. Names like `global-eu-1` and `global-eu-2` follow that. Nothing checks it - the
framework does not look inside a url - but the design assumes it. A read that visits every shard
is slower when the shards are far apart.

An id that names a shard this deployment does not have goes to the default shard, and **a warning
says so** - see [Unregistered shards](#unregistered-shards-fall-back-to-default-and-say-so) below.
Set `UnknownShardPolicy.FAIL` to make it an error instead.

## Declarative configuration

The layout has two levels: **groups**, each holding **members**. Each member is one shard, with
its database connections listed by name.

```python
from ekbatan import (
    DatabaseRegistry,
    DataSourceConfig,
    ShardGroupConfig,
    ShardingConfig,
    ShardMemberConfig,
)

layout = ShardingConfig(
    default_shard=GLOBAL_SHARD,
    groups=(
        ShardGroupConfig(group=0, name="global", members=(
            ShardMemberConfig(member=0, name="global-eu-1", configs={
                "primaryConfig":   DataSourceConfig(url=global_url, pool_size=20),
                "secondaryConfig": DataSourceConfig(url=global_replica_url),
                "lockConfig":      DataSourceConfig(url=global_url, pool_size=50),
            }),
        )),
        ShardGroupConfig(group=1, name="mexico", members=(
            ShardMemberConfig(member=0, name="mexico-1", configs={
                "primaryConfig": DataSourceConfig(url=mexico_url),
            }),
        )),
    ),
)
registry = DatabaseRegistry.from_config(layout)
# async mode: the same layout, AsyncDatabaseRegistry.from_config(layout) from ekbatan.aio
```

The same layout can also be read from a YAML, TOML, JSON or INI file: see
[Config files](config-files.md).

A member's `(group, member)` pair is its `ShardIdentifier`. Its `configs` has two reserved names,
and room for any others you need:

| key | |
| --- | --- |
| `"primaryConfig"` | **required.** The pool for writes, and for reads inside a transaction |
| `"secondaryConfig"` | optional. A read replica, for reads outside a transaction. Leave it out and those reads go to the primary |
| anything else | yours - `"jobsConfig"`, `"lockConfig"`, `"analyticsConfig"`. The registry builds pools only for the two above. Read yours back with `member.config_for(name)`, and build it with `DataSource.from_config(...)` |

Spell the two reserved names exactly as shown. A group needs a `name`. A member's `name` is
optional; it labels the member's spans and log lines.

The layout also names the schema of the two event tables, `eventlog_schema`: one name for every
shard, `eventlog` when left out - see [Naming the schema](tables/events.md#naming-the-schema).

`DataSourceConfig` is one connection pool:

| | default | |
| --- | --- | --- |
| `url` | - | a SQLAlchemy url; the dialect is read from it. No login in it |
| `username` | None | the user to log in as; never blank |
| `password` | None | the login password; the empty string is valid |
| `pool_size` | 10 | connections kept |
| `max_overflow` | 0 | connections beyond `pool_size`. Zero is deliberate - see below |
| `pool_timeout` | 30.0 | seconds to wait for a connection while all are in use - not for opening one, see [Opening a connection](#opening-a-connection); in a config file a duration, `PT30S` |
| `max_lifetime` | 1800 | retire a connection after this many seconds, more than zero; handed to SQLAlchemy as `pool_recycle`; in a config file a duration, `PT30M` |
| `pool_pre_ping` | True | check a connection is alive before handing it out |
| `data_source_properties` | `{}` | extra driver settings, handed over as given |
| `echo` | False | log every statement |

**`max_overflow` is 0 by default**, where SQLAlchemy's own default is 10. An overflow connection
is opened when it is needed and closed when it is returned. So a burst beyond `pool_size` silently
becomes a burst of new connections to the database - the expensive part, at exactly the moment you
can least afford it. With a fixed pool, the limit shows up as waiting, where you can see it,
rather than as hidden latency.

A connection is retired by age (`max_lifetime`), not by how long it has been idle. There is no
setting for a minimum number of idle connections.

`max_lifetime` must be more than zero. It is handed to SQLAlchemy as `pool_recycle`, which reads
zero as "open a new connection for every use" and a negative number as "never replace one", so
both are refused. For practically no limit, give a long time: `2592000` seconds is 30 days, `P30D`
in a config file.

Up to 0.3.0 this setting was called `pool_recycle`. The builder's `pool_recycle()` now fails with
a message naming `max_lifetime`, and so does `pool-recycle` in a config file;
`DataSourceConfig(pool_recycle=...)` fails as any unknown keyword does.

### The login

**The login goes in `username` and `password`, never in the url.** A url gets logged and
repeated, so a url that carries a user name or a secret is refused. The error says where each part
goes instead, without repeating the url:

```python
DataSourceConfig(
    url="postgresql+psycopg://db:5432/wallet",
    username="app",
    password=os.environ["DB_PASSWORD"],
)
```

Both are optional. Leave out `username` only when the driver supplies the user, and `password` for
a login that has none. The check also covers a url SQLAlchemy cannot parse, such as two hosts
written `h1:3306,h2:3306`: the framework then reads the url's text itself.

When a url arrives with a login in it, such as a test container's, `split_login(url)` from
`ekbatan.config` takes the login out:

```python
from ekbatan.config import split_login

url, username, password = split_login(container.get_connection_url())
config = DataSourceConfig(url=url, username=username, password=password)
```

### Driver settings

**`data_source_properties` are handed to the driver as given.** A number stays a number, and a
group of settings stays a group:

```python
DataSourceConfig(
    url="mariadb+pymysql://db:3306/wallet",
    username="app",
    password=password,
    data_source_properties={
        "connect_timeout": 10,
        "ssl": {"capath": "/etc/ssl/certs"},
    },
)
```

Three names are refused there, in any letter case: `user`, `password` and PyMySQL's `passwd`.
They would silently win over `username` and `password`. Other secrets that have no field of their
own belong here - a client key's `sslpassword`, PyMySQL's `ssl_key_password`. A setting with no
value (`None`) is refused. The pool and the migrator both connect with the same login and the same
settings.

**The password is never printed**, and neither is any `data_source_properties` value: all of them
are treated as secrets. Printing a `DataSourceConfig`, or anything that holds one - a layout, a
member, a migration result - shows `***` in their place. `log.info(layout)` is safe to write.

### Opening a connection

**How long opening a connection may take is the driver's own setting, written in
`data_source_properties`.** Ekbatan has no setting of its own for it, and `pool_timeout` does not
cover it: `pool_timeout` limits only the wait for a connection that another request is using.
When the pool opens a new connection, the request waits for as long as the driver does. So does
the migrator, which connects with the same settings.

The limit matters when a server accepts the connection and then never answers - a stuck or
overloaded server, or something in front of it. Here is what each driver does then, measured
against such a server with psycopg 3.3.9, asyncpg 0.32, PyMySQL 1.2.4 and aiomysql 0.3.2:

| driver | connects | the setting that gives up | with nothing set |
| --- | --- | --- | --- |
| psycopg | the sync pool and the migrator on PostgreSQL, and the async pool on a `postgresql+psycopg_async` url | `connect_timeout` | gives up after 130 seconds |
| asyncpg | the async pool on PostgreSQL | `connect_timeout`, which the async pool hands to asyncpg as `timeout` | gives up after 60 seconds |
| PyMySQL | the sync pool and the migrator on MySQL and MariaDB | `read_timeout`, which limits every query too | no limit |
| aiomysql | the async pool on MySQL and MariaDB | none | no limit |

**Set one in production.** On PostgreSQL, one setting serves every pool and the migrator:

```python
DataSourceConfig(
    url="postgresql+psycopg://db:5432/wallet",
    username="app",
    password=password,
    data_source_properties={"connect_timeout": 10},
)
```

It is the driver's setting, so it is written in the driver's unit, seconds: `connect_timeout: 10`
in a config file, not an ISO-8601 duration. On MySQL and MariaDB nothing is as simple: PyMySQL's
only such setting also limits every query, and aiomysql has none - see below.

About 10 seconds is a good start:

- a request that cannot get a connection fails after 10 seconds, instead of waiting for the
  driver's own limit, or for ever;
- a migration at deploy fails after 10 seconds instead of hanging;
- a database that pauses when idle needs more for its first connection after a pause: AWS says
  Aurora Serverless v2 resumes in about 15 seconds.

What each driver does with it:

- **psycopg** counts whole seconds and waits at least two: `connect_timeout: 1` waits 2 seconds,
  and `2.5` waits 2. The limit is per host, so a url with two hosts can take twice as long.
- **asyncpg** gets the same `connect_timeout` from the async pool, as `timeout`, with fractions
  kept: `2.5` waits 2.5 seconds. Write `connect_timeout`, not `timeout`: psycopg refuses `timeout`
  as an invalid connection option, so only `connect_timeout` also serves the sync pool and the
  migrator. Setting both is refused. Write it in `data_source_properties`, not in the url: the
  async pool translates only `data_source_properties`, and asyncpg refuses `connect_timeout` in a
  url.
- **PyMySQL**'s `connect_timeout` (10 seconds unless set) covers only reaching the server. Once the
  server has accepted the connection, only `read_timeout` makes PyMySQL give up, and it limits
  every read of every query as well: with `read_timeout: 2`, `SELECT SLEEP(3)` fails, and so does
  a migration statement that runs for 3 seconds. Set it above the slowest statement the service
  and its migrations run, or leave it out and accept the wait.
- **aiomysql** has no setting that gives up on a server that has accepted the connection and never
  answers. Its `connect_timeout` covers only reaching the server, and it has no `read_timeout`. On
  MySQL and MariaDB, a request on the async pool waits until the server answers or closes the
  connection.

## Sharded models

A model that takes part in sharding declares its id type as `ShardedId` instead of `Id`:

```python
@dataclass(frozen=True, kw_only=True)
class Wallet(Model[ShardedId["Wallet"], WalletState, WalletBuilder]):
    owner_id: UUID
    currency: str
    balance: Decimal

    @staticmethod
    def create_wallet(
        shard: ShardIdentifier,
        owner_id: UUID,
        currency: str,
        initial_balance: Decimal,
        created_date: Instant,
    ) -> WalletBuilder:
        wallet_id = ShardedId[Wallet].generate(shard)       # the shard bits go into the UUID here
        return (
            WalletBuilder()
            .id(wallet_id)
            .state(WalletState.OPENED)
            .owner_id(owner_id)
            .currency(currency)
            .balance(initial_balance)
            .created_date(created_date)
            .with_initial_version()
            .with_event(WalletCreatedEvent(model_id=str(wallet_id), owner_id=owner_id,
                                          currency=currency, initial_balance=initial_balance))
        )
```

**That is all the model has to do.** One id type, and one argument at the single point where a row
is created. Nothing else on the model mentions a shard, because after `generate(shard)` the id
carries it. The row stays on that database for its whole life, and `ShardedId[Wallet].generate`
is the only place that decision is made.

No field holds the shard, on purpose. A column would be a second copy of what the primary key
already says, free to disagree with it after a bad backfill. Reading the shard out of the id
cannot drift.

The framework's own tables need no change at all. Each shard has its own `events` and
`event_notifications`, and an event is written to the same database as the row it describes. So
the outbox is sharded without any setting.

## Self-describing IDs: `ShardedId`

The shard is packed into the random part of a UUIDv7 (the `rand_b` bits, in the standard's
terms):

```
┌────────────────────────────────────────────────────────────────┐
│ MSB: [48-bit timestamp][4-bit version=7][12-bit rand_a]         │
│ LSB: [2-bit variant][8-bit GROUP][6-bit MEMBER][48-bit rand]    │
└────────────────────────────────────────────────────────────────┘
```

Ekbatan for Java packs the shard into the same bits, so a Java service can read the shard out of
an id in this service's events - see [Running beside a Java service](../beside-java.md#ids).

Making one, and reading it back:

```python
wallet_id = ShardedId[Wallet].generate(MEXICO_SHARD)      # on that shard for the row's whole life
wallet_id.shard                            # -> ShardIdentifier(1, 0)
wallet_id.minted_at                        # -> datetime, from the v7 timestamp
```

`ShardedId[Wallet].random()` makes one on the default shard. The timestamp is in the high bits,
so ids sort by the time they were made. That keeps a primary-key index from fragmenting the way
random (v4) uuids do.

**An edge case in sorting.** Comparing two ids in Python (`<`, `sorted`) reads each half of the
uuid as a signed number. Version 7 ids still sort by time. But a random `Id[...]` whose first
digit is `8`-`f` sorts before one starting `0`-`7`, while the database's own order is unsigned.
This is the order a Java service gives the same ids, so the two agree.

## Sharded repositories

Opt a repository in by passing a `ShardingStrategy` to `super().__init__`. The bundled
`EmbeddedBitsShardingStrategy` reads the shard from the bits inside the id:

**Sync**

```python
class WalletRepository(ModelRepository[Wallet, WalletsRecord, UUID]):
    def __init__(self, registry: DatabaseRegistry) -> None:
        super().__init__(
            Wallet, WALLETS, registry, sharding=EmbeddedBitsShardingStrategy()
        )
```

**Async**

```python
class WalletRepository(AsyncModelRepository[Wallet, WalletsRecord, UUID]):
    def __init__(self, registry: AsyncDatabaseRegistry) -> None:
        super().__init__(
            Wallet, WALLETS, registry, sharding=EmbeddedBitsShardingStrategy()
        )
```

That one keyword is the whole difference from an unsharded repository. `to_record` and
`from_record` stay the same, because the id type already carries the shard.

What it changes about the inherited reads and writes:

| | routes by |
| --- | --- |
| `get_by_id`, `find_by_id`, `find_all_by_ids`, `exists_by_id`, `update`, `delete` | the shard packed into the id |
| `add` | the shard packed into the id the model was created with |
| `find_all`, `find_all_where`, `find_one_where`, `exists_where`, `count`, `count_where` | **every shard** — a predicate says nothing about placement |
| anything passed `shard=` | that shard, and only that one |

A read across every shard visits them in shard order. `find_one_where` and `exists_where` stop at
the first shard that has a match, so the shards after it are never asked. If a shard fails, the
whole read fails, with that shard's own error and a note naming it:
`ekbatan: reading shard 1:0 (mexico) failed, so the whole read failed`. There are no partial
results.

`find_all_by_ids(ids)` deserves a mention: it **groups the ids by shard and queries each shard
once**, not once per id. Duplicates are dropped first. An empty input returns an empty list
without touching a database - never `IN ()`, and never an accidental read of the whole table.

### Shard-aware accessors for custom queries

When no inherited method answers your question, write the query yourself with these accessors.
They take the same routing information the inherited methods use, so a hand-written query lands
on the right database without you working out which one that is. A key is what the id column
holds - for a `ShardedId`, its `.value`:

**Sync**

```python
def find_all_by_owner_beside(self, wallet_id: ShardedId[Wallet], owner_id: UUID) -> list[Wallet]:
    with self.readonly_db(key=wallet_id.value) as conn:    # that wallet's shard
        return conn.rows(
            select(WALLETS).where(WALLETS.c.owner_id == owner_id)
        ).fetch(self.from_record)
```

**Async**

```python
async def find_all_by_owner_beside(
    self, wallet_id: ShardedId[Wallet], owner_id: UUID
) -> list[Wallet]:
    async with self.readonly_db(key=wallet_id.value) as conn:   # that wallet's shard
        found = await conn.rows(select(WALLETS).where(WALLETS.c.owner_id == owner_id))
        return found.fetch(self.from_record)
```

| accessor | connection |
|---|---|
| `db(key=…)` / `db(model=…)` / `db(shard=…)` | the writer for that shard, outside any transaction |
| `readonly_db(key=…)` / `readonly_db(shard=…)` | the **replica**, for a read that can be a little behind - the primary where no replica is configured |
| `tx_db(key=…)` | the transaction already open on that shard, or `None` |
| `tx_db_else_db(key=…)` | that transaction, or no transaction at all |
| `dbs()` / `readonly_dbs()` | **every** shard's, one at a time, as `(shard, conn)` pairs |

The routing arguments - `key=`, `model=` and `shard=` - are **keyword-only**, so a call always
says what it routes by. Pass one. Passing more than one is not an error: `shard=` wins, then
`model=`, then `key=`. Passing none routes to the default shard.

Which accessor you call is the decision, and you make it explicitly. Nothing joins a transaction
behind your back: `db()` works outside any transaction, and `tx_db_else_db()` joins the open one.
See [Repositories](repositories.md).

An **unsharded** repository's `dbs()` visits only the default shard, even when the registry holds
several. A repository that did not opt in to sharding should not quietly start reading every
shard.

### Reaching a specific shard

You rarely need these: a repository routes for you. They are for an admin script, a
reconciliation job, or a test that checks where a row landed:

```python
registry.manager(MEXICO_SHARD)           # the transaction manager for one shard
registry.default                         # the default shard's
registry.effective_shard(MEXICO_SHARD)   # the shard actually used: the default, if this one is not configured
registry.shards                          # every configured identifier
```

An `AsyncDatabaseRegistry` answers the same four. To ask where an id lives, ask its repository:
`wallet_repository.shard_for(wallet_id.value)`.

## Custom sharding strategies

The bundled strategy reads the shard from the id. Write your own when that is not enough. Two
cases justify it:

- **Moving live data between shards.** The shard bits stay in an id for the row's whole life, so
  moving a row would make its id wrong.
- **Placement by a key the id does not carry**, decided after the row was created.

A strategy answers one question - which shard does this row, or this id, live on - and says
whether it can answer from an id alone:

```python
class ShardingStrategy(Protocol):
    @property
    def uses_shard_aware_id(self) -> bool: ...

    def shard_for_id(self, key: object) -> ShardIdentifier | None: ...

    def shard_for(self, persistable: object) -> ShardIdentifier | None: ...
```

`shard_for_id` and `shard_for` return `None` to mean *use the default shard*, rather than guess.

Both cases pay the same price: the id stops saying where its row is. A read that starts from an id
needs a lookup before it can route - a round trip on every such read. That is why the
embedded-bits strategy is the default, though it is the less flexible one.

A strategy whose `uses_shard_aware_id` is `False` is fine in itself: rows still route through its
`shard_for`. But the first call that has only an id to go on - `get_by_id`, for one - raises
`UnsupportedError`. The error names the strategy and tells you to override `shard_for()` on the
repository, which is where your lookup goes. It is refused rather than guessed at, because a guess
means reading the right id from the wrong database and finding nothing.

## Unregistered shards fall back to default, and say so

An id naming a shard this deployment has not configured **lands on the default shard**. That is
what lets a staging database with one shard read ids made where there are four.

A mistyped shard identifier does exactly the same thing, and that one writes to the wrong
database. Nothing at the call site can tell the two apart, so the framework does not try. **What
it does instead is say it happened:**

```
WARNING  io.ekbatan.core.shard.DatabaseRegistry  Shard ShardIdentifier(9, 9) is not registered, routing to default ShardIdentifier(0, 0) [registered=[ShardIdentifier(0, 0), ShardIdentifier(1, 0)]]
```

A silent fallback is what would make a typo expensive: the write succeeds, the row is in the wrong
database, and nothing shows until somebody counts.

A deployment that holds the **whole** layout can go further. There an unregistered shard can only
be a bug, so make it an error:

```python
from ekbatan import UnknownShardPolicy

ShardingConfig(
    default_shard=GLOBAL_SHARD,
    groups=(...),
    unknown_shard_policy=UnknownShardPolicy.FAIL,   # omitted -> USE_DEFAULT_SHARD: fall back, and warn
)
```

```
ValidationError: shard 9:9 is not registered and unknown_shard_policy is FAIL; registered: ['0:0', '1:0']
```

Under `FAIL` this error takes the place of the warning.

In code the policy is the enum, `UnknownShardPolicy.USE_DEFAULT_SHARD` or
`UnknownShardPolicy.FAIL`. A string there is refused with a `TypeError`. In a config file it is a
word, read by `UnknownShardPolicy.from_`. Case and separators do not matter, so `fail`, `FAIL`,
`useDefaultShard`, `use_default_shard` and `USE-DEFAULT-SHARD` all work, and an empty value means
the default.

The policy applies wherever routing happens, so it covers **reads and writes alike**:
`find_by_id(id)` on an unregistered shard raises just as `add(model)` does. Leave it off if your
deployment holds only **part** of the layout. There it would refuse exactly the reads of other
deployments' ids that the fallback exists for.

A strategy that returns `None` is a different case, and warns about nothing. It means no strategy
proposed a shard, which is the ordinary unsharded path.

Running unsharded on purpose is `NoShardingStrategy`: every key maps to the default shard, and its
`dbs()` and `readonly_dbs()` visit only that shard.

## Cross-shard actions

An action whose changes land on more than one shard is refused by default: `CrossShardError`
names the two shards involved. To allow it, say so for that one call:

**Sync**

```python
executor.execute(
    None,
    TransferAction,
    params,
    config=ExecutionConfiguration(allow_cross_shard=True),
)
```

**Async**

```python
await executor.execute(
    None,
    TransferAction,
    params,
    config=ExecutionConfiguration(allow_cross_shard=True),
)
```

With it on, each shard gets its own transaction, and each commits on its own. The action's outbox
row is written to **every** shard involved, under the same id. So a consumer reading any one shard
sees the whole action, and a consumer reading all of them can tell it was one action rather than
several. If one shard fails, only that shard rolls back, and the framework logs an error naming
the shards that stayed committed.

**This is not two-phase commit.** There is no such thing to have across separate databases. Each
shard commits on its own, so a partial commit is not an edge case the framework failed to handle.
It is what the flag means, and the flag exists to make you say you accept it. Shards that already
committed stay committed.

Set it per call, so the risk is visible where the risk is taken. Making it an executor's default
(`config=` when you build the executor) is only for an executor whose actions are *all* designed
for per-shard commits.

Use it only when the operation really spans regions or tenants, and the domain is designed to be
eventually consistent. If a partial commit would need undoing, you want a
[saga](../concepts/sagas.md): one action per shard, chained through the outbox, with a compensating
action when a later step fails. Slower to write, and the only version that recovers from a partial
failure without a human.

## Migrating every shard

```python
migrate(layout, MIGRATIONS)                          # every shard
migrate(layout, MIGRATIONS, shards=[MEXICO_SHARD])   # only these
```

`MIGRATIONS` is the directory of your `.sql` files. Shards are migrated in the order of the
configuration, whatever order `shards=` lists them in. An identifier the configuration does not
have is refused, not skipped. Migrations are sync in both modes: an async service runs this at
startup, before it opens its async pools. See [Migrations](migrations.md).

## What sharding does not provide

Side-by-side reads in sync mode. There a read across every shard visits them **one at a time**:
on eight shards it takes eight round trips, not one. In async mode the inherited reads ask every
shard at the same time, so they cost about one round trip. `dbs()` and `readonly_dbs()` still go
one shard at a time in both modes. The event jobs are different: they work through every shard at
once - see
[Concurrency](../runtime/concurrency.md#5-fan-out-and-dispatch---shards-and-handlers-side-by-side).

## See also

- [Concepts → Sharding](../concepts/sharding.md) - the reasoning
- [Repositories](repositories.md) - the shard-aware accessors
- [Migrations](migrations.md) - applying migrations across shards
- [`fastapi-wallet-rest-uv-sharded-pg`](../../ekbatan-py-examples/fastapi-wallet-rest-uv-sharded-pg) (sync) and [`fastapi-wallet-rest-uv-async-sharded-pg`](../../ekbatan-py-examples/fastapi-wallet-rest-uv-async-sharded-pg) (async)
