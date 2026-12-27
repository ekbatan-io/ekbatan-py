# Exact-numbers probes: Java encodes the awkward event Python reads

`tests/unit/test_streaming_exact_numbers.py` reads one Avro and one Protobuf message that Java's own
Kafka Connect transforms wrote from an outbox row holding the awkward event: a trailing zero, 18
and 50 decimals, 60 digits, an exponent, a negative, a whole number past 64 bits, the largest
64-bit one, a double, and text with Persian, an emoji, quotes, a backslash, a newline and a control
character. The row's `payload` and `action_params` are the text ekbatan-py writes for it,
`tests/fixtures/streaming/exact-numbers/input/`, the same values
`tests/integration/test_exact_numbers.py` sends through the databases.

| probe | runs | writes, under `$EKBATAN_EXACT_PROBE_DIR` |
| --- | --- | --- |
| `ParityExactNumbersAvroProbeTest.java` | `OutboxToAvroTransform` on the row | `avro/`: `awkward.bin`, the payload schema `AwkwardEvent.avsc` (each decimal with a schema it fits exactly), and the envelope schema `ActionEvent.avsc`; `avro-text/`: the same from `input/payload-text.json`, the event plus a decimal with 300 decimal places and NaN, Infinity and -Infinity doubles, with each decimal a `string` field |
| `ParityExactNumbersProtobufProbeTest.java` | `OutboxToProtobufTransform` on the row | `protobuf/`: `awkward.bin`, the payload descriptor set `AwkwardEvent.desc` (each decimal a `string` field), and the envelope's `ActionEvent.desc` |

The fixtures were written by a Java working tree whose Avro transform reads a payload's numbers
exactly; Ekbatan for Java 1.3.2's reads them as doubles, and its message would hold the rounded
values these tests refuse. `avro-text/` needs a Java working tree whose Avro transform puts a
number into a `string` field as its text and takes NaN and Infinity in a `double`, as the Protobuf
transform does (2026-12-27); 1.3.2's refuses that row.

## Running them

From the Java repository's root, with the input files in place:

```bash
PROBES=/path/to/ekbatan-py/parity-probes/exact-numbers
SMT=ekbatan-events/streaming/debezium-smt
OUT=/tmp/ekbatan-exact-probe
mkdir -p $OUT/input
cp /path/to/ekbatan-py/tests/fixtures/streaming/exact-numbers/input/*.json $OUT/input/
cp $PROBES/ParityExactNumbersAvroProbeTest.java \
   $SMT/avro/src/test/java/io/ekbatan/events/streaming/debeziumsmt/avro/
cp $PROBES/ParityExactNumbersProtobufProbeTest.java \
   $SMT/protobuf/src/test/java/io/ekbatan/events/streaming/debeziumsmt/protobuf/

EKBATAN_EXACT_PROBE_DIR=$OUT ./gradlew \
  :ekbatan-events-streaming-debezium-smt-avro:test --tests '*ParityExactNumbersAvroProbeTest' \
  :ekbatan-events-streaming-debezium-smt-protobuf:test --tests '*ParityExactNumbersProtobufProbeTest'

rm $SMT/avro/src/test/java/io/ekbatan/events/streaming/debeziumsmt/avro/ParityExactNumbersAvroProbeTest.java \
   $SMT/protobuf/src/test/java/io/ekbatan/events/streaming/debeziumsmt/protobuf/ParityExactNumbersProtobufProbeTest.java
```

Then copy `awkward.bin` and `AwkwardEvent.avsc` from `$OUT/avro` and `$OUT/avro-text`, and
`awkward.bin` and `AwkwardEvent.desc` from `$OUT/protobuf`, over
`tests/fixtures/streaming/exact-numbers/avro`, `.../avro-text` and `.../protobuf` here. The
envelope files are the ones `tests/fixtures/streaming/` already holds.
