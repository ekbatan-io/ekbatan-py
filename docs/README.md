# Documentation

Linked from the top-level [README](../README.md). Each section has its own index.

**Start here**

- **[Concepts](concepts/README.md)** - the dual-write trap, the outbox, actions, models and
  entities, sagas, sharding
- **[Getting started](getting-started.md)** - install, the extras, the generators, your first
  action
- **[Startup and shutdown](startup-and-shutdown.md)** - create ekbatan's objects in your app's startup code and close
  them in its shutdown code: which objects, their real calls, and where that is under each server

**Building an application**

- **[Wiring](wiring.md)** - the complete bootstrap, block by block
- **[Wiring with FastAPI](wiring-fastapi.md)** - the lifespan, the dependency, and three sharp
  traps
- **[Sync or async?](sync-or-async.md)** - how to pick one per service, and what is the same
  either way
- **[Going async](going-async.md)** - moving a sync service to `ekbatan.aio`, file by file
- **[Database](database/README.md)** - the framework's tables, repositories, transactions, keyed
  locks, sharding, migrations, the four dialects, schemagen
- **[Events out](events/README.md)** - in-process handlers, and Debezium
- **[Jobs](jobs/README.md)** - cluster-exclusive background work

**Running it**

- **[Concurrency](runtime/concurrency.md)** - threads, the GIL, asyncio, gevent, and pool sizing
- **[Native asyncio](runtime/async.md)** - `ekbatan.aio`, its drivers, its pool, and what stays
  sync
- **[Observability](runtime/observability.md)** - spans, attributes, metrics, what to alert on
- **[Running beside a Java service](beside-java.md)** - working with a Java service through
  events on a broker and a Redis lock: what lines up
- **[Types across ports](types-across-ports.md)** - what arrives unchanged between Python, Java
  and Rust services, type by type, and what doesn't
- **[Upgrading](upgrading.md)** - what to change in an existing service when you move to a newer
  version
- **[Releasing](../RELEASE.md)** - how a release is cut

**About the port**

- **[DIVERGENCE.md](../DIVERGENCE.md)** - every deliberate difference from the Java port
- **[SHORTCOMINGS.md](SHORTCOMINGS.md)** - where this port is behind, and by how much
- **[DECISIONS-TO-REVIEW.md](DECISIONS-TO-REVIEW.md)** - decisions worth arguing about, and two
  still open
- **[JAVA-PARITY-LEDGER.md](JAVA-PARITY-LEDGER.md)** - every Java source file, and where it went
- **[BEYOND-CODE-LEDGER.md](BEYOND-CODE-LEDGER.md)** - the same discipline for everything else
- **[DOCS-PARITY.md](DOCS-PARITY.md)** - how far this tree has drifted from the Java port's docs,
  and what is capped

For conventions and how to work in this repository, see [AGENTS.md](../AGENTS.md).
