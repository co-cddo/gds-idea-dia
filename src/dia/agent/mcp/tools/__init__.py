"""MCP tools served locally: graph-timeout recovery and web search."""

from dia.agent.mcp.tools import graph, web_search


def register_all_tools(mcp_server) -> None:
    """Register the graph-timeout and web-search tool modules."""
    graph.register(mcp_server)
    web_search.register(mcp_server)
