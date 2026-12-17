# Ledger: every Ekbatan duration in ISO-8601 (EKB-0618-)

## Decided with the user (2026-12-15)

> "i like the things other than the `driver settings` to be iso in all of the projects [...] all
> of the projects and all of the docs and all of the examples and all of the websites"

| Part | Decision |
|---|---|
| Form | every Ekbatan-owned duration in a config file is ISO-8601, as Java's `Duration.parse` reads it: `PT30S`, `PT0.5S`, `PT10M`, `P7D` |
| Bare numbers | refused - `30`, `2.5`, `"30"` quoted, INI text, a filled-in placeholder; the message names the key's path, gives an ISO example, and for a key that took a number before, says what the number meant (`30 is PT30S`) |
| Driver settings | untouched: anything inside `data-source-properties` keeps the driver's own unit (`connect_timeout: 10`) |
| Code | unchanged: `DataSourceConfig.pool_timeout` float seconds, `pool_recycle` int seconds, `JobsConfig` and `LocalEventHandlerConfig` `timedelta`; only what a file accepts changes |
| Exactness | a value the setting's type cannot hold exactly is refused, never rounded |
| Range rules | each setting's own, unchanged |
| Version | 0.3.0, bumped after CI, website and heavy verification were green in all three ports (EKB-0622) |

## Settings read from files

| Key | Read into | Before | Now |
|---|---|---|---|
| `pool-timeout` (datasource) | `DataSourceConfig.pool_timeout`, float seconds | bare number of seconds | ISO; exact to the nanosecond |
| `pool-recycle` (datasource) | `DataSourceConfig.max_lifetime` (`pool_recycle` until EKB-0629), int seconds | bare whole number of seconds | ISO; a fraction of a second refused; since EKB-0627 zero and a negative duration refused too; since EKB-0629 the key is `max-lifetime` and `pool-recycle` is refused, naming it |
| `jobs.polling-interval`, `heartbeat-interval`, `shutdown-max-wait` | `JobsConfig`, `timedelta` | ISO | ISO; a fraction finer than a microsecond refused (was rounded) |
| `local-event-handler.fanout-poll-delay`, `handling-poll-delay`, `handling-max-backoff-cap`, `handling-retention-window` | `LocalEventHandlerConfig`, `timedelta` | ISO | as the jobs' |
| db-scheduler package | - | reads no config file | nothing to do |
| `data-source-properties.*` | the driver | the driver's unit | unchanged - driver settings |

Nine Ekbatan durations in all; two change form, seven were ISO already.

## Tasks

| # | Task | State |
|---|---|---|
| 1 | Reader: the pool's two durations read as ISO, converted to seconds; old unit named in the refusal | done, EKB-0618 |
| 2 | Reader: one exact parser (whole nanoseconds); a value the type cannot hold refused, not rounded; a value too long for a `timedelta` refused with its path (was a raw `OverflowError`) | done, EKB-0618 |
| 3 | `config_files.py` module docstring: every duration ISO, driver settings untouched | done, EKB-0618 |
| 4 | Unit tests, `tests/unit/test_config_files.py`: the four format fixtures carry ISO pool durations; accepted forms, bare numbers in every format, a fraction for `pool-recycle`, the range rule, placeholders, driver settings keep their unit | done, EKB-0618 |
| 5 | Unit tests, `tests/unit/test_ekbatan_config_file.py`: a sub-microsecond fraction and an over-long duration refused with the path | done, EKB-0618 |
| 6 | Integration test, `tests/integration/test_config_files_connect.py`: a real file in each format with ISO pool durations; the built pool checked | done, EKB-0618: 8/8 on SQLite, 8/8 on PostgreSQL; the pool check fails when its expectation is changed (7.4), so it reads the real pool |
| 7 | The new tests fail on the old code (run before the reader change) | done: on the old reader all 51 new unit cases failed (the added `PT0.000001S` accepted case passes on both, as it should), and 8/8 SQLite integration cases stopped at `pool-timeout: must be a number` |
| 8 | Examples: `poolTimeout: 5` -> `PT5S` and "poolTimeout seconds" comments in the 12 `*-uv-*` sources; `scripts/sync-examples.py` for the pip and Poetry copies | done, EKB-0619: 22 values, 18 comment lines, 36 files with the copies; all 14 uv configs load (each `primaryConfig` 5.0 s); `fastapi-wallet-rest-uv-pg` `make`: 6 passed |
| 9 | Docs + website, page for page: config-files (a Durations section, the migration note), sharding (the pool table), going-async / learn/async, wiring, runtime/async; complete-project-setup (website only) | done, EKB-0620: 5 docs pages, 6 website pages; docs-website sync 34 pairs, none below 80%; the 6 pages compile with the site's MDX compiler (3.1.1) |
| 10 | Records: `DECISIONS-TO-REVIEW.md` "Durations in ISO-8601 (EKB-0618-)" | done, EKB-0620; `DIVERGENCE.md` gains the missing `pool_timeout` row |
| 11 | Checks: `make lint`, `tests/unit`, the config-file tests on SQLite and PostgreSQL, one example | done: `make lint` exit 0; `tests/unit` 2301 passed, 1 skipped; config-file integration 8/8 SQLite, 8/8 PostgreSQL; `fastapi-wallet-rest-uv-pg` 6 passed; no container left running |
| 12 | Commits on main, from EKB-0618, no push | done: EKB-0618 code and tests, EKB-0619 examples, EKB-0620 docs, website and records; not pushed, version still 0.2.2 |

## Inventory: files that show one of these settings

| File | What it shows | Action |
|---|---|---|
| `src/ekbatan/config_files.py` | the reader; module docstring | change (1-3) |
| `src/ekbatan/config.py` | the fields, seconds in code; docstrings name no unit | unchanged |
| `src/ekbatan/persistence.py`, `src/ekbatan/aio/persistence.py` | seconds handed to SQLAlchemy | unchanged |
| `tests/unit/test_config_files.py` | four format fixtures | change (4) |
| `tests/unit/test_ekbatan_config_file.py` | jobs and handler durations | change (5) |
| `tests/integration/test_config_files_connect.py` | a real file per format | change (6) |
| `tests/unit/test_config.py`, `test_builders.py`, `test_async_engine.py`, `test_documented_defaults.py`, `tests/integration/test_async.py`, `db-scheduler/tests/integration/test_scheduler.py` | seconds in code | unchanged: code API |
| `scripts/bench-async.py`, `parity-probes/**` | seconds in code | unchanged: code API |
| 12 `ekbatan-py-examples/*-uv-*/**/ekbatan.yaml` (+ 24 pip/Poetry copies) | `poolTimeout: 5`, "poolTimeout seconds" | change (8) |
| `ekbatan-py-examples/*/app.py`, `__main__.py` | the name `pool_timeout`, no unit | unchanged |
| `website/src/setup-guide/*/ekbatan.yaml` | no duration | unchanged |
| `docs/database/config-files.md` / `reference/config-files.mdx` | durations rule for `ekbatan.*` only | change (9) |
| `docs/database/sharding.md` / `reference/sharding.mdx` | pool table: "seconds" | change (9) |
| `docs/going-async.md` / `learn/async.mdx` | `poolTimeout: 5` | change (9) |
| `docs/wiring.md` / `reference/wiring.mdx` | `poolTimeout: 5` twice | change (9) |
| `docs/runtime/async.md` / `reference/runtime/async.mdx` | "`pool_timeout` 30 s", "0.5 s" | change (9) |
| `learn/complete-project-setup.mdx` (no docs twin) | "poolTimeout seconds" | change (9) |
| `docs/wiring-fastapi.md`, `docs/startup-and-shutdown.md` (+ pages), `learn/going-to-production.mdx` | the name only, no value | unchanged |
| `docs/jobs/*`, `docs/events/*` (+ pages) | jobs and handler durations, ISO already | unchanged |
| `DIVERGENCE.md` | pool knobs vs Hikari; config files table | no listed divergence changes; the pool table gains its missing `pool_timeout` row (no Java counterpart) |
| `docs/DRACULAS.md` #10, `docs/SHORTCOMINGS.md` | pool knobs, no unit | checked: still true |
| `docs/DECISIONS-TO-REVIEW.md` | - | new section (10) |
| ledgers and dracula/parity records (`docs/ASYNC-*`, `docs/parity-fix/*`, `docs/dracula/*`) | history | unchanged: records of their time |
