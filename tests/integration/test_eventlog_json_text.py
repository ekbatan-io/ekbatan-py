"""A payload's `19.99` and `120.50` stay as written: in the outbox, its copy, and the handler.

MySQL's `JSON` type keeps every number with a fraction as a double, so `120.50` would read back as
`120.5`, with its keys reordered - and Debezium, reading the stored double, sends a number of
10,000,000 or more in its full expansion. So on MySQL the two event tables keep `action_params`
and `payload` as text with a `JSON_VALID` check (`ekbatan.schema`), which is also what MariaDB's
own `JSON` is. This holds the result on every database: the text Ekbatan wrote is the text
stored (PostgreSQL's `jsonb` keeps the digits and reorders the keys), fan-out copies it as it
is, and a handler gets the decimals with their scale. The executor runs both modes; fan-out and
dispatch are sync in both, as in `test_time_kinds_handlers`.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import Text, cast, literal, select, update
from sqlalchemy.exc import DBAPIError

import ekbatan.persistence as sync_persistence
from ekbatan import DEFAULT_SHARD, Action
from ekbatan._json import loads
from ekbatan.config import ShardGroupConfig, ShardingConfig, ShardMemberConfig
from ekbatan.events import EventDispatch, EventFanout, EventHandlerRegistry
from ekbatan.ids import ShardedId
from fixtures.domain import Wallet, WalletMoneyDepositedEvent
from fixtures.executing import run
from fixtures.handlers import RecordingHandler, of_kind
from fixtures.logins import data_source
from fixtures.schema import EVENT_NOTIFICATIONS, EVENTS
from modes import stager_twin

MODES = ("sync", "async")
HANDLER_KINDS = ("sync", "async")

#: The text the outbox keeps for these, on every database but PostgreSQL: its own, compact.
AMOUNT, NEW_BALANCE = "19.99", "120.50"


@dataclass(frozen=True)
class DepositedParams:
    amount: Decimal
    new_balance: Decimal


class DepositedAction(Action[DepositedParams, Wallet]):
    """A wallet with a deposit on it: the action's params and the event both carry fractions."""

    def perform(self, principal: str | None, params: DepositedParams) -> Wallet:
        wallet = Wallet.open(
            id=ShardedId[Wallet].generate(DEFAULT_SHARD),
            owner_id=uuid4(),
            currency="EUR",
            balance=params.new_balance,
            created_date=self.clock.instant(),
        )
        return self.plan.add(
            wallet.evolve(
                emit=WalletMoneyDepositedEvent(
                    model_id=str(wallet.id),
                    amount=params.amount,
                    new_balance=params.new_balance,
                )
            )
        )


stager_twin(DepositedAction)


def deposited(executor: Any) -> Wallet:
    return run(
        executor,
        DepositedAction(executor.clock),
        DepositedParams(amount=Decimal(AMOUNT), new_balance=Decimal(NEW_BALANCE)),
    )


@pytest.fixture
def sync_registry(registry: Any, backend: Any, mode: str) -> Iterator[Any]:
    """The registry fan-out and dispatch run on: the test's own in a sync run, a sync one over
    the same database in an async run (as in `test_time_kinds_handlers`)."""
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
    """``payload`` and ``action_params`` of the deposit's row, as the database gives them back
    as text."""
    with registry.default.connection(readonly=True) as conn:
        (row,) = conn.execute(
            select(cast(table.c.payload, Text), cast(table.c.action_params, Text)).where(
                table.c.event_type == "WalletMoneyDepositedEvent"
            )
        ).all()
    return row[0], row[1]


def test_the_payload_and_the_params_are_stored_as_written(executor, registry, dialect):
    wallet = deposited(executor)

    payload, params = stored_text(registry, EVENTS)

    if dialect == "postgres":
        # jsonb keeps a number's digits; its own text puts keys in its order, with spaces.
        assert f'"amount": {AMOUNT}' in payload and f'"newBalance": {NEW_BALANCE}' in payload
        assert f'"amount": {AMOUNT}' in params and f'"newBalance": {NEW_BALANCE}' in params
    else:
        assert payload == (
            f'{{"modelId":"{wallet.id}","modelName":"Wallet",'
            f'"amount":{AMOUNT},"newBalance":{NEW_BALANCE}}}'
        ), "the text Ekbatan wrote, as it wrote it"
        assert params == f'{{"amount":{AMOUNT},"newBalance":{NEW_BALANCE}}}'


def test_fan_out_copies_the_text_and_the_handler_gets_the_digits(
    executor, registry, sync_registry, clock, handler_kind
):
    deposited(executor)

    recorder = RecordingHandler("deposits", WalletMoneyDepositedEvent)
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
    assert (str(event.amount), str(event.new_balance)) == (AMOUNT, NEW_BALANCE), (
        "the scale is kept: 120.50, not 120.5"
    )
    params = recorder.received[0].action_params
    assert (str(params["amount"]), str(params["newBalance"])) == (AMOUNT, NEW_BALANCE)


def test_mysql_and_mariadb_refuse_text_that_is_not_json(executor, registry, dialect):
    if dialect not in ("mysql", "mariadb"):
        pytest.skip("the JSON_VALID check is MySQL's and MariaDB's")
    deposited(executor)

    with pytest.raises(DBAPIError) as refused, registry.default.connection() as conn:
        conn.execute(
            update(EVENTS)
            .where(EVENTS.c.event_type == "WalletMoneyDepositedEvent")
            .values(payload=literal("not json", Text))
        )

    assert "ck_events_payload_json" in str(refused.value), "the check that refused it, named"
    payload, _ = stored_text(registry, EVENTS)
    assert loads(payload)["newBalance"] == Decimal(NEW_BALANCE), "and the row is as it was"
