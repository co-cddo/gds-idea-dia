"""Factory for resolving the correct extractor by content type."""

from pathlib import PurePosixPath

from dia.extractors.docx import DocxExtractor
from dia.extractors.pdf import PdfExtractor
from dia.extractors.protocol import TextExtractor

PDF_CONTENT_TYPE = "application/pdf"
DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

_EXTRACTOR_MAP: dict[str, type] = {
    PDF_CONTENT_TYPE: PdfExtractor,
    DOCX_CONTENT_TYPE: DocxExtractor,
}
_CONTENT_TYPE_BY_EXTENSION = {
    ".pdf": PDF_CONTENT_TYPE,
    ".docx": DOCX_CONTENT_TYPE,
}
SUPPORTED_EXTENSIONS = frozenset(_CONTENT_TYPE_BY_EXTENSION)


def content_type_for(key: str) -> str | None:
    """Return the content type of a document from its key's extension, ignoring case.

    Args:
        key: An S3 key or file name, for example `files/HMRC case.PDF`.

    Returns:
        The content type to give `get_extractor`, or None if no extractor reads this type of file.
    """
    return _CONTENT_TYPE_BY_EXTENSION.get(PurePosixPath(key).suffix.lower())


def get_extractor(content_type: str) -> TextExtractor:
    """Return the appropriate extractor for a given content type.

    Raises:
        ValueError: If the content type is not supported.
    """
    extractor_cls = _EXTRACTOR_MAP.get(content_type)
    if extractor_cls is None:
        supported = ", ".join(sorted(_EXTRACTOR_MAP.keys()))
        raise ValueError(f"Unsupported content type: {content_type!r}. Supported: {supported}")
    return extractor_cls()
