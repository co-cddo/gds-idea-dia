"""Tests for dia.agent.agents — make_model() and the default agent factory.

make_model() is pure branching logic (which Bedrock models need adaptive vs.
manual thinking config) with no AWS/Strands side effects at construction time.

make_default_agent() is tested only for plumbing: that it calls the shared
make_agent() helper with a non-empty prompt string, built without raising, for
both a given department and no department (None/omitted -> cross-government
prompt). make_agent()'s internals (real MCPClient/Strands Agent construction)
are deliberately not tested here — that needs a running MCP server / AWS.

The other per-persona factories (make_dbr_agent, make_gats_query_agent, etc.)
were removed from dia.agent.agents as part of the migration to Strands
AgentSkills (see docs/agent-refactor.md) — only the default persona is wired
up as a plain factory function today.
"""

from unittest.mock import patch

from dia.agent.agents import make_agent, make_default_agent, make_model
from dia.agent.gateway import gateway_transport


def test_manual_thinking_model_gets_enabled_type_and_budget_tokens():
    model = make_model(model_id="eu.anthropic.claude-sonnet-4-6", thinking_budget_tokens=4096)
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"] == {"type": "enabled", "budget_tokens": 4096}


def test_manual_thinking_model_includes_temperature():
    model = make_model(model_id="eu.anthropic.claude-sonnet-4-6", temperature=0.5)
    config = model.get_config()

    assert config["additional_request_fields"]["temperature"] == 0.5


def test_adaptive_thinking_model_gets_adaptive_type_and_effort():
    model = make_model(model_id="global.anthropic.claude-sonnet-5", effort="high")
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"]["type"] == "adaptive"
    assert config["additional_request_fields"]["output_config"] == {"effort": "high"}


def test_adaptive_thinking_model_omits_temperature():
    model = make_model(model_id="global.anthropic.claude-sonnet-5")
    config = model.get_config()

    assert "temperature" not in config["additional_request_fields"]


def test_adaptive_thinking_model_sets_display():
    model = make_model(model_id="global.anthropic.claude-sonnet-5", thinking_display="summarized")
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"]["display"] == "summarized"


def test_claude_opus_5_is_treated_as_adaptive():
    model = make_model(model_id="global.anthropic.claude-opus-5")
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"]["type"] == "adaptive"


def test_claude_opus_4_7_is_treated_as_adaptive():
    model = make_model(model_id="eu.anthropic.claude-opus-4-7")
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"]["type"] == "adaptive"


def test_regional_prefix_does_not_prevent_adaptive_detection():
    """Matching is on the model-name portion, so a regional/inference-profile
    prefix (e.g. 'eu.anthropic.') shouldn't stop adaptive models being detected."""
    model = make_model(model_id="eu.anthropic.claude-sonnet-5-20250101-v1:0")
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"]["type"] == "adaptive"


def test_older_claude_4_x_model_is_not_treated_as_adaptive():
    model = make_model(model_id="anthropic.claude-sonnet-4-5-20250929-v1:0")
    config = model.get_config()

    assert config["additional_request_fields"]["thinking"]["type"] == "enabled"


def test_max_tokens_passed_through():
    model = make_model(model_id="eu.anthropic.claude-sonnet-4-6", max_tokens=5000)
    config = model.get_config()

    assert config["max_tokens"] == 5000


def test_uses_settings_model_id_by_default():
    from dia.agent.config import settings

    model = make_model()
    config = model.get_config()

    assert config["model_id"] == settings.model_id


# --- make_default_agent() (plumbing only) ---


def test_default_agent_calls_make_agent_with_nonempty_prompt():
    with patch("dia.agent.agents.make_agent") as mock_make_agent:
        make_default_agent("Home Office")

        mock_make_agent.assert_called_once()
        prompt = mock_make_agent.call_args[0][0]
        assert isinstance(prompt, str)
        assert prompt != ""


def test_default_agent_handles_missing_department():
    with patch("dia.agent.agents.make_agent") as mock_make_agent:
        make_default_agent()

        mock_make_agent.assert_called_once()
        prompt = mock_make_agent.call_args[0][0]
        assert isinstance(prompt, str)
        assert prompt != ""
        assert "None" not in prompt


def test_default_agent_handles_none_department():
    with patch("dia.agent.agents.make_agent") as mock_make_agent:
        make_default_agent(None)

        mock_make_agent.assert_called_once()
        prompt = mock_make_agent.call_args[0][0]
        assert isinstance(prompt, str)
        assert prompt != ""
        assert "None" not in prompt


# --- make_agent() (which tool sources the agent gets) ---


def test_agent_gets_both_the_local_and_the_gateway_tools():
    local, gateway = object(), object()
    with patch("dia.agent.agents.Agent") as mock_agent:
        make_agent("a prompt", model=object(), mcp_client=local, gateway_client=gateway, callback_handler=object())

        assert mock_agent.call_args.kwargs["tools"] == [local, gateway]


def test_gateway_client_defaults_to_one_that_uses_the_signed_gateway_transport():
    with (
        patch("dia.agent.agents.Agent"),
        patch("dia.agent.agents.MCPClient") as mock_client,
    ):
        make_agent("a prompt", model=object(), mcp_client=object(), callback_handler=object())

        mock_client.assert_called_once_with(gateway_transport)


def test_a_given_gateway_client_is_used_instead_of_building_one():
    with (
        patch("dia.agent.agents.Agent"),
        patch("dia.agent.agents._make_gateway_mcp_client") as mock_make,
    ):
        make_agent("a prompt", model=object(), mcp_client=object(), gateway_client=object(), callback_handler=object())

        mock_make.assert_not_called()
