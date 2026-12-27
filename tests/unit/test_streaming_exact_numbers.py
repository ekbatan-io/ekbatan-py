"""The awkward event's numbers, read from the Avro and Protobuf messages Java's transforms wrote.

The fixtures were written by Java itself: `parity-probes/exact-numbers/` holds the probes that ran
Java's `OutboxToAvroTransform` and `OutboxToProtobufTransform` on one outbox row whose `payload`
and `action_params` are the text ekbatan-py writes for the awkward event (`input/`), the same
values `tests/integration/test_exact_numbers.py` sends through the databases. A trailing zero,
18 and 50 decimals, 60 digits, an exponent, a negative, a whole number past 64 bits, the largest
64-bit one, a double, and text with Persian, an emoji, quotes, a backslash, a newline and a
control character: none may change on the way to a consumer.
"""

from __future__ import annotations

import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

from ekbatan._json import loads
from ekbatan.streaming import ActionEvent, read_avro_payload

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "streaming" / "exact-numbers"

TEXT = 'Persian: \u0633\u0644\u0627\u0645, emoji: \U0001f642, "q" \\ \n \u0001'

#: Each value as written, and the type a reader gives it: a number with a fraction or an exponent
#: is a `Decimal`, a whole one an `int`.
WRITTEN: dict[str, Any] = {
    "trailingZero": Decimal("120.50"),
    "eighteenDecimals": Decimal("0.123456789012345678"),
    "fiftyDecimals": Decimal("3.14159265358979323846264338327950288419716939937510"),
    "sixtyDigits": Decimal("123456789012345678901234567890.123456789012345678901234567890"),
    "tiny": Decimal("1E-7"),
    "negative": Decimal("-0.01"),
    "hugeWhole": 2**70,
    "largestLong": 9223372036854775807,
    "aDouble": Decimal("0.1"),
    "text": TEXT,
}


def assert_exact(got: Any, want: Any, where: str) -> None:
    """The same value, of the same type, written the same way: `120.50` is not `120.5`."""
    assert type(got) is type(want), f"{where}: {type(got).__name__}, wanted {type(want).__name__}"
    assert got == want and str(got) == str(want), f"{where}: {got!r}, wanted {want!r}"


def test_the_probe_input_is_the_awkward_event() -> None:
    params = loads((FIXTURES / "input" / "params.json").read_text(encoding="utf-8"))
    for key, want in WRITTEN.items():
        assert_exact(params[key], want, key)


def test_avro_keeps_every_number() -> None:
    event = ActionEvent.from_avro((FIXTURES / "avro" / "awkward.bin").read_bytes())
    for key, want in WRITTEN.items():
        assert_exact(event.action_params[key], want, f"action_params.{key}")

    assert isinstance(event.payload, bytes)
    schema = json.loads((FIXTURES / "avro" / "AwkwardEvent.avsc").read_text())
    payload = read_avro_payload(event.payload, schema)
    # Avro's own types: a decimal field as a Decimal with the schema's scale - which fits each
    # value exactly - the whole number past 64 bits as a decimal of scale 0, a double a float.
    for key, want in {**WRITTEN, "hugeWhole": Decimal(2**70), "aDouble": 0.1}.items():
        assert_exact(payload[key], want, f"payload.{key}")


def protobuf_payload_type() -> type[Any]:
    """`wallet.proto.AwkwardEvent`, built from the descriptor set the probe gave Java's
    transform - the way a consumer without generated code gets a message class."""
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    files_ = descriptor_pb2.FileDescriptorSet.FromString(
        (FIXTURES / "protobuf" / "AwkwardEvent.desc").read_bytes()
    )
    pool = descriptor_pool.DescriptorPool()
    for file in files_.file:
        pool.Add(file)
    kind: type[Any] = message_factory.GetMessageClass(
        pool.FindMessageTypeByName("wallet.proto.AwkwardEvent")
    )
    return kind


def test_protobuf_keeps_every_number_a_string_field_holds() -> None:
    event = ActionEvent.from_protobuf((FIXTURES / "protobuf" / "awkward.bin").read_bytes())
    for key, want in WRITTEN.items():
        assert_exact(event.action_params[key], want, f"action_params.{key}")

    assert isinstance(event.payload, bytes)
    payload = protobuf_payload_type().FromString(event.payload)
    # Protobuf has no decimal: each one is a string field, holding the number's own text.
    assert (
        payload.trailing_zero,
        payload.eighteen_decimals,
        payload.fifty_decimals,
        payload.sixty_digits,
        payload.tiny,
        payload.negative,
        payload.huge_whole,
    ) == (
        "120.50",
        "0.123456789012345678",
        "3.14159265358979323846264338327950288419716939937510",
        "123456789012345678901234567890.123456789012345678901234567890",
        "1E-7",
        "-0.01",
        "1180591620717411303424",
    )
    assert payload.largest_long == 9223372036854775807
    assert payload.a_double == 0.1
    assert payload.text == TEXT


#: The `avro-text` message: the same event, with each decimal in a `string` field, as a schema
#: declares a decimal with no limit on its decimal places, plus one with 300 decimal places. Java's
#: transform puts the number's own text there, the text a Protobuf `string` field holds.
AS_TEXT: dict[str, str] = {
    "trailingZero": "120.50",
    "eighteenDecimals": "0.123456789012345678",
    "fiftyDecimals": "3.14159265358979323846264338327950288419716939937510",
    "sixtyDigits": "123456789012345678901234567890.123456789012345678901234567890",
    "tiny": "1E-7",
    "negative": "-0.01",
    "hugeWhole": "1180591620717411303424",
    "unlimitedDecimal": "0." + "1234567890" * 30,
}


def test_the_text_probe_input_is_the_awkward_event_and_more() -> None:
    payload = (FIXTURES / "input" / "payload-text.json").read_text(encoding="utf-8")
    for key, text in AS_TEXT.items():
        assert f'"{key}":{text}' in payload, key
    for key, text in {
        "notANumber": "NaN",
        "plusInfinity": "Infinity",
        "minusInfinity": "-Infinity",
    }.items():
        assert f'"{key}":"{text}"' in payload, key


def test_avro_string_fields_keep_each_numbers_text() -> None:
    event = ActionEvent.from_avro((FIXTURES / "avro-text" / "awkward.bin").read_bytes())
    assert isinstance(event.payload, bytes)
    schema = json.loads((FIXTURES / "avro-text" / "AwkwardEvent.avsc").read_text())
    payload = read_avro_payload(event.payload, schema)
    # A string field is text: the number's own text, as written - the same as Protobuf's.
    for key, text in AS_TEXT.items():
        assert_exact(payload[key], text, f"payload.{key}")
    assert payload["largestLong"] == 9223372036854775807
    assert payload["aDouble"] == 0.1
    assert payload["text"] == TEXT


def test_avro_doubles_hold_nan_and_infinity() -> None:
    event = ActionEvent.from_avro((FIXTURES / "avro-text" / "awkward.bin").read_bytes())
    assert isinstance(event.payload, bytes)
    schema = json.loads((FIXTURES / "avro-text" / "AwkwardEvent.avsc").read_text())
    payload = read_avro_payload(event.payload, schema)
    assert isinstance(payload["notANumber"], float) and math.isnan(payload["notANumber"])
    assert payload["plusInfinity"] == math.inf
    assert payload["minusInfinity"] == -math.inf
