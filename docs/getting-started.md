# Getting started

What it takes to have a service writing domain rows and their events in one transaction: one
dependency, one connection url, one migration, one generated schema module, and a wiring
function you can read top to bottom.

The step with any depth to it is code generation - see [schemagen](database/schemagen.md).

## Requirements

Python **3.13** or newer. The framework uses PEP 695 type parameters and `Self`, and the suite
runs on 3.13 and 3.14.

A database: PostgreSQL, MySQL or MariaDB. SQLite works and the suite uses it, but it is not a
supported production dialect - it has no `SKIP LOCKED`, so the job scheduler and the keyed lock
degrade to behaviour that is fine for one process and wrong for a cluster.

## Install

```
uv add "ekbatan[postgres]"
```

The quotes matter: `zsh`, the macOS default shell, reads bare brackets as a glob and stops with
*"no matches found"*.

Everything optional is an extra, and nothing you do not name is installed:

| extra | brings | when |
| --- | --- | --- |
| `postgres` | psycopg 3 | your dialect |
| `mysql`, `mariadb` | PyMySQL | your dialect |
| `postgres-async` | asyncpg | the async API, `ekbatan.aio`, on PostgreSQL - beside `postgres` |
| `mysql-async`, `mariadb-async` | aiomysql | `ekbatan.aio` on MySQL or MariaDB - beside the sync extra |
| `sqlite-async` | aiosqlite | `ekbatan.aio` on SQLite |
| `migrations` | yoyo | you want `ekbatan.migrations.migrate` to run your SQL migrations across every shard |
| `redis` | redis-py | you want the Redis-backed keyed lock rather than the SQL one |
| `avro` | fastavro | you read the [event stream](events/event-streaming.md#reading-avro-and-protobuf) in Avro |
| `protobuf` | protobuf | you read the [event stream](events/event-streaming.md#reading-avro-and-protobuf) in Protobuf |
| `codegen` | testcontainers, psycopg | **development only** - see below |

`SQLAlchemy` and `ekbatan-py-db-scheduler` come unconditionally. The second is this repository's
port of `kagkarlsson/db-scheduler`, published separately because there is no upstream for it on
PyPI, and pinned to the version `ekbatan` was cut with.

`codegen` belongs in the dev group, not the runtime dependencies. It starts a database container
to reflect your schema, which is a thing your build does and your deployment must never do:

```
uv add --dev "ekbatan[codegen]"
```

That is the whole of the setup. There is no plugin to register, no build step to hook into and
no flag to remember: Python knows a function's parameter names and a dataclass's fields at
runtime, so the framework reads them from your classes as they are.

## The one thing that is generated

The table definitions your repositories query are generated from your migrations:

```toml
# pyproject.toml
[tool.ekbatan.schemagen]
migrations = "migrations"
out = "myapp/schema.py"
image = "postgres:17-alpine"
```

```
uv run python -m ekbatan.schemagen
```

It starts a throwaway database in a container - Docker must be running - applies **your**
migrations to it, reads the resulting tables back, and writes them out as a module of SQLAlchemy
`Table` definitions. Its other settings go in the same section; see
[schemagen](database/schemagen.md). The output is **gitignored**, because it comes from a database
you have to start, and it is regenerated whenever the migrations change.

**Gitignored is not left out of the package - check that it is not.** Some build tools leave a
gitignored file out of the wheel: poetry-core and hatchling drop `schema.py` unless told to keep
it, while `uv_build` keeps it. The wheel then imports a module it does not contain, and fails at
startup. *Complete project setup* has the one line each tool needs, and a command that lists what
a wheel holds.

There is a second, smaller generator for typed builders:

```
uv run python -m ekbatan.codegen myapp.model --out myapp/builders.py
```

That one is *committed*. It is the only thing Python cannot infer for itself - the runtime
builder resolves setters by name, so a type checker sees `__getattr__` and `.balance("oops")`
slips through. See [Typed builders](../README.md#typed-builders).

## A Makefile, because uv has no task runner

`uv` manages dependencies and runs commands. What it does not have is a **dependency graph**: something that knows `schema.py` is derived from
`migrations/` and rebuilds it when they change. Without that, either every run starts a
container or you regenerate by hand and forget.

Make is the answer, and it is four lines:

```make
myapp/schema.py: $(wildcard migrations/*.sql) pyproject.toml
	uv run python -m ekbatan.schemagen

lint: myapp/schema.py
	uv run mypy
```

`lint` depends on the generated module because mypy reads it - a fresh clone would otherwise
report `cannot find implementation for module myapp.schema`, which is true and unhelpful.

Every example in [`ekbatan-py-examples/`](../ekbatan-py-examples) carries one of these. The repository root delegates to them with `$(MAKE) -C`.
The complete one for a new project - the builders too, and a run and a test target - is on the
website's *Complete project setup* page.

## The event tables

Every action writes its events into two tables of the framework's, `events` and
`event_notifications`. Your own migrations create them: copy `V0001__eventlog.sql` from the
example for your database in [`ekbatan-py-examples/`](../ekbatan-py-examples). They go in a schema
of their own, `eventlog` unless you choose another name:

- **PostgreSQL:** keep `eventlog`. Each database has its own, so another service with its own
  database never sees these tables.
- **MySQL and MariaDB:** a schema there is a database of its own on the server, shared by every
  database on it. Name it after your service - `CREATE DATABASE IF NOT EXISTS wallet_eventlog;`
  first, then the tables in it - and give the layout the same name:

  ```yaml
  ekbatan:
    sharding:
      eventlog-schema: wallet_eventlog
  ```

  The MySQL and MariaDB examples do exactly this.
- **SQLite:** nothing to name. The tables are plain `events` and `event_notifications` in the
  file.

The rule for the name: [Naming the schema](database/tables/events.md#naming-the-schema).

## Your first action, end to end

The framework comes in two modes: the sync API, and `ekbatan.aio`, where every database call is
awaited. Only the code that waits on the database differs, so where a sample differs it is shown
both ways, under **Sync** and **Async**. [Sync or async?](sync-or-async.md) helps you choose.

### 1. A model

```python
@dataclass(frozen=True, kw_only=True)
class Wallet(Model[ShardedId["Wallet"], WalletState, WalletBuilder]):
    owner_id: UUID
    currency: str
    balance: Decimal

    def validate(self) -> None:
        if self.balance < 0:
            raise ValidationError("balance cannot be negative")

    def deposit(self, amount: Decimal) -> Wallet:
        if amount <= 0:
            raise ValidationError(f"deposit amount must be positive, got {amount}")
        new_balance = self.balance + amount
        return (
            self.copy()
            .with_event(WalletMoneyDepositedEvent(model_id=str(self.id), amount=amount, new_balance=new_balance))
            .balance(new_balance)
            .build()
        )
```

Frozen, so a deposit returns a new wallet rather than mutating one. `with_event` is the entire
outbox API from a domain author's point of view.

`validate()` is the wallet's own rules, in one place, and every model and entity must define it
(`pass` if it has none). Ekbatan runs it every time a wallet is made - opened, changed, or read
back - after its own checks, so no wallet with a negative balance can exist. See
[Models and entities](concepts/models-and-entities.md#validate-the-models-own-rules).

**Time is UTC, and stored as given.** A model's dates come from the framework's clock
(`self.clock.instant()` in an action) - an `Instant`, UTC with no zone attached
([time kinds](database/multi-database.md#time-kinds)) - and are stored in zone-less columns
exactly as they are: the framework never converts a time
([What you give is what is stored](database/multi-database.md#what-you-give-is-what-is-stored)). UTC is the strong
recommendation everywhere - in your code and on the database - see
[Always UTC](database/multi-database.md#always-utc).

### 2. A repository

**Sync**

```python
class WalletRepository(ModelRepository[Wallet, WalletsRecord, UUID]):
    def __init__(self, registry: DatabaseRegistry) -> None:
        super().__init__(Wallet, WALLETS, registry)

    def to_record(self, wallet: Wallet) -> WalletsRecord:
        return self.columns_by_field_name(wallet)

    def from_record(self, record: WalletsRecord) -> Wallet:
        return self.model_by_field_name(record)
```

**Async**

```python
class WalletRepository(AsyncModelRepository[Wallet, WalletsRecord, UUID]):
    def __init__(self, registry: AsyncDatabaseRegistry) -> None:
        super().__init__(Wallet, WALLETS, registry)

    def to_record(self, wallet: Wallet) -> WalletsRecord:       # plain def: mapping waits on nothing
        return self.columns_by_field_name(wallet)

    def from_record(self, record: WalletsRecord) -> Wallet:
        return self.model_by_field_name(record)
```

That is the whole repository - `get_by_id`, `find_all_where`, `add`, `update`, counting and existence are
inherited. `WalletsRecord` is the table's record, which schemagen writes into `schema.py` beside
`WALLETS`: a `dict` with a key per column, typed as the column reads - `record.column_owner_id()` (preferred),
or `record["owner_id"]` - so mypy checks the mapping against the table. The mapping between a record and the model is yours to write, and
when the names line up it is the two methods above: every field to the column of the same name. A repository without
them is refused when it is created, so a renamed column can never quietly stop matching. Where a
name or a shape differs, write the mapping out instead.

What you add here are the questions your application actually asks:

**Sync**

```python
    def find_all_by_owner(self, owner_id: UUID) -> list[Wallet]:
        return self.find_all_where(WALLETS.c.owner_id == owner_id)
```

**Async**

```python
    async def find_all_by_owner(self, owner_id: UUID) -> list[Wallet]:
        return await self.find_all_where(WALLETS.c.owner_id == owner_id)
```

### 3. An action

**Sync**

```python
class WalletDepositMoneyAction(Action["WalletDepositMoneyAction.Params", Wallet]):
    def __init__(self, clock: Clock, wallet_repository: WalletRepository) -> None:
        super().__init__(clock)
        self.wallet_repository = wallet_repository

    def perform(self, principal: str | None, params: Params) -> Wallet:
        wallet = self.wallet_repository.get_by_id(params.wallet_id.value)
        return self.plan.update(wallet.deposit(params.amount))
```

**Async**

```python
class WalletDepositMoneyAction(AsyncAction["WalletDepositMoneyAction.Params", Wallet]):
    def __init__(self, clock: Clock, wallet_repository: WalletRepository) -> None:
        super().__init__(clock)
        self.wallet_repository = wallet_repository

    async def perform(self, principal: str | None, params: Params) -> Wallet:
        wallet = await self.wallet_repository.get_by_id(params.wallet_id.value)
        return self.plan.update(wallet.deposit(params.amount))
```

`self.plan.update` writes nothing. It *stages*. The executor opens one transaction afterwards
and flushes the wallet row and its event together.

### 4. Wire it

See [Wiring](wiring.md) for the whole of it. The short version:

**Sync**

```python
registry = DatabaseRegistry.from_config(layout)
wallet_repository = WalletRepository(registry)

executor = ActionExecutor(
    namespace="com.example.wallets",
    registry=registry,
    repositories=RepositoryRegistry.builder().with_model_repository(wallet_repository).build(),
    actions=ActionRegistry.builder().with_action(WalletDepositMoneyAction(clock, wallet_repository)).build(),
)
```

**Async**

```python
registry = AsyncDatabaseRegistry.from_config(layout)
wallet_repository = WalletRepository(registry)

executor = AsyncActionExecutor(
    namespace="com.example.wallets",
    registry=registry,
    repositories=RepositoryRegistry.builder().with_model_repository(wallet_repository).build(),
    actions=ActionRegistry.builder().with_action(WalletDepositMoneyAction(clock, wallet_repository)).build(),
)
```

Create these in your app's startup code and close the registry in its shutdown code - in a
FastAPI lifespan, or at the top and bottom of a worker's `main()`, never at import time.
[Startup and shutdown](startup-and-shutdown.md) has the calls for every object.

### 5. Run it

**Sync**

```python
wallet = executor.execute(
    None,
    WalletDepositMoneyAction,
    WalletDepositMoneyAction.Params(wallet_id=wallet_id, amount=Decimal("25.50")),
)
```

**Async**

```python
wallet = await executor.execute(
    None,
    WalletDepositMoneyAction,
    WalletDepositMoneyAction.Params(wallet_id=wallet_id, amount=Decimal("25.50")),
)
```

One transaction. The wallet row, its version bump and the outbox row, or none of them.

## Testing before there is a database

An action's logic needs no database at all. `ActionSpec` (`AsyncActionSpec` in async mode, from
`ekbatan.aio.testing`) runs the action and checks what it staged and emitted:

**Sync**

```python
(ActionSpec.of(WalletDepositMoneyAction(clock, wallet_repository))
    .with_principal("alice")
    .execute(WalletDepositMoneyAction.Params(wallet_id=..., amount=Decimal("50.00")))
    .assert_updated(Wallet, lambda w: w.balance == Decimal("150.00"))
    .assert_emitted(WalletMoneyDepositedEvent, lambda e: e.amount == Decimal("50.00"))
    .assert_no_additions())
```

**Async**

```python
checked = await (
    AsyncActionSpec.of(WalletDepositMoneyAction(clock, wallet_repository))
    .with_principal("alice")
    .execute(WalletDepositMoneyAction.Params(wallet_id=..., amount=Decimal("50.00")))
)
(checked
    .assert_updated(Wallet, lambda w: w.balance == Decimal("150.00"))
    .assert_emitted(WalletMoneyDepositedEvent, lambda e: e.amount == Decimal("50.00"))
    .assert_no_additions())
```

A verifier can be a `lambda` returning its verdict or a function that asserts inside itself; a
falsy verdict fails, so neither can pass by accident. When plain `assert` reads better,
`run_action` (`async_run_action`) hands back the same information as data:

**Sync**

```python
staged = run_action(None, WalletDepositMoneyAction(clock, wallet_repository), WalletDepositMoneyAction.Params(wallet_id=..., amount=Decimal("50.00")))

assert staged.result.balance == Decimal("150.00")
assert staged.emitted(WalletMoneyDepositedEvent)[0].amount == Decimal("50.00")
```

**Async**

```python
staged = await async_run_action(None, WalletDepositMoneyAction(clock, wallet_repository), WalletDepositMoneyAction.Params(wallet_id=..., amount=Decimal("50.00")))

assert staged.result.balance == Decimal("150.00")
assert staged.emitted(WalletMoneyDepositedEvent)[0].amount == Decimal("50.00")
```

Both bind the plan through the same mechanism the executor uses, so `self.plan`,
`self.clock` and the `principal` argument behave as they do in production. Nothing is written - which is
also the limit of it: that state and events land *together* is a claim about a transaction, and
only a test against a real database checks it.

## Async mode

The async samples above need the async driver beside the sync one -
`"ekbatan[postgres,postgres-async,migrations]"`, `mysql-async`, `mariadb-async` or
`sqlite-async`. Models, events, migrations and the generated schema are the same in both modes;
the keyed lock has an async twin in `ekbatan.aio.locks`, an event handler may extend `AsyncEventHandler`,
and the jobs stay on threads. How to choose is [Sync or async?](sync-or-async.md); the reference is
[Native asyncio](runtime/async.md).

## Where to go next

- [Wiring](wiring.md) - the complete bootstrap, every block of it
- [schemagen](database/schemagen.md) - the code generation step in full
- [Wiring with FastAPI](wiring-fastapi.md) - a lifespan, a dependency, and the three pools
- [Concurrency](runtime/concurrency.md) - threads, the GIL, and the one way to use this wrongly
- [Sync or async?](sync-or-async.md) - how to choose, and what is the same either way
- [Startup and shutdown](startup-and-shutdown.md) - where to create and close ekbatan's objects:
  in a FastAPI lifespan, or at the top and bottom of a worker's `main()`
- [`ekbatan-py-examples/`](../ekbatan-py-examples) - fourteen runnable projects, each for uv, pip
  and Poetry
