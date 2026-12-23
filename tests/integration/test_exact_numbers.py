"""Every number an event carries arrives as written: in the outbox, its copy, the handler, the
streaming reader, and an application's own JSON column.

JSON carries only text, numbers, true/false and null, and text passes every step unchanged, so
numbers are what can go wrong: a step that reads one as a float turns ``120.50`` into ``120.5`` and
cuts a long decimal to 17 digits. This sends one awkward event through every step on every
database - a trailing zero, 18 and 50 decimals, 60 digits, an exponent, a negative, a whole number
past 64 bits, the largest 64-bit one, a float, and text with Persian, an emoji, quotes, a
backslash, a newline and a control character - the same values Java and Rust check.

What a database does to the text is asserted as what it does: PostgreSQL's ``jsonb`` keeps every
digit but sorts the keys, adds spaces and writes ``1E-7`` out as ``0.0000001``, and refuses the
character ``\\u0000``; MySQL's ``JSON`` type, which the event tables do not use but an
application's own ``json_column()`` does, keeps every number with a fraction as a double.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, fields
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Text, cast, select

import ekbatan.persistence as sync_persistence
from ekbatan import DEFAULT_SHARD, Action, ModelEvent
from ekbatan._json import json_name, loads
from ekbatan.config import ShardGroupConfig, ShardingConfig, ShardMemberConfig
from ekbatan.events import EventDispatch, EventFanout, EventHandlerRegistry
from ekbatan.ids import ShardedId
from ekbatan.schema import json_column
from ekbatan.streaming import ActionEvent
from fixtures.domain import Wallet
from fixtures.executing import run
from fixtures.handlers import RecordingHandler, of_kind
from fixtures.logins import data_source
from fixtures.schema import EVENT_NOTIFICATIONS, EVENTS
from modes import stager_twin

MODES = ("sync", "async")
HANDLER_KINDS = ("sync", "async")

TEXT = 'Persian: \u0633\u0644\u0627\u0645, emoji: \U0001f642, "q" \\ \n \u0001'


@dataclass(frozen=True, kw_only=True)
class AwkwardValues:
    trailing_zero: Decimal
    eighteen_decimals: Decimal
    fifty_decimals: Decimal
    sixty_digits: Decimal
    tiny: Decimal
    negative: Decimal
    huge_whole: int
    largest_long: int
    a_double: float
    text: str


AWKWARD = AwkwardValues(
    trailing_zero=Decimal("120.50"),
    eighteen_decimals=Decimal("0.123456789012345678"),
    fifty_decimals=Decimal("3.14159265358979323846264338327950288419716939937510"),
    sixty_digits=Decimal("123456789012345678901234567890.123456789012345678901234567890"),
    tiny=Decimal("0.0000001"),
    negative=Decimal("-0.01"),
    huge_whole=2**70,
    largest_long=9223372036854775807,
    a_double=0.1,
    text=TEXT,
)

#: The JSON Ekbatan writes for them, Java's text: `BigDecimal.toString()` for a decimal (so
#: `0.0000001` is `1E-7`), `Double.toString()` for a float.
VALUES_JSON = (
    '{"trailingZero":120.50,"eighteenDecimals":0.123456789012345678,'
    '"fiftyDecimals":3.14159265358979323846264338327950288419716939937510,'
    '"sixtyDigits":123456789012345678901234567890.123456789012345678901234567890,'
    '"tiny":1E-7,"negative":-0.01,"hugeWhole":1180591620717411303424,'
    '"largestLong":9223372036854775807,"aDouble":0.1,'
    '"text":"Persian: \u0633\u0644\u0627\u0645, emoji: \U0001f642, \\"q\\" \\\\ \\n \\u0001"}'
)


@dataclass(frozen=True, kw_only=True)
class AwkwardEvent(ModelEvent["Wallet"]):
    trailing_zero: Decimal
    eighteen_decimals: Decimal
    fifty_decimals: Decimal
    sixty_digits: Decimal
    tiny: Decimal
    negative: Decimal
    huge_whole: int
    largest_long: int
    a_double: float
    text: str


class AwkwardAction(Action[AwkwardValues, Wallet]):
    """A wallet whose action params and event both carry the awkward values."""

    def perform(self, principal: str | None, params: AwkwardValues) -> Wallet:
        wallet = Wallet.open(
            id=ShardedId[Wallet].generate(DEFAULT_SHARD),
            owner_id=uuid4(),
            currency="EUR",
            balance=Decimal("0"),
            created_date=self.clock.instant(),
        )
        values = {f.name: getattr(params, f.name) for f in fields(params)}
        return self.plan.add(wallet.evolve(emit=AwkwardEvent(model_id=str(wallet.id), **values)))


stager_twin(AwkwardAction)


def awkward(executor: Any, values: AwkwardValues = AWKWARD) -> Wallet:
    return run(executor, AwkwardAction(executor.clock), values)


def assert_exact(got: Any, want: Any, where: str) -> None:
    """The same value, of the same type, written the same way: `120.50` is not `120.5`."""
    assert type(got) is type(want), f"{where}: {type(got).__name__}, wanted {type(want).__name__}"
    assert got == want and str(got) == str(want), f"{where}: {got!r}, wanted {want!r}"


def assert_exact_json(read: Any, where: str) -> None:
    """A JSON object read back: each value as the awkward one, a float read as the Decimal of
    its text, as Ekbatan reads every number with a fraction."""
    for field in fields(AwkwardValues):
        want = getattr(AWKWARD, field.name)
        if isinstance(want, float):
            want = Decimal(repr(want))
        assert_exact(read[json_name(field.name)], want, f"{where}.{field.name}")


@pytest.fixture
def sync_registry(registry: Any, backend: Any, mode: str) -> Iterator[Any]:
    """The registry fan-out and dispatch run on: the test's own in a sync run, a sync one over
    the same database in an async run (as in `test_eventlog_json_text`)."""
    if mode == "sync":
        yield registry
        return
    config = ShardingConfig.builder().default_shard(DEFAULT_SHARD)
    built = sync_persistence.DatabaseRegistry.from_config(
        config.groups(
            [
                ShardGroupConfig.builder()
                .group(0)
                .name("group-0")
                .with_member(
                    ShardMemberConfig.builder()
                    .member(0)
                    .name("ekbatan_main")
                    .primary_config(data_source(backend.url("ekbatan_main"), pool_size=5))
                    .build()
                )
                .build()
            ]
        ).build()
    )
    try:
        yield built
    finally:
        built.close()


def stored_text(registry: Any, table: Any) -> tuple[str, str]:
    """``payload`` and ``action_params`` of the awkward event's row, as the database gives them
    back as text."""
    with registry.default.connection(readonly=True) as conn:
        (row,) = conn.execute(
            select(cast(table.c.payload, Text), cast(table.c.action_params, Text)).where(
                table.c.event_type == "AwkwardEvent"
            )
        ).all()
    return row[0], row[1]


def test_the_outbox_keeps_every_number(executor, registry, dialect):
    wallet = awkward(executor)

    payload, params = stored_text(registry, EVENTS)

    if dialect == "postgres":
        # jsonb keeps every digit; its own text sorts the keys, adds spaces, and writes an
        # exponent out.
        assert '"tiny": 0.0000001' in payload and "1E-7" not in payload
        assert '"tiny": 0.0000001' in params
        assert '"trailingZero": 120.50' in payload
    else:
        written = f'{{"modelId":"{wallet.id}","modelName":"Wallet",{VALUES_JSON[1:]}'
        assert payload == written, "the text Ekbatan wrote, as it wrote it"
        assert params == VALUES_JSON
    assert_exact_json(loads(payload), "payload")
    assert_exact_json(loads(params), "action_params")


def test_the_copy_and_the_handler_get_every_number(
    executor, registry, sync_registry, clock, handler_kind
):
    awkward(executor)

    recorder = RecordingHandler("awkward", AwkwardEvent)
    subscriptions = EventHandlerRegistry([of_kind(handler_kind, recorder)])
    fanout = EventFanout(sync_registry, subscriptions, clock=clock)
    dispatch = EventDispatch(sync_registry, subscriptions, clock=clock)
    try:
        assert fanout.drain_once() == 1
        dispatch.drain_once()
    finally:
        dispatch.close()

    assert stored_text(registry, EVENT_NOTIFICATIONS) == stored_text(registry, EVENTS), (
        "the notification's copy is the event row's text"
    )
    assert recorder.calls == 1
    event = recorder.received[0].event
    for field in fields(AwkwardValues):
        assert_exact(getattr(event, field.name), getattr(AWKWARD, field.name), field.name)
    assert_exact_json(recorder.received[0].action_params, "action_params")


def test_the_streaming_reader_gets_every_number(executor, registry, dialect):
    """A JSON message as Debezium sends it: the JSON columns as their text."""
    awkward(executor)
    with registry.default.connection(readonly=True) as conn:
        row = dict(
            conn.execute(select(EVENTS).where(EVENTS.c.event_type == "AwkwardEvent")).one()._mapping
        )
    row["payload"], row["action_params"] = stored_text(registry, EVENTS)
    row["id"], row["action_id"] = str(row["id"]), str(row["action_id"])

    event = ActionEvent.from_message(row, json_columns_are_strings=True)

    assert_exact_json(event.payload, "payload")
    assert_exact_json(event.action_params, "action_params")


NOTES = Table(
    "exact_number_notes",
    MetaData(),
    Column("id", Integer, primary_key=True, autoincrement=False),
    Column("body", json_column()),
)


@pytest.fixture
def notes(registry: Any, backend: Any) -> Iterator[Table]:
    # Through the backend: an async run rebinds this module's own names to their twins, and
    # this table is made with a sync pool in both runs (as in `test_json_columns`).
    source = backend.data_source("ekbatan_main")
    try:
        NOTES.metadata.create_all(source.sqlalchemy_engine)
        with source.sqlalchemy_engine.begin() as conn:
            conn.execute(NOTES.delete())
        yield NOTES
    finally:
        source.close()


def test_an_application_json_column_gets_every_number_mysql_s_json_type_aside(
    registry, notes, dialect
):
    body = {json_name(f.name): getattr(AWKWARD, f.name) for f in fields(AwkwardValues)}
    with registry.default.connection() as conn:
        conn.execute(notes.insert().values(id=1, body=body))
    with registry.default.connection(readonly=True) as conn:
        (read,) = conn.execute(select(notes.c.body)).scalars().all()

    if dialect == "mysql":
        # MySQL's own JSON type keeps every number with a fraction as a double: the database
        # changed it, not the reading. The event tables are text there for this reason.
        assert {k: str(v) for k, v in read.items() if k != "text"} == {
            "trailingZero": "120.5",
            "eighteenDecimals": "0.12345678901234568",
            "fiftyDecimals": "3.141592653589793",
            "sixtyDigits": "1.2345678901234566E+29",
            "tiny": "1E-7",
            "negative": "-0.01",
            "hugeWhole": "1.1805916207174113E+21",
            "largestLong": "9223372036854775807",
            "aDouble": "0.1",
        }, "MySQL's JSON type: every number with a fraction, and a whole one past 64 bits, a double"
        assert read["text"] == TEXT
        return
    assert_exact_json(read, "body")


def test_postgresql_refuses_the_zero_character_and_the_others_keep_it(executor, registry, dialect):
    zero = AwkwardValues(**{**AWKWARD.__dict__, "text": "before\u0000after"})

    if dialect == "postgres":
        with pytest.raises(Exception, match=r"\\u0000"):
            awkward(executor, zero)
        return
    awkward(executor, zero)
    payload, _ = stored_text(registry, EVENTS)
    assert loads(payload)["text"] == "before\u0000after"
