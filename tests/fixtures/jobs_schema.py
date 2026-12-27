"""The jobs table under a schema of its own, made the way an application makes it: its own
migration's statements for ``scheduled_tasks`` with the table put in that schema.

The statements are the suite's own - ``tests/migrations`` - so the table has the shape and the
indexes a deployment has. Only where it lives changes: a schema on PostgreSQL, a database on
MySQL and MariaDB.
"""

from __future__ import annotations

import re
from pathlib import Path

from fixtures.eventlog_schema import execute

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"

#: The suite's migration directory per dialect - MariaDB shares MySQL's.
DIRECTORIES = {"postgres": "postgres", "mysql": "mysql", "mariadb": "mysql", "sqlite": "sqlite"}


def scheduled_tasks_statements(dialect: str) -> list[str]:
    """The suite's own statements for ``scheduled_tasks``: the table and its three indexes."""
    file = MIGRATIONS / DIRECTORIES[dialect] / "V0001__schema.sql"
    body = "\n".join(
        line for line in file.read_text().splitlines() if not line.lstrip().startswith("--")
    )
    return [
        sql.strip() for sql in body.split(";") if re.search(r"\b(TABLE|ON) scheduled_tasks\b", sql)
    ]


def in_schema(statement: str, schema: str) -> str:
    """``statement`` with the table put in ``schema`` - what an application writes in its own
    migration. The indexes keep their names: on PostgreSQL an index lives in its table's schema,
    on MySQL and MariaDB in its table."""
    return re.sub(r"\b(TABLE|ON) scheduled_tasks\b", rf"\1 {schema}.scheduled_tasks", statement)


def create_jobs_schema(url: str, dialect: str, schema: str) -> None:
    """``schema`` with an empty ``scheduled_tasks`` in it, made afresh, on the server at ``url``."""
    drop_jobs_schema(url, dialect, schema)
    made = f"CREATE SCHEMA {schema}" if dialect == "postgres" else f"CREATE DATABASE {schema}"
    execute(url, made, *(in_schema(s, schema) for s in scheduled_tasks_statements(dialect)))


def drop_jobs_schema(url: str, dialect: str, schema: str) -> None:
    if dialect == "postgres":
        execute(url, f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    else:
        execute(url, f"DROP DATABASE IF EXISTS {schema}")
