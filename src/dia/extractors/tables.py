"""Turn a table's cells into a markdown pipe table, shared by the PDF and Word extractors."""

import re
from collections.abc import Iterable, Sequence
from typing import Any

# A PDF "table" is whatever pdfplumber finds a grid of lines or boxes in. A pasted screenshot's window frame
# is one, and it is mostly empty. A table needs at least this many rows and columns, and this share of its
# cells filled (after empty rows and columns are removed), to be kept as a table.
MIN_ROWS = 2
MIN_COLUMNS = 2
MIN_FILLED_SHARE = 0.25

_WHITESPACE = re.compile(r"\s+")


def clean_cell(value: Any) -> str:
    """The text of one cell on a single line, with a `|` escaped so it cannot end the cell."""
    return _WHITESPACE.sub(" ", str(value or "")).strip().replace("|", "\\|")


def tidy(rows: Iterable[Sequence[Any]]) -> list[list[str]]:
    """Clean every cell, then drop the rows and the columns that are empty.

    Args:
        rows: The table's rows. They may have different lengths.

    Returns:
        A rectangular list of lists of text. Empty if the table has no text at all.
    """
    cleaned = [[clean_cell(cell) for cell in row] for row in rows]
    width = max((len(row) for row in cleaned), default=0)
    cleaned = [row + [""] * (width - len(row)) for row in cleaned if any(row)]
    keep = [column for column in range(width) if any(row[column] for row in cleaned)]
    return [[row[column] for column in keep] for row in cleaned]


def looks_like_table(rows: list[list[str]]) -> bool:
    """Whether tidied rows are a real table, not the frame of a screenshot or a decorative box.

    Args:
        rows: The result of `tidy`.
    """
    if len(rows) < MIN_ROWS or len(rows[0]) < MIN_COLUMNS:
        return False
    cells = [cell for row in rows for cell in row]
    return sum(1 for cell in cells if cell) / len(cells) >= MIN_FILLED_SHARE


def to_markdown(rows: list[list[str]]) -> str:
    """The rows as markdown pipe-table lines, one per row."""
    return "\n".join("| " + " | ".join(row) + " |" for row in rows)
