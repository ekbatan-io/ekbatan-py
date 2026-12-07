"""schemagen's completeness, without a database: the readers of the database's own text, and
what the writer makes of what they read.

The round trips that prove each of these on a real database are in
`tests/integration/test_schemagen_round_trip.py`; the ledger is
`docs/SCHEMAGEN-COMPLETENESS-LEDGER.md`.
"""

from __future__ import annotations

import pytest

from ekbatan.schemagen._reflect import (
    index_parts,
    split_top_level,
    sqlite_table_parts,
    unquote,
)

# -- index text -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "elements", "tail"),
    [
        ("CREATE INDEX i ON t (a)", ["a"], ""),
        (
            "CREATE INDEX t_mixed ON public.t USING btree (a, ((b + 1)) DESC, "
            'lower(name) COLLATE "C")',
            ["a", "((b + 1)) DESC", 'lower(name) COLLATE "C"'],
            "",
        ),
        (
            "CREATE UNIQUE INDEX u ON public.t USING btree (lower(name), a) WHERE (a IS NOT NULL)",
            ["lower(name)", "a"],
            "WHERE (a IS NOT NULL)",
        ),
        (
            "CREATE INDEX i ON public.t USING btree (a) INCLUDE (b, name)",
            ["a"],
            "INCLUDE (b, name)",
        ),
        # A table whose name holds what the reader looks for.
        ('CREATE INDEX i ON "t (on, x)" (a, b)', ["a", "b"], ""),
        ('CREATE INDEX "x ON y" ON t ("a,b" DESC)', ['"a,b" DESC'], ""),
        ("CREATE INDEX i\nON t\n(a)\nWHERE a > 0", ["a"], "WHERE a > 0"),
        ("CREATE INDEX i ON t (substr(name, 1, 2), 'x,y')", ["substr(name, 1, 2)", "'x,y'"], ""),
        ("CREATE INDEX i ON ONLY public.m USING btree (a)", ["a"], ""),
    ],
)
def test_an_index_s_elements_are_read_as_the_database_wrote_them(
    statement: str, elements: list[str], tail: str
) -> None:
    assert index_parts(statement) == (elements, tail)


def test_text_that_is_no_index_reads_as_nothing() -> None:
    assert index_parts("CREATE INDEX i") is None


def test_splitting_respects_parentheses_and_every_kind_of_quote() -> None:
    assert split_top_level("a, f(b, c), 'x,y', \"p,q\", `r,s`, [t,u]") == [
        "a",
        "f(b, c)",
        "'x,y'",
        '"p,q"',
        "`r,s`",
        "[t,u]",
    ]


@pytest.mark.parametrize(
    ("token", "name"),
    [('"a ""b"""', 'a "b"'), ("`a``b`", "a`b"), ("[a b]", "a b"), ("plain", "plain")],
)
def test_unquote(token: str, name: str) -> None:
    assert unquote(token) == name


# -- SQLite's table text ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "alias", "autoincrement"),
    [
        ("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT)", "id", True),
        ("CREATE TABLE t (id integer primary key, v TEXT)", "id", False),
        ("CREATE TABLE t (id INTEGER, v TEXT, PRIMARY KEY (id))", "id", False),
        ("CREATE TABLE t (id INTEGER, v TEXT, PRIMARY KEY (id AUTOINCREMENT))", "id", True),
        # Not the rowid's alias: another type, DESC, two columns, or no rowid at all.
        ("CREATE TABLE t (id INT PRIMARY KEY)", None, False),
        ("CREATE TABLE t (id BIGINT PRIMARY KEY)", None, False),
        ("CREATE TABLE t (id INTEGER PRIMARY KEY DESC)", None, False),
        ("CREATE TABLE t (a INTEGER, b INTEGER, PRIMARY KEY (a, b))", None, False),
        ("CREATE TABLE t (k INTEGER PRIMARY KEY, v INT) WITHOUT ROWID", None, False),
        ("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT) STRICT", "id", False),
        ("CREATE TABLE t (k TEXT PRIMARY KEY) STRICT, WITHOUT ROWID", None, False),
    ],
)
def test_sqlite_rowid_alias_and_autoincrement(
    statement: str, alias: str | None, autoincrement: bool
) -> None:
    parts = sqlite_table_parts(statement)
    assert (parts.rowid_alias, parts.autoincrement) == (alias, autoincrement)


# -- what a column given as the database spells its type reads back as -------------------------


@pytest.mark.parametrize(
    ("kind", "spelled", "expected"),
    [
        ("postgresql", "xml", str),
        ("postgresql", "tsquery", str),
        ("postgresql", "jsonpath", str),
        ("postgresql", "xml[]", list[str]),
        ("postgresql", "xml[][]", list[list[str]]),
        # The drivers disagree (asyncpg's Point, psycopg's text): nothing to say.
        ("postgresql", "point", None),
        ("postgresql", "point[]", None),
        ("postgresql", "address", None),
        ("mysql", "point", bytes),
        ("mysql", "point SRID 4326", bytes),
        ("mysql", "geometry", bytes),
        ("mariadb", "inet6", str),
        ("mariadb", "inet4", str),
        ("mysql", "inet6", None),
        # SQLite, by its affinity rules.
        ("sqlite", "UNSIGNED BIG INT", int),
        ("sqlite", "VARYING CHARACTER(255)", str),
        ("sqlite", "CLOB", str),
        ("sqlite", "DOUBLE PRECISION", float),
        ("sqlite", "FLOATING POINT", int),  # "POINT" holds "INT": SQLite's rule, in order
        ("sqlite", "", None),
        ("sqlite", "ANY", None),
        ("sqlite", "my type(5)", None),
    ],
)
def test_a_spelled_type_reads_as_what_every_driver_gives(
    kind: str, spelled: str, expected: object
) -> None:
    from ekbatan.schemagen._records import spelled_type

    assert spelled_type(kind, spelled) == expected


def test_sqlite_foreign_keys_are_read_with_their_columns_and_names() -> None:
    from ekbatan.schemagen._reflect import SqliteForeignKey

    found = sqlite_table_parts(
        "CREATE TABLE c (id INTEGER PRIMARY KEY,\n"
        "  p INT REFERENCES cc (id) ON DELETE CASCADE,\n"
        "  q INT NOT NULL CONSTRAINT q_fk REFERENCES c (id) DEFERRABLE INITIALLY DEFERRED,\n"
        "  r INT REFERENCES c NOT DEFERRABLE,\n"
        '  a INT, b INT, FOREIGN KEY ("a", b) REFERENCES cp (a, b)\n'
        "    ON UPDATE CASCADE\n    DEFERRABLE INITIALLY IMMEDIATE)"
    ).foreign_keys
    assert found == (
        SqliteForeignKey(("p",)),
        SqliteForeignKey(("q",), name="q_fk"),
        SqliteForeignKey(("r",)),
        SqliteForeignKey(("a", "b")),
    )


@pytest.mark.parametrize(
    ("reflected", "held"),
    [("x\\\\y", "x\\y"), ("a\\'b", "a'b"), ("tab\\there", "tab\there"), ("plain", "plain")],
)
def test_a_mysql_enum_value_is_read_as_the_server_holds_it(reflected: str, held: str) -> None:
    from ekbatan.schemagen._types import _mysql_value

    assert _mysql_value(reflected, "mysql") == held
    assert _mysql_value(reflected, "mariadb") == held
    assert _mysql_value(reflected, "postgresql") == reflected
