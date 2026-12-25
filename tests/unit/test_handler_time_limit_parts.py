"""The parts the handler time limit is built from: the pool that stops waiting, and the loop that
cancels an async handler.

`tests/integration/test_handler_time_limit.py` runs them through the real job on every database;
these pin each part's own promises, with no database. Every wait is bounded and every gate is
opened in ``finally``, so a broken part fails a test rather than hanging the suite.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import threading
import time
import warnings
from datetime import timedelta
from typing import Any

import pytest

from conftest import NOT_UNDER_GEVENT, under_gevent
from ekbatan.events import HandlerLoop
from ekbatan.events._across import Call, WithLimits, bounded
from ekbatan.events.loop import TimeLimitReached

LOG = logging.getLogger("test.with-limits")
SHORT = timedelta(seconds=0.3)
#: The longest a gate is held, so a test that fails cannot hang the suite.
STUCK_FOR = 30.0


def gave_up(item: Any, limit: timedelta, waited: float) -> tuple[str, Any, float]:
    return ("gave up", item, waited)


def calls(work: Any) -> Any:
    """``work(item)`` as the pool calls it: started, run, and finished."""

    def run(item: Any, call: Call) -> Any:
        if call.start() is None:
            return None
        result = work(item)
        return result if call.finish() else None

    return run


def wait_until(condition: Any, within: float = 10.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


@pytest.fixture
def pool():
    made = WithLimits(4, name="test-limited", log=LOG)
    yield made
    made.close()


# -- WithLimits ---------------------------------------------------------------------------------


def test_a_batch_of_one_runs_on_a_daemon_worker_not_on_the_caller(pool):
    """`Concurrently` runs a batch of one on the calling thread, which then cannot stop waiting
    for it. Under a limit every call has a worker - one that does not hold up the process."""
    (ran_on,) = pool.run([1], lambda _: SHORT, calls(lambda _: threading.current_thread()), gave_up)

    assert ran_on is not threading.current_thread()
    assert ran_on.daemon
    assert ran_on.name.startswith("test-limited_")


def test_results_come_back_in_the_order_of_the_items(pool):
    def slower_first(n: int) -> int:
        time.sleep(0.05 * (3 - n))
        return n * 10

    assert pool.run([0, 1, 2], lambda _: timedelta(seconds=5), calls(slower_first), gave_up) == [
        0,
        10,
        20,
    ]


def test_a_call_past_its_limit_is_given_up_on_and_the_rest_are_kept(pool):
    gate = threading.Event()
    try:
        began = time.monotonic()
        results = pool.run(
            ["stuck", "quick"],
            lambda _: SHORT,
            calls(lambda item: gate.wait(STUCK_FOR) if item == "stuck" else "done"),
            gave_up,
        )
        took = time.monotonic() - began
    finally:
        gate.set()

    assert results[1] == "done"
    assert results[0][:2] == ("gave up", "stuck")
    assert 0.3 <= results[0][2] < 1.0, "waited about its limit"
    assert took < 1.0


def test_the_limit_counts_from_when_the_handler_starts_not_from_when_it_was_queued(pool):
    """0.3s before the handler starts and 0.2s in it: past 0.3s in all, but not in the handler."""

    def late_start(item: int, call: Call) -> Any:
        time.sleep(0.3)
        if call.start() is None:
            return None
        time.sleep(0.2)
        return item if call.finish() else None

    # The batch would give up on a call that never starts, at the limit; this one does start.
    (result,) = pool.run([7], lambda _: timedelta(seconds=0.4), late_start, gave_up)

    assert result == 7


def test_a_call_that_never_starts_within_its_limit_is_given_up_on_and_never_runs(pool):
    gate = threading.Event()
    ran = threading.Event()
    returned = threading.Event()

    def blocked_before_start(item: int, call: Call) -> Any:
        try:
            gate.wait(STUCK_FOR)
            if call.start() is None:
                return None
            ran.set()
            return item
        finally:
            returned.set()

    try:
        (result,) = pool.run([1], lambda _: SHORT, blocked_before_start, gave_up)
    finally:
        gate.set()

    assert result[:2] == ("gave up", 1)
    assert returned.wait(5.0)
    assert not ran.is_set(), "a call the batch gave up on before it started ran anyway"


def test_a_handler_that_returns_after_the_batch_gave_up_is_not_recorded(pool):
    gate = threading.Event()
    finished: list[bool] = []

    def late(item: int, call: Call) -> Any:
        call.start()
        gate.wait(STUCK_FOR)
        finished.append(call.finish())
        return "late result"

    try:
        (result,) = pool.run([1], lambda _: SHORT, late, gave_up)
    finally:
        gate.set()

    assert result[:2] == ("gave up", 1)
    assert wait_until(lambda: finished == [False]), "finish() told it the outcome was its own"


def test_threads_stuck_in_handlers_never_fill_the_pool():
    """A batch the width of the pool, all stuck, and then another: the second batch's calls
    start at once, on threads that took the stuck ones' places."""
    narrow = WithLimits(2, name="test-narrow", log=LOG)
    gate = threading.Event()
    try:
        first = narrow.run(
            ["a", "b"], lambda _: SHORT, calls(lambda _: gate.wait(STUCK_FOR)), gave_up
        )
        assert [r[0] for r in first] == ["gave up", "gave up"]

        began = time.monotonic()
        second = narrow.run(["c", "d"], lambda _: SHORT, calls(lambda item: item), gave_up)

        assert second == ["c", "d"]
        assert time.monotonic() - began < 0.25, "the second batch waited for a thread"
    finally:
        gate.set()
        narrow.close()


def test_a_replaced_thread_leaves_once_its_handler_returns():
    narrow = WithLimits(1, name="test-leaves", log=LOG)
    gate = threading.Event()
    seen: list[threading.Thread] = []

    def stuck(_: Any) -> None:
        seen.append(threading.current_thread())
        gate.wait(STUCK_FOR)

    try:
        narrow.run([1], lambda _: SHORT, calls(stuck), gave_up)
        assert seen[0].is_alive(), "still in its handler"
    finally:
        gate.set()
        narrow.close()
    seen[0].join(5.0)
    assert not seen[0].is_alive(), "the replaced thread did not leave once its handler returned"


def test_close_does_not_wait_for_a_thread_stuck_in_a_handler():
    narrow = WithLimits(1, name="test-close", log=LOG)
    gate = threading.Event()
    try:
        narrow.run([1], lambda _: SHORT, calls(lambda _: gate.wait(STUCK_FOR)), gave_up)

        began = time.monotonic()
        narrow.close()
        narrow.close()  # safe twice

        assert time.monotonic() - began < 0.1
        with pytest.raises(RuntimeError, match="test-close is closed"):
            narrow.run([2], lambda _: SHORT, calls(lambda item: item), gave_up)
    finally:
        gate.set()


def test_idle_threads_leave_on_close():
    narrow = WithLimits(3, name="test-idle", log=LOG)
    seen: set[threading.Thread] = set()
    narrow.run(
        [1, 2, 3],
        lambda _: SHORT,
        calls(lambda _: (seen.add(threading.current_thread()), time.sleep(0.05))),
        gave_up,
    )
    narrow.close()

    assert wait_until(lambda: not any(t.is_alive() for t in seen), within=5.0)


def test_a_failure_is_raised_once_every_call_has_run(pool, caplog):
    done: list[int] = []

    def some_fail(n: int) -> int:
        time.sleep(0.05)
        if n == 1:
            raise ValueError("one failed")
        done.append(n)
        return n

    with pytest.raises(ValueError, match="one failed"):
        pool.run([0, 1, 2], lambda _: timedelta(seconds=5), calls(some_fail), gave_up)

    assert sorted(done) == [0, 2], "a sibling was abandoned because another failed"
    assert any("test-limited: 1 failed this round" in r.getMessage() for r in caplog.records)


def test_a_limit_longer_than_threading_can_wait_still_works(pool):
    """``threading`` refuses a wait longer than ``TIMEOUT_MAX`` - about 292 years - and a limit
    can be written longer than that."""
    assert bounded(1e300) == threading.TIMEOUT_MAX
    assert bounded(-5.0) == 0.0

    (result,) = pool.run([1], lambda _: timedelta.max, calls(lambda item: item + 1), gave_up)

    assert result == 2


# -- HandlerLoop.run(timeout=...) ----------------------------------------------------------------


@pytest.fixture
def loop():
    if under_gevent():
        pytest.skip(NOT_UNDER_GEVENT)
    made = HandlerLoop()
    yield made
    made.close()


def test_work_past_the_timeout_is_cancelled_and_a_timeout_raised(loop):
    cancelled = threading.Event()

    async def forever() -> None:
        try:
            await asyncio.sleep(STUCK_FOR)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    began = time.monotonic()
    with pytest.raises(TimeLimitReached) as raised:
        loop.run(forever(), timeout=0.3)

    assert 0.3 <= time.monotonic() - began < 2.0
    assert isinstance(raised.value, TimeoutError), "a caller need not know the subclass"
    assert cancelled.wait(5.0), "the work was left running on the loop"


def test_work_done_in_time_returns_its_result(loop):
    async def quick() -> str:
        await asyncio.sleep(0.01)
        return "done"

    assert loop.run(quick(), timeout=5.0) == "done"
    assert loop.run(quick()) == "done", "and with no timeout, as before"


def test_a_timeout_error_of_the_work_s_own_is_raised_as_it_was(loop):
    async def own() -> None:
        raise TimeoutError("the payment service took too long")

    with pytest.raises(TimeoutError, match="the payment service took too long") as raised:
        loop.run(own(), timeout=5.0)

    assert not isinstance(raised.value, TimeLimitReached)


def test_work_that_never_began_is_closed_not_left_unawaited(loop):
    """A timeout of nothing can cancel the task before its first step; the coroutine is then
    closed, or Python warns that it was never awaited."""

    async def never_begun() -> None:
        await asyncio.sleep(STUCK_FOR)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for _ in range(20):
            with pytest.raises(TimeLimitReached):
                loop.run(never_begun(), timeout=0)
        time.sleep(0.2)  # the cancellations run on the loop's thread
        gc.collect()

    assert not [w for w in caught if "never awaited" in str(w.message)]


def test_a_timeout_longer_than_threading_can_wait_still_works(loop):
    async def quick() -> int:
        return 1

    assert loop.run(quick(), timeout=1e300) == 1
