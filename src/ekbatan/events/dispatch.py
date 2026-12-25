"""Running the work fan-out created.

One pass per shard: take the notifications that are due, hand each to its handler, and record
what happened. Failures are retried on a capped backoff until the retention window closes, at
which point the row expires and the handler is never called for it again - because a queue that
never drains is an outage that never ends.

The batch is the subtle part. Each notification is isolated from its siblings, including
against the failure class an ordinary ``except Exception`` misses. Letting one escape past the
batch's state writes means a sibling that already succeeded never has its success recorded, so
it is invoked again on every poll: at-least-once quietly becomes once-per-poll-forever, and
nothing in the logs says so.

**A handler that never returns** is the same problem in another form: the batch waits for it, so
its siblings' outcomes are never written and no later batch starts, on any shard. So each call
has a time limit, one minute unless set otherwise. Past it, the batch stops waiting, records the
call as a failure that is retried as usual, and moves on.
"""

from __future__ import annotations

import inspect
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from .._json import decode
from .._logtext import java_duration
from .._metrics import counter, histogram
from ..clock import Clock, SystemClock
from ..domain import ModelEvent
from ..errors import EkbatanError, ValidationError
from ..persistence import DatabaseRegistry
from ..sharding import ShardIdentifier
from ..time import Instant
from ._across import Call, Concurrently, WithLimits
from .handler import AnyEventHandler, AsyncEventHandler, EventEnvelope, EventHandlerRegistry
from .loop import HandlerLoop, TimeLimitReached
from .notification import EventNotification, backoff
from .repository import EventNotificationRepository

#: Java's three, name for name. `handled` is tagged with the outcome a row reached; `duration`
#: reports `succeeded`/`failed` - at the moment a handler returns the only fact known is whether
#: it threw, and whether a failure becomes a retry or an expiry is decided afterwards - and
#: `timed_out` for a call the job stopped waiting for, with the time it waited.
HANDLED = counter(
    "ekbatan.events.handled",
    "Notification rows processed by the event-handling job, tagged by outcome",
    "{notification}",
)
HANDLER_DURATION = histogram(
    "ekbatan.events.handler.duration",
    "Wall-clock duration of a single event-handler invocation",
    "s",
)
#: Recorded on success only, so it measures time-to-delivery rather than time-spent-failing.
#: This is what reveals a growing backlog; a counter cannot, because a shard falling behind
#: still reports a healthy success count.
DELIVERY_LAG = histogram(
    "ekbatan.events.delivery.lag",
    "Age of the source event when its handler succeeded",
    "s",
)

__all__ = ["EventDispatch"]

LOG = logging.getLogger("io.ekbatan.events.localeventhandler.job.EventHandlingJob")

DEFAULT_RETENTION = timedelta(days=7)
DEFAULT_MAX_BACKOFF = timedelta(minutes=5)
DEFAULT_HANDLER_TIMEOUT = timedelta(minutes=1)


#: What a delivery decided, each written by its own repository method.
SUCCEEDED = "succeeded"
FAILED = "failed"
EXPIRED_PREFLIGHT = "expired_preflight"
EXPIRED_POST_FAILURE = "expired_post_failure"
#: The reason each kind of discard gives in Java's ``DISCARDED`` line, word for word.
_DISCARD_REASONS = {
    EXPIRED_PREFLIGHT: "was already past the retention window when it was claimed",
    EXPIRED_POST_FAILURE: "exhausted the retention window after repeated handler failures",
}
#: The order the outcome buckets are written in - Java's.
_WRITE_ORDER = {
    EXPIRED_PREFLIGHT: 0,
    SUCCEEDED: 1,
    EXPIRED_POST_FAILURE: 2,
    FAILED: 3,
}


@dataclass(frozen=True, slots=True)
class _Outcome:
    """What one notification's delivery decided, in a form several rows can share.

    ``retry_delay`` rather than a resolved timestamp, because the timestamp is what would stop
    two identical outcomes from being one `UPDATE`: computed per row it differs by microseconds
    and every row needs its own statement. Java resolves it once per batch for the same reason.

    A failure carries its row too: whether it is retried or expired is decided after the whole
    batch has run, against one clock reading, as Java's ``postInvokeNow`` is.
    """

    notification_id: Any
    kind: str
    retry_delay: timedelta | None = None
    row: EventNotification | None = None


class EventDispatch:
    """Delivers notifications to handlers, at least once.

    A handler whose ``handle`` is ``async def`` runs on ``handler_loop`` - one long-lived event
    loop on a thread of its own - while the delivery thread waits for it; everything else is the
    same for both kinds. Without a ``handler_loop`` the dispatch makes one, started only when an
    async handler first runs, and closes it in :meth:`close`.

    **Each call has a time limit**: ``handler_timeout``, one minute unless set, or a handler's own
    ``timeout()``. It counts from when the handler starts. Past it the batch stops waiting: an
    async handler is cancelled, a sync one cannot be stopped and runs on, unwatched, on its
    thread. Either way the call is recorded as a failure, retried on the usual backoff, with one
    warning. ``handler_timeout_enabled=False`` turns every limit off, and the batch waits for
    each handler however long it takes - this port's behaviour before the limit existed.
    """

    __slots__ = (
        "_batch",
        "_clock",
        "_delivery",
        "_handler_loop",
        "_handler_timeout",
        "_handler_timeout_enabled",
        "_handlers",
        "_limited",
        "_max_backoff",
        "_notification_repository",
        "_owns_loop",
        "_registry",
        "_retention",
        "_shards",
    )

    def __init__(
        self,
        registry: DatabaseRegistry,
        handlers: EventHandlerRegistry,
        *,
        clock: Clock | None = None,
        batch_size: int = 100,
        retention: timedelta = DEFAULT_RETENTION,
        max_backoff: timedelta = DEFAULT_MAX_BACKOFF,
        handler_timeout: timedelta = DEFAULT_HANDLER_TIMEOUT,
        handler_timeout_enabled: bool = True,
        handler_loop: HandlerLoop | None = None,
    ) -> None:
        self._handler_timeout = _checked_handler_timeout(handler_timeout)
        if not isinstance(handler_timeout_enabled, bool):
            raise ValidationError(
                f"handler_timeout_enabled must be True or False, got {handler_timeout_enabled!r}"
            )
        self._handler_timeout_enabled = handler_timeout_enabled
        self._registry = registry
        self._owns_loop = handler_loop is None
        self._handler_loop = handler_loop or HandlerLoop()
        self._handlers = handlers
        self._notification_repository = EventNotificationRepository(registry)
        self._clock = clock or SystemClock()
        self._batch = batch_size
        self._retention = retention
        self._max_backoff = max_backoff
        self._shards = Concurrently(len(registry.shards), name="ekbatan-dispatch-shard", log=LOG)
        # One pool per shard, each the width of a batch - which is the shape Java has, where
        # the executor is created inside each shard's batch rather than around the round. Which
        # of the two a shard uses depends on the limit; the other is never built.
        self._delivery = {
            shard: Concurrently(batch_size, name=f"ekbatan-handler-{shard}", log=LOG)
            for shard in registry.shards
        }
        self._limited = {
            shard: WithLimits(batch_size, name=f"ekbatan-handler-{shard}", log=LOG)
            for shard in registry.shards
        }

    def drain_once(self) -> int:
        """One batch on every shard, the shards concurrently.

        Java forks a virtual thread per shard here too. Returns how many notifications
        reached a new state. Within one shard a batch's handlers run at the same time too,
        one thread per notification, bounded by the batch size. With the time limit off, a batch
        of one runs inline; with it on, every call runs on a thread of its own, so the batch can
        stop waiting for it.
        """
        return sum(self._shards.run(self._registry.shards, self._drain_shard))

    @property
    def handler_loop(self) -> HandlerLoop:
        """The loop async handlers run on."""
        return self._handler_loop

    def close(self) -> None:
        """Let the shard and handler pools' threads go - and the handler loop, when this
        dispatch made it. One handed in is its owner's to close. A thread still in a handler the
        job gave up on is not waited for."""
        self._shards.close()
        for pool in self._delivery.values():
            pool.close()
        for limited in self._limited.values():
            limited.close()
        if self._owns_loop:
            self._handler_loop.close()

    def drain_until_idle(self, *, limit: int = 1000) -> int:
        total = 0
        for _ in range(limit):
            done = self.drain_once()
            total += done
            if done == 0:
                return total
        LOG.warning("dispatch still had work after %d rounds; stopping to avoid spinning", limit)
        return total

    def _drain_shard(self, shard: ShardIdentifier) -> int:
        repository = self._notification_repository
        due = repository.find_due(shard, self._batch, self._clock.instant())
        if not due:
            return 0

        # Java forks a virtual thread per notification here and joins them. A handler is
        # application code that is almost always waiting on something, so this is time a
        # batch spends blocked rather than computing - and the GIL is released for it.
        if self._handler_timeout_enabled:
            outcomes = self._limited[shard].run(
                due, self._limit_for, self._deliver_within, self._gave_up
            )
        else:
            outcomes = self._delivery[shard].run(due, self._deliver)

        # Written after the whole batch has been attempted, each bucket its own statement that
        # commits itself, in Java's order: pre-flight expiries, successes, post-failure expiries,
        # then the retries. No transaction around them, as in Java: if one write fails, the
        # ones before it stay written, so a handler that already succeeded is not called again.
        # No single delivery can take the others' results with it.
        #
        # One statement per *bucket* rather than per row, which is what Java does: rows that
        # decided the same thing are one `UPDATE ... WHERE id IN (...)`. A batch of a hundred
        # first attempts that all succeed is one statement, not a hundred. Retries group by
        # their delay, which is Java's `failedRetryByAttempts` - the delay follows from the
        # attempt count.
        #
        # One `now` for the whole batch, again as Java's `postInvokeNow` is. Resolved per row it
        # would differ by microseconds and no two rows could ever share a statement.
        now = self._clock.instant()
        outcomes = [self._retry_or_expire(outcome, now) for outcome in outcomes]
        self._log_discarded(outcomes)
        buckets: dict[tuple[str, timedelta | None], list[Any]] = defaultdict(list)
        for outcome in outcomes:
            buckets[(outcome.kind, outcome.retry_delay)].append(outcome.notification_id)

        for (kind, delay), ids in sorted(buckets.items(), key=lambda b: _WRITE_ORDER[b[0][0]]):
            if kind == SUCCEEDED:
                repository.mark_succeeded_all(ids, now, shard)
            elif kind == EXPIRED_PREFLIGHT:
                repository.mark_expired_all_preflight(ids, now, shard)
            elif kind == EXPIRED_POST_FAILURE:
                repository.mark_expired_all_post_failure(ids, now, shard)
            elif kind == FAILED:
                repository.mark_failed_bucket(ids, now + delay, now, shard)  # type: ignore[operator]
        return len(outcomes)

    def _deliver(self, row: EventNotification) -> _Outcome:
        """One notification with no time limit, on whichever thread the pool gives it - the
        caller's own, for a batch of one."""
        if self._expired(row.event_date, self._clock.instant()):
            return self._expired_preflight(row)
        started = time.monotonic()
        return self._outcome(row, started, self._invoke(row, None))

    def _deliver_within(self, row: EventNotification, call: Call) -> _Outcome | None:
        """One notification on a worker of :class:`WithLimits`, whose batch may give up on it.

        Nothing is written, logged or counted for a call the batch gave up on: the batch has
        recorded the timeout itself, and ``None`` here goes nowhere.
        """
        if self._expired(row.event_date, self._clock.instant()):
            return self._expired_preflight(row) if call.finish() else None
        started = call.start()
        if started is None:
            return None  # given up on before it could start, so never started
        deadline = started + call.limit.total_seconds()
        result = self._invoke(row, deadline)
        if not call.finish():
            return None
        if result is _TIMED_OUT:
            return self._timed_out(row, call.limit, time.monotonic() - started)
        return self._outcome(row, started, result)

    def _limit_for(self, row: EventNotification) -> timedelta:
        """The handler's own ``timeout()``, or the job's ``handler_timeout``."""
        return self._handlers.timeout_for(row.handler_name) or self._handler_timeout

    def _gave_up(self, row: EventNotification, limit: timedelta, waited: float) -> _Outcome:
        """The batch's thread, at the limit of a call that had not finished."""
        return self._timed_out(row, limit, waited)

    def _expired_preflight(self, row: EventNotification) -> _Outcome:
        # Checked before invoking, not after. Handing a handler an event already known to be
        # too old risks a side effect nobody wanted - a stale email, a reversed charge - for
        # work that will be discarded either way.
        # Logged once per handler for the whole batch, by `_log_discarded`, as Java does.
        HANDLED.add(1, {"outcome": "expired_preflight", "handler": row.handler_name})
        return _Outcome(row.id, EXPIRED_PREFLIGHT, None, row)

    def _invoke(
        self, row: EventNotification, deadline: float | None
    ) -> BaseException | _TimedOut | None:
        """Call the row's handler: ``None`` when it returned, what it raised when it raised, or
        :data:`_TIMED_OUT` when an async one was still running at ``deadline`` (a
        ``time.monotonic()`` reading) and was cancelled. Nothing is logged or counted here."""
        try:
            handler = self._handlers.by_name(row.handler_name)
            if handler is None:
                # Nothing answers to the row's name any more - the handler was deleted, or
                # renamed without its old name in `aliases()`. Java throws this inside the
                # delivery, so it is an ordinary failure: the attempt counts, the wait doubles,
                # and the row expires the usual way. Its queue is still there until then.
                raise EkbatanError(
                    f"No handler registered with name: {row.handler_name} (event {row.event_id})"
                )
            envelope = self._envelope(handler, row, row.attempts + 1)
            if isinstance(handler, AsyncEventHandler):
                # Run on the handler loop while this thread waits, so the outcome below is
                # decided from it exactly as from a sync one. Told by its base, which the
                # registry has already matched to its handle(). Under a limit the loop cancels
                # it at the deadline.
                if deadline is None:
                    self._handler_loop.run(handler.handle(envelope))
                else:
                    self._handler_loop.run(
                        handler.handle(envelope), timeout=deadline - time.monotonic()
                    )
            else:
                handled = handler.handle(envelope)
                if inspect.isawaitable(handled):
                    # A sync handler's handle() that hands back a coroutine anyway - a plain
                    # def returning one. Never awaited, it would do nothing and count as done.
                    close = getattr(handled, "close", None)
                    if callable(close):
                        close()
                    raise TypeError(
                        f"{type(handler).__qualname__}.handle() returned something to await: "
                        f"extend AsyncEventHandler and make it async def"
                    )
        except TimeLimitReached:
            return _TIMED_OUT
        except BaseException as error:
            # BaseException on purpose. The failure class an ordinary `except Exception`
            # misses is exactly the one that would otherwise escape and discard this batch's
            # siblings, whose successes would then never be recorded.
            return error
        return None

    def _outcome(
        self, row: EventNotification, started: float, raised: BaseException | _TimedOut | None
    ) -> _Outcome:
        """What a call that came back decided, logged and counted as Java logs and counts it."""
        if isinstance(raised, BaseException):
            HANDLER_DURATION.record(
                time.monotonic() - started,
                {"handler": row.handler_name, "outcome": "failed"},
            )
            # Java's two lines: an ordinary failure at WARN, and what Java calls an `Error` - here
            # an exception that is not an `Exception`, a cancellation - at ERROR. Both name the
            # event and carry the traceback. `attempts` is the count before this one, as Java's.
            if isinstance(raised, Exception):
                LOG.warning(
                    "Handler '%s' threw %s while processing event %s (attempts=%d): %s",
                    row.handler_name,
                    type(raised).__name__,
                    row.event_id,
                    row.attempts,
                    raised,
                    exc_info=raised,
                )
            else:
                LOG.error(
                    "Handler '%s' threw Error %s while processing event %s (attempts=%d): %s",
                    row.handler_name,
                    type(raised).__name__,
                    row.event_id,
                    row.attempts,
                    raised,
                    exc_info=raised,
                )
            # Retry or expire is decided once the whole batch has run - `_retry_or_expire`.
            return _Outcome(row.id, FAILED, backoff(row.attempts + 1, self._max_backoff), row)

        HANDLER_DURATION.record(
            time.monotonic() - started, {"handler": row.handler_name, "outcome": "succeeded"}
        )
        HANDLED.add(1, {"outcome": "succeeded", "handler": row.handler_name})
        DELIVERY_LAG.record(
            (self._clock.instant() - row.event_date).total_seconds(),
            {"handler": row.handler_name},
        )
        return _Outcome(row.id, SUCCEEDED)

    def _timed_out(self, row: EventNotification, limit: timedelta, waited: float) -> _Outcome:
        """A call that ran past its limit: a failure like any other - retried on the usual
        backoff, or expired if the retry would land past the window - with one warning, at the
        level of a handler that threw. The limit is printed as Java prints a ``Duration``."""
        HANDLER_DURATION.record(waited, {"handler": row.handler_name, "outcome": "timed_out"})
        LOG.warning(
            "Handler '%s' timed out after %s while processing event %s (attempts=%d)",
            row.handler_name,
            java_duration(limit),
            row.event_id,
            row.attempts,
        )
        return _Outcome(row.id, FAILED, backoff(row.attempts + 1, self._max_backoff), row)

    def _retry_or_expire(self, outcome: _Outcome, now: Instant) -> _Outcome:
        """A failure is retried unless its next retry would land past the retention deadline,
        in which case it expires now - Java's rule, against the batch's one clock reading.

        Waiting for the deadline to pass instead would leave the row ``FAILED`` with a retry
        nobody will ever make, and expire it later without the handler being called.
        """
        row = outcome.row
        if outcome.kind != FAILED or row is None or outcome.retry_delay is None:
            return outcome
        if now + outcome.retry_delay > row.event_date + self._retention:
            HANDLED.add(1, {"outcome": "expired_postfailure", "handler": row.handler_name})
            return _Outcome(row.id, EXPIRED_POST_FAILURE, None, row)
        HANDLED.add(1, {"outcome": "failed_retry", "handler": row.handler_name})
        return outcome

    def _log_discarded(self, outcomes: Sequence[_Outcome]) -> None:
        """Java's ``DISCARDED`` line: one per handler and reason for the whole batch, at ERROR,
        with the first discarded event as the example - not one line per row, which after an
        outage is thousands of lines and an alert on the word that never matches.

        ERROR, not INFO: expiry is the only outcome that throws an event away.
        """
        groups: dict[tuple[str, str], list[EventNotification]] = {}
        for outcome in outcomes:
            if outcome.kind in _DISCARD_REASONS and outcome.row is not None:
                groups.setdefault((outcome.kind, outcome.row.handler_name), []).append(outcome.row)
        for (kind, handler), discarded in groups.items():
            LOG.error(
                "DISCARDED %d event notification(s) for handler '%s' - each %s (%s). These events "
                "will never be delivered. Example event: %s (attempts=%d).",
                len(discarded),
                handler,
                _DISCARD_REASONS[kind],
                java_duration(self._retention),
                discarded[0].event_id,
                discarded[0].attempts,
            )

    def _expired(self, event_date: Instant, now: Instant) -> bool:
        return event_date + self._retention <= now

    def _envelope(
        self, handler: AnyEventHandler, row: EventNotification, attempt: int
    ) -> EventEnvelope[ModelEvent[Any]]:
        event_type = handler.event_type()
        payload = row.payload or {}
        return EventEnvelope(
            event=decode(event_type, payload),
            event_id=row.event_id,
            namespace=row.namespace,
            action_id=row.action_id,
            action_name=row.action_name,
            action_params=dict(row.action_params or {}),
            started_date=row.started_date,
            completion_date=row.completion_date,
            event_date=row.event_date,
            model_id=row.model_id,
            model_type=row.model_type,
            attempt=attempt,
        )


class _TimedOut:
    """The type of :data:`_TIMED_OUT`."""

    __slots__ = ()


#: What :meth:`EventDispatch._invoke` returns for an async handler the loop cancelled at the
#: deadline - not an exception, because the handler raised nothing.
_TIMED_OUT = _TimedOut()


def _checked_handler_timeout(limit: object) -> timedelta:
    if limit is None or not isinstance(limit, timedelta):
        raise ValidationError(
            f"handler_timeout must be a timedelta, got {limit!r} (left out, it is 1 minute); to "
            "turn the limit off, set handler_timeout_enabled to false"
        )
    if limit <= timedelta(0):
        raise ValidationError(
            "handler_timeout must be more than zero (left out, it is 1 minute); to turn the limit "
            "off, set handler_timeout_enabled to false"
        )
    return limit
