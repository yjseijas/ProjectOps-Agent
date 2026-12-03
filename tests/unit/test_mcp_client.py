import asyncio
from types import SimpleNamespace

import pytest

import projectops_mcp.client as client_module
from projectops_mcp.client import StdioMCPClient


class _FakeContext:
    def __init__(
        self,
        value: object = None,
        *,
        enter_error: BaseException | None = None,
        exit_error: BaseException | None = None,
    ) -> None:
        self.value = value
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.entered = False
        self.exited = False

    async def __aenter__(self) -> object:
        self.entered = True
        if self.enter_error is not None:
            raise self.enter_error
        return self.value

    async def __aexit__(self, *_: object) -> None:
        self.exited = True
        if self.exit_error is not None:
            raise self.exit_error


class _FakeSession:
    def __init__(self, *, initialize_error: BaseException | None = None) -> None:
        self.initialize_error = initialize_error
        self.initialized = False
        self.tools_result = SimpleNamespace(
            tools=[
                SimpleNamespace(
                    name="assign_work_item",
                    description="Assign a work item",
                    inputSchema={"type": "object"},
                    model_dump=lambda **_: {
                        "name": "assign_work_item",
                        "description": "Assign a work item",
                        "inputSchema": {"type": "object"},
                    },
                )
            ]
        )
        self.call_result = SimpleNamespace(
            content=[],
            structuredContent={"status": "success"},
            isError=False,
        )
        self.context = _FakeContext(self)

    async def __aenter__(self) -> "_FakeSession":
        self.context.entered = True
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.context.__aexit__(*_)

    async def initialize(self) -> None:
        self.initialized = True
        if self.initialize_error is not None:
            raise self.initialize_error

    async def list_tools(self) -> object:
        return self.tools_result

    async def call_tool(self, name: str, arguments: dict[str, object]) -> object:
        return self.call_result


@pytest.mark.asyncio
async def test_successful_connect_list_and_call(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    transport = _FakeContext(("read", "write"))
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=["--flag", "value"])
    await client.connect()
    tools = await client.list_tools()
    result = await client.call_tool("assign_work_item", {"project_id": "atlas"})

    assert session.initialized
    assert tools[0]["name"] == "assign_work_item"
    assert result["structured_content"] == {"status": "success"}
    assert result["is_error"] is False


@pytest.mark.asyncio
async def test_failed_initialization_cleans_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    original_error = RuntimeError("initialize failed")
    session = _FakeSession(initialize_error=original_error)
    transport = _FakeContext(("read", "write"))
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=None)
    with pytest.raises(RuntimeError, match="initialize failed") as raised:
        await client.connect()

    assert raised.value is original_error
    assert session.context.exited
    assert transport.exited
    assert client._session is None
    assert client._session_context is None
    assert client._transport_context is None


@pytest.mark.asyncio
async def test_failed_connect_does_not_leave_stale_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_error = RuntimeError("session initialization failed")
    transport = _FakeContext(("read", "write"))
    session = _FakeSession(initialize_error=original_error)
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=None)
    with pytest.raises(RuntimeError) as raised:
        await client.connect()

    assert raised.value is original_error
    assert client._session is None
    assert client._session_context is None
    assert client._transport_context is None


@pytest.mark.asyncio
async def test_close_cleans_session_and_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    transport = _FakeContext(("read", "write"))
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=None)
    await client.connect()
    await client.close()

    assert session.context.exited
    assert transport.exited
    assert client._session is None
    assert client._session_context is None
    assert client._transport_context is None
    assert client._closed


@pytest.mark.asyncio
async def test_session_cleanup_failure_does_not_skip_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    session.context.exit_error = RuntimeError("session close failed")
    transport = _FakeContext(("read", "write"))
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=None)
    await client.connect()
    with pytest.raises(RuntimeError, match="session close failed"):
        await client.close()

    assert transport.exited
    assert client._transport_context is None
    assert client._session_context is None


@pytest.mark.asyncio
async def test_repeated_close_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    transport = _FakeContext(("read", "write"))
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=None)
    await client.connect()
    await client.close()
    await client.close()

    assert session.context.exited
    assert transport.exited


@pytest.mark.asyncio
async def test_cancellation_during_cleanup_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    session.context.exit_error = asyncio.CancelledError()
    transport = _FakeContext(("read", "write"))
    monkeypatch.setattr(client_module, "stdio_client", lambda _: transport)
    monkeypatch.setattr(client_module, "ClientSession", lambda *_: session)

    client = StdioMCPClient(command="mcp-server", args=None)
    await client.connect()
    with pytest.raises(asyncio.CancelledError):
        await client.close()

    assert transport.exited
