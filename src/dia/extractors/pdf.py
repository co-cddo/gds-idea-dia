"""PDF text extraction using pdfplumber."""

import logging
from io import BytesIO

import pdfplumber
from pdfplumber.page import Page

from dia.extractors.tables import looks_like_table, tidy, to_markdown

logger = logging.getLogger(__name__)

_Box = tuple[float, float, float, float]
_Part = tuple[str, bool]  # a piece of the page, and whether it is a table


class PdfExtractor:
    """Extracts text and tables from PDF documents, in reading order."""

    def extract(self, content: bytes) -> str:
        """Extract text and tables from PDF bytes.

        Each page's text is written top to bottom, with each table as a markdown pipe table where it
        sits on the page. The text inside a table is written once, as the table. A grid that does not
        look like a table (see `looks_like_table`) is left as ordinary text. A table is separated from
        the text and from any other table around it by a blank line.
        """
        parts: list[_Part] = []
        try:
            with pdfplumber.open(BytesIO(content)) as pdf:
                for page in pdf.pages:
                    parts.extend(self._page_parts(page))
        except Exception:
            # The stage already logs a warning with the error for each failed document, so this is
            # debug only, to avoid printing the traceback twice.
            logger.debug("PDF extraction failed", exc_info=True)
            raise
        return self._join(parts).strip()

    @staticmethod
    def _join(parts: list[_Part]) -> str:
        """Put the parts one per line, with a blank line on each side of a table."""
        joined: list[str] = []
        after_table = False
        for text, is_table in parts:
            if joined:
                joined.append("\n\n" if is_table or after_table else "\n")
            joined.append(text)
            after_table = is_table
        return "".join(joined)

    def _page_parts(self, page: Page) -> list[_Part]:
        """The page's text and tables from the top down, without the empty ones."""
        tables = self._tables(page)
        if not tables:
            return [(text, False)] if (text := page.extract_text()) else []

        boxes = [box for box, _ in tables]
        # The page is cut at the top of each table, so N tables make N + 1 pieces of text.
        edges = [float("-inf"), *(box[1] for box in boxes), float("inf")]
        parts: list[_Part] = []
        for index, (top, bottom) in enumerate(zip(edges, edges[1:])):
            parts.append((self._text_between(page, boxes, top, bottom), False))
            if index < len(tables):
                parts.append((tables[index][1], True))
        return [part for part in parts if part[0]]

    def _tables(self, page: Page) -> list[tuple[_Box, str]]:
        """The tables worth keeping on a page, top first, each with its box and its markdown."""
        found = []
        for table in page.find_tables():
            rows = tidy(table.extract())
            if looks_like_table(rows):
                found.append((table.bbox, to_markdown(rows)))
        return sorted(found, key=lambda item: item[0][1])

    def _text_between(self, page: Page, boxes: list[_Box], top: float, bottom: float) -> str:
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
