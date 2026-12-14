"""MCP tools served locally: graph-timeout recovery, knowledge-base search and web search."""

from dia.agent.mcp.tools import graph, knowledge_base, web_search


def register_all_tools(mcp_server) -> None:
    """Register the graph-timeout, knowledge-base, and web-search tool modules."""
    graph.register(mcp_server)
    knowledge_base.register(mcp_server)
    web_search.register(mcp_server)
