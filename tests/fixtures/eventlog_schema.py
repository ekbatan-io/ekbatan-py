"""The event tables under another name, made the way an application makes them: its own
migration's statements with the schema called something else.

The statements are the suite's own - ``tests/migrations`` - so the tables have the shape and the
indexes a deployment has. Only the name changes.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"


def eventlog_statements(dialect: str) -> list[str]:
    """The suite's own statements for the event tables, as its migrations run them: the schema,
    the two tables and their indexes, in ``eventlog``. MySQL and MariaDB share one set."""
    if dialect == "postgres":
        files = [MIGRATIONS / "postgres" / "V0001__schema.sql"]
    else:
        files = sorted((MIGRATIONS / "mysql-eventlog").glob("*.sql"))
    statements = []
    for file in files:
        # Comments out first: one may hold a semicolon.
        body = "\n".join(
            line for line in file.read_text().splitlines() if not line.lstrip().startswith("--")
        )
        statements += [sql.strip() for sql in body.split(";") if re.search(r"\beventlog\b", sql)]
    return statements


def renamed(statement: str, name: str) -> str:
    """``statement`` with the event tables' schema called ``name`` - what an application does to
    its own migration to use another name."""
    return re.sub(r"\beventlog\b", name, statement)


def execute(url: str, *statements: str) -> None:
    """Run ``statements`` in one transaction on the database at ``url``."""
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            for statement in statements:
                conn.execute(text(statement))
    finally:
        engine.dispose()


def scalar(url: str, sql: str) -> Any:
    """The one value ``sql`` reads on the database at ``url``."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return conn.execute(text(sql)).scalar()
    finally:
        engine.dispose()
