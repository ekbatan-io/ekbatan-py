package io.ekbatan.events.streaming.debeziumsmt.protobuf;

import com.google.protobuf.DescriptorProtos.DescriptorProto;
import com.google.protobuf.DescriptorProtos.FieldDescriptorProto;
import com.google.protobuf.DescriptorProtos.FileDescriptorProto;
import com.google.protobuf.DescriptorProtos.FileDescriptorSet;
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
 * A parity probe for ekbatan-py, not a test of this repository: Java's own
 * OutboxToProtobufTransform encodes the awkward event, whose payload and params text ekbatan-py
 * wrote, into the message the Python reader is checked against. Copied into this module, run, and
 * removed again - see ekbatan-py/parity-probes/exact-numbers/README.md.
 */
class ParityExactNumbersProtobufProbeTest {

    static final Instant STARTED = Instant.parse("2026-07-31T10:15:30.123456Z");
    static final Instant COMPLETED = Instant.parse("2026-07-31T10:15:31.654321Z");
    static final Instant EVENT = Instant.parse("2026-07-31T10:15:31.500000Z");

    @Test
    void write_the_fixtures() throws Exception {
        var root = Path.of(System.getenv("EKBATAN_EXACT_PROBE_DIR"));
        var out = root.resolve("protobuf");
        Files.createDirectories(out);
        var envelope = Path.of(System.getProperty("ekbatan.actionEventDescriptor"));
        Files.copy(envelope, out.resolve("ActionEvent.desc"), StandardCopyOption.REPLACE_EXISTING);

        // wallet.proto.AwkwardEvent, as protoc would declare it: every decimal and the whole
        // number past 64 bits as a string - protobuf has no decimal - the rest as their own type.
        var message = DescriptorProto.newBuilder().setName("AwkwardEvent");
        String[] strings = {
            "model_id", "model_name", "trailing_zero", "eighteen_decimals", "fifty_decimals", "sixty_digits",
            "tiny", "negative", "huge_whole"
        };
        int number = 1;
        for (var name : strings) {
            message.addField(field(name, number++, FieldDescriptorProto.Type.TYPE_STRING));
        }
        message.addField(field("largest_long", number++, FieldDescriptorProto.Type.TYPE_INT64));
        message.addField(field("a_double", number++, FieldDescriptorProto.Type.TYPE_DOUBLE));
        message.addField(field("text", number, FieldDescriptorProto.Type.TYPE_STRING));
        var payloadFile = FileDescriptorProto.newBuilder()
                .setName("wallet_awkward_event.proto")
                .setPackage("wallet.proto")
                .setSyntax("proto3")
                .addMessageType(message)
                .build();
        var payloadDescriptor = out.resolve("AwkwardEvent.desc");
        try (var stream = Files.newOutputStream(payloadDescriptor)) {
            FileDescriptorSet.newBuilder().addFile(payloadFile).build().writeTo(stream);
        }

        var transform = new OutboxToProtobufTransform<SourceRecord>();
        transform.configure(Map.of(
                OutboxToProtobufTransform.ACTION_EVENT_DESCRIPTOR_CONFIG, envelope.toString(),
                OutboxToProtobufTransform.PAYLOAD_DESCRIPTORS_CONFIG,
                "wallet.proto.AwkwardEvent:" + payloadDescriptor));

        var params = Files.readString(root.resolve("input/params.json"));
        var payload = Files.readString(root.resolve("input/payload.json"));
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

    /** snake_case, with protoc's camelCase JSON name, which the payload's keys are. */
    static FieldDescriptorProto field(String name, int number, FieldDescriptorProto.Type type) {
        var parts = name.split("_");
        var json = new StringBuilder(parts[0]);
        for (int i = 1; i < parts.length; i++) {
            json.append(Character.toUpperCase(parts[i].charAt(0))).append(parts[i].substring(1));
        }
        return FieldDescriptorProto.newBuilder()
                .setName(name)
                .setNumber(number)
                .setType(type)
                .setLabel(FieldDescriptorProto.Label.LABEL_OPTIONAL)
                .setJsonName(json.toString())
                .build();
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
