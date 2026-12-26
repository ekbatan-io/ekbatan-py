"""A batch update keeps fractions of a second, even when one row's time is empty.

On MySQL and MariaDB a batch update is one `UPDATE ... JOIN (SELECT ... UNION ALL SELECT ...)`.
The database works out one type for each column of that union from all its rows. The Rust port
found its own batch dropping the fractions of a second of `DATETIME(6)` and `TIME(6)` values in
**every** row when one row's value was `NULL`: the union's column took a type with no fraction.
These pin that the same batch here writes every digit, on every database, in both modes - the
empty value first, last and alone, two rows and fifty.

Each row is read back with plain SQL, not through the repository.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from enum import Enum
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import BigInteger, Column, DateTime, MetaData, String, Table, Time, Uuid, select
from sqlalchemy.dialects import mysql

from ekbatan import AbstractRepository, Model
from ekbatan.ids import ShardedId
from ekbatan.sharding import ShardIdentifier
from modes import rebased

#: Each test runs on the sync API and on `ekbatan.aio` - see tests/modes.py.
MODES = ("sync", "async")

GLOBAL = ShardIdentifier(0, 0)
NOW = datetime(2026, 1, 1, 12, 0)

#: `DATETIME(6)` and `TIME(6)` on MySQL and MariaDB, where a plain `DateTime` would make a
#: column with no fraction at all and hide what is being checked.
PRECISE_DATETIME = DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")
PRECISE_TIME = Time().with_variant(mysql.TIME(fsp=6), "mysql", "mariadb")

metadata = MetaData()
ALARMS = Table(
    "fraction_alarms",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("version", BigInteger, nullable=False),
    Column("state", String(24), nullable=False),
    Column("rings_at", PRECISE_DATETIME, nullable=True),
    Column("daily_at", PRECISE_TIME, nullable=True),
    Column("created_date", PRECISE_DATETIME, nullable=False),
    Column("updated_date", PRECISE_DATETIME, nullable=False),
)


class AlarmState(Enum):
    ACTIVE = "ACTIVE"


@dataclass(frozen=True, kw_only=True)
class Alarm(Model[ShardedId["Alarm"], AlarmState]):
    rings_at: datetime | None
    daily_at: time | None

    def validate(self) -> None:
        pass


@rebased
class AlarmRepository(AbstractRepository[Alarm, dict[str, Any], ShardedId[Alarm]]):
    def to_record(self, alarm: Alarm) -> dict[str, Any]:
        return {
            "id": alarm.id.value,
            "version": alarm.version,
            "state": alarm.state.name,
            "rings_at": alarm.rings_at,
            "daily_at": alarm.daily_at,
            "created_date": alarm.created_date,
            "updated_date": alarm.updated_date or alarm.created_date,
        }

    def from_record(self, record: Any) -> Alarm:
        return Alarm(
            id=ShardedId[Alarm](record["id"]),
            version=record["version"],
            state=AlarmState[record["state"]],
            rings_at=record["rings_at"],
            daily_at=record["daily_at"],
            created_date=record["created_date"],
            updated_date=record["updated_date"],
        )


def _prepare(registry: Any) -> None:
    for shard in registry.shards:
        engine = registry.manager(shard).primary.sqlalchemy_engine
        with engine.begin() as conn:
            if hasattr(conn, "run_sync"):
                conn.run_sync(metadata.create_all)
            else:
                metadata.create_all(conn)
            conn.execute(ALARMS.delete())


@pytest.fixture
def alarms(registry, clock):
    _prepare(registry)
    return AlarmRepository(Alarm, ALARMS, registry, clock=clock)


def an_alarm() -> Alarm:
    return Alarm(
        id=ShardedId[Alarm].generate(GLOBAL),
        state=AlarmState.ACTIVE,
        version=1,
        rings_at=None,
        daily_at=None,
        created_date=NOW,
    )


def precise(n: int) -> tuple[datetime, time]:
    """A different six-digit fraction for each row, none of them ending in zero."""
    micros = 123457 + n * 1111
    return datetime(2026, 3, 14, 15, 9, 26, micros), time(6, 30, 15, micros)


def stored(repo: Any) -> dict[UUID, tuple[Any, Any]]:
    """`rings_at` and `daily_at` by id, read with plain SQL."""
    stmt = select(ALARMS.c.id, ALARMS.c.rings_at, ALARMS.c.daily_at)
    with repo.db(shard=GLOBAL) as conn:
        return {row[0]: (row[1], _as_time(row[2])) for row in conn.execute(stmt)}


def _as_time(value: Any) -> Any:
    """MySQL's drivers hand `TIME` back as a `timedelta`; compare it as a time of day."""
    if value is None or isinstance(value, time):
        return value
    seconds, micros = divmod(round(value.total_seconds() * 1_000_000), 1_000_000)
    hours, rest = divmod(seconds, 3600)
    return time(hours, rest // 60, rest % 60, micros)


@pytest.mark.parametrize("size", [2, 50])
@pytest.mark.parametrize("empty", ["first", "last", "every_other"])
@pytest.mark.parametrize("read_back", [True, False], ids=["update_all", "update_all_no_result"])
def test_a_batch_update_keeps_every_fraction_when_a_row_is_empty(alarms, size, empty, read_back):
    rows = alarms.add_all([an_alarm() for _ in range(size)])

    def is_empty(n: int) -> bool:
        return {"first": n == 0, "last": n == size - 1, "every_other": n % 2 == 0}[empty]

    wanted = {p.id.value: (None, None) if is_empty(n) else precise(n) for n, p in enumerate(rows)}
    changed = [
        p.evolve(rings_at=wanted[p.id.value][0], daily_at=wanted[p.id.value][1]) for p in rows
    ]
    if read_back:
        alarms.update_all(changed)
    else:
        alarms.update_all_no_result(changed)

    assert stored(alarms) == wanted


@pytest.mark.parametrize("read_back", [True, False], ids=["update_all", "update_all_no_result"])
def test_a_batch_update_of_only_empty_times_writes_them_empty(alarms, read_back):
    rows = alarms.add_all(
        [an_alarm().evolve(rings_at=precise(1)[0], daily_at=precise(1)[1]) for _ in range(2)]
    )
    changed = [p.evolve(rings_at=None, daily_at=None) for p in rows]
    if read_back:
        alarms.update_all(changed)
    else:
        alarms.update_all_no_result(changed)
    assert stored(alarms) == {p.id.value: (None, None) for p in rows}
