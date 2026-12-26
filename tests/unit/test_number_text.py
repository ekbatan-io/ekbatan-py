"""A number field reads what Java's Jackson reads into the matching Java type, and refuses what
it refuses.

`tests/fixtures/number_text/java.out` is Jackson 3.1.8 - the version Ekbatan for Java builds with -
reading each value of `input.txt` into a `long`, a `Long`, a `double`, a `Double` and a
`BigDecimal`, the way Java's local event handler reads a payload (`NumberText.java`; `run.sh`
records it again). Each line is checked against `decode` here, field type for field type:

| Java | Python |
| --- | --- |
| `long` | `int` |
| `Long` | `int \\| None` |
| `double` | `float` |
| `Double` | `float \\| None` |
| `BigDecimal` | `Decimal` |

Two differences are kept on purpose and listed in `KEPT`: a Python `int` has no upper limit, so a
whole number too big for a Java `long` is read rather than refused; and a JSON `null` in a field
not declared `| None` is left `None` - Python has no field that cannot hold one.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest

from ekbatan._json import _java_double, decode, loads
from ekbatan.errors import ValidationError

HERE = pathlib.Path(__file__).resolve().parent.parent / "fixtures" / "number_text"


@dataclass(frozen=True)
class AsLong:
    v: int


@dataclass(frozen=True)
class AsBoxedLong:
    v: int | None


@dataclass(frozen=True)
class AsDouble:
    v: float


@dataclass(frozen=True)
class AsBoxedDouble:
    v: float | None


@dataclass(frozen=True)
class AsBigDecimal:
    v: Decimal


FIELDS: dict[str, type] = {
    "long": AsLong,
    "Long": AsBoxedLong,
    "double": AsDouble,
    "Double": AsBoxedDouble,
    "BigDecimal": AsBigDecimal,
}

#: (field, value) pairs where this port reads on purpose what Java refuses.
KEPT = {
    ("long", "123456789012345678901234567890"),
    ("Long", "123456789012345678901234567890"),
    ("long", "null"),
    ("double", "null"),
}


def _cases() -> list[tuple[str, str, str]]:
    cases = []
    for line in (HERE / "java.out").read_text().splitlines():
        _, field, rest = line.split(" ", 2)
        value, java = rest.rsplit(" ", 1)
        cases.append((field, value, java))
    return cases


def _shown(value: Any) -> str:
    """The value as the Java probe prints it."""
    if value is None:
        return "null"
    if isinstance(value, int):
        return f"Long:{value}"
    if isinstance(value, float):
        return "Double:" + _java_double(value).strip('"')
    return f"BigDecimal:{value}"


def _python(field: str, value: str) -> str:
    try:
        read = decode(FIELDS[field], {"v": loads(value)})
    except ValidationError:
        return "REFUSED"
    return _shown(read.v)


CASES = _cases()


def test_the_recording_covers_every_value_in_every_field():
    values = (HERE / "input.txt").read_text().splitlines()
    assert len(CASES) == len(values) * len(FIELDS) == 270


@pytest.mark.parametrize(("field", "value", "java"), CASES, ids=[f"{f} {v}" for f, v, _ in CASES])
def test_a_number_field_reads_what_jackson_reads(field, value, java):
    if (field, value) in KEPT:
        pytest.skip("kept on purpose, see KEPT")
    assert _python(field, value) == java


def test_the_kept_differences_are_still_the_only_ones():
    """If one of them starts matching, it leaves the list."""
    java = {(f, v): j for f, v, j in CASES}
    for field, value in KEPT:
        assert _python(field, value) != java[(field, value)], (field, value)


@pytest.mark.parametrize(
    ("hint", "value", "expected"),
    [
        (AsLong, "5", 5),
        (AsLong, 5.99, 5),
        (AsDouble, "5", 5.0),
        (AsBigDecimal, "5", Decimal("5")),
    ],
)
def test_text_in_a_number_field_becomes_the_number(hint, value, expected):
    read = decode(hint, {"v": value})
    assert read.v == expected
    assert type(read.v) is type(expected)


@pytest.mark.parametrize("hint", [AsLong, AsDouble, AsBigDecimal])
@pytest.mark.parametrize("value", ["abc", True, "1_0"])
def test_what_jackson_refuses_is_refused_naming_the_field(hint, value):
    with pytest.raises(ValidationError, match=r"\.v: cannot read"):
        decode(hint, {"v": value})
