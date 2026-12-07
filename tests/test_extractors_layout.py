"""Tests that the extractors write text and tables once each, in the order they appear on the page."""

from io import BytesIO

import docx
from docx.oxml.ns import qn

from dia.extractors import DocxExtractor, PdfExtractor

# --- a small PDF writer, so the tests control exactly where text and lines are ---


def _text(x: int, y: int, text: str) -> str:
    return f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET"


def _grid(x: int, top: int, widths: list[int], rows: int, height: int = 20) -> str:
    """Lines for a grid whose top left corner is at (x, top)."""
    right, bottom = x + sum(widths), top - rows * height
    horizontal = [f"{x} {top - r * height} m {right} {top - r * height} l S" for r in range(rows + 1)]
    edges = [x + sum(widths[:c]) for c in range(len(widths) + 1)]
    vertical = [f"{edge} {top} m {edge} {bottom} l S" for edge in edges]
    return "\n".join(horizontal + vertical)


def _cells(x: int, top: int, widths: list[int], rows: list[list[str]], height: int = 20) -> str:
    """Text for the cells of a grid made with `_grid`."""
    items = []
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            if value:
                items.append(_text(x + sum(widths[:c]) + 4, top - (r + 1) * height + 6, value))
    return "\n".join(items)


def _pdf(*pages: str) -> bytes:
    """A PDF with one page for each content stream."""
    objects: list[bytes] = [b"", b"", b""]  # catalog, page tree, font (filled in below)
    kids = []
    for content in pages:
        stream = content.encode()
        content_id = len(objects) + 2
        page = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>"
        )
        kids.append(f"{len(objects) + 1} 0 R")
        objects += [page.encode(), b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"]
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    objects[2] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, xref)
    return out


WIDTHS = [150, 150]
ROWS = [["Name", "Value"], ["Alpha", "100"], ["Beta", "200"]]


def _page_with_a_table(above: str, below: str) -> str:
    return "\n".join(
        [
            _text(72, 740, above),
            _grid(72, 700, WIDTHS, 3),
            _cells(72, 700, WIDTHS, ROWS),
            _text(72, 600, below),
        ]
    )


# --- PDF ---


def test_pdf_a_page_with_no_table_is_just_its_text():
    result = PdfExtractor().extract(_pdf(_text(72, 700, "Just a sentence")))

    assert result == "Just a sentence"


def test_pdf_a_table_comes_between_the_text_above_and_below_it():
    result = PdfExtractor().extract(_pdf(_page_with_a_table("Heading above", "Paragraph below")))

    assert result.index("Heading above") < result.index("| Name | Value |") < result.index("Paragraph below")
    assert "| Alpha | 100 |" in result
    assert "| Beta | 200 |" in result


def test_pdf_the_text_of_a_table_is_written_once():
    result = PdfExtractor().extract(_pdf(_page_with_a_table("Heading above", "Paragraph below")))

    assert result.count("Alpha") == 1
    assert result.count("Name") == 1
    assert result.count("Heading above") == 1
    assert result.count("Paragraph below") == 1


def test_pdf_two_tables_each_stay_where_they_are():
    first = [_grid(72, 700, WIDTHS, 2), _cells(72, 700, WIDTHS, [["One", "1"], ["Two", "2"]])]
    second = [_grid(72, 500, WIDTHS, 2), _cells(72, 500, WIDTHS, [["Three", "3"], ["Four", "4"]])]
    page = "\n".join([_text(72, 740, "Intro"), *first, _text(72, 600, "Middle"), *second, _text(72, 400, "End")])

    result = PdfExtractor().extract(_pdf(page))

    positions = [result.index(word) for word in ("Intro", "| One |", "Middle", "| Three |", "End")]
    assert positions == sorted(positions)


def test_pdf_a_table_has_a_blank_line_on_each_side():
    result = PdfExtractor().extract(_pdf(_page_with_a_table("Heading above", "Paragraph below")))

    assert "Heading above\n\n| Name | Value |" in result
    assert "| Beta | 200 |\n\nParagraph below" in result


def test_pdf_two_tables_with_no_text_between_them_are_two_blocks():
    first = [_grid(72, 700, WIDTHS, 2), _cells(72, 700, WIDTHS, [["One", "1"], ["Two", "2"]])]
    second = [_grid(72, 600, WIDTHS, 2), _cells(72, 600, WIDTHS, [["Three", "3"], ["Four", "4"]])]

    result = PdfExtractor().extract(_pdf("\n".join([*first, *second])))

    assert result == "| One | 1 |\n| Two | 2 |\n\n| Three | 3 |\n| Four | 4 |"


def test_pdf_a_page_of_only_a_table_is_just_the_table():
    page = "\n".join([_grid(72, 700, WIDTHS, 2), _cells(72, 700, WIDTHS, [["Name", "Value"], ["Alpha", "100"]])])

    assert PdfExtractor().extract(_pdf(page)) == "| Name | Value |\n| Alpha | 100 |"


def test_pdf_a_table_at_the_end_of_a_page_is_separated_from_the_next_pages_text():
    page = "\n".join([_grid(72, 700, WIDTHS, 2), _cells(72, 700, WIDTHS, [["Name", "Value"], ["Alpha", "100"]])])

    result = PdfExtractor().extract(_pdf(page, _text(72, 700, "Next page")))

    assert result.endswith("| Alpha | 100 |\n\nNext page")


def test_pdf_text_lines_are_still_one_per_line():
    page = "\n".join([_text(72, 700, "First line"), _text(72, 680, "Second line")])

    assert PdfExtractor().extract(_pdf(page)) == "First line\nSecond line"


def test_pdf_pages_come_one_after_another():
    result = PdfExtractor().extract(_pdf(_page_with_a_table("First page", "end one"), _text(72, 700, "Second page")))

    assert result.index("end one") < result.index("Second page")


def test_pdf_a_mostly_empty_grid_is_left_as_text_and_not_written_twice():
    grid = [_grid(72, 700, [100, 100, 100, 100], 5), _text(80, 674, "Search box")]

    result = PdfExtractor().extract(_pdf("\n".join(grid)))

    assert "|" not in result
    assert result.count("Search box") == 1


def test_pdf_a_table_cell_with_a_pipe_does_not_break_the_row():
    page = "\n".join([_grid(72, 700, WIDTHS, 2), _cells(72, 700, WIDTHS, [["a|b", "x"], ["c", "d"]])])

    result = PdfExtractor().extract(_pdf(page))

    assert "| a\\|b | x |" in result


# --- Word ---


def _docx(build) -> bytes:
    document = docx.Document()
    build(document)
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def test_docx_a_table_comes_between_the_paragraphs_around_it():
    def build(document):
        document.add_paragraph("Introduction")
        table = document.add_table(rows=2, cols=2)
        for r, row in enumerate([["Name", "Value"], ["Alpha", "100"]]):
            for c, value in enumerate(row):
                table.cell(r, c).text = value
        document.add_paragraph("Conclusion")

    result = DocxExtractor().extract(_docx(build))

    assert result.index("Introduction") < result.index("| Name | Value |") < result.index("Conclusion")
    assert "| Alpha | 100 |" in result


def test_docx_a_cell_merged_across_a_row_is_written_once():
    def build(document):
        table = document.add_table(rows=2, cols=3)
        merged = table.cell(0, 0).merge(table.cell(0, 2))
        merged.text = "Header"
        for c, value in enumerate(["a", "b", "c"]):
            table.cell(1, c).text = value

    result = DocxExtractor().extract(_docx(build))

    assert result.count("Header") == 1
    assert result.splitlines() == ["| Header |  |  |", "| a | b | c |"]


def test_docx_a_cell_merged_down_a_column_is_written_once():
    def build(document):
        table = document.add_table(rows=3, cols=2)
        table.cell(0, 0).merge(table.cell(2, 0)).text = "Group"
        for r, value in enumerate(["x", "y", "z"]):
            table.cell(r, 1).text = value

    result = DocxExtractor().extract(_docx(build))

    assert result.count("Group") == 1
    assert result.splitlines() == ["| Group | x |", "|  | y |", "|  | z |"]


def test_docx_two_cells_with_the_same_text_that_are_not_merged_are_both_kept():
    def build(document):
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Yes"
        table.cell(0, 1).text = "Yes"

    assert DocxExtractor().extract(_docx(build)) == "| Yes | Yes |"


def test_docx_a_row_python_docx_cannot_read_is_skipped_and_the_rest_is_kept():
    """A vertical merge marked "continue" in a table's first row has no cell above it to continue."""

    def build(document):
        table = document.add_table(rows=3, cols=2)
        for r in range(3):
            for c in range(2):
                table.cell(r, c).text = f"r{r}c{c}"
        first_cell = table._tbl.tr_lst[0].tc_lst[0]
        first_cell.get_or_add_tcPr().append(first_cell.tcPr.makeelement(qn("w:vMerge"), {qn("w:val"): "continue"}))

    result = DocxExtractor().extract(_docx(build))

    assert result.splitlines() == ["| r1c0 | r1c1 |", "| r2c0 | r2c1 |"]


def test_docx_empty_paragraphs_and_empty_tables_are_left_out():
    def build(document):
        document.add_paragraph("   ")
        document.add_table(rows=2, cols=2)
        document.add_paragraph("Only text")

    assert DocxExtractor().extract(_docx(build)) == "Only text"
