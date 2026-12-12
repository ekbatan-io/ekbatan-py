"""Reading and writing rows, awaited.

The counterpart to :mod:`ekbatan.repository`. A repository here is the sync one's core - the
same construction checks, mapping, shard routing, soft-delete filter, statements and
optimistic-lock rules, inherited rather than copied - with the methods that run a statement
written as coroutines::

    class WalletRepository(AsyncModelRepository[Wallet, WalletsRecord, UUID]):
        def to_record(self, wallet: Wallet) -> WalletsRecord: ...    # plain def, as in sync
        def from_record(self, record: WalletsRecord) -> Wallet: ...

        async def find_all_by_owner(self, owner_id: UUID) -> list[Wallet]:
            return await self.find_all_where(WALLETS.c.owner_id == owner_id)

It opens no transaction, as the sync one opens none: inside a unit of work it joins the one the
executor opened, outside one each statement commits itself.
"""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from typing import Any, Protocol

from sqlalchemy import ColumnElement, Row, insert

from ..domain import Entity, Model, Persistable
from ..repository import (
    _ONE_STATEMENT,
    _must_be_entity,
    _must_be_model,
    _RepositoryCore,
)
from ..sharding import ShardIdentifier, ShardingStrategy
from .persistence import AsyncDatabaseRegistry, AsyncDb

__all__ = [
    "AbstractAsyncRepository",
    "AsyncEntityRepository",
    "AsyncModelRepository",
    "AsyncRepository",
]


class AsyncRepository[M: Persistable[Any, Any]](Protocol):
    """What the async executor asks of a repository - :class:`~ekbatan.repository.Repository`,
    with the writes awaited."""

    model_type: type[M]
    sharding: ShardingStrategy

    @abstractmethod
    def shard_of(self, model: M) -> ShardIdentifier: ...

    @abstractmethod
    async def add(self, model: M) -> M: ...

    @abstractmethod
    async def add_no_result(self, model: M) -> None: ...

    @abstractmethod
    async def add_all(self, models: Sequence[M]) -> list[M]: ...

    @abstractmethod
    async def add_all_no_result(self, models: Sequence[M]) -> None: ...

    @abstractmethod
    async def update(self, model: M) -> M: ...

    @abstractmethod
    async def update_no_result(self, model: M) -> None: ...

    @abstractmethod
    async def update_all(self, models: Sequence[M]) -> list[M]: ...

    @abstractmethod
    async def update_all_no_result(self, models: Sequence[M]) -> None: ...

    @abstractmethod
    async def find_all(self, *, shard: ShardIdentifier | None = None) -> list[M]: ...


class AbstractAsyncRepository[M: Persistable[Any, Any], R: Mapping[str, Any], K](
    _RepositoryCore[M, R, K], AsyncRepository[M]
):
    """Rows of one table, as models, awaited - the async
    :class:`~ekbatan.repository.AbstractRepository`.

    Every method here is the sync one's, line for line, with ``await`` where it waits on the
    database; what it sends and what the answer means come from the shared core.
    """

    _EXTEND = "AsyncModelRepository or AsyncEntityRepository"

    registry: AsyncDatabaseRegistry

    # ------------------------------------------------------- where the queries run

    @asynccontextmanager
    async def db(
        self, *, key: K | None = None, model: M | None = None, shard: ShardIdentifier | None = None
    ) -> AsyncIterator[AsyncDb]:
        """A writer connection for one shard, outside any transaction. Each statement commits.

        See the sync :meth:`~ekbatan.repository.AbstractRepository.db`: it does **not** join an
        open transaction, which is why :meth:`tx_db_else_db` is the usual choice.
        """
        async with AsyncDb(self._manager(key, model, shard)._engine()) as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            yield conn

    async def dbs(self) -> AsyncIterator[tuple[ShardIdentifier, AsyncDb]]:
        """Every shard's writer, one at a time, outside any transaction - the sync
        :meth:`~ekbatan.repository.AbstractRepository.dbs`, as an async generator.

        One at a time and lazy, as in sync: the caller decides what to do on each shard, and one
        that stops at the first shard that answers has not opened the rest. An unsharded
        repository visits only the default shard.
        """
        for shard in self._scatter_shards():
            async with self.db(shard=shard) as conn:
                yield shard, conn

    @asynccontextmanager
    async def readonly_db(
        self, *, key: K | None = None, shard: ShardIdentifier | None = None
    ) -> AsyncIterator[AsyncDb]:
        """The **replica**, for a read that can live with replication lag - the primary when
        the shard has none. Never joins an open transaction, as the sync one does not."""
        async with AsyncDb(self._manager(key, None, shard)._engine(readonly=True)) as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            yield conn

    async def readonly_dbs(self) -> AsyncIterator[tuple[ShardIdentifier, AsyncDb]]:
        """Every shard's **replica**, one at a time - as :meth:`dbs`."""
        for shard in self._scatter_shards():
            async with self.readonly_db(shard=shard) as conn:
                yield shard, conn

    def tx_db(
        self, *, key: K | None = None, model: M | None = None, shard: ShardIdentifier | None = None
    ) -> AsyncDb | None:
        """The transaction already open on this shard in this task, or ``None``."""
        current: AsyncDb | None = self._manager(key, model, shard).current()
        return current

    @asynccontextmanager
    async def tx_db_else_db(
        self, *, key: K | None = None, model: M | None = None, shard: ShardIdentifier | None = None
    ) -> AsyncIterator[AsyncDb]:
        """The transaction open on this shard, or no transaction at all if there is none. What
        every built-in write uses. It never opens one - see the sync
        :meth:`~ekbatan.repository.AbstractRepository.tx_db_else_db`."""
        async with self._manager(key, model, shard).connection() as conn:
            yield conn

    @asynccontextmanager
    async def _batch_writer(
        self, shard: ShardIdentifier, *, pieces: int = 1, driver_splits: bool = False
    ) -> AsyncIterator[AsyncDb]:
        """Where a batch write goes: all of its statements or none, when it takes more than
        one - see the sync :meth:`~ekbatan.repository.AbstractRepository._batch_writer`."""
        if pieces == 1 and not driver_splits:
            async with self.tx_db_else_db(shard=shard) as conn:
                yield conn
            return
        manager = self._manager(None, None, shard)
        current: AsyncDb | None = manager.current()
        if current is None:
            async with manager.transaction() as tx:
                yield tx.connection
        elif pieces > 1:
            async with current.begin_nested():
                yield current
        else:
            yield current

    @asynccontextmanager
    async def _reader(
        self, *, key: K | None = None, shard: ShardIdentifier | None = None
    ) -> AsyncIterator[AsyncDb]:
        """What every built-in read uses: :meth:`db` - the primary, outside any transaction,
        exactly as the sync repository and Java's do."""
        async with self.db(key=key, shard=shard) as conn:
            yield conn

    async def _on_each[T](
        self,
        shards: Sequence[ShardIdentifier],
        read: Callable[[ShardIdentifier], Awaitable[T]],
    ) -> list[T]:
        """``read`` on every shard **at the same time**, the answers in shard order.

        The one place the async repository does better than the sync one, which visits shards
        one after another: a read across sixteen shards costs about one shard's round trip.
        All or nothing, as the sync read is: if one shard fails, the reads still running on the
        others are cancelled and that shard's error is raised - the same exception the sync
        read would raise, with a note naming the shard. There are no partial results.
        """
        if len(shards) == 1:
            return [await read(shards[0])]
        answers: dict[ShardIdentifier, T] = {}
        failures: dict[ShardIdentifier, Exception] = {}

        async def one(shard: ShardIdentifier) -> None:
            try:
                answers[shard] = await read(shard)
            except Exception as error:
                failures[shard] = error
                raise

        try:
            async with asyncio.TaskGroup() as group:
                for shard in shards:
                    group.create_task(one(shard))
        except BaseExceptionGroup:
            if not failures:
                raise
            # Raised outside the handler, so the error is the shard's own and not chained to
            # the group that carried it.
            failed = self._shard_failure(shards, failures, cancelled=True)
        else:
            return [answers[shard] for shard in shards]
        raise failed

    async def _first_answer[T](
        self,
        shards: Sequence[ShardIdentifier],
        read: Callable[[ShardIdentifier], Coroutine[Any, Any, T | None]],
    ) -> T | None:
        """``read`` on every shard at the same time, answered as the sync call answers.

        The sync call asks shard by shard and stops at the first that answers. Here every shard
        is asked at once, but the answers are taken in shard order: the first shard with an
        answer wins and the reads still running are cancelled, and a shard's failure fails the
        read only when every shard before it answered ``None`` - exactly when the sync call
        would have reached it. A broken shard after the one that answers costs nothing, in
        either mode. ``None`` is "not here".
        """
        if len(shards) == 1:
            return await read(shards[0])
        tasks: dict[ShardIdentifier, asyncio.Task[T | None]] = {
            each: asyncio.create_task(read(each)) for each in shards
        }
        try:
            for each in shards:
                try:
                    found = await tasks[each]
                except Exception as error:
                    failed, failure = each, error
                    break
                if found is not None:
                    return found
            else:
                return None
        finally:
            for task in tasks.values():
                task.cancel()
            # Every task is waited for, so each connection is back in its pool and no error
            # is left unretrieved.
            await asyncio.gather(*tasks.values(), return_exceptions=True)
        # Raised outside the handler, so the error is the shard's own and not chained.
        raise self._shard_failure(shards, {failed: failure}, cancelled=True)

    # ------------------------------------------------------------------ reads

    async def find_by_id(self, key: K) -> M | None:
        """The row with this id - what the id column holds - or ``None``."""
        stmt = self._by_id(self._own_key(key, "find_by_id"))
        async with self._reader(key=key) as conn:
            row = (await conn.execute(stmt)).first()
        return self._read_back(row) if row is not None else None

    async def get_by_id(self, key: K) -> M:
        """The row with this id, or raise."""
        return self._found(await self.find_by_id(self._own_key(key, "get_by_id")), key)

    async def find_all_by_ids(self, keys: Iterable[K]) -> list[M]:
        """The rows with these ids that exist, in no promised order - one query per shard the
        keys live on, the shards at the same time. Duplicates are collapsed; no keys is no
        query."""
        by_shard = self._keys_by_shard(keys)

        async def read(shard: ShardIdentifier) -> list[M]:
            async with self._reader(shard=shard) as conn:
                found = await conn.execute(self._among(conn, by_shard[shard]))
                return self._read_all(found)

        if not by_shard:
            return []
        return [model for found in await self._on_each(list(by_shard), read) for model in found]

    async def find_all_where(
        self,
        condition: ColumnElement[bool],
        *more: ColumnElement[bool],
        shard: ShardIdentifier | None = None,
    ) -> list[M]:
        """Live rows matching every condition, on the shard named or on every shard."""
        return self._read_all(await self._read(self._where(condition, *more), shard))

    async def find_one_where(
        self,
        condition: ColumnElement[bool],
        *more: ColumnElement[bool],
        shard: ShardIdentifier | None = None,
    ) -> M | None:
        """The one row matching, or ``None``; a shard holding two is refused.

        Across shards every shard is asked at once, and the answer is the sync one's: the first
        shard in order that has the row; the reads after it are cancelled, and a shard after it
        that fails does not fail the read.
        """
        stmt = self._one_where(condition, *more)

        async def read(each: ShardIdentifier) -> M | None:
            async with self._reader(shard=each) as conn:
                return self._unique(list(await conn.execute(stmt)))

        return await self._first_answer(self._shards(shard), read)

    async def find_all(self, *, shard: ShardIdentifier | None = None) -> list[M]:
        """Every live row, on the shard named or on every shard."""
        return self._read_all(await self._read(self._where(), shard))

    async def exists_by_id(self, key: K) -> bool:
        """Whether a live row has this id."""
        stmt = self._presence(self.id_column == self._own_key(key, "exists_by_id"))
        async with self._reader(key=key) as conn:
            return (await conn.execute(stmt)).first() is not None

    async def exists_where(
        self,
        condition: ColumnElement[bool],
        *more: ColumnElement[bool],
        shard: ShardIdentifier | None = None,
    ) -> bool:
        """Whether any row matches - one row read per shard at most, the shards at once, the
        answer the sync one's: the first shard in order with a row settles it."""
        stmt = self._presence(condition, *more)

        async def read(each: ShardIdentifier) -> bool | None:
            async with self._reader(shard=each) as conn:
                return True if (await conn.execute(stmt)).first() is not None else None

        return await self._first_answer(self._shards(shard), read) is not None

    async def count(self, *, shard: ShardIdentifier | None = None) -> int:
        """How many live rows there are, on the shard named or on every shard."""
        return sum(int(r[0]) for r in await self._read(self._count(), shard))

    async def count_where(
        self,
        condition: ColumnElement[bool],
        *more: ColumnElement[bool],
        shard: ShardIdentifier | None = None,
    ) -> int:
        """How many live rows match every condition, on the shard named or on every shard."""
        return sum(int(r[0]) for r in await self._read(self._count(condition, *more), shard))

    async def _read(self, stmt: Any, shard: ShardIdentifier | None) -> list[Row[Any]]:
        """Run a read on the shard named, or on every shard at once when none is."""

        async def read(each: ShardIdentifier) -> list[Row[Any]]:
            async with self._reader(shard=each) as conn:
                return list(await conn.execute(stmt))

        return [row for rows in await self._on_each(self._shards(shard), read) for row in rows]

    # ----------------------------------------------------------------- writes

    async def add(self, model: M) -> M:
        """Insert one row and hand back what the database now holds."""
        return (await self.add_all([self._one(model)]))[0]

    async def add_no_result(self, model: M) -> None:
        await self.add_all_no_result([self._one(model)])

    async def add_all(self, models: Sequence[M]) -> list[M]:
        """Insert, all or nothing however many rows, and read the rows back - see the sync
        :meth:`~ekbatan.repository.AbstractRepository.add_all`."""
        if not self._all(models):
            return []
        shard, rows = self._insert_rows(models)

        # The shape is the live connection's to decide: a dialect learns some of what its server
        # has - MariaDB's RETURNING - only on its first connect, and _dialect_of may be read
        # before that. Its guess only says whether the driver will be handed the rows to split.
        pieces = self._insert_pieces(rows)
        driver_splits = len(rows) > 1 and not self._dialect_of(shard).insert_returning
        async with self._batch_writer(
            shard, pieces=len(pieces), driver_splits=driver_splits
        ) as conn:
            if conn.dialect.insert_returning:
                written: list[Row[Any]] = []
                for piece in pieces:
                    written.extend(
                        await conn.execute(
                            self._insert_returning(), rows[piece], execution_options=_ONE_STATEMENT
                        )
                    )
                return self._read_all(written)
            await conn.execute(insert(self.table), rows)
        return [self.from_record(self._as_record(r)) for r in rows]

    async def add_all_no_result(self, models: Sequence[M]) -> None:
        """Insert without reading anything back, all or nothing."""
        if not self._all(models):
            return
        with self._writing("BATCH_INSERT", len(models)):
            shard, rows = self._insert_rows(models)
            async with self._batch_writer(shard, driver_splits=len(rows) > 1) as conn:
                await conn.execute(insert(self.table), rows)

    async def update(self, model: M) -> M:
        """Update one row under the optimistic lock, and hand back what the database holds."""
        return (await self.update_all([self._one(model)]))[0]

    async def update_no_result(self, model: M) -> None:
        await self.update_all_no_result([self._one(model)])

    async def update_all(self, models: Sequence[M]) -> list[M]:
        """Update under the optimistic lock - one statement, or several all or nothing past
        the value limit - and read the rows back. A short count raises
        :class:`~ekbatan.errors.StaleRecordError`, as in sync."""
        written = await self._apply_updates(self._all(models), read_back=True)
        return written if written is not None else []

    async def update_all_no_result(self, models: Sequence[M]) -> None:
        """Update without reading anything back."""
        if not self._all(models):
            return
        with self._writing("BATCH_UPDATE", len(models)):
            await self._apply_updates(models, read_back=False)

    async def _apply_updates(self, models: Sequence[M], *, read_back: bool) -> list[M] | None:
        if not models:
            return [] if read_back else None
        shard, stamped = self._stamped(models)
        records, columns = self._update_records(stamped)
        pieces = self._update_pieces(shard, len(stamped), columns)

        written: list[Row[Any]] = []
        affected = 0
        async with self._batch_writer(shard, pieces=len(pieces)) as conn:
            returning = read_back and conn.dialect.update_returning
            for piece in pieces:
                stmt, binds = self._update_statement(
                    conn.dialect.name, stamped[piece], records[piece], columns, returning=returning
                )
                result = await (conn.execute(stmt) if binds is None else conn.execute(stmt, binds))
                rows, matched = self._outcome(result, returning=returning)
                written.extend(rows)
                affected += matched
        self._checked(affected, stamped)

        return self._updated(stamped, written, read_back=read_back, returning=returning)


class AsyncModelRepository[M: Model[Any, Any], R: Mapping[str, Any], K](
    AbstractAsyncRepository[M, R, K]
):
    """Rows of a :class:`~ekbatan.domain.Model`, awaited - the async
    :class:`~ekbatan.repository.ModelRepository`, held to the same declaration."""

    def __init__(self, model_type: type[M], *args: Any, **kwargs: Any) -> None:
        super().__init__(_must_be_model(model_type), *args, **kwargs)


class AsyncEntityRepository[M: Entity[Any, Any], R: Mapping[str, Any], K](
    AbstractAsyncRepository[M, R, K]
):
    """Rows of an :class:`~ekbatan.domain.Entity`, awaited - the async
    :class:`~ekbatan.repository.EntityRepository`."""

    def __init__(self, model_type: type[M], *args: Any, **kwargs: Any) -> None:
        super().__init__(_must_be_entity(model_type), *args, **kwargs)
