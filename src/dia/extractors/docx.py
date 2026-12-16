"""DOCX text extraction using python-docx."""

import logging
from io import BytesIO
from typing import TYPE_CHECKING

import docx
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from dia.extractors.tables import tidy, to_markdown

if TYPE_CHECKING:
    from docx.table import _Cell

logger = logging.getLogger(__name__)


class DocxExtractor:
    """Extracts text and tables from DOCX documents, in the order they appear."""

    def extract(self, content: bytes) -> str:
        """Extract text and tables from DOCX bytes.

        Paragraphs and tables are written in document order, with each table as a markdown pipe table
        where it sits, so a table stays next to the text that introduces it.
        """
        document = docx.Document(BytesIO(content))
        parts: list[str] = []

        for element in document.element.body.iterchildren():
            if element.tag == qn("w:p"):
                text = Paragraph(element, document).text
                if text.strip():
                    parts.append(text)
            elif element.tag == qn("w:tbl"):
                markdown = to_markdown(tidy(self._rows(Table(element, document))))
                if markdown:
                    parts.append(markdown)

        return "\n".join(parts).strip()

    def _rows(self, table: Table) -> list[list[str]]:
        """The table's rows of cell text. A merged cell is written once, where it starts."""
        rows: list[list[str]] = []
        seen = set()
        for row in table.rows:
            try:
                cells = row.cells
            except Exception:
                logger.debug("Skipping malformed table row", exc_info=True)
                continue
            # python-docx gives a merged cell once for every grid position it covers.
            rows.append([self._text_of_first_occurrence(cell, seen) for cell in cells])
        return rows

    @staticmethod
    def _text_of_first_occurrence(cell: "_Cell", seen: set) -> str:
        """The cell's text, or nothing if this cell has already been written in this table.

        A merged cell is the same `<w:tc>` element at every position it covers. `_tc` is private in
        python-docx, but the only way to tell them apart: the merged-cell tests in
        `tests/test_extractors_layout.py` fail if an upgrade changes it.
        """
        if cell._tc in seen:
            return ""
        seen.add(cell._tc)
        return cell.text
