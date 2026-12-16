"""End-to-end agent bootstrap: config -> stores -> MCP server -> agent -> answer."""

import logging
from contextlib import nullcontext

from dia.agent.config import settings
from dia.agent.gateway import MAX_TOOL_NAME_LENGTH
from dia.agent.models import AgentInput, AgentResponse, CheckStatus
from dia.agent.patches import apply_all
from dia.agent.steps import _connect_stores, _list_gateway_tools, _run_agent, _start_mcp_server
from dia.agent.tunnel import _is_port_open, ensure_tunnel_open
from dia.clients.neptune import register_tunnel_host

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def _check_gateway() -> CheckStatus:
    """OK if the AgentCore gateway answers a signed request and lists usable tools.

    FAILED if the request fails, the gateway lists no tools, or a tool name is longer than
    Bedrock accepts.
    """
    try:
        tools = _list_gateway_tools()
    except Exception as e:
        logger.error("gateway check failed: %s", e, exc_info=True)
        return CheckStatus.FAILED
    if not tools:
        logger.error("gateway check failed: the gateway lists no tools")
        return CheckStatus.FAILED
    too_long = [name for name in tools if len(name) > MAX_TOOL_NAME_LENGTH]
    if too_long:
        logger.error("gateway check failed: tool names over %d characters: %s", MAX_TOOL_NAME_LENGTH, too_long)
        return CheckStatus.FAILED
    return CheckStatus.OK


def check(*, tunnel: bool = True) -> dict[str, CheckStatus]:
    """Connectivity check of everything the agent needs. No LLM call.

    Runs the local stack (tunnel -> stores -> mcp_server, skipping later steps on failure),
    then the gateway. The gateway check is independent of the local stack: it always runs,
    and a failure in one never skips the other. The gateway is required, so a gateway failure
    makes the overall status FAILED.
    """
    result = _check_local_stack(tunnel=tunnel)
    result["gateway"] = _check_gateway()
    return result


def _check_local_stack(*, tunnel: bool) -> dict[str, CheckStatus]:
    """Check tunnel -> stores -> mcp_server, skipping later steps once one fails.

    The tunnel check is read-only - it verifies something is already
    listening on the configured tunnel port. It does not spawn or tear
    down a tunnel process (unlike ask(), which owns the tunnel's lifecycle
    for the duration of the call).
    """
    result: dict[str, CheckStatus] = {
        "tunnel": CheckStatus.SKIPPED,
        "stores": CheckStatus.SKIPPED,
        "mcp_server": CheckStatus.SKIPPED,
    }

    if tunnel:
        if _is_port_open(settings.tunnel_port, settings.tunnel_host):
            register_tunnel_host(settings.neptune_endpoint)
            result["tunnel"] = CheckStatus.OK
        else:
            logger.error("tunnel check failed: nothing listening on %s:%s", settings.tunnel_host, settings.tunnel_port)
            result["tunnel"] = CheckStatus.FAILED
            return result

    try:
        graph_store, vector_store = _connect_stores()
        result["stores"] = CheckStatus.OK
    except Exception as e:
        logger.error("stores check failed: %s", e)
        result["stores"] = CheckStatus.FAILED
        return result

    try:
        _start_mcp_server(graph_store, vector_store)
        result["mcp_server"] = CheckStatus.OK
    except Exception as e:
        logger.error("mcp_server check failed: %s", e)
        result["mcp_server"] = CheckStatus.FAILED

    return result


def ask(department: str | None, query: str, *, tunnel: bool = False) -> AgentResponse:
    """Run the agent end-to-end for a scoped query.

    Applies patches, connects to Neptune/AOSS, starts the MCP server,
    and calls the default agent. Auto-opens the Neptune
    SSH tunnel for the duration of the call.
    """
    agent_input = AgentInput(department=department, query=query)
    ctx = ensure_tunnel_open() if tunnel else nullcontext()
    with ctx:
        try:
            apply_all()
            logger.info("[1/5] Toolkit bugfix patches applied")
        except Exception as e:
            logger.error("failed applying patches: %s", e)
            raise
        try:
            graph_store, vector_store = _connect_stores()
            logger.info("[2/5] Connected to stores")
        except Exception as e:
            logger.error("failed connecting to stores: %s", e)
            raise

        try:
            _start_mcp_server(graph_store, vector_store)
            logger.info("[3/5] Started MCP server")
        except Exception as e:
            logger.error("failed starting MCP server: %s", e)
            raise

        try:
            output = _run_agent(agent_input.department, agent_input.query)
            logger.info("[4/5] Call dia agent")
        except Exception as e:
            logger.error("failed calling agent: %s", e)
            raise

        try:
            response = AgentResponse(department=agent_input.department, query=agent_input.query, output=str(output))
            logger.info("[5/5] Finito!")
        except Exception as e:
            logger.error("failed building response object: %s", e)
            raise
        return response
