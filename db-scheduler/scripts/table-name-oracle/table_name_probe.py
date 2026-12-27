"""The port's twin of TableNameOracle.java: a client schedules a one-time task into the table
the name says, and a scheduler over the same name runs it. Prints the same PROBE lines.

    uv run python db-scheduler/scripts/table-name-oracle/table_name_probe.py URL TABLE
"""

from __future__ import annotations

import sys
import threading
from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine

from db_scheduler.builder import create
from db_scheduler.client import SchedulerClient
from db_scheduler.task.helper import Tasks


def main(url: str, table: str) -> None:
    engine = create_engine(url)
    ran = threading.Event()
    task = Tasks.one_time("probe-task").execute(lambda instance, ctx: ran.set())
    try:
        client = SchedulerClient.builder(engine, task).table_name(table).build()
        client.schedule_if_not_exists(task.instance("one"), datetime.now(UTC))
        print(f"PROBE upstream.client_sees: {len(client.get_scheduled_executions())}")
        scheduler = (
            create(engine, task)
            .table_name(table)
            .polling_interval(timedelta(milliseconds=200))
            .build()
        )
        scheduler.start()
        print(f"PROBE upstream.ran: {str(ran.wait(10)).lower()}")
        scheduler.stop()
    except Exception as exc:  # the line the comparison reads, then the cause
        print(f"PROBE upstream.refused: {type(exc).__name__}: {str(exc).splitlines()[0]}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
