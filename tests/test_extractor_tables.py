"""Tests for dia.extractors.tables: cleaning a table's cells and deciding whether a grid is a table."""

import pytest

from dia.extractors.tables import clean_cell, looks_like_table, tidy, to_markdown


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("  Alpha  ", "Alpha"),
        ("two\nlines", "two lines"),
        ("tabs\t\tand   spaces", "tabs and spaces"),
        ("a | b", "a \\| b"),
        (None, ""),
        ("", ""),
        (12, "12"),
    ],
)
def test_clean_cell(value, expected):
    assert clean_cell(value) == expected


def test_tidy_drops_empty_rows_and_empty_columns():
    rows = [["a", None, "b"], [None, None, None], ["c", "", "d"]]

    assert tidy(rows) == [["a", "b"], ["c", "d"]]


def test_tidy_pads_short_rows():
    assert tidy([["a", "b", "c"], ["d"]]) == [["a", "b", "c"], ["d", "", ""]]


def test_tidy_of_a_table_with_no_text_is_empty():
    assert tidy([[None, ""], ["  ", None]]) == []
    assert tidy([]) == []


def test_to_markdown_writes_one_pipe_line_per_row():
    assert to_markdown([["Name", "Value"], ["Alpha", "100"]]) == "| Name | Value |\n| Alpha | 100 |"


def test_to_markdown_keeps_empty_cells_in_a_row():
    assert to_markdown([["a", "", "c"]]) == "| a |  | c |"


# --- looks_like_table ---


def test_a_two_by_two_table_with_all_cells_filled_is_a_table():
    assert looks_like_table([["Name", "Value"], ["Alpha", "100"]])


def test_one_row_or_one_column_is_not_a_table():
    assert not looks_like_table([["a", "b", "c"]])
    assert not looks_like_table([["a"], ["b"], ["c"]])
    assert not looks_like_table([])


def test_a_grid_that_is_mostly_empty_is_not_a_table():
    rows = [["a", "", "", ""], ["", "", "", ""], ["", "", "b", ""], ["", "", "", ""]]
    # tidy removes the empty rows and columns first, so this is what the extractors check
    assert not looks_like_table(rows)


def test_a_quarter_of_the_cells_filled_is_enough_and_a_little_less_is_not():
    quarter = [["a", "", "", ""], ["", "b", "", ""], ["", "", "c", ""], ["", "", "", "d"]]
    assert sum(bool(c) for row in quarter for c in row) / 16 == 0.25
    assert looks_like_table(quarter)
    less = [["a", "", "", ""], ["", "b", "", ""], ["", "", "", ""], ["", "", "", "d"]]
    assert not looks_like_table(less)
