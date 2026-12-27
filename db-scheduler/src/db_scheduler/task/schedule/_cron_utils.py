"""Cron patterns read exactly as Java db-scheduler reads them, then handed to croniter.

Java db-scheduler reads every pattern with cron-utils 9.2.1, through the cron-utils definition its
`CronStyle` names. croniter reads none of the five the same way: it numbers the days of the week
from Sunday = 0 where QUARTZ has Sunday = 1, it lacks `L-3` and `LW`, it ORs the two day fields
where SPRING, SPRING53 and CRON4J AND them, it accepts what cron-utils refuses and refuses some of
what cron-utils accepts. So no pattern is given to croniter as it is. This module reads it the way
cron-utils does - a port of its parser, its validation, its value generators and its choice of
days, check for check - and writes out croniter patterns that mean the same thing.

The reference is cron-utils, not Quartz, Spring, cron4j or crontab: where they disagree,
cron-utils is what a Java service sharing the table actually runs. That includes readings that
surprise:

- a range that wraps (`22-2`, `NOV-FEB`) is only its first value, and nothing inside a list;
  where a field's range is strict - every field but SPRING's day of month and month, and QUARTZ's
  first six - it is refused instead;
- in a day-of-month list, `L`, `L-n` and `LW` are dropped, and `nW` means plain `n`;
- `nW` that falls on a Sunday at the end of the month stays on that Sunday;
- `L` alone in day-of-week, and `L-n` there, mean Saturday in QUARTZ and Sunday in SPRING53;
- in CRON4J, whose week runs 0-6, `7`, `SUN` and `SAT-SUN` are refused;
- `1#7` in SPRING and SPRING53 is `1#0`, the zeroth Monday: it never runs.

A pattern cron-utils accepts but would throw on while computing a time - `31W` once a shorter
month is in range, `6-2/2` - is refused here up front, as is anything that is not printable
ASCII. `docs/PORTING.md` lists these. `docs/QUARTZ-CONVERTER-LEDGER.md` has how QUARTZ was
checked, and `scripts/cron-oracle/` how the other four were: every rule below is pinned by tests
against the output of cron-utils itself.

What croniter receives is deliberately plain: explicit lists for seconds, minutes, hours, months
and years, so croniter never interprets a range or a step. QUARTZ's days are explicit days for
the day-of-month specials, computed here, or weekday names, `NAME#k` and `L<n>`, with the other
day field `*`. The other four styles' days are computed here for every kind of month - its
length, the weekday it starts on - and said as day-of-month lists ANDed with weekday lists, which
croniter reads with `day_or=False`.
"""

from __future__ import annotations

import calendar
import contextlib
import functools
import re
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

__all__ = ["CompiledCron", "CronError", "compile_cron"]


class CronError(ValueError):
    """Why a pattern was refused."""


class _JavaThrows(CronError):
    """cron-utils accepts the pattern but throws while computing a time from it."""


class _NoValue(Exception):
    """cron-utils' `NoSuchValueException`: a generator has no further value."""


# --- what cron-utils parses into --------------------------------------------------------------

# The members of cron-utils' `SpecialChar`, by name: `FieldParser.map` turns a range endpoint
# spelled like one of them into that special instead of a number.
_SPECIAL_NAMES = ("LW", "L", "W", "HASH", "QUESTION_MARK", "NONE")
_DEFAULT = -1  # cron-utils' "not given" for `On.time` and `On.nth`


@dataclass(frozen=True)
class _Always:
    pass


@dataclass(frozen=True)
class _Question:
    pass


@dataclass(frozen=True)
class _On:
    time: int
    special: str = "NONE"  # NONE, L, W, LW, HASH, QUESTION_MARK
    nth: int = _DEFAULT


@dataclass(frozen=True)
class _Between:
    start: int | str  # a number, or a special's name
    end: int | str


@dataclass(frozen=True)
class _Every:
    expression: _Always | _On | _Between
    period: int


@dataclass(frozen=True)
class _And:
    items: tuple[_Expression, ...]


type _Expression = _Always | _Question | _On | _Between | _Every | _And

#: `CronBuilder.yearly()` and the rest, for SPRING53: second, minute, hour, day of month, month,
#: day of week. `@weekly` is day of week 0, Sunday.
_NICKNAMES: dict[str, tuple[_Expression, ...]] = {
    "@yearly": (_On(0), _On(0), _On(0), _On(1), _On(1), _Always()),
    "@annually": (_On(0), _On(0), _On(0), _On(1), _On(1), _Always()),
    "@monthly": (_On(0), _On(0), _On(0), _On(1), _Always(), _Always()),
    "@weekly": (_On(0), _On(0), _On(0), _Always(), _Always(), _On(0)),
    "@daily": (_On(0), _On(0), _On(0), _Always(), _Always(), _Always()),
    "@midnight": (_On(0), _On(0), _On(0), _Always(), _Always(), _Always()),
    "@hourly": (_On(0), _On(0), _Always(), _Always(), _Always(), _Always()),
}


@dataclass(frozen=True)
class _Field:
    """One field's constraints, as a cron-utils definition gives them."""

    name: str
    low: int
    high: int
    names: dict[str, int]
    specials: frozenset[str]  # beyond NONE: which of L, W, LW, HASH, QUESTION_MARK it takes
    strict_range: bool = False
    int_mapping: tuple[tuple[int, int], ...] = ()  # `withIntMapping`: 7 is read as 0


@dataclass(frozen=True)
class _Definition:
    """A cron-utils `CronDefinition`: the fields in order, and how the two day fields combine."""

    style: str
    fields: tuple[_Field, ...]  # in the order a pattern gives them
    optional_year: bool = False  # QUARTZ: a seventh field, the year, may be left out
    nicknames: bool = False  # SPRING53: @yearly, @monthly, @weekly, @daily, @midnight, @hourly
    one_question_mark: bool = False  # QUARTZ: exactly one of the day fields is ?
    match_both_days: bool = False  # CRON4J: `matchDayOfWeekAndDayOfMonth`
    monday: int = 1  # `withMondayDoWValue`

    def field(self, name: str) -> _Field | None:
        return next((field for field in self.fields if field.name == name), None)

    @property
    def day_of_week(self) -> _Field:
        field = self.field("day-of-week")
        assert field is not None
        return field

    @property
    def day_of_month(self) -> _Field:
        field = self.field("day-of-month")
        assert field is not None
        return field

    @property
    def first_day_zero(self) -> bool:
        """cron-utils' `WeekDay.firstDayZero`: whether 0 is a day of the week here."""
        return self.day_of_week.low <= 0


#: cron-utils' default day names, MON = 1 to SUN = 7 ...
_NAMED_DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def _day_names(low: int, high: int, monday: int) -> dict[str, int]:
    """... moved as `withShiftedStringMapping` moves them: past the end wraps to the start."""
    shift = monday - 1
    names = {}
    for n, name in enumerate(_NAMED_DAYS, 1):
        value = n
        if shift > 0 or high < len(_NAMED_DAYS):
            value += shift
            if value > high:
                value -= len(_NAMED_DAYS)
            elif value < low:
                value += low - high
        names[name] = value
    return names


_MONTH_NAMES = {name.upper(): n for n, name in enumerate(calendar.month_abbr[1:], 1)}
_SPECIALS_DAY_OF_MONTH = frozenset({"L", "W", "LW", "QUESTION_MARK"})


def _second(strict: bool = False) -> _Field:
    return _Field("second", 0, 59, {}, frozenset(), strict)


def _minute(strict: bool = False) -> _Field:
    return _Field("minute", 0, 59, {}, frozenset(), strict)


def _hour(strict: bool = False) -> _Field:
    return _Field("hour", 0, 23, {}, frozenset(), strict)


def _month(strict: bool = False) -> _Field:
    return _Field("month", 1, 12, _MONTH_NAMES, frozenset(), strict)


def _week(low: int, high: int, monday: int, specials: frozenset[str], **more: object) -> _Field:
    return _Field("day-of-week", low, high, _day_names(low, high, monday), specials, **more)  # type: ignore[arg-type]


_YEAR = _Field("year", 1970, 2099, {}, frozenset(), strict_range=True)
_SEVEN_IS_SUNDAY = ((7, 0),)

#: `CronDefinitionBuilder.quartz()`.
_QUARTZ = _Definition(
    "QUARTZ",
    (
        _second(),
        _minute(),
        _hour(),
        _Field("day-of-month", 1, 31, {}, _SPECIALS_DAY_OF_MONTH),
        _month(),
        _week(1, 7, 2, frozenset({"L", "HASH", "QUESTION_MARK"})),
        _YEAR,
    ),
    optional_year=True,
    one_question_mark=True,
    monday=2,
)
#: `CronDefinitionBuilder.spring()`: no L, W or LW anywhere.
_SPRING = _Definition(
    "SPRING",
    (
        _second(True),
        _minute(True),
        _hour(True),
        _Field("day-of-month", 1, 31, {}, frozenset({"QUESTION_MARK"})),
        _month(),
        _week(0, 7, 1, frozenset({"HASH", "QUESTION_MARK"}), int_mapping=_SEVEN_IS_SUNDAY),
    ),
)
#: `CronDefinitionBuilder.spring53()`: SPRING with L, W and LW, and the nicknames.
_SPRING53 = _Definition(
    "SPRING53",
    (
        _second(True),
        _minute(True),
        _hour(True),
        _Field("day-of-month", 1, 31, {}, _SPECIALS_DAY_OF_MONTH),
        _month(),
        _week(0, 7, 1, frozenset({"L", "HASH", "QUESTION_MARK"}), int_mapping=_SEVEN_IS_SUNDAY),
    ),
    nicknames=True,
)
#: `CronDefinitionBuilder.unixCrontab()`: no seconds, no specials, every range strict.
_UNIX = _Definition(
    "UNIX",
    (
        _minute(True),
        _hour(True),
        _Field("day-of-month", 1, 31, {}, frozenset(), strict_range=True),
        _month(True),
        _week(0, 7, 1, frozenset(), strict_range=True, int_mapping=_SEVEN_IS_SUNDAY),
    ),
)
#: `CronDefinitionBuilder.cron4j()`: day of month from 0, `L` only, both day fields must match.
_CRON4J = _Definition(
    "CRON4J",
    (
        _minute(True),
        _hour(True),
        _Field("day-of-month", 0, 31, {}, frozenset({"L"}), strict_range=True),
        _month(True),
        _week(0, 6, 1, frozenset(), strict_range=True),
    ),
    match_both_days=True,
)
_DEFINITIONS = {d.style: d for d in (_QUARTZ, _SPRING, _SPRING53, _UNIX, _CRON4J)}


# --- Java's string handling, where Python's differs -------------------------------------------

_JAVA_WHITESPACE = re.compile(r"[ \t\n\x0b\f\r]+")  # Java's `\s`: ASCII only
_ALLOWED = re.compile(r"[ -~\t\n\x0b\f\r]*")  # printable ASCII and Java's whitespace
_JAVA_INT = re.compile(r"[+-]?[0-9]+")


def _java_split(text: str, separator: str) -> list[str]:
    """`String.split` with a literal separator: no match keeps the input; trailing empties go."""
    if separator not in text:
        return [text]
    parts = text.split(separator)
    while parts and parts[-1] == "":
        parts.pop()
    return parts


def _java_split_whitespace(text: str) -> list[str]:
    parts = _JAVA_WHITESPACE.split(text)
    if len(parts) == 1:
        return parts
    while parts and parts[-1] == "":
        parts.pop()
    return parts


def _java_trim(text: str) -> str:
    """`String.trim`: drops every character up to and including the space, at both ends."""
    return text.strip("".join(chr(c) for c in range(33)))


def _parse_int(text: str) -> int:
    """`Integer.parseInt`, minus its non-ASCII digits (refused up front)."""
    if not _JAVA_INT.fullmatch(text):
        raise CronError(f"not a number: {text!r}")
    value = int(text)
    if not -(2**31) <= value < 2**31:
        raise CronError(f"number out of range: {text!r}")
    return value


# --- the parser: cron-utils' CronParser, CronParserField and FieldParser ----------------------


type _Fields = dict[str, _Expression]  # by field name


def _parse(expression: str, definition: _Definition) -> list[_Fields]:
    """`CronParser.parse`: the fields of each part (`||` and `|` make several)."""
    replaced = _java_trim(_JAVA_WHITESPACE.sub(" ", expression))
    if not replaced:
        raise CronError("empty pattern")
    if expression.startswith("@"):
        if not definition.nicknames:
            raise CronError(f"nicknames such as @daily are not supported by {definition.style}")
        if expression == "@reboot":
            raise CronError("@reboot is not supported")
        if expression in _NICKNAMES:
            fields = dict(
                zip(
                    ("second", "minute", "hour", "day-of-month", "month", "day-of-week"),
                    _NICKNAMES[expression],
                    strict=True,
                )
            )
            for field in definition.fields:
                _validate(field, fields[field.name])
            return [fields]
        # Anything else that starts with @ is read as a pattern - and refused as one.
    if "||" in expression:
        return [
            fields for part in _java_split(expression, "||") for fields in _parse(part, definition)
        ]
    if "|" in expression:
        tokens = _java_split_whitespace(expression)
        count = max((len(_java_split(token, "|")) for token in tokens), default=0)
        parts = []
        for j in range(count):
            words = []
            for token in tokens:
                if "|" in token:
                    pieces = _java_split(token, "|")
                    if j >= len(pieces):
                        # Java: ArrayIndexOutOfBoundsException, out of the constructor.
                        raise CronError(f"{token!r} has fewer |-alternatives than another field")
                    words.append(pieces[j])
                else:
                    words.append(token)
            parts.append(_java_trim(" ".join(words)))
        return [fields for part in parts for fields in _parse(part, definition)]
    words = replaced.upper().split(" ")
    if any(word.endswith(",") for word in words):
        raise CronError("a field ends with a comma")
    counts = (len(definition.fields) - 1, len(definition.fields))
    if len(words) not in (counts if definition.optional_year else counts[1:]):
        expected = (
            f"{counts[0]}, or {counts[1]} with a year"
            if definition.optional_year
            else str(counts[1])
        )
        raise CronError(f"{len(words)} fields; {definition.style} takes {expected}")
    fields = {
        field.name: _parse_field(field, word)
        for field, word in zip(definition.fields, words, strict=False)
    }
    for field in definition.fields:
        if field.name in fields:
            _validate(field, fields[field.name])
    if definition.optional_year:
        fields.setdefault("year", _Always())
    if definition.one_question_mark:
        # `CronConstraintsFactory.ensureEitherDayOfWeekOrDayOfMonth`: exactly one of them is `?`.
        day_of_month, day_of_week = fields["day-of-month"], fields["day-of-week"]
        if isinstance(day_of_month, _Question) == isinstance(day_of_week, _Question):
            raise CronError("exactly one of day-of-month and day-of-week must be ?")
    return [fields]


def _parse_field(field: _Field, text: str) -> _Expression:
    """`CronParserField.parse`: a day-of-week name before `L` becomes its number first."""
    if field.name == "day-of-week" and text.endswith("L") and text[:-1] in field.names:
        text = f"{field.names[text[:-1]]}L"
    return _parse_expression(field, text)


def _parse_expression(field: _Field, text: str) -> _Expression:
    """`FieldParser.parse`."""
    if not any(c in text for c in "/-,"):
        if "?" in text and "QUESTION_MARK" not in field.specials:
            raise CronError(f"? is not allowed in the {field.name} field")
        return _no_specials(field, text)
    items = _java_split(text, ",")
    if len(items) > 1:
        return _And(tuple(_parse_expression(field, item) for item in items))
    halves = _java_split(text, "-")
    if "-" in text and len(halves) != 2:
        raise CronError(f"not a range: {text!r}")
    if halves[0] == "L":
        return _parse_l(field, "L", _to_int(field, halves[1]))
    if len(halves) > 1:
        return _parse_between(field, halves)
    return _parse_slash(field, text, _java_split(text, "/"))


def _parse_between(field: _Field, halves: list[str]) -> _Expression:
    if not halves[0] or not halves[1]:
        raise CronError(f"not a range: {'-'.join(halves)!r}")
    if "/" in halves[1]:
        step = _java_split(halves[1], "/")
        if len(step) < 2:
            raise CronError(f"a step is missing: {'-'.join(halves)!r}")
        # Java reads only the first step: `1-5/2/3` is `1-5/2`.
        return _Every(_Between(_map(field, halves[0]), _map(field, step[0])), _to_int(field, step[1]))
    return _Between(_map(field, halves[0]), _map(field, halves[1]))


def _parse_slash(field: _Field, text: str, parts: list[str]) -> _Expression:
    if len(parts) == 1:
        raise CronError(f"a step is missing: {text!r}")
    if len(parts) != 2:
        raise CronError(f"not a step: {text!r}")
    start, step = parts
    if start.strip() == "*" and step == "1":
        return _no_specials(field, start)
    if start.strip() in ("*", ""):
        return _Every(_Always(), _parse_int(step))
    return _Every(_On(_to_int(field, start)), _parse_int(step))


def _no_specials(field: _Field, text: str) -> _Expression:
    if text == "*":
        return _Always()
    if text == "?":
        return _Question()
    return _parse_on(field, text)


def _parse_on(field: _Field, text: str) -> _On:
    if "#" in text:
        if "HASH" not in field.specials:
            raise CronError(f"# is not allowed in the {field.name} field")
        parts = _java_split(text, "#")
        if len(parts) < 2:
            raise CronError(f"not an n#k: {text!r}")
        nth = _to_int(field, parts[1])
        if not parts[0]:
            raise CronError(f"not an n#k: {text!r}")
        # Java reads only the first `#`: `6#3#2` is `6#3`.
        return _On(_to_int(field, parts[0]), "HASH", nth)
    if "LW" in text:
        if text.replace("LW", ""):
            raise CronError(f"expected LW: {text!r}")
        return _On(_DEFAULT, "LW")
    if re.search(r"[0-9]L", text) or text == "L":
        return _parse_l(field, text, _DEFAULT)
    if re.search(r"[0-9]W", text):
        return _On(_to_int(field, text.replace("W", "")), "W")
    return _On(_to_int(field, text))


def _parse_l(field: _Field, text: str, days_before: int) -> _On:
    rest = text.replace("L", "")
    return _On(_to_int(field, rest) if rest else _DEFAULT, "L", days_before)


def _to_int(field: _Field, text: str) -> int:
    """`mapToIntegerFieldValue`: a name of this field, or a number - then the field's int
    mapping, which turns SPRING's day-of-week 7 into 0."""
    value = field.names[text] if text in field.names else _parse_int(text)
    return dict(field.int_mapping).get(value, value)


def _map(field: _Field, text: str) -> int | str:
    """`FieldParser.map`, for range endpoints: a special's name stays a special, and the int
    mapping is NOT applied - the end of `5-7` stays 7."""
    if text in _SPECIAL_NAMES:
        return text
    return field.names[text] if text in field.names else _parse_int(text)


# --- validation: cron-utils' ValidationFieldExpressionVisitor ---------------------------------


def _validate(field: _Field, expression: _Expression) -> None:
    match expression:
        case _And(items):
            for item in items:
                _validate(field, item)
        case _Between(start, end):
            for end_point in (start, end):
                if isinstance(end_point, int):
                    _in_range(field, end_point)
            for end_point in (start, end):
                if isinstance(end_point, str) and end_point not in field.specials:
                    raise CronError(f"{end_point} is not allowed in the {field.name} field")
            if any(isinstance(p, str) and p != "L" for p in (start, end)):
                raise CronError("no special characters allowed in a range, except L")
            if (
                field.strict_range
                and isinstance(start, int)
                and isinstance(end, int)
                and start > end
            ):
                raise CronError(f"invalid range: {start}-{end}")
        case _Every(inner, period):
            _validate(field, inner)
            if not (0 < period <= field.high - field.low + 1 and period <= field.high):
                raise CronError(f"step {period} out of range for the {field.name} field")
        case _On(time, special, nth):
            if special not in ("NONE", "QUESTION_MARK") and special not in field.specials:
                raise CronError(f"{special} is not allowed in the {field.name} field")
            if time != _DEFAULT:
                _in_range(field, time)
            if nth != _DEFAULT:
                _in_range(field, nth)


def _in_range(field: _Field, value: int) -> None:
    if not field.low <= value <= field.high:
        raise CronError(f"{value} not in range [{field.low}, {field.high}] for {field.name}")


# --- value generators: cron-utils' FieldValueGenerator family ---------------------------------


class _Generator:
    """`FieldValueGenerator`: `next` past a reference, `matches`, and candidates in a window."""

    def next(self, reference: int) -> int:
        raise NotImplementedError

    def matches(self, value: int) -> bool:
        raise NotImplementedError

    def inside(self, start: int, end: int) -> list[int]:
        """`generateCandidatesNotIncludingIntervalExtremes`."""
        raise NotImplementedError

    def candidates(self, start: int, end: int) -> list[int]:
        """`generateCandidates`."""
        found = set(self.inside(start, end))
        if self.matches(start):
            found.add(start)
        if self.matches(end):
            found.add(end)
        return sorted(found)

    def _walk(self, start: int, end: int) -> list[int]:
        values = []
        try:
            reference = self.next(start)
            while reference < end:
                values.append(reference)
                reference = self.next(reference)
        except _NoValue:
            pass
        return values


def _integer(value: int | str) -> int:
    """`BetweenFieldValueGenerator.map`: a special at a range end throws."""
    if isinstance(value, str):
        raise _JavaThrows(f"{value} as the end of a range")
    return value


class _AlwaysGenerator(_Generator):
    def __init__(self, field: _Field) -> None:
        self.field = field

    def next(self, reference: int) -> int:
        if reference + 1 <= self.field.high:
            return reference + 1
        raise _NoValue

    def matches(self, value: int) -> bool:
        return self.field.name == "day-of-week" or self.field.low <= value <= self.field.high

    def inside(self, start: int, end: int) -> list[int]:
        return list(range(start + 1, end))


class _OnGenerator(_Generator):
    """`OnFieldValueGenerator`: only the time counts, whatever special the `On` carries."""

    def __init__(self, on: _On) -> None:
        self.time = on.time

    def next(self, reference: int) -> int:
        if self.time <= reference:
            raise _NoValue
        return self.time

    def matches(self, value: int) -> bool:
        return self.time == value

    def inside(self, start: int, end: int) -> list[int]:
        return [self.time] if start < self.time < end else []


class _BetweenGenerator(_Generator):
    def __init__(self, between: _Between) -> None:
        self.between = between

    def next(self, reference: int) -> int:
        start, end = _integer(self.between.start), _integer(self.between.end)
        candidate = reference + 1
        while candidate < start:
            candidate += 1
        if candidate > end:
            raise _NoValue
        return candidate

    def matches(self, value: int) -> bool:
        return _integer(self.between.start) <= value <= _integer(self.between.end)

    def inside(self, start: int, end: int) -> list[int]:
        values: list[int] = []
        low, high = _integer(self.between.start), _integer(self.between.end)
        range_start, range_end = start, end
        if start <= high and low <= end:
            if high < end:
                range_end = high
            if low > start:
                range_start = low
            try:
                if range_start != start:
                    values.append(range_start)
                reference = self.next(range_start)
                while reference < range_end:
                    values.append(reference)
                    reference = self.next(reference)
                if range_end != end:
                    values.append(reference)
            except _NoValue:
                pass
        return values


class _EveryGenerator(_Generator):
    def __init__(self, every: _Every, field: _Field) -> None:
        self.period = every.period
        inner = every.expression
        if isinstance(inner, _Between):
            self.start = max(field.low, _integer(inner.start))
            self.end = min(field.high, _integer(inner.end))
        elif isinstance(inner, _On):
            self.start, self.end = inner.time, field.high
        else:
            self.start, self.end = field.low, field.high
        self.offset = inner.time if isinstance(inner, _On) else self.start

    def next(self, reference: int) -> int:
        if reference >= self.end:
            raise _NoValue
        if reference >= self.offset:
            following = reference + (self.period - (reference - self.offset) % self.period)
        else:
            following = self.offset
        if following < self.start:
            return self.start
        if following > self.end:
            raise _NoValue
        return following

    def matches(self, value: int) -> bool:
        return (
            value >= self.offset
            and (value - self.offset) % self.period == 0
            and self.start <= value <= self.end
        )

    def inside(self, start: int, end: int) -> list[int]:
        values = []
        try:
            if start < self.offset < end:
                values.append(self.offset)
            reference = self.next(start)
            while reference < end:
                if reference != self.offset:
                    values.append(reference)
                reference = self.next(reference)
        except _NoValue:
            pass
        return values


class _AndGenerator(_Generator):
    def __init__(self, conjunction: _And, field: _Field) -> None:
        self.items = [_list_item_generator(item, field) for item in conjunction.items]

    def next(self, reference: int) -> int:
        found = []
        for item in self.items:
            with contextlib.suppress(_NoValue):
                found.append(item.next(reference))
        found = sorted(value for value in found if value >= 0)
        if not found:
            raise _NoValue
        return found[0]

    def matches(self, value: int) -> bool:
        return any(item.matches(value) for item in self.items)

    def inside(self, start: int, end: int) -> list[int]:
        return self._walk(start, end)


def _list_item_generator(item: _Expression, field: _Field) -> _Generator:
    """`AndFieldValueGenerator.createCandidateGeneratorInstance`."""
    match item:
        case _Always():
            return _AlwaysGenerator(field)
        case _Between():
            return _BetweenGenerator(item)
        case _Every():
            return _EveryGenerator(item, field)
        case _On():
            return _OnGenerator(item)
    raise _JavaThrows(f"{type(item).__name__.strip('_')} inside a list")


def _generator(expression: _Expression, field: _Field) -> _Generator:
    """`FieldValueGeneratorFactory.forCronField`."""
    match expression:
        case _Always():
            return _AlwaysGenerator(field)
        case _And():
            return _AndGenerator(expression, field)
        case _Between():
            return _BetweenGenerator(expression)
        case _Every():
            return _EveryGenerator(expression, field)
        case _On(special="NONE"):
            return _OnGenerator(expression)
        case _On():
            raise _JavaThrows(f"{expression.special} in the {field.name} field")
    return _NullGenerator()


class _NullGenerator(_Generator):
    def next(self, reference: int) -> int:
        raise _NoValue

    def matches(self, value: int) -> bool:
        return False

    def inside(self, start: int, end: int) -> list[int]:
        return []


def _time_values(expression: _Expression, field: _Field) -> list[int]:
    """What `ExecutionTimeBuilder` builds a `TimeNode` from; an empty one is refused there."""
    values = _generator(expression, field).candidates(field.low, field.high)
    if not values:
        raise CronError(f"the {field.name} field matches no value")
    return values


def _year_values(expression: _Expression) -> list[int]:
    """The years the search stops in: those the generator matches, in 1970-2099.

    cron-utils checks a year with `generateCandidates(y, y)`, which is `isMatch(y)`, and moves
    to the next with `generateNextValue`. Both are ported; the two agree for every expression the
    year field accepts, which the tests check.
    """
    generator = _generator(expression, _YEAR)
    return [year for year in range(_YEAR.low, _YEAR.high + 1) if generator.matches(year)]


# --- day of month ----------------------------------------------------------------------------


def _month_length(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _special_day(on: _On, year: int, month: int) -> int | None:
    """`OnDayOfMonthValueGenerator`: the one day `L`, `L-n`, `nW` or `LW` picks, if any."""
    length = _month_length(year, month)
    match on.special:
        case "L":
            value = length - max(on.nth, 0)
        case "W":
            if on.time > length:
                raise _JavaThrows(f"{on.time}W in a month of {length} days")
            weekday = calendar.weekday(year, month, on.time)  # Monday = 0
            if weekday == 5:
                value = 3 if on.time == 1 else on.time - 1
            elif weekday == 6 and on.time + 1 <= length:
                value = on.time + 1
            else:
                value = on.time
        case "LW":
            overshoot = calendar.weekday(year, month, length) + 1 - 5
            value = length - overshoot if overshoot > 0 else length
        case _:
            return None
    return value if 1 <= value <= length else None


def _days_of_month(
    expression: _Expression, years: list[int], months: list[int]
) -> dict[tuple[int, int], tuple[int, ...]]:
    """{(year, month): days} for every month the search can stop in."""
    if isinstance(expression, _On) and expression.special != "NONE":
        days: dict[tuple[int, int], tuple[int, ...]] = {}
        for year in years:
            for month in months:
                day = _special_day(expression, year, month)
                days[year, month] = (day,) if day is not None else ()
        return days
    by_length = _plain_days(expression)
    return {
        (year, month): by_length[_month_length(year, month)] for year in years for month in months
    }


def _plain_days(expression: _Expression) -> dict[int, tuple[int, ...]]:
    """{month length: days} for a day-of-month field without a special: `generateCandidates(1,
    length)`, which can only depend on the month through its length."""
    generator = _generator(expression, _QUARTZ.day_of_month)
    return {length: tuple(generator.candidates(1, length)) for length in (28, 29, 30, 31)}


# --- day of week -----------------------------------------------------------------------------

_CRONITER_DAY = ("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT")  # by Quartz number - 1


@dataclass(frozen=True)
class _Weekdays:
    """A day-of-week field as croniter can say it: plain days, `n#k` items, `nL` items."""

    plain: frozenset[int] = frozenset()  # Quartz numbers, 1 = Sunday
    nth: frozenset[tuple[int, int]] = frozenset()
    last: frozenset[int] = frozenset()

    def __or__(self, other: _Weekdays) -> _Weekdays:
        return _Weekdays(self.plain | other.plain, self.nth | other.nth, self.last | other.last)


_SATURDAY = 7


def _weekdays(expression: _Expression) -> _Weekdays:
    """`FieldValueGeneratorFactory.createDayOfWeekValueGeneratorInstance`, per expression kind."""
    match expression:
        case _On(time, "NONE"):
            return _Weekdays(plain=frozenset({time}))
        case _On(time, "L") if time == _DEFAULT:
            return _Weekdays(plain=frozenset({_SATURDAY}))  # "L by itself simply means SAT"
        case _On(time, "L"):
            return _Weekdays(last=frozenset({time}))
        case _On(time, "HASH", nth):
            return _Weekdays(nth=frozenset({(time, nth)}))
        case _On():
            return _Weekdays()
        case _Between(start, end):
            if isinstance(start, str) or isinstance(end, str):
                raise _JavaThrows("L as the end of a day-of-week range")
            if end >= start:
                return _Weekdays(plain=frozenset(range(start, end + 1)))
            return _Weekdays(plain=frozenset([*range(start, 8), *range(1, end + 1)]))
        case _Every():
            generator = _EveryGenerator(expression, _QUARTZ.day_of_week)
            days = frozenset(range(generator.start, generator.end + 1, expression.period))
            if not days:
                raise _JavaThrows("a day-of-week step that matches no day")
            return _Weekdays(plain=days)
        case _And(items):
            found = _Weekdays()
            for item in items:
                found |= _weekdays(item)
            return found
        case _Always():
            return _Weekdays(plain=frozenset(range(1, 8)))
    return _Weekdays()  # `?` in a list: cron-utils' NullFieldValueGenerator, which adds nothing


# --- the days of a month, for SPRING, SPRING53, UNIX and CRON4J ------------------------------
#
# cron-utils' `SingleExecutionTime.generateDays` and the day-of-week generators it builds,
# ported line for line. A month's days depend on nothing but its length and the weekday it
# starts on, so they are worked out here for every kind of month, and said to croniter as
# day-of-month lists ANDed with weekday lists.


def _java_weekday(value: int, definition: _Definition) -> int:
    """`WeekDay.mapTo(value, ConstantsMapper.JAVA8)`: a day-of-week number of this definition as
    Java's `DayOfWeek`, Monday = 1 to Sunday = 7."""
    monday = definition.monday
    if not definition.first_day_zero:  # both weeks 1-7: `bothSameStartOfRange(1, 7, ...)`
        result = value + (1 - monday)
        if 1 - monday < 0 and result < 1:
            result = 7 + 1 - (1 - result)
        return result
    # A week from 0 against Java's from 1: cron-utils maps onto a week from 0 with Monday 0,
    # `bothSameStartOfRange(0, 6, ...)`, then adds one.
    result = value + (0 - monday)
    if 0 - monday < 0 and result < 0:
        result = 6 + 1 - (0 - result)
    return result % 7 + 1


def _weekday_of(year: int, month: int, day: int) -> int:
    """Java's `LocalDate.getDayOfWeek().getValue()`: Monday = 1 to Sunday = 7."""
    return calendar.weekday(year, month, day) + 1


class _OnDayOfWeek(_Generator):
    """`OnDayOfWeekValueGenerator`: `n`, `nL`, `n#k`, and `L` alone (day 7, whatever 7 is)."""

    def __init__(self, on: _On, year: int, month: int, definition: _Definition) -> None:
        self.on, self.year, self.month, self.definition = on, year, month, definition

    def _value(self, reference: int) -> int:
        on = self.on
        match on.special:
            case "HASH":
                return (on.nth - 1) * 7 + self._first(on.time)
            case "L" if on.time == _DEFAULT:
                return self._none(7, reference)
            case "L":
                return self._last(on.time)
            case "NONE":
                return self._none(on.time, reference)
        raise _NoValue

    def _first(self, time: int) -> int:
        diff = _weekday_of(self.year, self.month, 1) - _java_weekday(time, self.definition)
        if diff < 0:
            return 1 + abs(diff)
        if diff > 0:
            return 1 + 7 - diff
        return 1

    def _none(self, time: int, reference: int) -> int:
        day = self._first(time)
        if reference < 1:
            return day
        while day <= reference:
            day += 7
        return day

    def _last(self, time: int) -> int:
        length = _month_length(self.year, self.month)
        last = _weekday_of(self.year, self.month, length)
        required = _java_weekday(time, self.definition)
        diff = last - required
        if diff < 0:
            return length - (last + 7 - required)
        return length - diff

    def next(self, reference: int) -> int:
        value = self._value(reference)
        if value <= reference:
            raise _NoValue
        return value

    def matches(self, value: int) -> bool:
        try:
            return value == self._value(value - 1)
        except _NoValue:
            return False

    def inside(self, start: int, end: int) -> list[int]:
        return self._walk(start, end)


class _BetweenDayOfWeek(_Generator):
    """`BetweenDayOfWeekValueGenerator`: each value of the range read as a single day."""

    def __init__(
        self, between: _Between, field: _Field, year: int, month: int, definition: _Definition
    ) -> None:
        low, high = between.start, between.end
        if isinstance(low, str) or isinstance(high, str):
            raise _JavaThrows("L as the end of a day-of-week range")
        if high >= low:
            self.values = list(range(low, high + 1))
        else:  # FRI-WED is FRI-SAT plus SUN-WED
            self.values = [*range(low, field.high + 1), *range(field.low, high + 1)]
        self.year, self.month, self.definition = year, month, definition

    def matches(self, value: int) -> bool:
        weekday = _weekday_of(self.year, self.month, value) % 7 + (self.definition.monday - 1)
        return weekday in self.values

    def inside(self, start: int, end: int) -> list[int]:
        found: list[int] = []
        for value in self.values:
            day = _OnDayOfWeek(_On(value), self.year, self.month, self.definition)
            found += day.candidates(start, end)
        return sorted(found)


class _EveryDayOfWeek(_Generator):
    """`EveryDayOfWeekValueGenerator`: the weekdays `from`, `from + step`, ... up to `to`."""

    def __init__(
        self, every: _Every, field: _Field, year: int, month: int, definition: _Definition
    ) -> None:
        steps = _EveryGenerator(every, field)
        days = {
            _java_weekday(day, definition)
            for day in range(steps.start, steps.end + 1, every.period)
        }
        if not days:  # `EnumSet.copyOf` of nothing
            raise _JavaThrows("a day-of-week step that matches no day")
        self.days, self.year, self.month = days, year, month
        self.length = _month_length(year, month)

    def matches(self, value: int) -> bool:
        if not 1 <= value <= self.length:
            return False
        return _weekday_of(self.year, self.month, value) in self.days

    def inside(self, start: int, end: int) -> list[int]:
        return [day for day in range(start + 1, min(end, self.length + 1)) if self.matches(day)]


def _day_of_week_days(
    expression: _Expression, year: int, month: int, definition: _Definition
) -> list[int]:
    """`createDayOfWeekValueGeneratorInstance(...).generateCandidates(1, length)`."""
    field, length = definition.day_of_week, _month_length(year, month)
    match expression:
        case _On():
            return _OnDayOfWeek(expression, year, month, definition).candidates(1, length)
        case _Between():
            return _BetweenDayOfWeek(expression, field, year, month, definition).candidates(
                1, length
            )
        case _And(items):
            found: set[int] = set()
            for item in items:
                found.update(_day_of_week_days(item, year, month, definition))
            return sorted(found)
        case _Every():
            return _EveryDayOfWeek(expression, field, year, month, definition).candidates(1, length)
    return _generator(expression, field).candidates(1, length)


def _day_of_month_days(
    expression: _Expression, year: int, month: int, definition: _Definition
) -> list[int]:
    """`createDayOfMonthValueGeneratorInstance(...).generateCandidates(1, length)`."""
    if isinstance(expression, _On) and expression.special != "NONE":
        day = _special_day(expression, year, month)
        return [day] if day is not None else []
    return _generator(expression, definition.day_of_month).candidates(1, _month_length(year, month))


def _days(fields: _Fields, year: int, month: int, definition: _Definition) -> tuple[int, ...]:
    """`generateDaysDoWAndDoMSupported`: the days of this month the two day fields pick."""
    day_of_month, day_of_week = fields["day-of-month"], fields["day-of-week"]
    both_always = isinstance(day_of_month, _Always) and isinstance(day_of_week, _Always)
    if "QUESTION_MARK" in definition.day_of_week.specials:
        if both_always or isinstance(day_of_week, _Question):
            return tuple(_day_of_month_days(day_of_month, year, month, definition))
        if isinstance(day_of_month, _Question):
            return tuple(_day_of_week_days(day_of_week, year, month, definition))
        both = set(_day_of_month_days(day_of_month, year, month, definition))
        both &= set(_day_of_week_days(day_of_week, year, month, definition))
        return tuple(sorted(both))
    if both_always or isinstance(day_of_week, _Always):
        return tuple(_day_of_month_days(day_of_month, year, month, definition))
    if isinstance(day_of_month, _Always):
        return tuple(_day_of_week_days(day_of_week, year, month, definition))
    by_week = set(_day_of_week_days(day_of_week, year, month, definition))
    by_month = set(_day_of_month_days(day_of_month, year, month, definition))
    return tuple(sorted(by_month & by_week if definition.match_both_days else by_month | by_week))


#: For every month, one year of each kind: (leap year?, weekday of the 1st, Monday = 0) -> year.
#: The Gregorian calendar has all fourteen kinds within any 28 years from 1901 to 2099.
def _kinds_of(month: int) -> dict[tuple[bool, int], int]:
    kinds: dict[tuple[bool, int], int] = {}
    for year in range(2001, 2029):
        kinds.setdefault((calendar.isleap(year), calendar.weekday(year, month, 1)), year)
    return kinds


_KINDS = {month: _kinds_of(month) for month in range(1, 13)}


def _styled_part(fields: _Fields, definition: _Definition) -> _Part:
    """A pattern of SPRING, SPRING53, UNIX or CRON4J as croniter patterns.

    For each month the field allows and each kind of that month, the days are worked out as
    cron-utils works them out. Day d of a month that starts on weekday k is weekday k + d - 1;
    so "the days d, in months that start on the weekdays K" is croniter's `d` ANDed with the
    weekdays K + d - 1 - and that says any rule cron-utils has, without naming a year.

    Except one: February's days can depend on whether the year is a leap year, on days both kinds
    of February have (`L` is the 28th only in a common year). Those are said with the years
    written out, as far as croniter's year field goes: 2099. Java goes on past that.
    """
    named = {field.name: field for field in definition.fields}
    seconds = (
        _join(_time_values(fields["second"], named["second"]), range(60))
        if "second" in fields
        else "0"
    )
    minutes = _join(_time_values(fields["minute"], named["minute"]), range(60))
    hours = _join(_time_values(fields["hour"], named["hour"]), range(24))
    clock = f"{seconds} {minutes} {hours}"
    by_month: dict[int, dict[int, frozenset[int]]] = {}  # month -> day -> croniter weekdays
    leap_bound: list[tuple[int, int, bool]] = []  # (month, day, leap) said with years
    for month in _time_values(fields["month"], named["month"]):
        found: dict[tuple[bool, int], set[int]] = {}
        for (leap, first), year in _KINDS[month].items():
            found[leap, first] = set(_days(fields, year, month, definition))
        weekdays: dict[int, set[int]] = {}
        for day in range(1, 32):
            for leap in (False, True):
                for first in range(7):
                    if (leap, first) in found and day in found[leap, first]:
                        if (
                            (not leap, first) in found
                            and day <= _month_length(_KINDS[month][not leap, first], month)
                            and day not in found[not leap, first]
                        ):
                            leap_bound.append((month, day, leap))
                            continue
                        # croniter: Sunday = 0; here Monday = 0.
                        weekdays.setdefault(day, set()).add((first + day - 1 + 1) % 7)
        by_month[month] = {day: frozenset(names) for day, names in weekdays.items()}
    patterns: list[str] = []
    # Months whose days are told the same way share one set of patterns - also when one is
    # shorter: a day a month does not have cannot match in it, so only the days it has count.
    # Longest months first, so that the shorter ones join them.
    groups: list[tuple[dict[int, frozenset[int]], list[int]]] = []
    for month in sorted(by_month, key=lambda m: (-_month_length(2028, m), m)):
        rule, length = by_month[month], _month_length(2028, month)
        for group_rule, months in groups:
            if all(rule.get(day) == group_rule.get(day) for day in range(1, length + 1)):
                months.append(month)
                break
        else:
            groups.append((dict(rule), [month]))
    for group_rule, months in groups:
        months.sort()
        days_by_weekdays: dict[frozenset[int], list[int]] = {}
        for day, names in sorted(group_rule.items()):
            days_by_weekdays.setdefault(names, []).append(day)
        for names, days in days_by_weekdays.items():
            patterns.append(
                f"{clock} {_join(days, range(1, 32))} {_join(months, range(1, 13))} "
                f"{_join(sorted(names), range(7))}"
            )
    for month, day, leap in sorted(set(leap_bound)):
        years = [
            year
            for year in range(_YEAR.low, _YEAR.high + 1)
            if calendar.isleap(year) == leap and day in _days(fields, year, month, definition)
        ]
        if years:
            patterns.append(f"{clock} {day} {month} * {_years(years)}")
    return _Part(tuple(patterns), last_year=None)


# --- the croniter patterns -------------------------------------------------------------------


def _join(values: list[int] | tuple[int, ...], everything: range) -> str:
    return "*" if list(values) == list(everything) else ",".join(map(str, values))


def _years(values: list[int] | tuple[int, ...]) -> str:
    """The year field. croniter reads every year from 1970 to 2099 - written out or as a range -
    as `*`, and runs on past 2099 where cron-utils stops; `_Part.closest` cuts that off."""
    return _join(values, range(_YEAR.low, _YEAR.high + 1))


class _Part:
    """One pattern without `|`: the croniter patterns whose union it is.

    The croniter objects are built once and reused: building one is most of the cost, and a
    `W` or `LW` pattern becomes some thirty of them. croniter keeps its position inside the
    object, so the reuse is under a lock.

    `last_year` is where the search stops: 2099 for QUARTZ, whose year field ends there; none for
    the other styles, which have no year field and so no end in cron-utils.
    """

    __slots__ = ("_iterators", "_lock", "last_year", "patterns")

    def __init__(self, patterns: tuple[str, ...], last_year: int | None = _YEAR.high) -> None:
        # Imported here, never at module level - as `CronSchedule` always did. croniter calls
        # `platform.architecture()` on import, which runs `file` as a subprocess; importing it
        # with the module would do that in every process that imports ekbatan, and under gevent
        # one subprocess is enough to stop `multiprocessing` from seeing its children exit.
        from croniter import croniter

        self.patterns = patterns
        self.last_year = last_year
        # `day_or=False`: where a pattern restricts both day fields, a day must match both.
        # QUARTZ's patterns always leave one of them `*`, where it makes no difference.
        self._iterators = [
            croniter(
                pattern,
                _EPOCH,
                second_at_beginning=True,
                max_years_between_matches=130,
                day_or=False,
            )
            for pattern in patterns
        ]
        self._lock = threading.Lock()

    def closest(self, start: datetime) -> datetime | None:
        """cron-utils' `nextClosestMatch`: the earliest match at or after `start`.

        A start that matches is returned as it is, fraction and all. The 100-year limit is
        cron-utils' own.
        """
        from croniter import CroniterBadDateError

        whole = start.replace(microsecond=0)
        before = _shift(whole, -1)
        found: list[datetime] = []
        with self._lock:
            for iterator in self._iterators:
                with contextlib.suppress(CroniterBadDateError):
                    found.append(iterator.get_next(datetime, start_time=before))
        if not found:
            return None
        earliest = min(found)
        if self.last_year is not None and earliest.year > self.last_year:
            return None
        if earliest == whole:
            return start
        if earliest.year - start.year > 100:
            return None
        return earliest

    def next_after(self, start: datetime) -> datetime | None:
        """cron-utils' `SingleExecutionTime.nextExecution`."""
        following = self.closest(start)
        if following is not None and following == start:
            following = self.closest(_shift(start, 1))
        return following


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _shift(moment: datetime, seconds: int) -> datetime:
    """Plus or minus whole seconds of real time, as Java's `plusSeconds`, kept in the zone."""
    return (moment.astimezone(UTC) + timedelta(seconds=seconds)).astimezone(moment.tzinfo)


def _quartz_part(fields: _Fields) -> _Part:
    second, minute, hour = fields["second"], fields["minute"], fields["hour"]
    day_of_month, month, day_of_week = (
        fields["day-of-month"],
        fields["month"],
        fields["day-of-week"],
    )
    year = fields["year"]
    seconds = _join(_time_values(second, _QUARTZ.fields[0]), range(60))
    minutes = _join(_time_values(minute, _QUARTZ.fields[1]), range(60))
    hours = _join(_time_values(hour, _QUARTZ.fields[2]), range(24))
    month_values = _time_values(month, _QUARTZ.fields[4])
    years = _year_values(year)
    clock = f"{seconds} {minutes} {hours}"
    patterns: list[str] = []
    if isinstance(day_of_month, _Question):
        weekdays = _weekdays(day_of_week)
        tail = f"{_join(month_values, range(1, 13))}"
        year_text = _years(years)
        if years:
            if weekdays.plain:
                names = ",".join(_CRONITER_DAY[d - 1] for d in sorted(weekdays.plain))
                if len(weekdays.plain) == 7:
                    names = "*"
                patterns.append(f"{clock} * {tail} {names} {year_text}")
            for day, nth in sorted(weekdays.nth):
                if nth <= 5:  # a sixth or seventh such weekday never exists
                    patterns.append(f"{clock} * {tail} {_CRONITER_DAY[day - 1]}#{nth} {year_text}")
            for day in sorted(weekdays.last):
                patterns.append(f"{clock} * {tail} L{day - 1} {year_text}")
    elif years:
        months = _join(month_values, range(1, 13))
        if not (isinstance(day_of_month, _On) and day_of_month.special != "NONE"):
            by_length = _plain_days(day_of_month)
            every = by_length[31]
            if all(by_length[n] == tuple(d for d in every if d <= n) for n in (28, 29, 30)):
                # The same days in every month, as far as each month goes: one pattern.
                if every:
                    patterns.append(
                        f"{clock} {_join(every, range(1, 32))} {months} * {_years(years)}"
                    )
                return _Part(tuple(patterns))
        days = _days_of_month(day_of_month, years, month_values)
        # Group the months by (days, years) so that the patterns stay few and short.
        by_month: dict[tuple[tuple[int, ...], tuple[int, ...]], list[int]] = {}
        for month_value in month_values:
            by_days: dict[tuple[int, ...], list[int]] = {}
            for year_value in years:
                by_days.setdefault(days[year_value, month_value], []).append(year_value)
            for day_tuple, year_list in by_days.items():
                if day_tuple:
                    by_month.setdefault((day_tuple, tuple(year_list)), []).append(month_value)
        for (day_tuple, year_tuple), month_list in by_month.items():
            patterns.append(
                f"{clock} {_join(day_tuple, range(1, 32))} {_join(month_list, range(1, 13))} * "
                f"{_years(year_tuple)}"
            )
    return _Part(tuple(patterns))


# --- the public face -------------------------------------------------------------------------


@dataclass(frozen=True)
class CompiledCron:
    """A pattern, compiled: the parts of a `||` or `|`, each a union of croniter patterns."""

    parts: tuple[_Part, ...]

    @property
    def croniter_patterns(self) -> tuple[tuple[str, ...], ...]:
        """What croniter is given, per part. For tests and for reading, not for parsing back."""
        return tuple(part.patterns for part in self.parts)

    def next_after(self, start: datetime) -> datetime | None:
        """The next time after `start`, an aware datetime in the schedule's zone; None if none.

        cron-utils' `CompositeExecutionTime`: the earliest of the parts, each computed on its
        own - which is not quite the same as the union, because each part keeps or drops the
        start's fraction by its own rule.
        """
        found = [t for t in (part.next_after(start) for part in self.parts) if t is not None]
        return min(found) if found else None


@functools.lru_cache(maxsize=512)
def compile_cron(pattern: str, style: str) -> CompiledCron:
    """Read `pattern` as cron-utils reads it for `style` - a `CronStyle` name - and raise
    `CronError` where Java would not run it.

    Kept for the next time: working out a style's days takes some milliseconds, and the same
    pattern is read again each time a schedule is. What comes back never changes; the croniter
    objects inside keep their place under a lock.
    """
    definition = _DEFINITIONS[style]
    if not _ALLOWED.fullmatch(pattern):
        raise CronError("only printable ASCII is accepted")
    try:
        if definition is _QUARTZ:
            return CompiledCron(tuple(_quartz_part(f) for f in _parse(pattern, definition)))
        return CompiledCron(tuple(_styled_part(f, definition) for f in _parse(pattern, definition)))
    except _JavaThrows as exc:
        raise CronError(
            f"Java's cron-utils accepts this but throws when computing a time ({exc}), "
            "so it is refused here up front"
        ) from exc
