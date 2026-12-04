"""PDF text extraction using pdfplumber."""

import logging
from io import BytesIO
from typing import Any

import pdfplumber

from dia.extractors.tables import looks_like_table, tidy, to_markdown

logger = logging.getLogger(__name__)


class PdfExtractor:
    """Extracts text and tables from PDF documents, in reading order."""

    def extract(self, content: bytes) -> str:
        """Extract text and tables from PDF bytes.

        Each page's text is written top to bottom, with each table as a markdown pipe table where it
        sits on the page. The text inside a table is written once, as the table. A grid that does not
        look like a table (see `looks_like_table`) is left as ordinary text.
        """
        parts: list[str] = []
        try:
            with pdfplumber.open(BytesIO(content)) as pdf:
                for page in pdf.pages:
                    parts.extend(self._page_parts(page))
        except Exception:
            # The stage already logs a warning with the error for each failed document, so this is
            # debug only, to avoid printing the traceback twice.
            logger.debug("PDF extraction failed", exc_info=True)
            raise
        return "\n".join(parts).strip()

    def _page_parts(self, page: Any) -> list[str]:
        """The page's text and tables, from the top of the page to the bottom."""
        tables = self._tables(page)
        if not tables:
            return [text] if (text := page.extract_text()) else []

        parts: list[str] = []
        above = float("-inf")
        for index, (box, markdown) in enumerate(tables):
            parts.append(self._text_between(page, [box for box, _ in tables], above, box[1]))
            parts.append(markdown)
            above = box[1]
            if index == len(tables) - 1:
                parts.append(self._text_between(page, [box for box, _ in tables], above, float("inf")))
        return [part for part in parts if part]

    def _tables(self, page: Any) -> list[tuple[tuple[float, float, float, float], str]]:
        """The tables worth keeping on a page, top first, each with its box and its markdown."""
        found = []
        for table in page.find_tables():
            rows = tidy(table.extract())
            if looks_like_table(rows):
                found.append((table.bbox, to_markdown(rows)))
        return sorted(found, key=lambda item: item[0][1])

    def _text_between(
        self, page: Any, boxes: list[tuple[float, float, float, float]], top: float, bottom: float
    ) -> str:
        """The text outside every table whose middle is below `top` and above `bottom`.

        Text beside a table, at the same height, comes after it.
        """

        def wanted(obj: dict) -> bool:
            if obj.get("object_type") != "char":
                return True
            x, y = (obj["x0"] + obj["x1"]) / 2, (obj["top"] + obj["bottom"]) / 2
            in_table = any(left <= x <= right and above <= y <= below for left, above, right, below in boxes)
            return not in_table and top <= y < bottom

        return (page.filter(wanted).extract_text() or "").strip()
