"""Where a batch write is cut into statements: by values, and on SQLite by UNION ALL parts."""

from __future__ import annotations

from ekbatan.repository import _MAX_VALUES, _pieces


def rows_in(pieces: list[slice], total: int) -> list[int]:
    return [len(range(total)[piece]) for piece in pieces]


def test_a_batch_that_fits_is_one_statement():
    assert _pieces(1, 11) == [slice(0, _MAX_VALUES // 11)]
    assert rows_in(_pieces(2972, 11), 2972) == [2972], "32700 // 11 rows: exactly one statement"


def test_a_larger_batch_is_cut_by_values_in_the_rows_order():
    assert rows_in(_pieces(2973, 11), 2973) == [2972, 1]
    assert rows_in(_pieces(6000, 11), 6000) == [2972, 2972, 56]
    cut = _pieces(6000, 11)
    assert [piece.start for piece in cut] == [0, 2972, 5944], "consecutive, none skipped"


def test_sqlite_cuts_a_batch_update_at_500_rows_however_few_its_values():
    assert rows_in(_pieces(1001, 3, most_rows=500), 1001) == [500, 500, 1]
    assert rows_in(_pieces(500, 3, most_rows=500), 500) == [500]


def test_a_row_wider_than_the_limit_still_goes_one_at_a_time():
    assert rows_in(_pieces(3, _MAX_VALUES * 2), 3) == [1, 1, 1]
    assert rows_in(_pieces(3, 0), 3) == [3], "no values at all is not a division by zero"


def test_an_empty_batch_is_no_statement():
    assert _pieces(0, 11) == []
