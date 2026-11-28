"""
Package: app.mcp
Purpose: Official Model Context Protocol (MCP) server and client adapters
         for RouteWise Crowd Advisor transit intelligence capabilities.
"""

from app.mcp.server import create_mcp_server, get_mcp_server
from app.mcp.adapter import MCPToolAdapter, create_mcp_tool_registry

__all__ = [
    "create_mcp_server",
    "get_mcp_server",
    "MCPToolAdapter",
    "create_mcp_tool_registry",
]
