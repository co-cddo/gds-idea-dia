"""Tests for dia.sources.sidecar: the metadata file written next to every document."""

import datetime as dt
import json

import pytest

from dia.document_types import DocumentType
from dia.sources.definitions import SOURCES
from dia.sources.sidecar import (
    MAX_SIDECAR_BYTES,
    Sidecar,
    SidecarError,
    check,
    from_json,
    is_document_key,
    is_sidecar_key,
    label_metadata,
    parse_date,
    sidecar_key,
    to_json,
)


def _attributes(text: str) -> dict:
    return json.loads(text)["metadataAttributes"]


# --- sidecar_key ---


def test_sidecar_key_goes_next_to_the_document():
    assert sidecar_key("files/case-123.pdf") == "files/case-123.pdf.metadata.json"


def test_sidecar_key_keeps_spaces_and_nested_folders():
    key = "readouts/20260901 Letter to HMRC - Digital Business Review 010926.pdf"
    assert sidecar_key(key) == key + ".metadata.json"


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("files/case-123.pdf.metadata.json", True),
        ("case-123.metadata.json", True),
        ("files/case-123.pdf", False),
        ("files/metadata.json.pdf", False),
        ("", False),
    ],
)
def test_is_sidecar_key(key, expected):
    assert is_sidecar_key(key) is expected


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("files/a.pdf", True),
        ("files/a.PPTX", True),
        ("files/a.pdf.metadata.json", False),
        ("files/notes.json", False),
        ("files/NOTES.JSON", False),
    ],
)
def test_is_document_key(key, expected):
    assert is_document_key(key) is expected


def test_sidecar_key_rejects_an_empty_key():
    with pytest.raises(SidecarError):
        sidecar_key("")


def test_sidecar_key_rejects_a_sidecar_key():
    with pytest.raises(SidecarError, match="already a sidecar"):
        sidecar_key("files/case-123.pdf.metadata.json")


# --- Sidecar ---


def test_only_document_type_is_required():
    sidecar = Sidecar(document_type=DocumentType.BUSINESS_CASE)
    assert sidecar.department_name is None


def test_document_type_is_required():
    with pytest.raises(ValueError):
        Sidecar()  # type: ignore[call-arg]


def test_unknown_field_is_rejected():
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.BUSINESS_CASE, departmnet_name="DfE")  # type: ignore[call-arg]


def test_date_is_a_real_date():
    sidecar = Sidecar(document_type=DocumentType.BUSINESS_CASE, date=dt.date(2025, 3, 1))
    assert sidecar.date == dt.date(2025, 3, 1)


def test_date_can_be_given_as_a_yyyymmdd_number():
    assert Sidecar(document_type=DocumentType.BUSINESS_CASE, date=20250301).date == dt.date(2025, 3, 1)


@pytest.mark.parametrize("value", ["2025-03-01", "20250301", 2025, 202506, 20251301, 20250230, True])
def test_date_rejects_text_short_numbers_and_impossible_dates(value):
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.BUSINESS_CASE, date=value)  # type: ignore[arg-type]


def test_date_accepts_the_earliest_year_it_can_write():
    assert Sidecar(document_type=DocumentType.BUSINESS_CASE, date=dt.date(1000, 1, 1)).date == dt.date(1000, 1, 1)


def test_date_rejects_a_year_below_1000():
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.BUSINESS_CASE, date=dt.date(999, 12, 31))


@pytest.mark.parametrize("field", ["department_name", "alb", "report_type", "spend_id", "project_name"])
def test_text_fields_reject_an_empty_string(field):
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.BUSINESS_CASE, **{field: ""})


# --- parse_date ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2025", dt.date(2025, 1, 1)),
        ("202606", dt.date(2026, 6, 1)),
        ("2026-06", dt.date(2026, 6, 1)),
        ("20260901", dt.date(2026, 9, 1)),
        ("2026-09-01", dt.date(2026, 9, 1)),
        (" 2025 ", dt.date(2025, 1, 1)),
    ],
)
def test_parse_date_fills_in_the_first_of_what_is_missing(text, expected):
    assert parse_date(text) == expected


@pytest.mark.parametrize(
    "text", ["", "25", "20251", "2025-1", "202613", "20250230", "June 2025", "2025-03-01-01", "2026-0601", "202606-01"]
)
def test_parse_date_rejects_other_text_and_impossible_dates(text):
    with pytest.raises(SidecarError):
        parse_date(text)


@pytest.mark.parametrize("text", ["0001-01-01", "00010101", "0999-12-31", "0999", "0500-06"])
def test_parse_date_rejects_dates_before_the_year_1000(text):
    with pytest.raises(SidecarError, match="before the year 1000"):
        parse_date(text)


def test_parse_date_accepts_the_year_1000():
    assert parse_date("1000-01-01") == dt.date(1000, 1, 1)


def test_there_is_no_year_field():
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.BUSINESS_CASE, year=2025)  # type: ignore[call-arg]


def test_there_is_no_assurance_date_field():
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.BUSINESS_CASE, assurance_date="2025-03-01")  # type: ignore[call-arg]


def test_is_latest_must_be_a_real_boolean():
    with pytest.raises(ValueError):
        Sidecar(document_type=DocumentType.DBR_READOUT, is_latest="true")  # type: ignore[arg-type]


# --- to_json / from_json ---


def test_to_json_uses_bedrocks_wrapper_and_leaves_out_unset_fields():
    text = to_json(Sidecar(document_type=DocumentType.BUSINESS_CASE, department_name="DfE"))
    assert json.loads(text) == {"metadataAttributes": {"document_type": "business_case", "department_name": "DfE"}}


def test_to_json_writes_the_date_as_a_yyyymmdd_number_and_booleans_as_booleans():
    sidecar = Sidecar(document_type=DocumentType.DBR_READOUT, date=dt.date(2026, 9, 1), is_latest=True)
    attributes = _attributes(to_json(sidecar))
    assert attributes["date"] == 20260901
    assert attributes["is_latest"] is True


def test_round_trip_gives_the_same_sidecar():
    sidecar = Sidecar(
        document_type=DocumentType.BUSINESS_CASE,
        department_name="Department for Education",
        alb="Ofqual",
        date=dt.date(2025, 3, 1),
        spend_id="COSC-03416",
        project_name="School Data Platform",
    )
    assert from_json(to_json(sidecar)) == sidecar


def test_false_is_written_not_dropped():
    sidecar = Sidecar(document_type=DocumentType.DBR_READOUT, is_latest=False)
    assert _attributes(to_json(sidecar))["is_latest"] is False


def _bytes_with_project_name(project_name: str) -> int:
    return len(to_json(Sidecar(document_type=DocumentType.BUSINESS_CASE, project_name=project_name)).encode("utf-8"))


def test_to_json_accepts_a_sidecar_of_exactly_the_size_limit():
    padding = MAX_SIDECAR_BYTES - _bytes_with_project_name("x") + 1
    assert _bytes_with_project_name("x" * padding) == MAX_SIDECAR_BYTES


def test_to_json_rejects_a_sidecar_over_the_size_limit():
    padding = MAX_SIDECAR_BYTES - _bytes_with_project_name("x") + 1
    with pytest.raises(SidecarError, match="byte limit"):
        to_json(Sidecar(document_type=DocumentType.BUSINESS_CASE, project_name="x" * (padding + 1)))


def test_to_json_counts_the_bytes_written_not_the_characters():
    # Accented letters are written as 6-byte escapes (`\u00e9`), so few characters can be over the limit.
    characters = MAX_SIDECAR_BYTES // 6
    with pytest.raises(SidecarError, match="byte limit"):
        to_json(Sidecar(document_type=DocumentType.BUSINESS_CASE, project_name="é" * characters))


def test_from_json_rejects_text_that_is_not_json():
    with pytest.raises(SidecarError, match="not valid JSON"):
        from_json("{nope")


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        "{}",
        '{"metadataAttributes": []}',
        '{"document_type": "business_case"}',
        '{"metadataAttributes": {"document_type": "business_case"}, "other": 1}',
    ],
)
def test_from_json_rejects_the_wrong_shape(text):
    with pytest.raises(SidecarError, match="metadataAttributes"):
        from_json(text)


def test_from_json_rejects_an_unknown_key():
    text = json.dumps({"metadataAttributes": {"document_type": "business_case", "colour": "red"}})
    with pytest.raises(SidecarError, match="invalid metadata"):
        from_json(text)


def test_from_json_reads_a_yyyymmdd_number_as_a_date():
    text = json.dumps({"metadataAttributes": {"document_type": "business_case", "date": 20250301}})
    assert from_json(text).date == dt.date(2025, 3, 1)


def test_from_json_rejects_a_date_written_as_text():
    text = json.dumps({"metadataAttributes": {"document_type": "business_case", "date": "2025-03-01"}})
    with pytest.raises(SidecarError, match="invalid metadata"):
        from_json(text)


def test_from_json_rejects_a_year_only_number():
    text = json.dumps({"metadataAttributes": {"document_type": "business_case", "date": 2025}})
    with pytest.raises(SidecarError, match="invalid metadata"):
        from_json(text)


def test_from_json_rejects_an_unknown_document_type():
    text = json.dumps({"metadataAttributes": {"document_type": "sr_bid"}})
    with pytest.raises(SidecarError, match="invalid metadata"):
        from_json(text)


def test_from_json_rejects_a_missing_document_type():
    text = json.dumps({"metadataAttributes": {"date": 20250101}})
    with pytest.raises(SidecarError, match="invalid metadata"):
        from_json(text)


# --- label_metadata ---


def test_label_metadata_leaves_out_fields_that_are_not_set_and_writes_the_date_as_text():
    sidecar = Sidecar(document_type="business_case", date=parse_date("2025"), alb="Some ALB")

    assert label_metadata(sidecar) == {"document_type": "business_case", "alb": "Some ALB", "date": "2025-01-01"}
    assert label_metadata(Sidecar(document_type="business_case")) == {"document_type": "business_case"}


# --- check ---


def test_check_accepts_a_sidecar_that_fits_its_source():
    sidecar = Sidecar(
        document_type=DocumentType.BUSINESS_CASE,
        department_name="DfE",
        spend_id="COSC-03416",
        date=dt.date(2025, 3, 1),
    )
    check(sidecar, SOURCES["gats_business_cases"])


def test_check_rejects_another_sources_document_type():
    sidecar = Sidecar(document_type=DocumentType.SR_BIDS_2025)
    with pytest.raises(SidecarError, match="document_type"):
        check(sidecar, SOURCES["gats_business_cases"])


def test_check_rejects_a_key_the_source_does_not_declare():
    sidecar = Sidecar(document_type=DocumentType.BUSINESS_CASE, is_latest=True)
    with pytest.raises(SidecarError, match="is_latest"):
        check(sidecar, SOURCES["gats_business_cases"])


def test_check_lists_every_key_that_is_not_allowed():
    sidecar = Sidecar(document_type=DocumentType.NAO_REPORT, spend_id="X", is_latest=True)
    with pytest.raises(SidecarError, match="is_latest, spend_id"):
        check(sidecar, SOURCES["nao_reports"])


def test_check_allows_a_source_s_own_extra_keys():
    sidecar = Sidecar(document_type=DocumentType.DBR_READOUT, date=dt.date(2026, 9, 1), is_latest=True)
    check(sidecar, SOURCES["dbr_readouts_letter"])


@pytest.mark.parametrize("name", SOURCES)
def test_every_source_accepts_a_date(name):
    source = SOURCES[name]
    check(Sidecar(document_type=source.document_type, date=dt.date(2026, 9, 1)), source)


# --- the model and the declarations agree ---


def test_every_declared_key_is_a_sidecar_field():
    declared = {key for source in SOURCES.values() for key in source.metadata_keys}
    assert declared <= set(Sidecar.model_fields)


def test_every_sidecar_field_is_declared_by_some_source():
    declared = {key for source in SOURCES.values() for key in source.metadata_keys}
    # document_type is always set from the source, so it is in the common keys too.
    assert set(Sidecar.model_fields) <= declared


@pytest.mark.parametrize("name", SOURCES)
def test_a_sidecar_with_every_allowed_key_passes_check(name):
    source = SOURCES[name]
    values = {
        "document_type": source.document_type,
        "date": dt.date(2026, 9, 1),
        "is_latest": True,
    }
    allowed = {key: values.get(key, "x") for key in source.metadata_keys}
    check(Sidecar(**allowed), source)
