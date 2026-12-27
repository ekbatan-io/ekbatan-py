package io.ekbatan.events.streaming.debeziumsmt.avro;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.time.Instant;
import java.util.Map;
import org.apache.kafka.connect.data.Schema;
import org.apache.kafka.connect.data.SchemaBuilder;
import org.apache.kafka.connect.data.Struct;
import org.apache.kafka.connect.source.SourceRecord;
import org.junit.jupiter.api.Test;

/**
 * A parity probe for ekbatan-py, not a test of this repository: Java's own OutboxToAvroTransform
 * encodes the awkward event, whose payload and params text ekbatan-py wrote, into the message the
 * Python reader is checked against. Copied into this module, run, and removed again - see
 * ekbatan-py/parity-probes/exact-numbers/README.md.
 */
class ParityExactNumbersAvroProbeTest {

    static final Instant STARTED = Instant.parse("2026-07-31T10:15:30.123456Z");
    static final Instant COMPLETED = Instant.parse("2026-07-31T10:15:31.654321Z");
    static final Instant EVENT = Instant.parse("2026-07-31T10:15:31.500000Z");

    /** Each decimal with a schema it fits exactly; the whole number past 64 bits as a decimal. */
    static final String PAYLOAD_SCHEMA = """
            {
              "type": "record",
              "name": "AwkwardEvent",
              "namespace": "wallet.avro",
              "fields": [
                {"name": "modelId", "type": "string"},
                {"name": "modelName", "type": "string"},
                {"name": "trailingZero", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 5, "scale": 2}},
                {"name": "eighteenDecimals", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 18, "scale": 18}},
                {"name": "fiftyDecimals", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 51, "scale": 50}},
                {"name": "sixtyDigits", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 60, "scale": 30}},
                {"name": "tiny", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 7, "scale": 7}},
                {"name": "negative", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 3, "scale": 2}},
                {"name": "hugeWhole", "type":
                  {"type": "bytes", "logicalType": "decimal", "precision": 22, "scale": 0}},
                {"name": "largestLong", "type": "long"},
                {"name": "aDouble", "type": "double"},
                {"name": "text", "type": "string"}
              ]
            }
            """;

    /**
     * The same event with each decimal in a {@code string} field, as a schema declares a decimal with
     * no limit on its decimal places, plus one with 300 decimal places and three doubles Jackson
     * writes as text: NaN, Infinity and -Infinity. Needs a Java transform that takes a number in a
     * string field and those three texts in a double, which Ekbatan for Java 1.3.2's refuses.
     */
    static final String TEXT_PAYLOAD_SCHEMA = """
            {
              "type": "record",
              "name": "AwkwardEvent",
              "namespace": "wallet.avro",
              "fields": [
                {"name": "modelId", "type": "string"},
                {"name": "modelName", "type": "string"},
                {"name": "trailingZero", "type": "string"},
                {"name": "eighteenDecimals", "type": "string"},
                {"name": "fiftyDecimals", "type": "string"},
                {"name": "sixtyDigits", "type": "string"},
                {"name": "tiny", "type": "string"},
                {"name": "negative", "type": "string"},
                {"name": "hugeWhole", "type": "string"},
                {"name": "largestLong", "type": "long"},
                {"name": "aDouble", "type": "double"},
                {"name": "text", "type": "string"},
                {"name": "unlimitedDecimal", "type": "string"},
                {"name": "notANumber", "type": "double"},
                {"name": "plusInfinity", "type": "double"},
                {"name": "minusInfinity", "type": "double"}
              ]
            }
            """;

    @Test
    void write_the_text_fixture() throws Exception {
        write(Path.of(System.getenv("EKBATAN_EXACT_PROBE_DIR")), "avro-text", TEXT_PAYLOAD_SCHEMA, "payload-text.json");
    }

    @Test
    void write_the_fixtures() throws Exception {
        write(Path.of(System.getenv("EKBATAN_EXACT_PROBE_DIR")), "avro", PAYLOAD_SCHEMA, "payload.json");
    }

    static void write(Path root, String folder, String payloadSchemaText, String payloadFile) throws Exception {
        var out = root.resolve(folder);
        Files.createDirectories(out);
        var envelope = Path.of(System.getProperty("ekbatan.actionEventSchema"));
        Files.copy(envelope, out.resolve("ActionEvent.avsc"), StandardCopyOption.REPLACE_EXISTING);
        var payloadSchema = out.resolve("AwkwardEvent.avsc");
        Files.writeString(payloadSchema, payloadSchemaText);

        var transform = new OutboxToAvroTransform<SourceRecord>();
        transform.configure(Map.of(
                OutboxToAvroTransform.ACTION_EVENT_SCHEMA_CONFIG, envelope.toString(),
                OutboxToAvroTransform.SCHEMAS_CONFIG, "wallet.avro.AwkwardEvent:" + payloadSchema));

        var params = Files.readString(root.resolve("input/params.json"));
        var payload = Files.readString(root.resolve("input/" + payloadFile));
        var row = row(params, payload);
        var envelopeSchema = SchemaBuilder.struct()
                .name("debezium.Envelope")
                .field("after", row.schema())
                .field("op", Schema.STRING_SCHEMA)
                .build();
        var record = new SourceRecord(
                Map.of(), Map.of(), "topic", envelopeSchema, new Struct(envelopeSchema).put("after", row).put("op", "c"));
        Files.write(out.resolve("awkward.bin"), (byte[]) transform.apply(record).value());
    }

    /** A row as Debezium's PostgreSQL connector sends it: micro timestamps, the JSON as text. */
    static Struct row(String params, String payload) {
        var micros = new SchemaBuilder(Schema.Type.INT64).name("io.debezium.time.MicroTimestamp").build();
        var schema = SchemaBuilder.struct()
                .name("eventlog.events.Value")
                .field("id", Schema.STRING_SCHEMA)
                .field("namespace", Schema.STRING_SCHEMA)
                .field("action_id", Schema.STRING_SCHEMA)
                .field("action_name", Schema.STRING_SCHEMA)
                .field("action_params", Schema.STRING_SCHEMA)
                .field("started_date", micros)
                .field("completion_date", micros)
                .field("model_id", Schema.OPTIONAL_STRING_SCHEMA)
                .field("model_type", Schema.OPTIONAL_STRING_SCHEMA)
                .field("event_type", Schema.OPTIONAL_STRING_SCHEMA)
                .field("payload", Schema.OPTIONAL_STRING_SCHEMA)
                .field("event_date", micros)
                .field("delivered", Schema.BOOLEAN_SCHEMA)
                .build();
        return new Struct(schema)
                .put("id", "0198f4a2-1c3d-7e4f-8a9b-0c1d2e3f4a6b")
                .put("namespace", "wallet")
                .put("action_id", "0198f4a2-1c3d-7e4f-8a9b-0c1d2e3f4a6c")
                .put("action_name", "AwkwardAction")
                .put("action_params", params)
                .put("started_date", micros(STARTED))
                .put("completion_date", micros(COMPLETED))
                .put("model_id", "wallet-1")
                .put("model_type", "Wallet")
                .put("event_type", "AwkwardEvent")
                .put("payload", payload)
                .put("event_date", micros(EVENT))
                .put("delivered", false);
    }

    static long micros(Instant instant) {
        return instant.getEpochSecond() * 1_000_000L + instant.getNano() / 1_000L;
    }
}
