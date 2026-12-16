"""Smoke + unit tests for dia.agent.prompts — system prompt templates and fragment helpers."""

from pathlib import Path

import dia.agent.prompts
from dia.agent.prompts.fragments.common_rules import hard_gates
from dia.agent.prompts.fragments.house_style import REPORT_HOUSE_STYLE
from dia.agent.prompts.fragments.tools_and_sources import department_matching_rules
from dia.agent.prompts.fragments.utils import block, bullet_list, clean, join_sections
from dia.agent.prompts.templates import (
    get_ai_transformation_system_prompt,
    get_ai_transformation_system_prompt_v2,
    get_dbr_system_prompt,
    get_default_system_prompt,
    get_gats_query_system_prompt,
    get_graph_cost_aware_system_prompt,
    get_pitch_deck_system_prompt,
    get_project_investigation_system_prompt,
    get_sovereign_stack_system_prompt_v3,
    get_supplier_ecosystem_system_prompt,
    get_supplier_lockin_system_prompt,
    get_targeted_question_system_prompt,
)
from dia.agent.prompts.templates.dbr import dbr_output_card

# --- template factories: smoke tests (importability + non-empty output) ---
#
# This exact category of test (import + call, assert non-empty) would have
# caught the broken `from prompts.X import ...` import bug found and fixed
# earlier — every prompts/templates/*.py and prompts/fragments/*.py file used
# the wrong absolute import path.

_NO_ARG_FACTORIES = [
    get_gats_query_system_prompt,
    get_graph_cost_aware_system_prompt,
    get_pitch_deck_system_prompt,
    get_project_investigation_system_prompt,
    get_sovereign_stack_system_prompt_v3,
    get_targeted_question_system_prompt,
]

_DEPARTMENT_ARG_FACTORIES = [
    get_ai_transformation_system_prompt,
    get_ai_transformation_system_prompt_v2,
    get_dbr_system_prompt,
]

_OPTIONAL_DEPARTMENT_ARG_FACTORIES = [
    get_default_system_prompt,
    get_supplier_ecosystem_system_prompt,
    get_supplier_lockin_system_prompt,
]


def test_all_no_arg_factories_return_non_empty_strings():
    for factory in _NO_ARG_FACTORIES:
        result = factory()
        assert isinstance(result, str)
        assert len(result) > 0


def test_all_department_arg_factories_return_non_empty_strings():
    for factory in _DEPARTMENT_ARG_FACTORIES:
        result = factory("Home Office")
        assert isinstance(result, str)
        assert len(result) > 0


def test_all_optional_department_arg_factories_work_without_args():
    for factory in _OPTIONAL_DEPARTMENT_ARG_FACTORIES:
        result = factory()
        assert isinstance(result, str)
        assert len(result) > 0


def test_default_system_prompt_embeds_department_name():
    result = get_default_system_prompt("DWP")
    assert "DWP" in result


def test_dbr_system_prompt_embeds_department_name():
    result = get_dbr_system_prompt("HMRC")
    assert "HMRC" in result


def test_default_system_prompt_defaults_to_cross_government_when_not_given():
    result = get_default_system_prompt()
    assert "across central government" in result
    assert "Target department: All departments (cross-government)" in result
    assert "briefing for Home Office" not in result
    assert "None" not in result
    assert 'mode="business_case_all"' in result
    assert 'mode="metadata_filtered_business_case_department"' not in result


def test_supplier_lockin_system_prompt_works_with_empty_department():
    result = get_supplier_lockin_system_prompt()
    assert isinstance(result, str)
    assert len(result) > 0


def test_default_system_prompt_contains_expected_structural_markers():
    """Sanity check that the prompt is actually assembled from its fragments,
    not just returning some placeholder string."""
    result = get_default_system_prompt("Home Office")
    assert "<system_prompt>" in result
    assert "</system_prompt>" in result
    assert "<house_style>" in result


# --- fragments/house_style.py ---


def test_report_house_style_is_non_empty_string():
    assert isinstance(REPORT_HOUSE_STYLE, str)
    assert len(REPORT_HOUSE_STYLE) > 0


def test_report_house_style_wrapped_in_named_tag():
    assert REPORT_HOUSE_STYLE.startswith("<house_style>")
    assert REPORT_HOUSE_STYLE.rstrip().endswith("</house_style>")


def test_report_house_style_covers_key_rules():
    for marker in ("Exhibit", "Key Uncertainties", "Big Questions", "UK English"):
        assert marker in REPORT_HOUSE_STYLE


# --- fragments/utils.py: pure string helpers ---


def test_clean_dedents_and_strips():
    text = """
        line one
        line two
    """
    assert clean(text) == "line one\nline two"


def test_block_wraps_in_named_tags():
    result = block("my_section", "some body text")
    assert result == "<my_section>\nsome body text\n</my_section>"


def test_block_dedents_body_content():
    result = block("section", "    indented text\n    more text")
    assert "<section>" in result
    assert "indented text" in result


def test_join_sections_joins_with_blank_lines():
    result = join_sections("first", "second", "third")
    assert result == "first\n\nsecond\n\nthird"


def test_join_sections_skips_none_and_empty_sections():
    result = join_sections("first", None, "", "   ", "second")
    assert result == "first\n\nsecond"


def test_bullet_list_formats_each_item_with_dash():
    result = bullet_list(["one", "two", "three"])
    assert result == "- one\n- two\n- three"


def test_bullet_list_handles_empty_iterable():
    assert bullet_list([]) == ""


# --- fragments/common_rules.py: hard_gates ---


def test_hard_gates_returns_empty_string_when_no_fields_set():
    assert hard_gates() == ""


def test_hard_gates_includes_min_words_rule():
    result = hard_gates(min_words=2000)
    assert "2,000 words" in result


def test_hard_gates_includes_min_graph_calls_rule():
    result = hard_gates(min_graph_calls=5)
    assert "Minimum 5 `default_` graph queries" in result


def test_hard_gates_includes_first_n_must_be_graph_rule():
    result = hard_gates(first_n_must_be_graph=4)
    assert "FIRST 4 tool calls MUST be" in result


def test_hard_gates_includes_min_web_calls_rule():
    result = hard_gates(min_web_calls=1)
    assert "Minimum 1 `web_search_gov` calls." in result


def test_hard_gates_includes_extra_rules():
    result = hard_gates(min_words=100, extra_rules=["Custom rule one.", "Custom rule two."])
    assert "Custom rule one." in result
    assert "Custom rule two." in result


def test_hard_gates_wraps_output_in_hard_gates_block():
    result = hard_gates(min_words=100)
    assert result.startswith("<hard_gates>")
    assert result.endswith("</hard_gates>")


# --- fragments/tools_and_sources.py: department_matching_rules ---


def test_department_matching_rules_mentions_home_office():
    result = department_matching_rules()
    assert "Home Office" in result


def test_department_matching_rules_never_uses_exact_equality():
    result = department_matching_rules()
    assert "Never use exact equality" in result


# --- fragments/output_specs.py: dbr_output_card ---


def test_dbr_output_card_embeds_uppercased_department_name():
    result = dbr_output_card("Home Office")
    assert "HOME OFFICE" in result


def test_dbr_output_card_default_department():
    result = dbr_output_card()
    assert "HOME OFFICE" in result


# --- Athena tools: the default prompt and the DBR skill name the gateway's tools ---

_REMOVED_ATHENA_NAMES = [
    "list_athena_tables",
    "get_table_schema",
    "execute_sql",
    "extracted_contracts",
    "spend_controls_data_export",
    "workforce_commision_26",
    "service_assessments_snapshot20251217",
]

_DBR_SKILL = Path(dia.agent.prompts.__file__).parent / "skills" / "dbr" / "SKILL.md"


def test_default_system_prompt_names_no_removed_athena_tool_or_table():
    """The default prompt must not mention the deleted local Athena tools or their tables."""
    prompt = get_default_system_prompt("Home Office")

    assert [name for name in _REMOVED_ATHENA_NAMES if name in prompt] == []


def test_default_system_prompt_names_the_gateway_sql_tools():
    """The default prompt tells the agent to use the gateway's read_sql and run_sql tools."""
    prompt = get_default_system_prompt("Home Office")

    assert "<dataset>___read_sql" in prompt
    assert "<dataset>___run_sql" in prompt


def test_default_system_prompt_lists_every_gateway_dataset():
    """Every dataset the gateway serves is named in the default prompt."""
    prompt = get_default_system_prompt()

    for dataset in [
        "gats-assurance",
        "contracts",
        "gmpp",
        "service-assessments",
        "workforce-commission",
        "digital-performance",
    ]:
        assert f"`{dataset}`" in prompt


def test_default_system_prompt_leaves_department_matching_to_the_dataset_notes():
    """Department-name rules come from each dataset's notes, not from a fixed LIKE table."""
    assert "DEPARTMENT NAME MATCHING" not in get_default_system_prompt("Home Office")


def test_default_system_prompt_limits_retries_of_a_failed_query():
    """A failing query is retried at most three times, then reported."""
    assert "at most 3 attempts" in get_default_system_prompt("Home Office")


def test_dbr_skill_names_no_removed_athena_tool_or_table():
    """The DBR skill must not mention the deleted local Athena tools or their tables."""
    text = _DBR_SKILL.read_text()

    assert [name for name in _REMOVED_ATHENA_NAMES if name in text] == []


def test_dbr_skill_reads_a_dataset_before_running_sql_on_it():
    """The skill names read_sql and run_sql, and read_sql comes first."""
    text = _DBR_SKILL.read_text()

    assert "___read_sql" in text
    assert "___run_sql" in text
    assert text.index("___read_sql") < text.index("___run_sql")


def test_dbr_skill_covers_all_14_service_standard_points():
    """The gateway's service assessments have 14 points, not the old 11."""
    text = _DBR_SKILL.read_text()

    assert "all 14 points" in text
    assert "points_notmet" not in text


def test_dbr_skill_counts_risk_levels_instead_of_averaging_them():
    """GATS risk is a category (High, Medium, Low, Unspecified), so it can only be counted."""
    text = _DBR_SKILL.read_text()

    assert "number of cases at each risk level" in text
    assert "average risk" not in text.lower()
    assert "GATS Risk Score" not in text


def test_dbr_skill_uses_the_combined_ipa_or_sro_gmpp_rating():
    """Each GMPP project has an IPA or an SRO rating, so using one column alone misses most."""
    text = _DBR_SKILL.read_text()

    assert "given by either the IPA or the" in text
    assert "IPA Rating" not in text


def test_dbr_skill_names_no_table_columns_from_the_old_tools():
    """Column names come from the gateway's notes, not from the skill."""
    text = _DBR_SKILL.read_text()

    assert [name for name in ["digital_spend_category", "points_notmet", "Project Name"] if name in text] == []


# --- Knowledge bases: the default prompt and the DBR skill name the gateway's retrieve tools ---

_RETRIEVE_TOOLS = [
    "gats-business-cases___retrieve",
    "sr25-bids___retrieve",
    "sr21-bids___retrieve",
    "nao-reports___retrieve",
    "efficiency-reports-26___retrieve",
]

# The DBR skill deliberately leaves out other-reports; only the default prompt offers it.
_DEFAULT_ONLY_RETRIEVE_TOOLS = ["other-reports___retrieve"]


def test_default_system_prompt_names_no_removed_kb_tool():
    """The default prompt must not mention the deleted local kb_search tools."""
    assert "kb_search" not in get_default_system_prompt("Home Office")


def test_default_system_prompt_names_every_gateway_retrieve_tool():
    """Every knowledge base on the gateway is named in the default prompt."""
    prompt = get_default_system_prompt("Home Office")

    assert [tool for tool in [*_RETRIEVE_TOOLS, *_DEFAULT_ONLY_RETRIEVE_TOOLS] if tool not in prompt] == []


def test_dbr_skill_names_no_removed_kb_tool():
    """The DBR skill must not mention the deleted local kb_search tools."""
    assert "kb_search" not in _DBR_SKILL.read_text()


def test_dbr_skill_names_the_retrieve_tools_for_its_knowledge_base_phase():
    """The DBR skill's knowledge base phase names the gateway's retrieve tools."""
    text = _DBR_SKILL.read_text()

    assert [tool for tool in _RETRIEVE_TOOLS if tool not in text] == []


def test_citation_rules_allow_a_source_type_for_every_knowledge_base():
    """Every knowledge base the agent can search has a source type for the reference table."""
    prompt = get_default_system_prompt("Home Office")

    for source_type in ["KB:gats", "KB:sr25", "KB:sr21", "KB:nao", "KB:efficiency", "KB:other"]:
        assert source_type in prompt


def test_source_diagnostics_counts_calls_to_every_knowledge_base():
    """The KB call breakdown names every knowledge base, so it adds up to the total."""
    prompt = get_default_system_prompt("Home Office")

    assert "efficiency: X, other: X" in prompt


def test_dbr_skill_deliberately_leaves_out_other_reports():
    """other-reports is offered by the default prompt only; the DBR skill does not use it."""
    assert "other-reports" not in _DBR_SKILL.read_text()
