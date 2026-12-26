# Running beside a Java service

Ekbatan also exists for Java. A Python service built with this framework and a Java service built
with Ekbatan for Java can work together, through one stream of events and one Redis. They never
share a database: each service owns its own. This page lists everything that has to line up for
them to work together.

**If every service you run is written in Python, you can skip this page.** Nothing here changes
how the framework behaves on its own.

The Java framework is [Ekbatan](https://github.com/ekbatan-io/ekbatan), documented at
[ekbatan-io.github.io/ekbatan](https://ekbatan-io.github.io/ekbatan/). The two are built so that
each can read what the other publishes:

| shared | what lines up |
| --- | --- |
| [streaming](#streaming-the-events) | the same Debezium transforms, each reading its own service's `events` table |
| [the `events` table](#the-events-table) | the same columns, so the transforms read either one |
| [event payloads](#event-payloads) | the same JSON, byte for byte |
| [ids](#ids) | the same uuid text, the same shard bits, the same sort order |
| [keyed locks](#keyed-locks) | the same lock, on one Redis |
| [traces and logs](#traces-and-logs) | the same span, metric and logger names |

## What to set

Only two things.

1. **One database per service.** A Java service and a Python service never share a database:
   not its tables, not its outbox, not its `scheduled_tasks`. Each writes its own `events` table,
   and each table is streamed to the broker on its own. The services meet on the broker. On
   MySQL and MariaDB that also means an `eventlog` name each, because `eventlog` is shared by
   every database on a server: set `eventlog-schema` in each service, such as `wallet_eventlog`
   in one and `orders_eventlog` in the other. Both frameworks read that key.
2. **The namespace.** Each service has its own, so a consumer can tell whose event it is reading.

## The `events` table

The Java transforms read the Python service's own `events` table, so its columns must be the ones
they expect. They are - the two tables were created side by side and compared:

| | the same in both? |
| --- | --- |
| column names, order, nullability | **yes** |
| PostgreSQL types | **yes** |
| MySQL types | **yes** (see below) |
| MariaDB `id`, `action_id` | **no**: `UUID` in Java, `CHAR(36)` here - the text a consumer reads is the same |
| schema | **yes**: both are `eventlog.events` - a schema in each database on PostgreSQL, a database of its own on the server on MySQL and MariaDB - and both take another name from `eventlog-schema` |
| index names | **no**: `idx_events_action_id` in Java, `ix_events_action_id` here - only a name |

**On MySQL** the Java migration adds `CHARACTER SET ascii` to the uuid columns. That makes the
indexes smaller; the text stored is the same.

The indexes are yours either way: both frameworks declare the table's columns and leave the
indexes to your migration - see [`events`](database/tables/events.md#indexes).

`event_notifications` and `scheduled_tasks` stay inside each service: fan-out, dispatch and the
jobs read their own service's rows only, so nothing in them has to line up.

## Ids

**A uuid is stored as hyphenated text**: `CHAR(36)` on MySQL and MariaDB, the native type on
PostgreSQL. That is what the Java framework writes too. Left to itself, SQLAlchemy would write a
uuid on MySQL as `CHAR(32)`, the hex digits with the hyphens taken out. Then a Java service
writing `d5143465-787a-...` and a Python service writing `d5143465787a...` could not be matched
on `model_id`, **and neither would notice**: every query succeeds and finds nothing.
`uuid_column()` avoids that.

**A sharded id carries its shard in the same bits** on both sides (the layout is on
[Sharding](database/sharding.md#self-describing-ids-shardedid)), so a consumer in either language
reads the shard out of an id in the other's event.

**Ids sort the same way.** Comparing two ids in Python (`<`, `sorted`) gives the order the Java
framework gives, because each half of the uuid is read as a signed number. Version 7 ids sort by
time either way. One surprise: a random `Id[...]` whose first digit is `8` to `f` sorts before
one starting `0` to `7`. That holds in both languages, but not in a database, which compares them
unsigned.

## Event payloads

The `payload` column holds the same text, byte for byte, that the Java framework writes for the
same event - checked over 50,000 values. So a Java handler reads an event a Python action wrote,
and the other way round.

- **Keys are camelCase**, in the order the fields are declared: `new_balance` is written
  `newBalance`.
- **`modelId` and `modelName` come first.** The Java handler builds the event straight from the
  payload and refuses one without them.
- **`event_type` is the event class's bare name**, `WalletMoneyDepositedEvent`. A consumer routes on
  it, so give an event the same class name on both sides.
- **Each value is written in the form the matching Java type uses**:

| Python value | Java type | written as |
| --- | --- | --- |
| `Decimal` | `BigDecimal` | a JSON number: `10.50`, `1E+3` |
| `float` | `double` | a number: `0.1`, `1.0E20` |
| `Instant` (`ekbatan.time`) | `Instant` | `"2025-01-01T00:00:00.120Z"` |
| `OffsetDateTime` | `OffsetDateTime` | `"2025-01-01T02:00:00+02:00"` |
| `LocalDateTime` | `LocalDateTime` | `"2025-01-01T10:00:00"` |
| `date`, `time`, `timedelta` | `LocalDate`, `LocalTime`, `Duration` | `"2025-01-01"`, `"10:00:00"`, `"PT1.5S"` |
| `bytes` | `byte[]` | base64: `"AQL/"` |
| an `Enum` | an enum | the member's name |
| `Id`, `ShardedId` | `Id`, `ShardedId` | `{"id": "...", "value": "..."}` |

**A time field says which Java type it is.** Python has one `datetime` class where Java has
three, so the type you declare the field with decides. Declare it `Instant`, `LocalDateTime` or
`OffsetDateTime` from `ekbatan.time`, matching the Java event's field.

- A time from the clock is an `Instant`: UTC digits with no zone attached. It is written with
  Java's trailing `Z`, the text Jackson writes for an `Instant`. Nothing else is needed.
- A field declared as plain `datetime` is refused when the action runs, and nothing is saved,
  rather than written in a form the Java side may refuse.
- Java's text reads back the same way: `"...Z"` read into an `Instant` field gives the UTC
  digits, with no zone attached.

On MySQL the event tables keep `action_params` and `payload` as text, so `50.00` is streamed as
`50.00` there too, whichever language wrote it. An `events` table made with MySQL's `JSON` type
still turns it into `50.0`, because that type keeps a number with a fraction as a double;
[Upgrading an existing MySQL database](database/tables/events.md#upgrading-an-existing-mysql-database)
moves it to text.

The full rules for writing and reading a payload are on
[Models and entities](concepts/models-and-entities.md#modelevent).

## Keyed locks

**On Redis**, the lock is stored the way Redisson stores it - Redisson being the Redis client the
Java framework's lock is built on:

- a hash at `ekbatan-lock:<key>`, with one field per holder;
- its expiry set to `max_hold`;
- on release, a `0` published on `redisson_lock__channel:{ekbatan-lock:<key>}`.

So a Java service and a Python service on one Redis keep each other out, and a release on one
side wakes a waiter on the other at once.

The PostgreSQL, MySQL and MariaDB providers lock inside one database. The two services never share
one, so to hold a lock across them, use Redis.

## Streaming the events

Debezium and Kafka Connect are Java programs, whatever language wrote the rows. The two
transforms - the plug-ins that turn each outbox row into a message - are `OutboxToAvroTransform`
and `OutboxToProtobufTransform`, JARs from the Java project. A Python service uses the same JARs,
pointed at its own `events` table, and gets the same messages a Java service gets from its own.
Nothing in your own service runs Java.

The JARs are not on a package index. Every release of the Java project attaches both, each with a
signature and SHA-256 checksums, on its
[releases page](https://github.com/ekbatan-io/ekbatan/releases):

| transform | JAR |
| --- | --- |
| `OutboxToAvroTransform` | `ekbatan-debezium-smt-avro-<version>.jar` |
| `OutboxToProtobufTransform` | `ekbatan-debezium-smt-protobuf-<version>.jar` |

Put each in its own directory under the Connect worker's `plugin.path`. The transform's envelope
schema goes on the worker as a file too:

- `ActionEvent.avsc` sits at the root of the Java project's `ekbatan-action-event-avro` jar;
- the compiled `ActionEvent.desc` sits at the root of `ekbatan-action-event-protobuf`.

Both jars are on Maven Central, in the group `io.github.ekbatan-io`. The transforms' full settings
are documented on
[the Java project's streaming page](https://ekbatan-io.github.io/ekbatan/reference/events/streaming/).

Because the payload JSON is the same text, an Avro or Protobuf schema written for one producer
encodes the other's rows unchanged, and a consumer in either language reads both. The rest of
the setup is on [Streaming](events/event-streaming.md).

## Traces and logs

**The span, attribute and metric names are the same** - `ekbatan.action.name` and the rest - so a
dashboard or an alert written for one service covers the other. The instrumentation scope is
`io.ekbatan.core` on both sides (each reports its own version), and the meter is
`io.ekbatan.events.localeventhandler`.

**Logger names are the Java class names** that log the same lines, such as
`io.ekbatan.core.action.ActionExecutor` - which is why they do not look like Python module paths.
A logging setting written for the Java service, like `io.ekbatan.core.action: DEBUG` or
`io.ekbatan: WARN`, applies here unchanged. The full list is on
[Observability](runtime/observability.md#loggers).

While a migration runs, its log lines carry `ekbatanShard` and `ekbatanTarget`, the same keys the
Java migrator puts in its logging context. Write `%(ekbatanShard)s` in a format string where the
Java pattern writes `%X{ekbatanShard}`.

## See also

- [Types across ports](types-across-ports.md) - what arrives unchanged, type by type
- [Framework tables](database/tables.md) - each table in full
- [Sharding](database/sharding.md) - the id layout
- [Keyed locks](database/keyed-locks.md) - the providers
- [Streaming](events/event-streaming.md) - Debezium and the topics
