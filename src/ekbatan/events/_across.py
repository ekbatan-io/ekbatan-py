"""Doing a round's work at the same time rather than one item after another.

Java forks a virtual thread per item in both event jobs - one per shard in a round, and one
per notification in a batch - and joins them. This is the same shape with the only threads
CPython has, and it takes no configuration, because Java takes none either: a knob this port
has and that one does not is a divergence bought for nothing.

**The pool is built once and reused.** A round happens every poll delay, forever, and building
a pool each time would pay for the threads again on every one. A `ThreadPoolExecutor` also
grows lazily - declaring one of a hundred costs nothing until a hundred things are actually
submitted, and a quiet round of three creates three threads - so the size is a ceiling rather
than a reservation, and there is no reason to size it to the work in front of you.

Threads earn their keep here for the reason they usually do not in CPython: a shard's batch is
a round trip to a *different* database, and a handler is application code that is almost always
waiting on something. The GIL is released for both.

**A batch's handlers under a time limit run on** :class:`WithLimits` **instead**, which is built
for calls that may never come back: see there.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any


class Concurrently:
    """A lazily built, reused pool, and a way to run one round through it."""

    __slots__ = ("_log", "_name", "_pool", "_size")

    def __init__(self, size: int, *, name: str, log: logging.Logger) -> None:
        self._size = max(size, 1)
        self._name = name
        self._log = log  # the owning job's, so a failed round is logged under its class
        self._pool: ThreadPoolExecutor | None = None

    def run[I, T](self, items: Sequence[I], work: Callable[[I], T]) -> list[T]:
        """``work`` on every item, concurrently, with the results in ``items`` order.

        Runs inline - no pool, no thread - for a single item. That is the unsharded round and
        the quiet batch, which between them are most of what a deployment does.

        Every item is started before any failure is raised, as Java's version does: it submits
        the whole round and only then walks the futures. One item that fails therefore does not
        hold back the rest, and the first failure in order is what reaches the caller.
        """
        if len(items) <= 1:
            return [work(item) for item in items]

        pool = self._ensure()
        futures = [pool.submit(work, item) for item in items]
        results: list[T] = []
        failure: BaseException | None = None
        for item, future in zip(items, futures, strict=True):
            try:
                results.append(future.result())
            except BaseException as error:  # re-raised below, once the round has finished
                self._log.warning("%s: %r failed this round: %s", self._name, item, error)
                if failure is None:
                    failure = error
        if failure is not None:
            raise failure
        return results

    def _ensure(self) -> ThreadPoolExecutor:
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self._size, thread_name_prefix=self._name)
        return self._pool

    def close(self) -> None:
        """Let the threads go. Safe to call twice, and safe never to call at all - an
        executor left open is joined at interpreter exit."""
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None


# -- calls with a time limit ---------------------------------------------------------------------

#: Where a call is. Only a queued or running call can be given up on: once its worker has said it
#: is finishing, the outcome is moments away, and that is the one recorded.
_QUEUED, _RUNNING, _FINISHING, _GIVEN_UP = range(4)


def bounded(seconds: float) -> float:
    """``seconds`` as a wait the ``threading`` module accepts. It refuses one longer than
    ``threading.TIMEOUT_MAX`` - about 292 years - with an ``OverflowError``, and a limit can be
    written longer than that."""
    return min(max(seconds, 0.0), threading.TIMEOUT_MAX)


class Call:
    """One handler call that a batch waits for under a time limit.

    Two threads decide what it came to: its worker, when the handler returns, and the batch's
    thread, when the limit passes. They race, and one lock settles it - :meth:`finish` on one
    side, giving up on the other. Whichever comes first records the outcome and the other records
    nothing, so a timeout is one log line, and a handler that comes back after the job gave up on
    it changes nothing.
    """

    __slots__ = (
        "_began",
        "_error",
        "_lock",
        "_replaced",
        "_result",
        "_settled",
        "_started_at",
        "_state",
        "limit",
    )

    def __init__(self, limit: timedelta) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._state = _QUEUED
        self._replaced = False
        #: Set once the handler starts, or once the call is settled without it.
        self._began = threading.Event()
        self._settled = threading.Event()
        self._started_at = 0.0
        self._result: Any = None
        self._error: BaseException | None = None

    # -- the worker's side

    def start(self) -> float | None:
        """Just before the handler runs: the limit counts from here, not from when the call was
        queued. ``None`` when the batch has already given up on it, and the handler must then
        not run at all."""
        with self._lock:
            if self._state == _GIVEN_UP:
                return None
            self._state = _RUNNING
            self._started_at = time.monotonic()
        self._began.set()
        return self._started_at

    def finish(self) -> bool:
        """Once the handler has returned or raised: whether its outcome is still the worker's to
        record. ``False`` when the batch gave up on it first, and recorded the timeout itself."""
        with self._lock:
            if self._state == _GIVEN_UP:
                return False
            self._state = _FINISHING
            return True

    def settle(self, result: Any, error: BaseException | None = None) -> None:
        self._result, self._error = result, error
        self._settled.set()
        self._began.set()

    @property
    def replaced(self) -> bool:
        """Whether the batch gave up on it while its handler ran, and gave its worker's place to
        a new thread - the worker then leaves once the handler returns."""
        with self._lock:
            return self._replaced

    # -- the batch's side

    def outcome[T](self, gave_up: Callable[[float], T]) -> T:
        """The call's result, or ``gave_up(seconds waited)`` once its limit has passed - counted
        from when its handler started. A call that cannot even start within its limit is given
        up on too, so a batch never waits without end."""
        limit = self.limit.total_seconds()
        if not self._began.wait(bounded(limit)) and self._give_up():
            return gave_up(limit)
        if not self._settled.is_set():
            remaining = self._started_at + limit - time.monotonic()
            if not self._settled.wait(bounded(remaining)) and self._give_up():
                return gave_up(time.monotonic() - self._started_at)
        # Settled, or about to be: a worker that said it is finishing runs no handler code now.
        self._settled.wait()
        if self._error is not None:
            raise self._error
        result: T = self._result
        return result

    def _give_up(self) -> bool:
        with self._lock:
            if self._state == _FINISHING:
                return False
            self._replaced = self._state == _RUNNING
            self._state = _GIVEN_UP
            return True


class WithLimits:
    """A batch's handler calls on threads of their own, each waited for no longer than its limit.

    For handlers that may never return. :class:`Concurrently` cannot wait with a limit: it runs a
    batch of one on the calling thread, which then cannot stop waiting for it, and its threads are
    joined at the end of the process, which a handler stuck for good would hold up. So here:

    - **Every call runs on a worker**, a batch of one included.
    - **A worker given up on is replaced.** The batch gives its place to a new thread at once, so
      threads stuck in handlers that never return can never fill the pool and keep a later
      batch's handlers from starting. The stuck thread leaves if its handler ever returns.
    - **Daemon threads.** A stuck one holds up neither :meth:`close` nor the end of the process.

    Built once and reused, as :class:`Concurrently` is, and grown lazily up to ``size`` threads.
    """

    __slots__ = (
        "_closed",
        "_idle",
        "_jobs",
        "_live",
        "_log",
        "_name",
        "_ready",
        "_size",
        "_spawned",
    )

    def __init__(self, size: int, *, name: str, log: logging.Logger) -> None:
        self._size = max(size, 1)
        self._name = name
        self._log = log  # the owning job's, so a failed round is logged under its class
        self._ready = threading.Condition()
        self._jobs: deque[Callable[[], Call]] = deque()
        self._idle = 0  # workers waiting for a job
        self._live = 0  # workers that count towards `size`
        self._spawned = 0  # for the threads' names
        self._closed = False

    def run[I, T](
        self,
        items: Sequence[I],
        limit_for: Callable[[I], timedelta],
        work: Callable[[I, Call], T | None],
        gave_up: Callable[[I, timedelta, float], T],
    ) -> list[T]:
        """``work(item, call)`` on every item, concurrently, with the results in ``items`` order -
        or ``gave_up(item, limit, seconds waited)`` for an item whose limit passed first.

        ``work`` returns ``None`` only for a call the batch gave up on - when :meth:`Call.start`
        or :meth:`Call.finish` says so - and that result is never read: the batch has
        ``gave_up``'s in its place.

        Every item is started before any failure is raised, as :meth:`Concurrently.run` does, and
        the first failure in order is what reaches the caller.
        """
        calls = [Call(limit_for(item)) for item in items]
        for item, call in zip(items, calls, strict=True):
            self._submit(_job(work, item, call))
        results: list[T] = []
        failure: BaseException | None = None
        for item, call in zip(items, calls, strict=True):
            try:
                results.append(call.outcome(_bind(gave_up, item, call.limit)))
            except BaseException as error:  # re-raised below, once the round has finished
                self._log.warning("%s: %r failed this round: %s", self._name, item, error)
                if failure is None:
                    failure = error
            if call.replaced:
                with self._ready:
                    self._live -= 1
        if failure is not None:
            raise failure
        return results

    def close(self) -> None:
        """Let the threads go, without waiting for them: an idle one leaves at once, a busy one
        when its handler returns. Safe to call twice."""
        with self._ready:
            self._closed = True
            self._ready.notify_all()

    def _submit(self, job: Callable[[], Call]) -> None:
        with self._ready:
            if self._closed:
                raise RuntimeError(f"{self._name} is closed")
            self._jobs.append(job)
            spawn = len(self._jobs) > self._idle and self._live < self._size
            if spawn:
                self._live += 1
                self._spawned += 1
            self._ready.notify()
        if spawn:
            threading.Thread(
                target=self._serve, name=f"{self._name}_{self._spawned}", daemon=True
            ).start()

    def _serve(self) -> None:
        while True:
            with self._ready:
                self._idle += 1
                while not self._jobs and not self._closed:
                    self._ready.wait()
                self._idle -= 1
                if not self._jobs:
                    return  # closed, and nothing left to do
                job = self._jobs.popleft()
            if job().replaced:
                return  # the batch gave this thread's place to a new one when it gave up


def _job[I, T](work: Callable[[I, Call], T | None], item: I, call: Call) -> Callable[[], Call]:
    def run() -> Call:
        try:
            result = work(item, call)
        except BaseException as error:  # carried to the batch's thread, as a future carries it
            call.settle(None, error)
        else:
            call.settle(result)
        return call

    return run


def _bind[I, T](
    gave_up: Callable[[I, timedelta, float], T], item: I, limit: timedelta
) -> Callable[[float], T]:
    def bound(waited: float) -> T:
        return gave_up(item, limit, waited)

    return bound
