# Keyed locks

A keyed lock lets one caller at a time run the work you wrap in it, for a key you choose, such as
one wallet. A second caller waits, then goes ahead.

Every write already has optimistic locking: each row carries a version, and when two callers
race, the loser's version check misses and it raises. That is correct, but it is correct by
*failing*. A keyed lock is pessimistic: it makes the second caller *wait and then succeed*, which
is what anyone depositing into a busy wallet actually wants.

## Optimistic vs pessimistic — picking one

| | |
| --- | --- |
| **optimistic** (the default, always on) | no lock, no waiting, no connection held. The loser raises and the action retries. Right when conflicts are rare |
| **pessimistic** (a keyed lock) | the second caller waits and succeeds. Right when conflicts are expected and failing is the wrong answer |

The two work together. A keyed lock does not turn optimistic locking off: a write inside a lock
still carries its version check. That is a second safety net you get for free, and it catches a
writer that did not take the lock.

## The contract

`locks` below is a lock provider: one object you build at startup, over a database or Redis.
[Wiring up a backend](#wiring-up-a-backend) shows how.

**Sync**

```python
lease = locks.acquire(key, max_hold)                     # waits as long as it takes
lease = locks.try_acquire(key, max_wait, max_hold)       # None if it could not be had
with lease:
    ...
```

**Async**

```python
lease = await locks.acquire(key, max_hold)               # waits as long as it takes
lease = await locks.try_acquire(key, max_wait, max_hold) # None if it could not be had
async with lease:
    ...
```

Both calls return a *lease*. You hold the lock until the `with` block ends. `acquire` waits until
it gets the lock; `try_acquire` waits at most `max_wait`, then gives up and returns `None`.

A typical use of `try_acquire` is an HTTP handler that answers "busy, try again" rather than
wait. `LOCK_WAIT` and `LOCK_HOLD` are `timedelta`s you choose:

**Sync**

```python
lease = service.locks.try_acquire(f"wallet:{wallet_id}", LOCK_WAIT, LOCK_HOLD)
if lease is None:
    raise HTTPException(503, "that wallet is busy; retry", headers={"Retry-After": "1"})
with lease:
    ...
```

**Async**

```python
lease = await service.locks.try_acquire(f"wallet:{wallet_id}", LOCK_WAIT, LOCK_HOLD)
if lease is None:
    raise HTTPException(503, "that wallet is busy; retry", headers={"Retry-After": "1"})
async with lease:
    ...
```

Four rules come with the contract:

- **A lease always expires.** `max_hold` is required. It is not a timeout on your code: nothing
  interrupts the block. It is the promise that the lock is released even if this process dies
  holding it. Set it above the worst case for the work inside.
- **Busy is not broken.** `try_acquire` returns `None` when the key stays taken for all of
  `max_wait`, and `acquire` simply keeps waiting. A broken backend, an unreachable database
  included, raises `LockAcquisitionError`. Busy means "come back shortly"; broken means a bug or
  an outage. Keeping the two apart is what lets the handler above answer 503 with a
  `Retry-After` instead of 500.
- **The key is a string you choose**, and how much it covers is the whole design. `wallet:{id}`
  makes callers take turns on one wallet. `wallets` makes them take turns on every wallet, which
  is a different product.
- **Releasing is not your job.** The lease is a context manager (`async with` in async mode), so
  the lock is released when the block ends, however it ends. That includes an exception, the path
  that gets forgotten when release is a method call.

## Where to acquire the lock

### ✅ At the caller, around `executor.execute(...)` — the default

```
├─ acquire lock       ←─┐
├─ executor.execute()   │
│   ├─ Action.perform() │ lock held
│   │   ├─ read state   │
│   │   └─ plan.update  │
│   └─ commit           │
└─ release lock       ←─┘
```

**Sync**

```python
with service.locks.acquire(f"wallet:{wallet_id}", LOCK_HOLD):
    service.executor.execute(None, WalletDepositMoneyAction, params)
```

**Async**

```python
async with service.locks.acquire(f"wallet:{wallet_id}", LOCK_HOLD):
    await service.executor.execute(None, WalletDepositMoneyAction, params)
```

The lease covers **both** `perform()` and the executor's commit. The next caller cannot get in
until the previous commit is visible. So there is no race, and no version conflict between writes
the lock was meant to keep apart.

**This is what most applications want.** If concurrent writes to the same key must add up
correctly, the lock has to cover the commit, and only the caller's code contains the commit.

Set `LOCK_HOLD` to an honest upper bound on `perform()` plus the commit, not a guess. When it
runs out, a watchdog releases the lock, even mid-commit, and the next caller gets the key while
you are still writing.

### ⚠️ Inside `Action.perform()` — narrower use case only

Only worth it when what you are protecting is not the write itself.

```
└─ executor.execute()
    ├─ Action.perform()
    │   ├─ acquire lock   ←─┐
    │   ├─ read state       │ lock held
    │   ├─ plan.update      │
    │   └─ release lock   ←─┘  (the `with` block exits)
    └─ commit                  ← race window: another acquirer reads pre-commit state
```

The lease closes *before* the commit runs. The next caller takes the lock at once and reads the
old state, because the commit has not happened yet. Its update is built on a stale version, so
its own commit fails the version check with `StaleRecordError`, and the executor re-runs phase
one. **No data is lost.** But calls fail and retry where a lock at the caller would have made
them wait their turn.

This placement is for coordinating **side effects**, not commits:

- An outgoing webhook, with at most one in flight per resource. The lock is held across the
  external call; the database write is only record-keeping.
- A long external job, such as generating a PDF or calling a model, where only one should run
  per key at a time.
- A write that is safe to repeat (an upsert), where making writers take turns was never the goal.

To make **writes** take turns, which is the common case, take the lock at the caller.

### Why not just always lock inside `perform()`?

Because `perform()` is the body of the action, not the transaction. The change plan is built
there, but no transaction is open yet. The executor opens it *after* `perform()` returns the
plan, and commits it before `execute(...)` returns to the caller. The executor owns the
transaction.

So the action body cannot hold the lock until the commit. The lease closes when the `with` block
ends, and that is before the transaction it was meant to protect has even begun.

The caller's code works for the opposite reason: it *contains* the whole `execute(...)` call, so
its lease closes after the commit.

## Re-entry: taking a key you already hold

**A holder that takes a key it already holds gets in at once.** It does not deadlock, and it does
not take a second connection. The lock is released only when the **outermost** lease closes, or
when its watchdog fires.

**The first acquire's `max_hold` is the one that counts; an inner one's is ignored.** Some lock
libraries let the latest call win instead. Here the outer code chose its worst case, and an inner
call cannot change it underneath.

**The holder is the thread** (in async code, the task; see below). A thread you hand work to is a
different holder, so it waits for a key you hold. That is on purpose: if it could share your
hold, the key would no longer have one holder.

### Not on an event loop - use the async providers there

**A sync lock taken on an asyncio event loop's thread is refused** with a `ValidationError`. On a
loop, every request shares that one thread. A second request would count as the same holder and
walk straight into the first one's lock. And a request that did have to wait would freeze the
loop, the holder included. Threaded servers and gevent are not affected.

On an event loop, use the async providers in `ekbatan.aio.locks`. Their holder is the **task**,
and waiting for a lease does not block the loop. You take them the same way, at the caller,
around the unit of work:

```python
from ekbatan.aio.locks import AsyncPostgresKeyedLockProvider

locks = AsyncPostgresKeyedLockProvider.builder().data_source(AsyncDataSource.from_config(lock_config)).build()

async with locks.acquire(f"wallet:{wallet_id}", timedelta(seconds=30)):
    wallet = await executor.execute(None, WalletDepositMoneyAction, params)
```

| sync | async (`ekbatan.aio.locks`) |
| --- | --- |
| `PostgresKeyedLockProvider` | `AsyncPostgresKeyedLockProvider` |
| `MySQLKeyedLockProvider` | `AsyncMySQLKeyedLockProvider` |
| `MariaDBKeyedLockProvider` | `AsyncMariaDBKeyedLockProvider` |
| `RedisKeyedLockProvider` (`ekbatan.locks.redis`) | `AsyncRedisKeyedLockProvider` (`ekbatan.aio.locks.redis`), over `redis.asyncio.Redis` |

They keep the sync rules:

- `acquire` waits as long as it takes. Await it, or enter it with `async with`.
- `try_acquire` returns `None` when the key stays taken.
- `max_hold` bounds every hold, and the outermost hold's `max_hold` is the one that counts.
- Closing a lease twice is harmless.
- They take the same keys. An async holder and a sync one contend for one lock, and on Redis a
  Java service does too.

What differs:

- A task that takes a key it holds re-enters. Any other task waits, including one it started
  inside the held region: tasks started with `asyncio.gather` there do not share the lock.
- A wait that is cancelled or times out closes its connection instead of returning it to the
  pool. The server may have granted the lock in that instant, and it must not be left behind on
  a pooled connection. On Redis, the release is sent for that owner instead.
- The hold limit runs on the event loop rather than on a watchdog thread.

From sync code on an async server, the sync providers still work from a worker thread: a plain
`def` endpoint, which FastAPI and Starlette already run on one, or `await asyncio.to_thread(...)`.

## Four backends

| Provider | Scope | Mechanism | Hold | Notes |
|---|---|---|---|---|
| `PostgresKeyedLockProvider` | cross-process | `pg_advisory_lock` (session-scoped) | session + watchdog | Released automatically if the session ends: a crashed process or a dropped connection frees the key without anyone stepping in. One connection per lease |
| `MySQLKeyedLockProvider` | the server | `GET_LOCK(...)` | session + watchdog | `max_wait` is **rounded to whole seconds** — see [below](#mysql-rounds-the-wait-to-whole-seconds) |
| `MariaDBKeyedLockProvider` | the server | `GET_LOCK(...)` | session + watchdog | Same statements as the MySQL one, separate because MariaDB honours sub-second timeouts |
| `RedisKeyedLockProvider` | the Redis deployment | a hash, Lua scripts, an unlock message | **TTL** + watchdog | Can share a lock with a [Java service](../beside-java.md#keyed-locks). Waiters are woken, not polling. Single primary only — **not** Redlock |

There is **no in-process provider**. A lock in one process's memory does not stop another
process, and a Python service in production runs as several worker processes. Such a lock would
seem to work while letting callers from the other processes straight in, and nothing would tell
you. Every backend above works across processes and machines alike.

The "Hold" column is the difference that matters in production. The SQL backends hold a
*session*: the lock exists because a connection is open, so losing the connection releases it.
Redis holds a **TTL** (time to live): the key expires whether or not the holder is alive. So on
Redis `max_hold` has to be an honest upper bound on the work, not a generous guess. A holder that
dies releases nothing; the key simply expires and the next caller takes it.

Nothing extends a Redis lease behind your back: it expires at the first acquire's `max_hold`, as
on the SQL backends.

**Redis needs a single primary.** One managed by Sentinel, with reads and writes going to the
primary, is fine. The provider is not Redlock, so it is not safe on multi-master Redis, and a
failover that loses the key loses the lock with it.

On Redis the lock is a hash at `ekbatan-lock:<key>`, with one field per holder, set to expire at
`max_hold`. Releasing it publishes a message that wakes the next waiter at once, so nobody polls.

If the connection drops after Redis took the lock but before its answer arrives, redis-py sends the
command again (by default it does, up to 10 times). The second run sees the lock is already this
caller's and only renews its expiry, so the release still frees the key.

A Java service built on Ekbatan stores its lock the same way, so the two can share a lock on one
Redis - see [Running beside a Java service](../beside-java.md#keyed-locks). Only Redis does
this. The SQL providers lock inside one database, and a Java service never shares a database
with this service.

**What a held lock looks like on the server.** On the SQL servers each key is hashed to a 64-bit
number, and that number is what gets locked. On MySQL and MariaDB the lock's name is that hash in
hex, with no prefix (`813e4046e5b48a46` for `wallet:abc`). That is the name the server shows for
a held lock.

### Wiring up a backend

**Sync**

```python
lock_data_source = DataSource.from_config(DataSourceConfig(url=url, pool_size=5))
locks = PostgresKeyedLockProvider(lock_data_source)
```

**Async**

```python
lock_data_source = AsyncDataSource.from_config(DataSourceConfig(url=url, pool_size=5))
locks = AsyncPostgresKeyedLockProvider(lock_data_source)
```

A provider is a plain object: you build it and hand it to whatever needs it. Nothing discovers
it, and there is no registry to declare it in. The builder form, as in the async example above,
builds the same thing: `PostgresKeyedLockProvider.builder().data_source(lock_data_source).build()`.

A provider takes only a data source of its own mode: a `DataSource` for a sync provider, an
`AsyncDataSource` for an async one. Anything else, a SQLAlchemy `Engine` included, is refused
with a message that says what to pass.

The three SQL providers come from `ekbatan.locks`. The Redis one comes from `ekbatan.locks.redis`
and needs the `redis` extra. It is kept out of `ekbatan.locks` on purpose, so that package still
imports when redis-py is not installed. Redis takes a client rather than a data source:

**Sync**

```python
from ekbatan.locks.redis import RedisKeyedLockProvider

locks = RedisKeyedLockProvider(redis.Redis(host="localhost"))
```

**Async**

```python
from ekbatan.aio.locks.redis import AsyncRedisKeyedLockProvider

locks = AsyncRedisKeyedLockProvider(redis.asyncio.Redis(host="localhost"))
```

**Closing.** `locks.close()` does nothing: a lease still open stays held until it is released or
its `max_hold` passes. The data source is yours, so you close it
(`await lock_data_source.aclose()` for an async one). Let the leases end first, because they hold
connections from that pool.

### Dedicated pool via its own data source

**Give the SQL locks a pool of their own**, as `lock_data_source` above. A SQL keyed lock lives
in a database session, so each lease keeps a connection for as long as it is held. On the request
pool, a lease taken during a request would tie up one more request connection for that long.

Size that pool by **how many leases are held at the same moment**, not by request rate. The
number is usually much smaller than people expect. A hundred requests a second, each holding a
lease for 20 ms, need two or three connections. Ten long imports, each holding one for a minute,
need ten. If twelve requests can hold twelve different keys at once, the pool needs twelve. See
[Wiring](../wiring.md).

Leave `max_overflow` at its default, 0, so the thirteenth caller waits rather than opening a
connection the database has not budgeted for. Overflow exists to absorb bursts, and a burst of
lock holders is exactly what you want to refuse. A refused `try_acquire` is a 503 the caller can
retry; an absorbed burst is any number of connections, each held for the length of a lease.

This is also why `max_hold` is required: a connection held forever is a pool used up forever.

### How the SQL backends wait

The SQL providers wait in **5-second segments**, not in one endless call. An endless
`pg_advisory_lock` or `GET_LOCK` would sit inside a socket read that nothing can interrupt, and a
shutdown would hang on it.

What that means for you:

- **First come is not always first served.** Within a segment the waiter really is queued inside
  the database, so it gets the lock the moment the holder lets go; there is no polling. But each
  new segment joins the queue at the *back*, so a long waiter can lose its place to newer
  arrivals. If that matters, the key is so busy that you want optimistic locking rather than a
  lock.
- **A useful side effect:** the connection sends traffic every five seconds, so NAT gateways,
  load balancers and connection poolers do not close a long wait as idle.
- **A network failure during a segment** still leaves the caller stuck in a socket read, and no
  loop on the client side can limit that. If you need a hard limit, set a socket timeout on the
  lock pool. That is not special to locks: any long query has the same exposure.

**Nothing can stop a waiting sync `acquire`**, on any backend, because Python cannot interrupt
another thread. Code that must be able to stop waiting should call `try_acquire` with a bounded
`max_wait`, in a loop that checks its own stop flag. An async wait is different: it can be
cancelled, or bounded with `asyncio.timeout(...)`.

### MySQL rounds the wait to whole seconds

`GET_LOCK` takes its timeout in seconds, and the two servers differ on the fraction: MySQL rounds
it to the nearest whole second, MariaDB keeps it. Measured by holding the lock and timing a
second session (MySQL 26.7, MariaDB 12.2):

| timeout asked | MySQL | MariaDB |
| --- | --- | --- |
| 0.25s | **0.00s** | 0.25s |
| 0.5s | **1.00s** | 0.50s |
| 1s | 1.01s | 1.00s |
| 1.5s | **2.01s** | 1.50s |

So `try_acquire(key, timedelta(milliseconds=250), ...)` on MySQL is a single try, and a 500 ms
wait lasts a second.

The framework sends the wait as a decimal number of seconds (`0.5`), which MySQL rounds half up.
Sent as a float (`0.5e0`), it would be rounded half to even, and the 500 ms wait would become no
wait at all.

### The watchdog is one thread, not one per hold

Each outermost hold gets a deadline at `max_hold`, when the watchdog force-releases it. All the
deadlines share **one** watchdog thread, which sleeps until the earliest is due. So holding many
locks costs almost nothing: 1,000 held locks register in 2 ms and 10,000 in 18 ms, on that one
thread, and with 1,000 held the watchdog fires a median 6 ms after the deadline.

The thread is not started until the first hold is registered, so a process that never takes a
lock never pays for it. The async providers use the event loop instead, as described above.

## Caveat: not the right tool at very high concurrency

A keyed lock makes everyone who wants one key take turns, and a SQL one costs a connection per
hold while it does. Both are fine at the scale it is meant for: a busy wallet, a tenant-wide
import, a job that must not overlap itself. Neither scales to thousands of callers wanting the
same key at once.

Two signs tell you that you are past it. Waiters pile up faster than holders finish, so
`try_acquire` returns `None` under normal traffic, not just during incidents. Or the lock pool
runs out, and a request that could have gone ahead waits for a connection whose only job is to
hold a lock.

At that point the answer is not a bigger pool. It is to stop making callers take turns: split the
key so callers spread across several, batch the work so one holder does what many were queueing
for, or go back to optimistic locking and let the version check reject the losers. That is the
framework's default, and the reason a keyed lock is the exception rather than the rule.

## See also

- [Models and entities](../concepts/models-and-entities.md) - optimistic locking, which is always on
- [Wiring](../wiring.md) - the lock pool, and how to size it
- [Wiring with FastAPI](../wiring-fastapi.md) - a lease spanning a request
