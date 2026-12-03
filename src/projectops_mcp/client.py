"""MCP client abstraction and stdio implementation."""

import asyncio
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol, TypedDict

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


class MCPToolResult(TypedDict, total=False):
    """Transport-neutral representation of an MCP tool result."""

    content: list[object]
    structured_content: dict[str, object]
    is_error: bool


class MCPToolDefinition(TypedDict, total=False):
    """Transport-neutral MCP tool metadata used for initial discovery."""

    name: str
    description: str
    inputSchema: dict[str, object]
    input_schema: dict[str, object]


class MCPClient(Protocol):
    """Minimal client lifecycle and tool-call interface."""

    async def connect(self) -> None:
        """Establish a connection to an independently running MCP server."""
        ...

    async def call_tool(self, name: str, arguments: dict[str, object]) -> MCPToolResult:
        """Invoke a named server tool; this interface does not define business tools."""
        ...

    async def list_tools(self) -> list[MCPToolDefinition]:
        """Discover tools currently exposed by the MCP server."""
        ...

    async def close(self) -> None:
        """Release the client connection."""
        ...


class StdioMCPClient:
    """MCP stdio client that launches and communicates with the configured server."""

    def __init__(
        self,
        *,
        command: str | None,
        args: list[str] | None,
    ) -> None:
        if not isinstance(command, str) or not command.strip():
            raise ValueError(
                "MCP_SERVER_COMMAND must identify the server executable for MCP stdio."
            )
        if isinstance(args, list):
            if not all(isinstance(arg, str) for arg in args):
                raise ValueError("MCP server arguments must all be strings.")
            server_args = args
        elif args is None:
            server_args = []
        else:
            raise ValueError("MCP server arguments must be a list of strings.")
        self._parameters = StdioServerParameters(
            command=command.strip(),
            args=server_args,
        )
        self._transport_context: AbstractAsyncContextManager[tuple[Any, Any]] | None = None
        self._session_context: AbstractAsyncContextManager[ClientSession] | None = None
        self._session: ClientSession | None = None
        self._closed = False

    async def connect(self) -> None:
        if self._closed:
            raise RuntimeError("The MCP client has been closed.")
        if self._session is not None:
            return

        transport_entered = False
        session_entered = False
        original_error: BaseException | None = None
        self._transport_context = stdio_client(self._parameters)
        try:
            read_stream, write_stream = await self._transport_context.__aenter__()
            transport_entered = True
            self._session_context = ClientSession(read_stream, write_stream)
            await self._session_context.__aenter__()
            session_entered = True
            await self._session_context.initialize()
            self._session = self._session_context
        except BaseException as error:
            original_error = error
            cancellation_error: asyncio.CancelledError | None = None
            try:
                if session_entered and self._session_context is not None:
                    await self._session_context.__aexit__(None, None, None)
            except asyncio.CancelledError as cleanup_error:
                cancellation_error = cleanup_error
            except BaseException:
                pass
            try:
                if transport_entered and self._transport_context is not None:
                    await self._transport_context.__aexit__(None, None, None)
            except asyncio.CancelledError as cleanup_error:
                cancellation_error = cancellation_error or cleanup_error
            except BaseException:
                pass
            finally:
                self._session = None
                self._session_context = None
                self._transport_context = None
            if cancellation_error is not None:
                raise cancellation_error from None
            raise original_error from None

    async def list_tools(self) -> list[MCPToolDefinition]:
        if self._session is None:
            raise RuntimeError("The MCP client is not connected.")

        result = await self._session.list_tools()
        definitions: list[MCPToolDefinition] = []
        for tool in result.tools:
            data = tool.model_dump(by_alias=True, exclude_none=True)
            definition: MCPToolDefinition = {
                "name": str(data.get("name", "")),
                "description": str(data.get("description", "")),
                "inputSchema": data.get("inputSchema", {"type": "object"}),
            }
            definitions.append(definition)
        return definitions

    async def call_tool(self, name: str, arguments: dict[str, object]) -> MCPToolResult:
        if self._session is None:
            raise RuntimeError("The MCP client is not connected.")

        result = await self._session.call_tool(name, arguments)
        structured = getattr(result, "structuredContent", None)
        if structured is None:
            structured = getattr(result, "structured_content", None)

        content: list[object] = []
        for block in getattr(result, "content", []) or []:
            if hasattr(block, "model_dump"):
                content.append(block.model_dump(by_alias=True, exclude_none=True))
            else:
                content.append(block)

        is_error = bool(getattr(result, "isError", False))
        if hasattr(result, "is_error"):
            is_error = bool(result.is_error)

        mcp_result: MCPToolResult = {
            "content": content,
            "is_error": is_error,
        }
        if isinstance(structured, dict):
            mcp_result["structured_content"] = structured
        return mcp_result

    async def close(self) -> None:
        if self._closed:
            return

        session_context = self._session_context
        transport_context = self._transport_context
        cleanup_error: BaseException | None = None

        if session_context is not None:
            try:
                await session_context.__aexit__(None, None, None)
            except BaseException as error:
                cleanup_error = error
        self._session = None
        self._session_context = None

        if transport_context is not None:
            try:
                await transport_context.__aexit__(None, None, None)
            except BaseException as error:
                if cleanup_error is None:
                    cleanup_error = error
        self._transport_context = None
        self._closed = True

        if cleanup_error is not None:
            raise cleanup_error
