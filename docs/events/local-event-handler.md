# In-process event handlers

Events delivered to handlers inside your own application, with no broker. Handlers feel like
callbacks and keep the outbox's promise: delivery survives restarts, retries on failure, and works
across several instances.

This path suits an application that does not need to send its events to other services: a small
monolith, an internal tool, anywhere a Kafka cluster would be overkill. Two background jobs poll
the outbox and do the delivery:

- **Fan-out** (`EventFanoutJob`) turns each new event into one *notification* row per handler
  that subscribes to it, in the `event_notifications` table.
- **Dispatch** (`EventHandlingJob`) picks up the notifications that are due and calls their
  handlers, retrying with a growing wait when a handler fails.

```
Your application
   │  one transaction per action
   ▼
 ┌──────────────────────────────────────────────┐
 │  wallets, orders, …  +  events               │  committed atomically,
 └──────────────────────────────────────────────┘  delivered = FALSE
   │
   ▼
 ┌──────────────────────────────────────────────┐
 │  EventFanoutJob                              │  polls undelivered events,
 │                                              │  writes one notification per
 │                                              │  (event x subscribed handler),
 │                                              │  flips delivered
 └──────────────────────────────────────────────┘
   │
   ▼
 ┌──────────────────────────────────────────────┐
 │  event_notifications                         │  state = PENDING
 └──────────────────────────────────────────────┘
   │
   ▼
 ┌──────────────────────────────────────────────┐
 │  EventHandlingJob                            │  polls due notifications,
 │                                              │  invokes the typed handler,
 │                                              │  moves to SUCCEEDED / FAILED /
 │                                              │  EXPIRED with backoff
 └──────────────────────────────────────────────┘
   │
   ▼
 your handlers
```

Both are ordinary [distributed jobs](../jobs/distributed-jobs.md) on the same registry, so
they get the cluster-wide claim, the heartbeat and the crash recovery for free. Normally one
instance runs fan-out and one runs dispatch. That is not a guarantee, since a stalled instance
can have its run revived elsewhere, so both jobs are written to be safe if they repeat.

## Defining a handler

**Sync**

```python
class WalletMoneyDepositedEventHandler(EventHandler[WalletMoneyDepositedEvent]):
    def __init__(self, executor: ActionExecutor) -> None:
        self.executor = executor

    def name(self) -> str:
        return "money-deposited"

    def event_type(self) -> type[WalletMoneyDepositedEvent]:
        return WalletMoneyDepositedEvent

    def handle(self, envelope: EventEnvelope[WalletMoneyDepositedEvent]) -> None:
        event = envelope.event
        ...
```

**Async**

```python
class WalletMoneyDepositedEventHandler(AsyncEventHandler[WalletMoneyDepositedEvent]):
    def __init__(self, executor: AsyncActionExecutor) -> None:
        self.executor = executor

    def name(self) -> str:
        return "money-deposited"

    def event_type(self) -> type[WalletMoneyDepositedEvent]:
        return WalletMoneyDepositedEvent

    async def handle(self, envelope: EventEnvelope[WalletMoneyDepositedEvent]) -> None:
        event = envelope.event
        ...
```

A handler is a class that extends `EventHandler`, or `AsyncEventHandler` if its `handle()` is
`async def`, and has three methods:

- `name()` is the handler's id. It is written on every notification row, so treat it as
  permanent; [Renaming a handler safely](#renaming-a-handler-safely) shows how to change it.
- `event_type()` is the event class it subscribes to.
- `handle(envelope)` does the work. `envelope.event` is the typed event; the envelope also carries
  the event id and the action that produced it.

`aliases()` is optional: it is empty unless you override it. So is `timeout()`: `None`
unless you override it, which means the job's [time limit](#handler-time-limit) applies.

There is no decorator and no scanning. You register handlers yourself, in your wiring, where you
can read them. A class that extends neither base, or whose `handle()` is the wrong kind for its
base, is refused when it is registered.

Several handlers may subscribe to one event type. Each gets its own notification row and its own
retries.

Registration is checked as each handler is added, so an error points at the line that added it:

- Handler names and aliases must be unique across all handlers. So the same handler registered
  twice is refused too.
- Subscriptions are keyed by the event class's **name**, which is what the outbox stores in
  `events.event_type`. Two different event classes with the same name are refused, because the
  outbox could not tell them apart.

A handler runs **after** the action that emitted its event has committed: later, on dispatch's
own threads, never inside the action.

### An async handler

A handler that awaits an `ekbatan.aio` executor extends `AsyncEventHandler`, as in the Async block
above. Either kind works in either mode: a sync service may have an async handler, and an async
service a sync one. One registry may hold both kinds.

Dispatch still claims and records notifications on its own threads. It runs an async handler on
its **handler loop**, an event loop on a thread of its own that lives as long as the dispatch,
while the delivery thread waits for the result. A batch of async handlers runs on that loop at
the same time. Success, retries, backoff, expiry and the log lines work exactly as for a sync
handler.

What an async handler awaits belongs to that loop, because an async connection pool is bound to
the loop it is used on. So give the handlers their own async database registry
(`handler_registry` below) and executor, used only on that loop. Hand the job the loop, and close
the registry on it at shutdown:

```python
handler_loop = HandlerLoop()
handling = (
    EventHandlingJob.builder()
    .registry(registry)
    .handlers(handlers)
    .handler_loop(handler_loop)
    .build()
)

# at shutdown, once the jobs have stopped
handler_loop.run(handler_registry.aclose())
handler_loop.close()
```

Without `.handler_loop(...)` the dispatch makes its own, started only when an async handler
first runs and closed with the dispatch.

### Renaming a handler safely

A handler's `name()` is its permanent subscription id: fan-out writes it on every notification
row. You can rename the class freely. But rename `name()`, and the rows already queued under the
old name match no handler.

**What breaks without an alias:** each attempt on those rows fails with
`No handler registered with name: <old name>`. It is logged as a warning and counted like any
failure, and the wait before the next attempt doubles, until the retention window passes and the
rows are marked `EXPIRED`. The side effects they were going to cause never happen.

The way through is `aliases()`:

```python
class MoneyDepositedWelcomeHandler(EventHandler[WalletMoneyDepositedEvent]):
    def name(self) -> str:
        return "money-deposited-welcome"

    def aliases(self) -> set[str]:
        return {"money-deposited"}          # what it used to be

    def event_type(self) -> type[WalletMoneyDepositedEvent]:
        return WalletMoneyDepositedEvent
```

Two rules make the rename safe:

1. **Fan-out writes only the current `name()`.** From the deploy onward, every new notification
   row carries the new name. Rows already queued are not rewritten.
2. **Dispatch also looks up through `aliases()`.** A row still carrying the old name is matched
   to this handler and runs, so the queue drains under the new code rather than stalling.

So new work uses the new name at once, and old work finishes under the old one.

**Aliases are lookup-only.** They do not replay history, and they do not create a second
subscription. For that, write a second handler with its own name and no alias.

Drop the alias once no rows are left waiting (`PENDING` or `FAILED`) under the old name:

```sql
SELECT state, COUNT(*) FROM event_notifications
WHERE handler_name = 'money-deposited' AND state IN ('PENDING', 'FAILED')
GROUP BY state;
```

Keeping it longer costs nothing. It is a lookup, not a subscription, so an alias nobody uses
creates no rows and does no work.

## Wiring

Three different registries meet here: `registry` is your `DatabaseRegistry`, `handlers` is the
`EventHandlerRegistry`, and `job_registry()` builds the jobs' `JobRegistry`.

**Sync**

```python
handlers = EventHandlerRegistry([WalletMoneyDepositedEventHandler(executor)])
events_config = LocalEventHandlerConfig(handling=HandlingConfig(enabled=True))

jobs = (
    job_registry()
    .data_source(jobs_data_source)
    .with_jobs([
        EventFanoutJob(registry, handlers, config=events_config, clock=clock),
        EventHandlingJob(registry, handlers,
                         config=events_config, clock=clock,
                         enabled=events_config.handling.enabled),
    ])
    .build()
)
jobs.start()
```

**Async**

```python
# The handler awaits an async executor of its own, used only on the handler loop.
handler_loop = HandlerLoop()
handlers = EventHandlerRegistry([WalletMoneyDepositedEventHandler(handler_executor)])
events_config = LocalEventHandlerConfig(handling=HandlingConfig(enabled=True))

# Fan-out and dispatch are jobs: sync, on threads, over a sync `registry` built from the same
# layout file as the async one.
jobs = (
    job_registry()
    .data_source(jobs_data_source)
    .with_jobs([
        EventFanoutJob(registry, handlers, config=events_config, clock=clock),
        EventHandlingJob(registry, handlers,
                         config=events_config, clock=clock,
                         enabled=events_config.handling.enabled, handler_loop=handler_loop),
    ])
    .build()
)
jobs.start()

# at shutdown: the jobs, then the handler's pool on its own loop, then the loop
await asyncio.to_thread(jobs.stop)
await asyncio.to_thread(handler_loop.run, handler_registry.aclose())
handler_loop.close()
```

The executor already writes every committed event with `delivered = False`, so fan-out sees it
with nothing else to configure.

**The handling job does not read `handling.enabled` itself.** An `EventHandlingJob` you build
runs every handling poll delay (1 second by default), whatever the config says. The switch,
`handling.enabled` (off by default), is for your wiring: pass
`enabled=events_config.handling.enabled`, as above, or leave the job out. With `enabled=False`
the job is registered but never runs.

Why turn it off? Some deployments want fan-out on in this process, so events become
notifications, while the handlers run in a separate worker. The config has no such switch for
fan-out: a fan-out job you register runs.

## Schema additions

This path needs two things beyond the outbox table itself.

**`event_notifications`**: one row per (event, handler), holding how far delivery to that handler
has got. Each row carries its own copy of the event and its action context, taken from `events`
at fan-out time. So dispatch reads everything it needs from one row: no join, no second query,
and no problem if the `events` row has since been cleaned up. See
[`event_notifications`](../database/tables/event-notifications.md) for the DDL and every column.

**An index for the fan-out scan** on `events`. Fan-out looks for the rows not yet delivered, and
the index that finds them differs by database:

```sql
-- PostgreSQL:
CREATE INDEX ix_events_undelivered ON events (event_type, event_date)
    WHERE delivered = FALSE;

-- MySQL and MariaDB, which have no partial indexes:
CREATE INDEX ix_events_undelivered ON events (delivered, event_type, event_date);
```

The PostgreSQL index is *partial*: it holds only the rows fan-out is looking for, so it stays
small however large the outbox grows. The MySQL and MariaDB one holds every row, the delivered
ones included. Both come from your migration, not from `ekbatan.schema`;
[`events`](../database/tables/events.md#the-undelivered-index-and-what-it-costs) has the measured cost.

The `delivered` column itself is not an addition. It is part of the base table, written `FALSE`
on insert by every deployment. Only the *index* and the *notifications table* come with the
in-process path.

## Configuration

```python
LocalEventHandlerConfig(
    fanout_poll_delay=timedelta(seconds=1),      # default 1s
    fanout_batch_size=200,                       # default 200
    handling_poll_delay=timedelta(seconds=1),    # default 1s
    handling_batch_size=100,                     # default 100
    handling_max_backoff_cap=timedelta(minutes=5),   # default 5m
    handling_retention_window=timedelta(days=7),     # default 7 days
    handling_handler_timeout=timedelta(minutes=1),   # default 1m
    handling_handler_timeout_enabled=True,           # default on
    handling=HandlingConfig(enabled=True),
)
```

In code the durations are `timedelta`s. In a config file the settings sit under
`ekbatan.local-event-handler`, and each duration is written as ISO-8601 text: `PT10S`, not
`10s`. See [Config files](../database/config-files.md).

## Fan-out

Each round:

1. Read a batch of undelivered events whose `event_type` **currently has a registered handler**:
   `delivered = FALSE AND event_type IN (...)`, limited, oldest `event_date` first. The read goes
   **to the replica** when the shard has one, else to the primary. A lagging replica only makes
   fan-out late, and an event read twice is dropped by the unique key in step 2. The read takes
   a connection of its own; steps 2 and 3 are one transaction.
2. For each event, insert one notification row per subscribed handler, with the full copied
   context: `PENDING`, `attempts = 0`, `next_retry_at = event_date`. So an older event fanned out
   late is still handled first, and an event dated in the future waits for its date.
3. Mark the source events `delivered = TRUE`.
4. Go round again at once if anything was read; otherwise sleep the poll delay.

**Safe to repeat.** A re-run after a crash inserts the same `(event_id, handler_name)` rows
again, and the unique constraint turns that into a no-op. Nothing is checked first.

**Rows with no event are skipped.** An action that emitted no event still writes one outbox row,
a *sentinel*, with `event_type` NULL. There is no handler to call for it.

**Events with no subscriber yet are left undelivered.** Deploy a matching handler later, and the
next round creates notifications for those older rows. So old events are caught up on when you
deploy a handler for them, and no event is marked done while nobody could receive it.

## Dispatch

Each round:

1. Read a batch of due notifications **from the primary**:
   `state IN ('PENDING','FAILED') AND next_retry_at <= now`, limited, ordered. Not from a
   replica, so a handler is not called for a stale row that was already marked complete. Like
   fan-out's read, it takes a connection of its own and never joins an open transaction.
2. **Pre-flight expiry:** if `now > event_date + retention`, go straight to `EXPIRED` without
   calling the handler. A stale event should not cause anything.
3. Call the handler, and wait no longer than its [time limit](#handler-time-limit):
   - it returns → `SUCCEEDED`, `attempts++`
   - it raises or runs past its limit, and the next retry falls inside the window → `FAILED`,
     `attempts++`, `next_retry_at = now + backoff(attempts)`
   - it raises or runs past its limit, and the next retry would fall past
     `event_date + retention` → `EXPIRED`, `attempts++`, at once. `now` is read once, after the
     whole batch has run.
4. Write the outcomes, one statement per bucket of rows with the same outcome (see below), each
   committing itself: pre-flight expiries, successes, post-failure expiries, then the retries.
   There is no transaction around them, so if one write fails the ones before it stay written,
   and a handler that already succeeded is not called again.
5. Go round again if anything was read; otherwise sleep.

The wait between attempts doubles each time, up to a cap: `30s x 2^(attempts-1)`, at most 5
minutes. So 30s, 1m, 2m, 4m, then 5m each time, until the 7-day retention window closes.

### Handlers run in parallel, and outcomes are batched

**The handlers in a batch run in parallel**: one thread per notification, per shard, up to
`handling_batch_size`. There is no separate setting for it. Every call runs on a worker thread,
a batch of one included, so the batch can stop waiting for a call that runs past its
[time limit](#handler-time-limit); for a batch of one the worker costs about 11 µs. With the limit
switched off, a batch of one runs on the dispatch thread itself. Measured with a handler that
waits 20 ms:

| batch | in series | pooled | speed-up |
| --- | --- | --- | --- |
| 1 | 30 ms | 30 ms | 1.0x |
| 10 | 272 ms | 30 ms | 9.1x |
| 50 | 1342 ms | 32 ms | 42.1x |
| 100 | 2731 ms | 31 ms | 87.9x |

**So your handler runs at the same time as other handlers, and as other calls to itself.** If it
keeps state between calls, or touches something that is not safe to share between threads, that
is the thing to look at.

**Outcomes are written one `UPDATE` per bucket**, not one per row. Rows with the same outcome
(same state, same attempt count, same retry delay) share a statement:

| batch | shape | one per row | one per bucket |
| --- | --- | --- | --- |
| 100 | all succeed, first attempt | 100 | 1 |
| 100 | mostly ok, retries at two depths, one dead | 100 | 4 |

The buckets are successes, pre-flight expiries, post-failure expiries, and one per distinct
attempt count among the retries.

## Handler time limit

A handler that never returns would hold its batch for good: no outcome in that batch would be
written, and no later batch would start, on any shard. So each handler call has a time limit.

**The default is 1 minute**, counted from when the handler starts. Set it for the job with
`handling_handler_timeout` (in a config file, `handling-handler-timeout: PT30S`), or with
`handler_timeout(...)` on the job's builder, which wins over the config. It must be more than
zero.

**A handler can have its own limit**, longer or shorter than the job's:

```python
class MonthlyReportHandler(EventHandler[MonthClosedEvent]):
    ...

    def timeout(self) -> timedelta | None:
        return timedelta(minutes=10)  # None, the default, means the job's limit
```

It is read once, when the handler is registered, and must be more than zero or `None`.

**Which limit applies:** with the switch off, none. Otherwise the handler's own `timeout()`,
else the job's `handling_handler_timeout`, else 1 minute.

**The switch.** `handling_handler_timeout_enabled: false` (or `handler_timeout_enabled(False)`
on the builder) turns every limit off, the handlers' own included. The batch then waits for
each handler as long as it takes.

**When a call runs past its limit:**

- The job stops waiting for it. The rest of the batch carries on, and its outcomes are written.
- The row is recorded exactly like a handler that raised: `FAILED`, `attempts++`, retried after
  the usual backoff, or `EXPIRED` if that retry would fall past the retention window.
- One warning is logged, `Handler 'send-receipt' timed out after PT1M while processing event
  <event id> (attempts=0)`. `attempts` is the count before this try, as in the line for a handler
  that raised.
- [`ekbatan.events.handler.duration`](../runtime/observability.md) records the time waited, with
  `outcome="timed_out"`.
- If the handler finishes later, nothing happens: no log line, no metric, no write.

**An async handler is stopped; a sync one is not.** An async handler is cancelled:
`asyncio.CancelledError` is raised at the `await` it is waiting on, so its `finally` blocks and
`async with` exits still run. A sync handler cannot be stopped, because Python has no way to stop
a thread from outside. It keeps running on its thread, and what it does or returns is ignored.
Its place in the pool goes to a new thread at once, so stuck threads never fill the pool. It is a
daemon thread: neither the job's shutdown nor the end of the process waits for it.

**So a timed-out handler may still do its work.** A sync handler may finish the first try after
the job gave up on it, while the retry runs it again. An async handler may have done part of the
work before it was cancelled. This is one more reason
[handlers must be idempotent](#handlers-must-be-idempotent).

**Give every outside call its own timeout**, shorter than the handler's limit: the HTTP client's
timeout, the database's statement timeout, the broker's send timeout. Then a slow service makes
the handler raise by itself, cleanly, and nothing is left running behind the job's back. The
handler time limit is the safety net, not the plan.

**Upgrading from a version without the limit.** There was no limit before: a stuck handler
silently stopped all local event handling. Now a handler that normally takes more than a minute
is cut off and retried. Give it a longer `timeout()`, raise `handling_handler_timeout`, or switch
the limit off.

## Handlers must be idempotent

Delivery is **at least once**: never less, occasionally more. *Idempotent* means that running
twice does no more than running once. A handler runs twice when:

- it succeeds, and the process dies before the row is marked `SUCCEEDED`;
- it partly succeeds (the email goes out, the follow-up write fails), and the row is marked
  `FAILED`;
- it runs past its [time limit](#handler-time-limit): the row is retried, while a sync handler
  may still finish the first try;
- the dispatch job's execution stops heartbeating for
  `heartbeat_interval x missed_heartbeats_limit` (60 seconds on the defaults), so it is declared
  dead and the row is claimed again. Running *long* does not cause this: the heartbeat is
  stamped from its own thread, so a slow handler keeps the execution alive.

What works:

- **`INSERT ... ON CONFLICT DO NOTHING`** for rows the handler creates, keyed on the source event
  id. The repeat's insert does nothing.
- **`UPDATE ... WHERE state = <expected>`** for state changes. The first call moves the row on;
  repeats change nothing.
- **An idempotency key** on an external API call. Most APIs accept one.
- **A chained action** whose own outbox row carries the source event id in its params, so the
  next consumer can drop duplicates by it.

What you must not rely on:

- the order **between** events: each shard drains its own backlog;
- the order between handlers of one event: they may run at the same time;
- the handler being called *exactly* once. Plan for two.

If a handler cannot be made safe to repeat in any of those ways, you want the Kafka path, with
consumer-group offsets, not this one.

### Using a handler as a broker publisher

A handler does not have to keep the work inside the database. Write one for an event type and
publish from inside `handle(...)` with your own client:

```python
class WalletEventPublisher(EventHandler[WalletMoneyDepositedEvent]):
    def __init__(self, producer: KafkaProducer) -> None:
        self.producer = producer

    def name(self) -> str:
        return "wallet-kafka-publisher"

    def event_type(self) -> type[WalletMoneyDepositedEvent]:
        return WalletMoneyDepositedEvent

    def handle(self, envelope: EventEnvelope[WalletMoneyDepositedEvent]) -> None:
        self.producer.send(
            "wallets.deposits",
            key=envelope.model_id.encode(),
            value=json.dumps({"amount": str(envelope.event.amount)}).encode(),
        ).get(timeout=10)
```

Reach for this when you want **full control over the outgoing message**: the topic, the partition
key, the headers, the schema, the tenant route, which broker, or whether one event goes to
several destinations. The handler gets the typed event and the action context, so it can map an
internal event onto whatever public message the rest of the system expects.

It is the second of the [four delivery topologies](README.md), and the one to pick
when Debezium is more infrastructure than you want but you still need a broker.

**Still at least once.** If the publish succeeds and the process dies before the notification row
is marked `SUCCEEDED`, the handler runs again and publishes again. Consumers should drop
duplicates by the outbox event id or another stable business key.

The `.get(timeout=10)` above matters too: it waits until the broker has the message. Without it,
`handle` could return before the message is sent, and the framework would record the
notification as done even if the send then failed.

## A realistic handler — calling external services

Most handlers call something else to do the useful part: send a notification, write an audit
row, post to an external API. The shape is the same as any handler; only what the constructor
takes is different:

```python
class WalletMoneyDepositedEventHandler(EventHandler[WalletMoneyDepositedEvent]):
    def __init__(self, notifications: NotificationService) -> None:
        self.notifications = notifications

    def name(self) -> str:
        return "money-deposited-notification"

    def event_type(self) -> type[WalletMoneyDepositedEvent]:
        return WalletMoneyDepositedEvent

    def handle(self, envelope: EventEnvelope[WalletMoneyDepositedEvent]) -> None:
        self.notifications.deposit_received(
            envelope.model_id, envelope.event.amount, envelope.event.new_balance
        )
```

Nothing injects that service. You build the handler in your wiring, the same place you register
it, so you can see what it was given.

**The external call is what makes repeats hard.** A notification sent twice is a notification the
user received twice, and the outbox cannot undo it. If the service takes an idempotency key, pass
the **event id** (`envelope.event_id`): it is the same on every retry of this notification, and
different for every other one. If it takes none, keep a table of event ids you have acted on, and
check it in the same transaction as the work.

**Give the call a timeout of its own**, shorter than the handler's
[time limit](#handler-time-limit). A slow service then makes the handler raise by itself, rather
than be given up on while it is still running.

### Listen-to-yourself

A handler may instead take the executor and start another action:

**Sync**

```python
def handle(self, envelope: EventEnvelope[TransferInitiatedEvent]) -> None:
    self.executor.execute(None, CompleteTransferAction, params)
```

**Async**

```python
async def handle(self, envelope: EventEnvelope[TransferInitiatedEvent]) -> None:
    await self.executor.execute(None, CompleteTransferAction, params)
```

This is the **only** right place for one action to follow from another's effect. The first action
has already committed by the time a handler runs, so the new action gets its own transaction, its
own retry policy and its own outbox rows. It is what a [saga](../concepts/sagas.md) is built from.

What it must **not** do is grab a connection and write directly. A write outside an action writes
no outbox row, so the change has no event to explain it. That is the very failure this framework
exists to prevent.

## Coexistence with the Kafka path

Both paths can run against one outbox. The Debezium transforms drop every change that is not an
insert, so fan-out's `UPDATE delivered = TRUE` never becomes a Kafka message.

## See also

- [The outbox](../concepts/outbox.md) - where these events come from
- [`event_notifications`](../database/tables/event-notifications.md) - the table and its states
- [Distributed jobs](../jobs/distributed-jobs.md) - what both of these are
- [Streaming with Debezium](event-streaming.md) - the other consumer path
- [Types across ports](../types-across-ports.md) - how a payload's values are read back, and their limits
