---
name: ekbatan-py-maintainer
description: Maintain and evolve the ekbatan-py persistence and action framework. Use for implementing or reviewing changes to the core, repositories, actions, outbox behaviour, sharding, keyed locks, distributed jobs, migrations, schemagen, docs that describe framework semantics, or release-facing library behaviour.
---

# ekbatan-py maintainer

Use this when modifying the framework itself, not an application that depends on it.

## First reads

- `AGENTS.md` - architecture, conventions and the durable rules.
- `DIVERGENCE.md` before "fixing" something that looks wrong. It may be deliberate.
- `docs/SHORTCOMINGS.md` before claiming parity with the Java port.
- The relevant page under `docs/` when changing behaviour that is documented.
- `references/architecture-map.md` for a compact refresher.

## This is a port

`../ekbatan` is the reference implementation, and the two are expected to interoperate on the
same tables. **Read the Java file whole before changing the Python counterpart.** Every defect
this port found in its own code was found that way.

**Never commit in the Java repository.** Write the files and say what is ready. Defects found in
the Java while porting go in an openspec change, not a code change.

## Rules

- A library, not an application.
- Domain objects stay immutable. A mutation returns a new instance. This is load-bearing: the
  plan holds references, and the executor writes them after `perform()` returns.
- Every concrete `Model` and `Entity` defines `validate(self) -> None` - its one place for rules
  beyond its types, `pass` when it has none (AGENTS.md "Every model and entity defines
  `validate()`"). It is abstract and refused at class definition; ekbatan runs its built-in
  checks then `validate()` on every row made, and wraps a model's own `__post_init__`.
- `Action.perform()` declares intent. It stages on the plan; the executor persists afterwards.
- No nested or composable actions.
- Preserve optimistic locking. Every update carries `WHERE version = ?`.
- SQLAlchemy **Core**, used as a typed statement builder. Never introduce `Session`, an identity
  map, autoflush or lazy loading - two units of work fighting over one transaction is the worst
  thing that could happen to this design.
- Keep PostgreSQL, MySQL and MariaDB aligned unless a dialect difference is intentional and
  documented. SQLite is not a production dialect and proves less than it looks like it proves.
- **The framework never converts time** (hard rule, AGENTS.md "Time: the framework never
  converts it"): every time is written and read exactly as given; no `astimezone`/`tzinfo`
  normalisation anywhere in `src/` (`tests/unit/test_time_as_is.py` guards it). The default
  `SystemClock().instant()` is UTC with no zone attached. Changing this needs the user's OK.
- `timestamp_column()`, never a zoned type. `DATETIME(6)`, never bare `DATETIME`. It is only a
  column type: zone-less, microseconds.
- **UTC everywhere is the strong recommendation** - the user's job, not the framework's - in
  code, docs and examples alike: time from the clock (`clock.instant()`, `self.clock.instant()`), never
  `datetime.now()` (local time); `TIMESTAMP`,
  never `TIMESTAMPTZ`; the database in UTC or each session put on it via `data_source_properties`.
  Say so wherever timestamps come up. Guide: `docs/database/multi-database.md#always-utc`.
- Params and payload JSON is the text Java's default Jackson 3 mapper writes, byte for byte
  (camelCase keys, decimals as numbers); `ekbatan._json` and `parity-probes/G-domain-model/` hold it.
- On MySQL and MariaDB the two event tables keep `action_params` and `payload` as
  `LONGTEXT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin` with a named `JSON_VALID` check
  (`_EventJson` and `_holds_json` in `ekbatan.schema`), never MySQL's `JSON`, which turns
  `120.50` into `120.5`. `json_column()` stays `JSON` for application columns.
  `tests/integration/test_eventlog_json_text.py` holds it.
- The streaming envelope schemas, `src/ekbatan/streaming/ActionEvent.{avsc,proto,desc}`, are
  Java's byte for byte, and a test pins them. `tests/unit/test_streaming_robustness.py` holds the
  Avro and Protobuf readers to Java's generated ones on 62 inputs Java ran; when Java's schemas
  or transforms change, rerun `parity-probes/streaming/` (its README says how) and copy the new
  fixtures.
- **Time kinds** (`ekbatan.time`, AGENTS.md "Time kinds"): `Instant`, `LocalDateTime`,
  `OffsetDateTime` are `NewType` labels over `datetime`. `clock.instant()` is the one clock
  reading (no `now()`); models' dates and framework-written times are `Instant`; event and params
  JSON is written by the declared label and a plain `datetime` field is refused; schemagen types
  zone-less timestamps `Instant`, a forced `LocalDateTime` as such, `TIMESTAMPTZ` `OffsetDateTime`.
- Nothing in `src/` may import a web framework. `tests/test_structure.py` enforces it.
- The ambient transaction is a `ContextVar`. Work handed to a pool does not inherit it, and that
  is correct.
- Migrations are `V<version>__<description>.sql` and `R__<description>.sql` files, run the way
  Flyway runs them; `validate_scripts` checks them with no database. On MySQL and MariaDB keep
  one schema change per file - each commits on its own, and a failure after one is recorded and
  blocks until `repair()`. `docs/MIGRATOR-LEDGER.md` settles every behaviour against Flyway 12;
  a change to the migrator updates it, and `scripts/flyway-parity.py` reruns the comparison.

## Workflow

1. Map the change to the owning module before editing.
2. Read nearby code and tests. Prefer local patterns over new abstractions.
3. Write the test so it **fails for the right reason** first. Reinstate the bug and watch it go
   red before believing it - several "passing" tests here turned out to assert nothing.
4. Keep changes narrow. No unrelated refactors.
5. Update `docs/` when public semantics change, and record a new divergence in `DIVERGENCE.md`
   or a step backwards in `docs/SHORTCOMINGS.md`.
6. Run focused tests, then the broader suite.

## Checks

- Fast loop: `make test`
- Anything touching SQL: `make test-all` - dialects disagree, and SQLite agrees with everyone.
- `make lint` covers ruff, mypy `--strict` over `src` *and* the examples, and the docs link
  checker.
- Examples or generated schemas: `make examples`.
