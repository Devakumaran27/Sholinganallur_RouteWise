"""
Module: app.mcp.adapter
Purpose: Client adapter connecting LangChain Runnable pipelines and routers
         to the official Model Context Protocol (MCP) server.
         Encapsulates MCP tool invocation, parses TextContent JSON results,
         and provides an ainvoke() interface matching LangChain expectations.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from mcp.server.mcpserver import MCPServer

from app.mcp.server import get_mcp_server

logger = logging.getLogger("uvicorn.error")


class MCPToolAdapter:
    """
    Adapter wrapping an individual tool registered on an MCPServer
    into a LangChain-compatible interface supporting `ainvoke()`.
    """

    def __init__(
        self,
        server: MCPServer,
        tool_name: str,
        description: str = "",
    ):
        self.server = server
        self.name = tool_name
        self.description = description

    async def ainvoke(self, input_args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Asynchronously invoke the MCP tool through the official SDK interface.
        Parses structured TextContent JSON responses from the server.
        """
        args = input_args or {}
        try:
            call_result = await self.server.call_tool(self.name, args)

            # Check if MCP marked the call as error
            if call_result.is_error:
                error_msg = "MCP tool execution failed."
                if call_result.content and hasattr(call_result.content[0], "text"):
                    error_msg = call_result.content[0].text
                return {
                    "status": "error",
                    "message": error_msg,
                }

            # Parse content from response
            if call_result.content and len(call_result.content) > 0:
                first_content = call_result.content[0]
                if hasattr(first_content, "text"):
                    text_data = first_content.text
                    try:
                        return json.loads(text_data)
                    except json.JSONDecodeError:
                        return {
                            "status": "success",
                            "raw_text": text_data,
                        }

            return {"status": "success"}

        except Exception as exc:
            logger.error("[MCPToolAdapter:%s] Unexpected failure: %s", self.name, exc)
            return {
                "status": "error",
                "message": f"Adapter invocation failure for tool '{self.name}'.",
                "error": str(exc),
            }


def create_mcp_tool_registry(server: Optional[MCPServer] = None) -> Dict[str, MCPToolAdapter]:
    """
    Constructs a dictionary of MCPToolAdapters for all four Crowd Advisor tools
    registered on the MCPServer instance.
    Compatible with CrowdAdvisorRouter(tools=...).
    """
    active_server = server or get_mcp_server()
    tool_names = [
        "get_tamil_nadu_holidays",
        "get_event_details",
        "calculate_crowd_risk",
        "get_relevant_transit_information",
    ]

    registry: Dict[str, MCPToolAdapter] = {}
    for name in tool_names:
        registry[name] = MCPToolAdapter(server=active_server, tool_name=name)

    return registry
