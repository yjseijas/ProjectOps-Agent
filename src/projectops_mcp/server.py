"""Independently runnable MCP server for ProjectOps action tools."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from typing import Any

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool

from projectops_mcp.schemas import ACTION_TOOL_SCHEMAS
from projectops_mcp.tools import (
    assign_work_item,
    create_work_item,
    update_work_item_status,
)


def create_server() -> Server[Any, Any]:
    """Create an MCP server exposing the catalogued action tools."""
    server: Server[Any, Any] = Server("ProjectOps Actions")
    action_handlers: dict[str, Callable[[Mapping[str, object]], Awaitable[dict[str, object]]]] = {
        "assign_work_item": assign_work_item,
        "update_work_item_status": update_work_item_status,
        "create_work_item": create_work_item,
    }

    if set(action_handlers) != set(ACTION_TOOL_SCHEMAS):
        raise RuntimeError("MCP action handlers and schemas must define the same tools.")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name=name,
                description=metadata["description"],
                inputSchema=deepcopy(metadata["input_schema"]),
            )
            for name, metadata in ACTION_TOOL_SCHEMAS.items()
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
        handler = action_handlers.get(name)
        if handler is None:
            raise ValueError(f"Unknown ProjectOps action tool: {name}")
        return await handler(arguments)

    return server


async def _run_server(server: Server[Any, Any]) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    """Run the action server over stdio."""
    asyncio.run(_run_server(create_server()))


if __name__ == "__main__":
    main()
