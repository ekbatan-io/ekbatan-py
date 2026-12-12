"""Batch writes past what one statement can carry.

One statement carries at most 65535 values on PostgreSQL through psycopg, 32767 through asyncpg
and 32766 on SQLite, where a UNION ALL - a batch update's shape there - may also have at most 500
parts. Java's jOOQ sends a larger batch as one statement with its values written into the SQL
text. Here a batch past ``_MAX_VALUES`` values is cut into several statements, sent one after
another on the connection the write uses anyway. Nothing opens a transaction or a savepoint for
them - the user's to decide (2026-12-12): inside the caller's transaction they go with it, and
outside one each is saved as it runs, so a failed one leaves the earlier ones saved.

Every failure below is a real one from the database: a duplicate in a unique column, placed in
the batch's last row so that it lands in its last statement.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    MetaData,
    String,
    Table,
    Uuid,
    event,
    func,
    select,
)
from sqlalchemy.exc import IntegrityError

from ekbatan.domain import Model
from ekbatan.errors import StaleRecordError, ValidationError
from ekbatan.ids import ShardedId
from ekbatan.repository import _MAX_VALUES, AbstractRepository, _pieces
from fixtures.domain import NOW, Wallet
from fixtures.schema import WALLETS
from modes import rebased

#: Each test runs on the sync API and on `ekbatan.aio` - see tests/modes.py.
MODES = ("sync", "async")

metadata = MetaData()

#: A table of this module's own, for its unique column: a duplicate there is an error every
#: database raises, in an insert and in an update alike.
ITEMS = Table(
    "batch_items",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("version", BigInteger, nullable=False),
    Column("state", String(24), nullable=False),
    Column("code", String(32), nullable=False, unique=True),
    Column("created_date", DateTime, nullable=False),
    Column("updated_date", DateTime, nullable=False),
)

#: Values an item's update carries: its six columns and the version it was read at.
ITEM_VALUES = len(ITEMS.columns) + 1

#: Just past one statement's values, so a batch of items is cut in two.
TWO_PIECES = _MAX_VALUES // ITEM_VALUES + 30


class ItemRecord(dict[str, Any]):
    __slots__ = ()

    def __init__(
        self,
        *,
        id: UUID,
        version: int,
        state: str,
        code: str,
        created_date: datetime,
        updated_date: datetime,
    ) -> None:
        super().__init__(
            id=id,
            version=version,
            state=state,
            code=code,
            created_date=created_date,
            updated_date=updated_date,
        )


class ItemState(Enum):
    ACTIVE = "ACTIVE"
    DELETED = "DELETED"


@dataclass(frozen=True, kw_only=True)
class Item(Model[ShardedId["Item"], ItemState]):
    code: str

    def validate(self) -> None:
        pass


@rebased
class ItemRepository(AbstractRepository[Item, ItemRecord, ShardedId[Item]]):
    def to_record(self, item: Item) -> ItemRecord:
        return ItemRecord(
            id=item.id.value,
            version=item.version,
            state=item.state.name,
            code=item.code,
            created_date=item.created_date,
            updated_date=item.updated_date or item.created_date,
        )

    def from_record(self, record: ItemRecord) -> Item:
        return Item(
            id=ShardedId[Item](record["id"]),
            version=record["version"],
            state=ItemState[record["state"]],
            code=record["code"],
            created_date=record["created_date"],
            updated_date=record["updated_date"],
        )


@rebased
class UnevenItemRepository(ItemRepository):
    """Leaves `updated_date` out of the record of an item whose code starts with "odd"."""

    def to_record(self, item: Item) -> ItemRecord:
        record = ItemRepository.to_record(self, item)
        if item.code.startswith("odd"):
            del record["updated_date"]
        return record


@pytest.fixture
def items(registry, clock):
    """This module brings its own table, so it creates and empties it itself. `run_sync` on an
    async connection, as SQLAlchemy's asyncio API says: DDL helpers are sync."""
    engine = registry.default.primary.sqlalchemy_engine
    with engine.begin() as conn:
        if hasattr(conn, "run_sync"):
            conn.run_sync(metadata.create_all)
        else:
            metadata.create_all(conn)
        conn.execute(ITEMS.delete())
    return ItemRepository(Item, ITEMS, registry, clock=clock)


@pytest.fixture
def sql(registry):
    """Every statement the primary sends, in order."""
    seen: list[str] = []

    @event.listens_for(registry.default.primary.sqlalchemy_engine, "before_cursor_execute")
    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    return seen


def statements(seen: Sequence[str], verb: str) -> int:
    return sum(1 for statement in seen if statement.lstrip().upper().startswith(verb))


def some_items(n: int, *, last_repeats_first: bool = False) -> list[Item]:
    made = [
        Item(
            id=ShardedId[Item].random(),
            version=1,
            state=ItemState.ACTIVE,
            code=f"code-{i}",
            created_date=NOW,
            updated_date=NOW,
        )
        for i in range(n)
    ]
    if last_repeats_first:
        made[-1] = made[-1].evolve(code=made[0].code)
    return made


def renamed(stored: Sequence[Item], *, last_repeats_first: bool = False) -> list[Item]:
    """Every item with a new code - the last one taking the first's, when asked."""
    changed = [item.evolve(code=f"renamed-{i}") for i, item in enumerate(stored)]
    if last_repeats_first:
        changed[-1] = changed[-1].evolve(code=changed[0].code)
    return changed


def stored_items(registry) -> dict[UUID, tuple[int, str]]:
    with registry.default.connection() as conn:
        rows = conn.execute(select(ITEMS.c.id, ITEMS.c.version, ITEMS.c.code)).all()
    return {row.id: (row.version, row.code) for row in rows}


def wallets_at(registry, version: int) -> int:
    with registry.default.connection() as conn:
        return conn.execute(
            select(func.count()).select_from(WALLETS).where(WALLETS.c.version == version)
        ).scalar_one()


# ------------------------------------------------------------------- past one statement's values


def test_a_batch_past_one_statements_values_is_added_and_updated_whole(
    wallet_repository, registry, sql, dialect
):
    """6000 wallets of ten columns are 66000 values to insert, and 66000 to update with the
    version each was read at: past what psycopg can send in one statement. Before the split,
    the update was refused outright on PostgreSQL ("number of parameters must be between 0 and
    65535"), on asyncpg and SQLite well before that."""
    n = 6000
    values = len(WALLETS.columns) + 1
    pieces = len(_pieces(n, values))
    assert pieces == 3, "the figure the statement counts below rest on"
    wallets = [
        Wallet.open(
            id=ShardedId[Wallet].random(),
            owner_id=uuid4(),
            currency="EUR",
            balance=Decimal("1.00"),
            created_date=NOW,
        )
        for _ in range(n)
    ]

    stored = wallet_repository.add_all(wallets)

    assert [w.id for w in stored] == [w.id for w in wallets], "every row, in the batch's order"
    if dialect != "mysql":  # MySQL has no INSERT ... RETURNING: its driver sends that batch
        assert statements(sql, "INSERT") == pieces, "three statements, one a piece"

    sql.clear()
    updated = wallet_repository.update_all([w.deposit(Decimal("1.00")) for w in stored])

    assert [w.id for w in updated] == [w.id for w in wallets]
    assert {w.version for w in updated} == {2}
    assert {w.balance for w in updated} == {Decimal("2.0000")}
    # SQLite's UNION ALL may have at most 500 parts, so a batch update there is cut by rows.
    assert statements(sql, "UPDATE") == (n // 500 if dialect == "sqlite" else pieces)
    assert wallets_at(registry, 2) == n

    wallet_repository.update_all_no_result([w.deposit(Decimal("1.00")) for w in updated])

    assert wallets_at(registry, 3) == n, "and without reading anything back"


def test_a_sqlite_batch_update_of_more_than_500_rows_is_written(items, registry, sql, dialect):
    """SQLite refused a 501-row batch update ("too many terms in compound SELECT") long before
    it ran out of values. 501 rows are two statements there and one everywhere else."""
    stored = items.add_all(some_items(501))
    sql.clear()

    items.update_all(renamed(stored))

    assert statements(sql, "UPDATE") == (2 if dialect == "sqlite" else 1)
    assert set(stored_items(registry).values()) == {(2, f"renamed-{i}") for i in range(501)}


# ---------------------------------------------- a failed piece, outside and inside a transaction


def items_at(registry, version: int) -> int:
    return sum(1 for got, _ in stored_items(registry).values() if got == version)


def before_the_last(pieces: list[slice], total: int) -> int:
    """How many rows the pieces before the last one hold."""
    return total - len(range(total)[pieces[-1]])


def test_an_insert_whose_last_piece_fails_outside_a_transaction_keeps_the_earlier_pieces(
    items, registry, dialect
):
    """Nothing wraps the pieces, so each one is saved as it runs: the batch raises, and exactly
    the rows of the pieces before the failed one are there."""
    if dialect == "mysql":
        pytest.skip("MySQL has no INSERT ... RETURNING: the batch goes to the driver whole")
    pieces = _pieces(TWO_PIECES, ITEM_VALUES)
    assert len(pieces) == 2

    with pytest.raises(IntegrityError):
        items.add_all(some_items(TWO_PIECES, last_repeats_first=True))

    assert len(stored_items(registry)) == before_the_last(pieces, TWO_PIECES)


@pytest.mark.parametrize("method", ["update_all", "update_all_no_result"])
def test_an_update_whose_last_piece_fails_outside_a_transaction_keeps_the_earlier_pieces(
    items, registry, dialect, method
):
    stored = items.add_all(some_items(TWO_PIECES))
    pieces = _pieces(TWO_PIECES, ITEM_VALUES, most_rows=500 if dialect == "sqlite" else None)
    assert len(pieces) > 1

    with pytest.raises(IntegrityError):
        getattr(items, method)(renamed(stored, last_repeats_first=True))

    saved = before_the_last(pieces, TWO_PIECES)
    assert items_at(registry, 2) == saved, "the pieces before the failed one, saved"
    assert items_at(registry, 1) == TWO_PIECES - saved, "the failed piece's rows, as they were"


def test_an_insert_whose_last_piece_fails_inside_a_transaction_saves_nothing(items, registry):
    """The caller's transaction is the unit: the error leaves the block and takes every piece
    with it."""
    with pytest.raises(IntegrityError), registry.default.transaction():
        items.add_all(some_items(TWO_PIECES, last_repeats_first=True))

    assert stored_items(registry) == {}, "not one row"


@pytest.mark.parametrize("method", ["update_all", "update_all_no_result"])
def test_an_update_whose_last_piece_fails_inside_a_transaction_saves_nothing(
    items, registry, method
):
    stored = items.add_all(some_items(TWO_PIECES))
    before = stored_items(registry)

    with pytest.raises(IntegrityError), registry.default.transaction():
        getattr(items, method)(renamed(stored, last_repeats_first=True))

    assert stored_items(registry) == before, "every row as it was, at version 1"


def test_a_stale_row_fails_a_split_batch_once_every_piece_has_run(items, registry):
    """The count is checked against the batch as a whole, as Java checks its one statement's:
    the rows that matched are written - outside a transaction there is nothing to undo them,
    as there is not in Java - and the error names the whole batch."""
    stored = items.add_all(some_items(TWO_PIECES))
    items.update(stored[0].evolve(code="moved-on"))

    with pytest.raises(StaleRecordError, match=f"expected to update {TWO_PIECES} .* matched "):
        items.update_all(renamed(stored))

    rows = stored_items(registry)
    assert rows[stored[0].id.value] == (2, "moved-on"), "the row someone else wrote, untouched"
    assert {rows[item.id.value] for item in stored[1:]} == {
        (2, f"renamed-{i}") for i in range(1, TWO_PIECES)
    }, "every other row, in both pieces, written"


def test_a_split_batch_inside_a_transaction_commits_with_it(items, registry):
    with registry.default.transaction():
        stored = items.add_all(some_items(TWO_PIECES))
        items.update_all_no_result(renamed(stored))

    assert set(stored_items(registry).values()) == {(2, f"renamed-{i}") for i in range(TWO_PIECES)}


def test_a_batch_refused_for_its_columns_is_refused_whatever_piece_the_odd_row_is_in(
    items, registry, clock
):
    """One statement writes one set of columns, so a batch whose rows carry different ones is
    refused. Checked across the whole batch, not piece by piece: a last piece of one row agrees
    with itself, and would otherwise be written with columns the first piece does not have."""
    uneven = UnevenItemRepository(Item, ITEMS, registry, clock=clock)
    batch = some_items(TWO_PIECES)
    batch[-1] = batch[-1].evolve(code="odd-one")

    with pytest.raises(ValidationError, match="different columns"):
        uneven.add_all(batch)
    with pytest.raises(ValidationError, match="different columns"):
        uneven.update_all(batch)
    assert stored_items(registry) == {}, "refused before anything was sent"
