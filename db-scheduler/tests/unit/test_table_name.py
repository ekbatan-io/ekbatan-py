"""``table_name`` as db-scheduler's ``tableName``: one name, or a schema and a name.

Java writes the name into its SQL as it is, so ``orders_jobs.scheduled_tasks`` is read by the
database as the table in schema ``orders_jobs`` - checked against Java db-scheduler 16.12.0 on
PostgreSQL and MySQL by ``scripts/table-name-oracle/run.sh``.
"""

from __future__ import annotations

from sqlalchemy import MetaData
from sqlalchemy.dialects import mysql, postgresql

from db_scheduler.jdbc import scheduled_tasks_table


def test_a_plain_name_is_the_table_s_alone() -> None:
    table = scheduled_tasks_table(MetaData(), "other_tasks")

    assert (table.schema, table.name) == (None, "other_tasks")
    assert {i.name for i in table.indexes} == {
        "other_tasks_execution_time_idx",
        "other_tasks_last_heartbeat_idx",
        "other_tasks_priority_execution_time_idx",
    }


def test_one_dot_names_the_schema_then_the_table() -> None:
    table = scheduled_tasks_table(MetaData(), "orders_jobs.scheduled_tasks")

    assert (table.schema, table.name) == ("orders_jobs", "scheduled_tasks")
    assert {i.name for i in table.indexes} == {
        "scheduled_tasks_execution_time_idx",
        "scheduled_tasks_last_heartbeat_idx",
        "scheduled_tasks_priority_execution_time_idx",
    }, "an index lives in its table's schema, so it is named after the table alone"


def test_the_sql_names_the_schema_as_java_s_does() -> None:
    table = scheduled_tasks_table(MetaData(), "orders_jobs.scheduled_tasks")
    for dialect in (postgresql.dialect(), mysql.dialect()):  # type: ignore[no-untyped-call]
        sql = str(table.select().compile(dialect=dialect))
        assert "orders_jobs.scheduled_tasks" in sql, sql


def test_any_other_dotted_name_is_left_as_one_name() -> None:
    for name in ("a.b.c", ".scheduled_tasks", "orders_jobs."):
        table = scheduled_tasks_table(MetaData(), name)
        assert (table.schema, table.name) == (None, name)
