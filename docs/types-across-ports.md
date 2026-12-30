# Types across ports

Ekbatan exists for Python, Java and Rust. A service written with any of them can read the events
another one writes: through Debezium from the event tables, as JSON, Avro or Protobuf messages. This
page lists, type by type, what arrives exactly as it was sent, and the few things that don't.

**If every service you run is written in Python,** only [Python's own limits](#pythons-own-limits)
and [the databases](#the-databases) apply to you.

## The short version

- Use UTC times ([`Instant`](concepts/models-and-entities.md#modelevent)) for moments, `Decimal`
  for money, and text for a number that needs more digits than a decimal holds.
- Everything in the table below arrives unchanged in every direction between Python, Java and
  Rust, unless its row says otherwise.

## Type by type

| Python | Java | Rust | Arrives unchanged? |
| --- | --- | --- | --- |
| `str` | `String` | `String` | Yes, at any length. PostgreSQL refuses the zero character, see [the databases](#the-databases). |
| `int` | `long` | `i64` | Yes, up to Java's `long` range. Python reads a bigger one, up to 4,300 digits; Java refuses it in a `long`. |
| `Decimal` | `BigDecimal` | `Decimal` | Yes between Python and Java, every digit. A Rust `Decimal` holds 28 significant digits and refuses a longer number; a Rust `BigDecimal` keeps every digit. Java refuses a number longer than 1,000 characters when it reads one, today. |
| `float` | `double` | `f64` | Yes, including `NaN`, `Infinity` and `-Infinity`, which all three write as the text `"NaN"`, `"Infinity"` and `"-Infinity"`. |
| `Instant` | `Instant` | `DateTime<Utc>` | Yes. Python keeps microseconds: nanoseconds from Java or Rust are cut. |
| `LocalDateTime` | `LocalDateTime` | `NaiveDateTime` | Yes, to the microsecond in Python. |
| `OffsetDateTime` | `OffsetDateTime` | `DateTime<FixedOffset>` | Python and Rust keep the offset. Java gives the time back in UTC unless its Jackson mapper has `DateTimeFeature.ADJUST_DATES_TO_CONTEXT_TIME_ZONE` turned off. |
| `date`, `time` | `LocalDate`, `LocalTime` | `NaiveDate`, `NaiveTime` | Yes. |
| `timedelta` | `Duration` | `TimeDelta` | Yes, as text such as `PT1.5S`. Python keeps microseconds. |
| `bytes` | `byte[]` | `Vec<u8>` | Yes, as base64. |
| an `Enum` | an enum | an enum | Yes, by name. A Rust enum without `rename_all` writes a variant as spelled, `Red`, which Python and Java refuse where their enum has `RED`. |
| `UUID`, `Id`, `ShardedId` | `UUID`, `Id`, `ShardedId` | `Uuid`, `Id`, `ShardedId` | Yes. |

## Zone names

A time is written with its offset, such as `+03:30`, never with a zone name such as `Asia/Tehran`.
The name, and with it the daylight-saving rules, does not travel. When the zone matters, keep its
name in a field of its own:

```python
@dataclass(frozen=True, kw_only=True)
class PickupBooked(ModelEvent["Booking"]):
    pickup_at: OffsetDateTime
    zone: str  # "Asia/Tehran"
```

## More digits than a decimal holds

Carry the number as text, in a `str` field. Text arrives unchanged in every port and every format,
at any length, so nothing is rounded or refused on the way.

## Python's own limits

- **Microseconds.** A time or a duration with nanoseconds, from Java or Rust, is read with the
  nanoseconds cut: `...00.123456789Z` is read as `...00.123456`. Nothing warns.
- **Whole numbers up to 4,300 digits.** A longer one in an `int` field is refused, both when an
  event is written and when one is read; that is Python's own limit for turning an `int` into
  text and back. A `Decimal` field has no such limit.
- **Years 1 to 9999.** A time in year 10000 or later is refused when it is read.
- **Durations up to 999,999,999 days.** A longer one is refused when it is read.
- **Text in a number field** is read the way Java reads it: `"5"` into an `int` is 5, and `"5.0"`,
  `"1e3"`, `"abc"` and `true` are refused. Empty text is `None` when the field is declared
  `| None`.

## Avro and Protobuf

- **JSON** carries the text exactly as it was written.
- **Avro**: a `timestamp-micros` field keeps times to the microsecond only, between any two
  services, Java to Java too; a `timestamp-nanos` field keeps nanoseconds, which fastavro hands
  over as a plain number. A
  decimal comes back at the scale its schema names: `120.50` in a `decimal(38,18)` arrives as
  `120.500000000000000000`, the same number. A decimal with more places than the schema has is
  refused, not rounded. A decimal with no limit on its decimal places goes in a `string` field,
  which receives the number's text, as in Protobuf, and a `double` takes `NaN`, `Infinity` and
  `-Infinity`. Both arrive with Java's next release: 1.3.2's Avro transform refuses a number in a
  `string` field, and NaN or Infinity in a `double`.
- **Protobuf** has no decimal type: put a decimal in a `string` field and it arrives as written.
  An empty list and a missing list arrive the same. A number that can be `None` needs `optional`
  (or a wrapper type such as `DoubleValue`): a plain number field turns `None` into `0`.
- **An enum name the schema lacks**, or one in the wrong case, is refused by both transforms,
  naming the field. In Protobuf that arrives with Java's next release: 1.3.2's Protobuf
  transform gives the field the enum's first value instead.

## The databases

- **PostgreSQL refuses text that contains the zero character** (`\u0000`). The whole action
  fails, in every port.
- **On PostgreSQL, `-0.0` in a `float` comes back as `0.0`.**

## Brokers

Kafka is the broker these messages have been run through, end to end. Pulsar (Debezium Server's
Pulsar sink, or Pulsar IO) is expected to work the same way, because nothing in a message depends
on the broker, but it has not been tested.

## See also

- [Running beside a Java service](beside-java.md) - everything else that lines up between the two
- [Models and entities](concepts/models-and-entities.md#modelevent) - how a payload is written and
  read
- [Streaming](events/event-streaming.md) - Debezium and the topics
