"""The JSON of action params and event payloads - the same text Java's Ekbatan writes.

The outbox is read by things that are not this process: a Java service sharing the table, a
Debezium connector, a CDC pipeline. So the text is the one Ekbatan's default Jackson 3 mapper
(``JsonMapper.builder().build()``) writes for the same object, byte for byte, measured against
Jackson in ``parity-probes/G-domain-model/``:

- **keys** are Java's field names: a dataclass field ``new_balance`` is written ``newBalance``
  (:func:`json_name`), in declaration order, as Jackson writes a record or a ``@JsonCreator``
  class. A map keeps its own keys, in insertion order. Nothing is sorted.
- **numbers**: a ``Decimal`` is a JSON number in Java's ``BigDecimal.toString()`` form (``10.50``,
  ``1E+3``); a ``float`` is a number in Java's ``Double.toString()`` form (``0.1``, ``1.0E20``).
- **times**: a ``datetime`` is written as the kind its field is **declared**
  (:mod:`ekbatan.time`): an ``Instant`` - naive UTC digits - as Java's ``Instant``
  (``2025-01-01T00:00:00.120Z``), a ``LocalDateTime`` as Java's (``...10:00:00.12``), an
  ``OffsetDateTime`` with its offset (``...02:00:00+02:00``). A field declared plain
  ``datetime``, or a ``datetime`` nothing declares (a ``dict[str, Any]`` value), is refused:
  Python has one class for the three, and only the declaration says which a Java reader gets.
  ``date``, ``time`` and ``timedelta`` as ``LocalDate``, ``LocalTime`` and ``Duration``.
- **bytes** are base64; **an enum** is its name; **a uuid** its text.
- **a typed value** is Jackson's shape for Java's ``TypedValue``: ``{"value": ...}``, and
  ``{"id": ..., "value": ...}`` for ``Id`` and ``ShardedId``.

Reading parses every JSON number with a fraction as a ``Decimal``, so nothing is lost on the
way in, and :func:`decode` rebuilds each field as its declared type.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import math
import re
import types
import typing
import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal
from enum import Enum
from typing import Any

from .errors import ValidationError
from .time import Instant, LocalDateTime, OffsetDateTime

__all__ = [
    "canonical",
    "canonical_event",
    "column_dumps",
    "decode",
    "dumps",
    "json_name",
    "loads",
]


def json_name(name: str) -> str:
    """A Python field name as Java spells the same field: ``new_balance`` -> ``newBalance``.

    Each underscore followed by a letter or digit is dropped and the next character raised.
    Leading and trailing underscores are kept, and a name already in camelCase is unchanged.
    """
    return _CAMEL.sub(lambda m: m.group(1).upper(), name)


_CAMEL = re.compile(r"(?<=[^_])_([0-9A-Za-z])")


#: Keyed by class and never invalidated - a dataclass's fields are fixed at definition.
_FIELDS: dict[type, tuple[tuple[str, str], ...]] = {}


def _json_fields(target: type) -> tuple[tuple[str, str], ...]:
    """``(field name, json key)`` for every field of a dataclass, in declaration order."""
    cached = _FIELDS.get(target)
    if cached is not None:
        return cached
    pairs = tuple((f.name, json_name(f.name)) for f in dataclasses.fields(target))
    seen: dict[str, str] = {}
    for name, key in pairs:
        if key in seen:
            raise ValidationError(
                f"{target.__name__}: fields {seen[key]!r} and {name!r} are both written as "
                f"{key!r} in JSON; rename one"
            )
        seen[key] = name
    _FIELDS[target] = pairs
    return pairs


class _Undeclared:
    """No declared type is known for a value: a bare value, or one inside ``dict[str, Any]``."""

    __slots__ = ("why",)

    def __init__(self, why: str | None = None) -> None:
        self.why = why

    def __repr__(self) -> str:
        return "<undeclared>"


class _SeveralKinds:
    """A declared union naming more than one time kind (``Instant | LocalDateTime``): a
    ``datetime`` fits each, so the declaration does not say which it is."""

    __slots__ = ("kinds",)

    def __init__(self, kinds: list[Any]) -> None:
        self.kinds = kinds

    def message(self, where: str) -> str:
        names = " | ".join(getattr(k, "__name__", str(k)) for k in self.kinds)
        return (
            f"{where} is declared as more than one kind ({names}); pick one - "
            "Instant, LocalDateTime or OffsetDateTime (ekbatan.time)"
        )


_UNDECLARED = _Undeclared()

#: The three kinds a ``datetime`` field may be declared, and plain ``datetime`` itself.
_KINDS: tuple[Any, ...] = (Instant, LocalDateTime, OffsetDateTime)

#: Each dataclass's field types, read once with ``typing.get_type_hints``. ``None`` with the
#: reason when they cannot be read - a type imported only under ``TYPE_CHECKING``.
_HINTS: dict[type, tuple[dict[str, Any], str | None]] = {}


def _hints(target: type) -> tuple[dict[str, Any], str | None]:
    cached = _HINTS.get(target)
    if cached is None:
        try:
            cached = (typing.get_type_hints(target), None)
        except Exception as error:  # a NameError, usually
            cached = (
                {},
                f"its annotations cannot be read ({type(error).__name__}: {error}) - is a type "
                f"imported only under TYPE_CHECKING?",
            )
        _HINTS[target] = cached
    return cached


def _field_hint(target: type, name: str) -> Any:
    hints, why = _hints(target)
    return hints[name] if name in hints else _Undeclared(why)


def _owner(target: type) -> str:
    from .domain import ModelEvent

    return "event" if issubclass(target, ModelEvent) else "dataclass"


def _kind(hint: Any) -> Any:
    """The label a ``datetime``'s declared type comes down to: one of :data:`_KINDS`,
    ``datetime`` itself, or :data:`_UNDECLARED`. A ``NewType`` of a label is that label."""
    seen = 0
    while seen < 16:
        seen += 1
        if any(hint is k for k in _KINDS) or hint is datetime:
            return hint
        supertype = getattr(hint, "__supertype__", None)
        if supertype is None:
            break
        hint = supertype
    return _UNDECLARED


def _resolve(hint: Any, value: Any) -> Any:
    """The part of a declared type that describes ``value``: ``Annotated`` and type aliases
    unwrapped, and from a union the one member the value can be."""
    for _ in range(16):
        if isinstance(hint, typing.TypeAliasType):
            hint = hint.__value__
            continue
        origin = typing.get_origin(hint)
        if origin is typing.Annotated:
            hint = typing.get_args(hint)[0]
            continue
        if origin in (typing.Union, types.UnionType):
            members = [a for a in typing.get_args(hint) if a is not type(None)]
            if len(members) == 1:
                hint = members[0]
                continue
            fitting = [m for m in members if _could_be(value, m)]
            if len(fitting) == 1:
                hint = fitting[0]
                continue
            kinds = _time_kinds(fitting)
            return _SeveralKinds(kinds) if len(kinds) > 1 else _UNDECLARED
        break
    return hint


def _time_kinds(members: Sequence[Any]) -> list[Any]:
    """The distinct time kinds (or plain ``datetime``) among a union's members, in order."""
    kinds: list[Any] = []
    for member in members:
        while isinstance(member, typing.TypeAliasType) or (
            typing.get_origin(member) is typing.Annotated
        ):
            member = (
                member.__value__
                if isinstance(member, typing.TypeAliasType)
                else typing.get_args(member)[0]
            )
        kind = _kind(member)
        if kind is not _UNDECLARED and not any(kind is k for k in kinds):
            kinds.append(kind)
    return kinds


def _could_be(value: Any, hint: Any) -> bool:
    """Whether ``value`` is of the runtime class a declared type stands for."""
    while getattr(hint, "__supertype__", None) is not None:
        hint = hint.__supertype__
    if isinstance(hint, typing.TypeAliasType):
        hint = hint.__value__
    origin = typing.get_origin(hint) or hint
    if origin is typing.Annotated:
        return _could_be(value, typing.get_args(hint)[0])
    if origin in (typing.Union, types.UnionType):
        return any(_could_be(value, a) for a in typing.get_args(hint))
    try:
        return isinstance(value, origin)
    except TypeError:
        return False


def _typed_value_hint(target: type) -> Any:
    """``X`` for a class extending ``TypedValue[X]``; undeclared where none says."""
    from .ids import TypedValue

    for klass in target.__mro__:
        for base in getattr(klass, "__orig_bases__", ()):
            if typing.get_origin(base) is TypedValue:
                args = typing.get_args(base)
                if args and not isinstance(args[0], typing.TypeVar):
                    return args[0]
    return _UNDECLARED


def canonical(
    value: Any, hint: Any = _UNDECLARED, *, where: str = "a value", by_value: bool = False
) -> Any:
    """``value`` as the JSON tree Java would write for it: dicts, lists, text, numbers.

    ``hint`` is its declared type, when the caller knows one; a dataclass's fields carry their
    own. A ``datetime`` is written as the kind declared for it (:mod:`ekbatan.time`), and
    refused when nothing declares one. ``where`` names the value in that refusal.

    ``by_value`` is for a JSON column of the application's own (:func:`column_dumps`): there a
    ``datetime`` nothing declares, or a field declared plain ``datetime``, is written as it is -
    no zone for a naive one, its offset (``Z`` at zero) for an aware one - and not refused.
    Persistence writes what it is given; the refusal is for event payloads and action params,
    whose JSON a Java reader takes by the declared kind.

    Decimals stay ``Decimal`` and floats stay ``float`` here; :func:`dumps` writes them as
    numbers. Running it on its own output changes nothing.
    """
    return _canonical(value, hint, where, by_value)


def canonical_event(event: Any) -> Any:
    """An event's ``payload()`` as its JSON tree, each value written as its field is declared.

    ``payload()`` hands back a plain mapping, keyed by Java's names; the declared types are the
    event class's own, matched to the keys by :func:`json_name`. A key no field gives (an
    overridden ``payload()``) has no declared type.
    """
    payload = event.payload()
    target = type(event)
    if not isinstance(payload, Mapping):
        return _canonical(payload, _UNDECLARED, f"event {target.__name__} payload")
    fields = {key: name for name, key in _json_fields(target)}
    tree: dict[str, Any] = {}
    for key, item in payload.items():
        name = fields.get(key) if isinstance(key, str) else None
        if name is not None:
            tree[_key(key)] = _canonical(
                item, _field_hint(target, name), f"event {target.__name__} field {name}"
            )
        else:
            tree[_key(key)] = _canonical(
                item, _UNDECLARED, f"event {target.__name__} payload key {key!r}"
            )
    return tree


def _canonical(value: Any, hint: Any, where: str, by_value: bool = False) -> Any:
    if value is None:
        return None
    if isinstance(value, Enum):
        # By name, as Java's enums write unless they override toString(). Checked first: a
        # StrEnum or an IntEnum is also a str or an int.
        return value.name
    if isinstance(value, bool | str | int):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValidationError(
                f"{value} cannot be written as JSON: Java's BigDecimal has no such value"
            )
        # Java's BigDecimal has no negative zero.
        return value.copy_abs() if value.is_zero() else value
    if isinstance(value, float):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return _datetime(value, _resolve(hint, value), where, by_value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return _time(value)
    if isinstance(value, timedelta):
        return _duration(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode("ascii")
    from .ids import Id, ShardedId, TypedValue

    if isinstance(value, Id | ShardedId):
        # Jackson writes Java's Id and ShardedId through their two getters, getId() and
        # getValue(), which both return the uuid.
        text = str(value.value)
        return {"id": text, "value": text}
    if isinstance(value, TypedValue):
        # Java's TypedValue has one getter, getValue().
        return {"value": _canonical(value.value, _typed_value_hint(type(value)), where, by_value)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        target = type(value)
        owner = _owner(target)
        return {
            key: _canonical(
                getattr(value, name),
                _field_hint(target, name),
                f"{owner} {target.__name__} field {name}",
                by_value,
            )
            for name, key in _json_fields(target)
        }
    declared = _resolve(hint, value)
    origin = typing.get_origin(declared) or declared
    args = typing.get_args(declared)
    if isinstance(value, Mapping):
        if isinstance(declared, type) and typing.is_typeddict(declared):
            keyed = typing.get_type_hints(declared)
            return {
                _key(k, by_value=by_value): _canonical(
                    v, keyed.get(k, _UNDECLARED), f"{where}[{k!r}]", by_value
                )
                for k, v in value.items()
            }
        key_hint, item_hint = args if len(args) == 2 else (_UNDECLARED, _UNDECLARED)
        return {
            _key(k, key_hint, where, by_value): _canonical(
                v, item_hint, f"{where}[{k!r}]", by_value
            )
            for k, v in value.items()
        }
    if isinstance(value, Sequence | set | frozenset):
        if origin is tuple and args and (len(args) != 2 or args[1] is not Ellipsis):
            positional = list(args) + [_UNDECLARED] * (len(value) - len(args))
            return [
                _canonical(v, a, f"{where}[{i}]", by_value)
                for i, (v, a) in enumerate(zip(value, positional, strict=False))
            ]
        item = args[0] if args else _UNDECLARED
        return [_canonical(v, item, f"{where}[{i}]", by_value) for i, v in enumerate(value)]
    # Refused rather than written as `str(value)`: for a plain object that is its repr -
    # `<Money object at 0x...>` - and the data would be gone, silently, with an address that
    # changes every run. Java's Jackson writes such an object's fields and reads them back; this
    # port reads back dataclasses only, so a dataclass is the way to the same JSON.
    raise ValidationError(
        f"a {type(value).__qualname__} cannot be written as JSON: make it a dataclass, whose "
        f"fields are written as Java writes an object's, or pass a supported value instead"
    )


def _key(
    key: Any, hint: Any = _UNDECLARED, where: str = "a map key", by_value: bool = False
) -> str:
    """A map key as Jackson writes one: always text."""
    rendered = _canonical(key, hint, f"{where} key {key!r}", by_value)
    if isinstance(rendered, str):
        return rendered
    if isinstance(rendered, bool | int | Decimal | float):
        return _number(rendered)
    return str(key)


def _fraction(micros: int, *, groups: bool) -> str:
    """The fraction of a second: in groups of three digits (``Instant``, ``LocalTime.toString``)
    or with trailing zeros cut (``DateTimeFormatter.ISO_LOCAL_TIME``)."""
    if micros == 0:
        return ""
    if groups:
        return f".{micros // 1000:03d}" if micros % 1000 == 0 else f".{micros:06d}"
    return "." + f"{micros:06d}".rstrip("0")


def _offset(offset: timedelta) -> str:
    """``ZoneOffset.toString()``: ``Z``, ``+02:00``, or ``+05:30:15``."""
    seconds = int(offset.total_seconds())
    if seconds == 0:
        return "Z"
    sign = "-" if seconds < 0 else "+"
    hours, rest = divmod(abs(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{sign}{hours:02d}:{minutes:02d}" + (f":{secs:02d}" if secs else "")


_DECLARE = "declare it Instant, LocalDateTime or OffsetDateTime (ekbatan.time)"


def _datetime(value: datetime, hint: Any, where: str, by_value: bool = False) -> str:
    """A ``datetime`` as the kind it is declared: the text Java's Jackson writes for that class.

    Nothing is converted. An ``Instant`` is already UTC's digits, so they are written as they
    are with a ``Z``; a value of the wrong sort for its kind - aware where the kind is naive, or
    naive where it is aware - is refused rather than guessed at.

    ``by_value`` (an application's own JSON column): a value with no kind declared, or a plain
    ``datetime`` field, is written as it is - no zone if naive, its offset if aware.
    """
    if isinstance(hint, _SeveralKinds):
        raise ValidationError(hint.message(where))
    kind = _kind(hint)
    offset = value.utcoffset()
    digits = f"{value.date().isoformat()}T{value:%H:%M:%S}"
    if by_value and (kind is datetime or kind is _UNDECLARED):
        if offset is None:
            return f"{digits}{_fraction(value.microsecond, groups=False)}"
        if offset == timedelta(0):
            return f"{digits}{_fraction(value.microsecond, groups=True)}Z"
        return f"{digits}{_fraction(value.microsecond, groups=False)}{_offset(offset)}"
    if kind is Instant:
        if offset is not None:
            raise ValidationError(
                f"{where} is declared Instant but holds an aware datetime ({value.isoformat()}); "
                "an Instant is UTC's digits with no zone attached, as clock.instant() gives"
            )
        # Instant, through ISO_INSTANT: the fraction in groups of three, then Z.
        return f"{digits}{_fraction(value.microsecond, groups=True)}Z"
    if kind is LocalDateTime:
        if offset is not None:
            raise ValidationError(
                f"{where} is declared LocalDateTime but holds an aware datetime "
                f"({value.isoformat()}); a LocalDateTime has no zone - declare it "
                "OffsetDateTime to keep the offset"
            )
        # LocalDateTime, through ISO_LOCAL_DATE_TIME.
        return f"{digits}{_fraction(value.microsecond, groups=False)}"
    if kind is OffsetDateTime:
        if offset is None:
            raise ValidationError(
                f"{where} is declared OffsetDateTime but holds a naive datetime "
                f"({value.isoformat()}); an OffsetDateTime carries its offset - declare it "
                "Instant for UTC digits with no zone"
            )
        # OffsetDateTime, through ISO_OFFSET_DATE_TIME.
        return f"{digits}{_fraction(value.microsecond, groups=False)}{_offset(offset)}"
    if kind is datetime:
        raise ValidationError(f"{where} is a plain datetime; {_DECLARE}")
    why = getattr(hint, "why", None)
    raise ValidationError(
        f"{where} is a datetime nothing declares a kind for, so it cannot be written: put it in "
        f"a dataclass field and {_DECLARE}" + (f". {why}" if why else "")
    )


def _time(value: time) -> str:
    offset = value.utcoffset()
    if offset is None:
        # LocalTime, through ISO_LOCAL_TIME.
        return f"{value:%H:%M:%S}{_fraction(value.microsecond, groups=False)}"
    # OffsetTime, through its toString(): seconds only when not zero.
    text = f"{value:%H:%M}"
    if value.second or value.microsecond:
        text += f":{value.second:02d}{_fraction(value.microsecond, groups=True)}"
    return text + _offset(offset)


def _duration(value: timedelta) -> str:
    """``Duration.toString()``: ``PT1.5S``, ``PT26H3M``, ``PT-0.5S``."""
    total_micros = (value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds
    seconds, micros = divmod(total_micros, 1_000_000)  # micros >= 0, as Java's nanos are
    nanos = micros * 1000
    if seconds == 0 and nanos == 0:
        return "PT0S"
    effective = seconds + 1 if seconds < 0 and nanos > 0 else seconds
    hours = int(effective / 3600)
    minutes = int((effective - hours * 3600) / 60)
    secs = effective - hours * 3600 - minutes * 60
    text = "PT"
    if hours:
        text += f"{hours}H"
    if minutes:
        text += f"{minutes}M"
    if secs == 0 and nanos == 0 and len(text) > 2:
        return text
    if seconds < 0 and nanos > 0:
        text += "-0" if secs == 0 else str(secs)
    else:
        text += str(secs)
    if nanos > 0:
        digits = str(2_000_000_000 - nanos if seconds < 0 else nanos + 1_000_000_000)
        text += "." + digits[1:].rstrip("0")
    return text + "S"


def _number(value: bool | int | Decimal | float) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        # Python's str() of a Decimal and Java's BigDecimal.toString() are the same algorithm:
        # the "to-scientific-string" of the General Decimal Arithmetic specification.
        return str(value)
    return _java_double(value)


def _java_double(value: float) -> str:
    """Java's ``Double.toString`` (JDK 19 and later): the shortest digits that read back as the
    same double, written plainly from 10^-3 up to 10^7 and as ``d.dddE<n>`` outside it."""
    if math.isnan(value):
        return '"NaN"'
    if math.isinf(value):
        return '"Infinity"' if value > 0 else '"-Infinity"'
    if value == 0:
        return "-0.0" if math.copysign(1.0, value) < 0 else "0.0"
    sign, digit_tuple, exponent = Decimal(repr(value)).as_tuple()
    digits = "".join(map(str, digit_tuple))
    stripped = digits.rstrip("0")
    exponent = int(exponent) + len(digits) - len(stripped)
    digits = stripped
    if len(digits) == 1:
        # Java always gives at least two digits, choosing the two-digit decimal nearest the
        # double - which differs from the one-digit answer only at the bottom of the subnormal
        # range (Double.MIN_VALUE is 4.9E-324, not 5E-324).
        two = Context(prec=2, rounding=ROUND_HALF_EVEN).plus(Decimal(abs(value)))
        _, two_digits, two_exponent = two.as_tuple()
        digits = "".join(map(str, two_digits))
        exponent = int(two_exponent)
        stripped = digits.rstrip("0")
        exponent += len(digits) - len(stripped)
        digits = stripped
    point = exponent + len(digits) - 1  # the power of ten of the first digit
    if 1e-3 <= abs(value) < 1e7:
        if point >= 0:
            whole = digits[: point + 1].ljust(point + 1, "0")
            fraction = digits[point + 1 :] or "0"
        else:
            whole, fraction = "0", "0" * (-point - 1) + digits
        text = f"{whole}.{fraction}"
    else:
        text = f"{digits[0]}.{digits[1:] or '0'}E{point}"
    return ("-" if sign else "") + text


_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}
_NEEDS_ESCAPE = re.compile(r'[\x00-\x1f"\\]')


def _escape(match: re.Match[str]) -> str:
    char = match.group(0)
    return _ESCAPES.get(char) or f"\\u{ord(char):04X}"


def _quote(text: str) -> str:
    """Jackson's string escaping: short forms where JSON has them, ``\\u00XX`` (upper case)
    for the other control characters, everything else as it is."""
    return '"' + _NEEDS_ESCAPE.sub(_escape, text) + '"'


def _write(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif isinstance(value, str):
        out.append(_quote(value))
    elif isinstance(value, bool | int | Decimal | float):
        out.append(_number(value))
    elif isinstance(value, dict):
        out.append("{")
        for i, (key, item) in enumerate(value.items()):
            if i:
                out.append(",")
            out.append(_quote(key))
            out.append(":")
            _write(item, out)
        out.append("}")
    elif isinstance(value, list):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _write(item, out)
        out.append("]")
    else:  # pragma: no cover - canonical() leaves nothing else
        raise TypeError(f"not a JSON value: {type(value).__name__}")


def dumps(value: Any, hint: Any = _UNDECLARED) -> str:
    """The JSON text Java's Ekbatan writes for ``value``: no spaces, keys in their own order.

    ``hint`` is the value's declared type, where the caller has one: what decides how a bare
    ``datetime`` is written."""
    out: list[str] = []
    _write(canonical(value, hint), out)
    return "".join(out)


def column_dumps(value: Any) -> str:
    """The engine's JSON writer: :func:`dumps`, but a ``datetime`` with no kind declared is
    written as it is rather than refused (``canonical(by_value=True)``).

    It writes every JSON column - an application's own ``json_column()`` as well as the outbox,
    whose params and payloads :mod:`ekbatan.action.outbox` has already turned into text by their
    declared kinds (refusing an undeclared ``datetime`` there). Persistence writes what it is
    given, so a ``datetime`` in a ``dict`` written to a column of the application's own is kept:
    no zone for a naive one, its offset for an aware one."""
    out: list[str] = []
    _write(canonical(value, by_value=True), out)
    return "".join(out)


def loads(text: str | bytes | None) -> Any:
    """JSON read with every number that has a fraction or exponent as a ``Decimal``.

    A float would turn Java's ``10.50`` into ``10.5`` and cut a long decimal to 17 digits.
    """
    return None if text is None else json.loads(text, parse_float=Decimal)


def decode[T](target: type[T], data: Mapping[str, Any]) -> T:
    """Rebuild a dataclass from its JSON, as Jackson rebuilds a Java object.

    Keys are Java's names (:func:`json_name`); each value is rebuilt as the field's declared type
    - a ``Decimal`` from a number or text, a ``datetime`` from its ISO form with whatever zone
    it was written with (none for a ``LocalDateTime``), ``date``, ``time``, ``timedelta``, bytes
    from base64, an enum from its name, typed ids and values from their JSON shape, nested
    dataclasses, lists and maps.

    Unknown keys are ignored. A missing key leaves the field ``None``, as Jackson leaves a Java
    field null - or takes the field's default, if it declares one. The class's own checks then
    run as for any construction.
    """
    hints = typing.get_type_hints(target)
    values: dict[str, Any] = {}
    init_fields = {f.name: f for f in dataclasses.fields(target) if f.init}  # type: ignore[arg-type]
    for name, key in _json_fields(target):
        declared = init_fields.get(name)
        if declared is None:
            # `model_name` and other init=False fields come from the class, not the JSON.
            continue
        if key in data:
            try:
                values[name] = _revive(data[key], hints.get(name))
            except (ArithmeticError, LookupError, TypeError, ValueError) as error:
                raise ValidationError(
                    f"{target.__name__}.{name}: cannot read {data[key]!r} from JSON key "
                    f"{key!r} as {_type_name(hints.get(name))}: {error}"
                ) from error
        elif (
            declared.default is dataclasses.MISSING
            and declared.default_factory is dataclasses.MISSING
        ):
            values[name] = None
    return target(**values)


def _type_name(hint: Any) -> str:
    return getattr(hint, "__name__", None) or str(hint)


def _revive(value: Any, hint: Any) -> Any:
    if value is None or hint is None or hint is Any:
        return value

    optional = False
    for _ in range(16):
        # `type When = Instant` and `Annotated[Instant, ...]` read as what they stand for.
        if isinstance(hint, typing.TypeAliasType):
            hint = hint.__value__
            continue
        if typing.get_origin(hint) is typing.Annotated:
            hint = typing.get_args(hint)[0]
            continue
        # `Decimal | None` and friends: the interesting type is the one that is not None.
        if typing.get_origin(hint) in (typing.Union, types.UnionType):
            candidates = [a for a in typing.get_args(hint) if a is not type(None)]
            optional = optional or len(candidates) < len(typing.get_args(hint))
            if len(candidates) != 1:
                kinds = _time_kinds(candidates)
                if len(kinds) > 1:
                    raise ValueError(_SeveralKinds(kinds).message("the field"))
                return value
            hint = candidates[0]
            continue
        break

    kind = _kind(hint)
    if kind is not _UNDECLARED and kind is not datetime:
        return _read_datetime(value, kind)

    origin = typing.get_origin(hint) or hint
    if origin is str:
        # Jackson reads a number or a boolean into a String field as its text.
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value) if isinstance(value, int | Decimal) else value
    if origin is bool:
        return value
    if origin is int:
        return _read_int(value, optional)
    if origin is Decimal:
        return _read_decimal(value)
    if origin is float:
        return _read_float(value, optional)
    if origin is uuid.UUID:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    if origin is datetime:
        return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if origin is date:
        return value if isinstance(value, date) else date.fromisoformat(str(value))
    if origin is time:
        return value if isinstance(value, time) else time.fromisoformat(str(value))
    if origin is timedelta:
        return value if isinstance(value, timedelta) else _parse_duration(str(value))
    if origin is bytes:
        return value if isinstance(value, bytes) else base64.b64decode(str(value))
    if isinstance(origin, type):
        from .ids import Id, ShardedId, TypedValue

        if issubclass(origin, TypedValue):
            if isinstance(value, origin):
                return value
            inner = value
            if isinstance(value, Mapping):
                inner = value.get("value", value.get("id"))
            if issubclass(origin, Id | ShardedId):
                inner = inner if isinstance(inner, uuid.UUID) else uuid.UUID(str(inner))
            return origin(inner)
        if issubclass(origin, Enum):
            return value if isinstance(value, origin) else origin[str(value)]
        if dataclasses.is_dataclass(origin) and isinstance(value, Mapping):
            return decode(origin, value)
    args = typing.get_args(hint)
    if origin is Sequence:
        origin = list
    if origin in (list, tuple, set, frozenset) and isinstance(value, list):
        if origin is tuple and args and (len(args) != 2 or args[1] is not Ellipsis):
            # tuple[A, B]: one hint per position.
            items = [_revive(v, a) for v, a in zip(value, args, strict=False)]
        else:
            items = [_revive(v, args[0] if args else None) for v in value]
        return items if origin is list else origin(items)
    if origin in (dict, Mapping) and isinstance(value, Mapping) and len(args) == 2:
        return {k: _revive(v, args[1]) for k, v in value.items()}
    return value


# What Jackson reads from text into a number field, measured against Jackson 3.1.8
# (`tests/fixtures/number_text/java.out`). Java trims only characters up to the space, not a
# no-break space; a whole number takes any Unicode digit, a decimal or a double only 0-9.
_WHOLE_TEXT = re.compile(r"[+-]?\d+")
_DECIMAL_TEXT = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", re.ASCII)
_DOUBLE_WORDS = {
    "NaN": math.nan,
    "Infinity": math.inf,
    "+Infinity": math.inf,
    "-Infinity": -math.inf,
}


def _java_trim(text: str) -> str:
    """Java's ``String.trim()``: every character up to and including the space, at both ends."""
    start, end = 0, len(text)
    while start < end and text[start] <= " ":
        start += 1
    while end > start and text[end - 1] <= " ":
        end -= 1
    return text[start:end]


def _not_a_number(value: Any, kind: str) -> ValueError:
    return ValueError(f"not {kind}: {type(value).__name__}")


def _read_int(value: Any, optional: bool) -> int | None:
    """An ``int`` field, as Jackson reads a Java ``long`` - an ``Long`` when the field may be
    ``None``. A number with a fraction is cut toward zero (``5.99`` is 5, ``-5.5`` is -5); text
    is a whole number with an optional sign, nothing else (``"5"``, ``" 5 "``; not ``"5.0"``,
    ``"1e3"`` or ``"1_0"``); empty text is ``None`` if the field allows it; ``true`` is refused."""
    if isinstance(value, bool):
        raise _not_a_number(value, "a whole number")
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal | float):
        if not math.isfinite(value):
            raise ValueError("not a whole number")
        return int(value)
    if isinstance(value, str):
        text = _java_trim(value)
        if not text and optional:
            return None
        if _WHOLE_TEXT.fullmatch(text):
            return int(text)
        raise ValueError("text that is not a whole number")
    raise _not_a_number(value, "a whole number")


def _read_float(value: Any, optional: bool) -> float | None:
    """A ``float`` field, as Jackson reads a Java ``double`` - a ``Double`` when the field may
    be ``None``. Text is a decimal number (``"5"``, ``".5"``, ``"1E3"``), or exactly ``NaN``,
    ``Infinity``, ``+Infinity`` or ``-Infinity``; not ``"nan"``, ``"inf"`` or ``"1_0"``. Empty
    text is ``None`` if the field allows it; ``true`` is refused."""
    if isinstance(value, bool):
        raise _not_a_number(value, "a number")
    if isinstance(value, int | Decimal | float):
        return float(value)
    if isinstance(value, str):
        if value in _DOUBLE_WORDS:
            return _DOUBLE_WORDS[value]
        text = _java_trim(value)
        if not text and optional:
            return None
        if _DECIMAL_TEXT.fullmatch(text):
            return float(text)
        raise ValueError("text that is not a number")
    raise _not_a_number(value, "a number")


def _read_decimal(value: Any) -> Decimal | None:
    """A ``Decimal`` field, as Jackson reads a ``BigDecimal``: a number exactly as written, or
    text in the same form (``"5"``, ``".5"``, ``"1E3"``; not ``NaN``, ``Infinity`` or
    ``"1_0"``). Empty text is ``None``, as Jackson gives null. There is no minus zero: ``-0.0``
    is ``0.0``."""
    if isinstance(value, bool):
        raise _not_a_number(value, "a decimal")
    if isinstance(value, str):
        text = _java_trim(value)
        if not text:
            return None
        if not _DECIMAL_TEXT.fullmatch(text):
            raise ValueError("text that is not a decimal")
        number = Decimal(text)
    elif isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        number = Decimal(str(value))
    else:
        raise _not_a_number(value, "a decimal")
    if not number.is_finite():
        raise ValueError("not a finite decimal")
    return number.copy_abs() if number.is_zero() else number


def _read_datetime(value: Any, kind: Any) -> datetime:
    """A ``datetime`` read back as the kind its field declares, as Java's Jackson reads that
    class: an ``Instant`` from UTC text ending in ``Z`` (its digits, no zone attached), a
    ``LocalDateTime`` from text with no zone, an ``OffsetDateTime`` from text with its offset.
    Nothing is converted: text of another sort is refused."""
    if isinstance(value, datetime):
        found = value
    elif kind is Instant:
        text = str(value)
        if text[-1:] not in ("Z", "z"):
            try:
                offset = datetime.fromisoformat(text).utcoffset()
            except ValueError:
                offset = None
            instead = (
                "has an offset and no Z - declare the field OffsetDateTime to read it with its "
                "offset"
                if offset is not None
                else "has no zone - declare the field LocalDateTime to read it as it is"
            )
            raise ValueError(
                f"an Instant is read from UTC text ending in Z, as Java writes one; this {instead}"
            )
        found = datetime.fromisoformat(text[:-1])
        if found.utcoffset() is not None:
            raise ValueError("an Instant's text has one zone, the Z at its end")
        return found
    else:
        found = datetime.fromisoformat(str(value))
    aware = found.utcoffset() is not None
    if kind is OffsetDateTime and not aware:
        raise ValueError("an OffsetDateTime is read from text with its offset; this has none")
    if kind is not OffsetDateTime and aware:
        name = "an Instant" if kind is Instant else "a LocalDateTime"
        raise ValueError(
            f"{name} has no zone attached; this has one - declare the field OffsetDateTime "
            "to read it with its offset"
        )
    return found


_DURATION = re.compile(
    r"([-+]?)P(?:([-+]?[0-9]+)D)?"
    r"(?:T(?:([-+]?[0-9]+)H)?(?:([-+]?[0-9]+)M)?(?:([-+]?)([0-9]+)(?:[.,]([0-9]{0,9}))?S)?)?",
    re.IGNORECASE,
)


def _parse_duration(text: str) -> timedelta:
    """``Duration.parse``: ``PnDTnHnMn.nS``, each part optional and signed."""
    match = _DURATION.fullmatch(text)
    if (
        match is None
        or match.group(2, 3, 4, 6) == (None, None, None, None)
        or text.upper().endswith("T")
    ):
        raise ValidationError(f"{text!r} is not an ISO-8601 duration")
    negate, days, hours, minutes, sec_sign, secs, fraction = match.groups()
    seconds = timedelta(
        seconds=int(secs or 0), microseconds=int((fraction or "").ljust(6, "0")[:6])
    )
    if sec_sign == "-":
        seconds = -seconds
    total = (
        timedelta(days=int(days or 0), hours=int(hours or 0), minutes=int(minutes or 0)) + seconds
    )
    return -total if negate == "-" else total
