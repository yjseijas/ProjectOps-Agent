import asyncio
from copy import deepcopy
from inspect import getclosurevars
from json import dumps
from types import SimpleNamespace

import pytest

import agent.orchestrator as orchestrator_module
from agent.graph import (
    _build_informational_synthesis_messages,
    _classify_mcp_action_result,
    _is_usable_informational_result,
    _parse_informational_summary,
    _serialize_mcp_result,
    build_informational_agent_graph,
)
from agent.orchestrator import AgentOrchestrator
from config.settings import Settings


def test_mcp_server_args_accepts_json_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_SERVER_ARGS", '["--port", "8123"]')
    settings = Settings(_env_file=None)
    assert settings.mcp_server_args == ["--port", "8123"]


def test_mcp_server_args_passed_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    received: dict[str, object] = {}

    class _MCP:
        def __init__(self, *, command: str, args: list[str] | None) -> None:
            received["command"] = command
            received["args"] = args

    monkeypatch.setattr(orchestrator_module, "StdioMCPClient", _MCP)
    configuration = Settings(
        mcp_server_command="python",
        mcp_server_args=["-m", "projectops_mcp.server"],
    )
    AgentOrchestrator.from_readers(
        _RAG(),
        _Graph(),
        llm_client=_LLM(),  # type: ignore[arg-type]
        configuration=configuration,
    )
    assert received == {
        "command": "python",
        "args": ["-m", "projectops_mcp.server"],
    }


def test_serialize_mcp_result_preserves_is_error_false() -> None:
    serialized = _serialize_mcp_result(
        {
            "structured_content": {"status": "success"},
            "content": [{"type": "text", "text": "done"}],
            "is_error": False,
        }
    )
    assert serialized["status"] == "success"
    assert serialized["is_error"] is False
    assert serialized["content"][0]["text"] == "done"


def test_serialize_mcp_result_preserves_is_error_true() -> None:
    serialized = _serialize_mcp_result(
        {
            "structured_content": {"status": "failure"},
            "content": [{"type": "text", "text": "failed"}],
            "is_error": True,
        }
    )
    assert serialized["status"] == "failure"
    assert serialized["is_error"] is True


def test_content_only_mcp_result_preserves_is_error() -> None:
    serialized = _serialize_mcp_result(
        {
            "content": [{"type": "text", "text": "tool failed"}],
            "is_error": True,
        }
    )
    assert serialized == {
        "content": [{"type": "text", "text": "tool failed"}],
        "is_error": True,
    }


@pytest.mark.parametrize(
    ("tool_name", "structured"),
    [
        (
            "assign_work_item",
            {
                "status": "success",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
                "message": "Work item assigned successfully.",
            },
        ),
        (
            "update_work_item_status",
            {
                "status": "success",
                "work_item_id": "PBI-102",
                "new_status": "In Progress",
                "message": "Work item status updated successfully.",
            },
        ),
        (
            "create_work_item",
            {
                "status": "success",
                "work_item_id": "PBI-103",
                "title": "Upgrade Angular",
                "message": "Work item created successfully.",
            },
        ),
    ],
)
def test_successful_action_shapes_are_confirmed(
    tool_name: str,
    structured: dict[str, object],
) -> None:
    outcome = _classify_mcp_action_result(
        "call-1",
        tool_name,
        {"structured_content": structured, "is_error": False},
    )
    assert outcome["classification"] == "success"
    assert outcome["tool_call_id"] == "call-1"
    assert outcome["tool_name"] == tool_name


@pytest.mark.parametrize(
    ("structured_content", "is_error", "classification"),
    [
        ({"status": "success", "message": "Comment added."}, False, "success"),
        ({"status": "success", "message": " "}, False, "malformed"),
        ({"message": "Comment added."}, False, "malformed"),
        ({"status": "failure", "message": "Work item not found."}, False, "application_failure"),
        ({"status": "success", "message": "Comment added."}, True, "mcp_error"),
    ],
)
def test_generic_mcp_result_requires_explicit_confirmation(
    structured_content: dict[str, object],
    is_error: bool,
    classification: str,
) -> None:
    outcome = _classify_mcp_action_result(
        "call-1",
        "new_action_tool",
        {"structured_content": structured_content, "is_error": is_error},
    )
    assert outcome["classification"] == classification


def test_application_failure_is_not_success() -> None:
    outcome = _classify_mcp_action_result(
        "call-1",
        "assign_work_item",
        {
            "structured_content": {
                "status": "failure",
                "work_item_id": "PBI-102",
                "message": "Assignee person not found.",
            },
            "is_error": False,
        },
    )
    assert outcome["classification"] == "application_failure"
    assert outcome["safe_message"] == "Assignee person not found."


def test_is_error_overrides_success_payload() -> None:
    outcome = _classify_mcp_action_result(
        "call-1",
        "assign_work_item",
        {
            "structured_content": {
                "status": "success",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
                "message": "Work item assigned successfully.",
            },
            "is_error": True,
        },
    )
    assert outcome["classification"] == "mcp_error"


@pytest.mark.parametrize(
    ("structured_content", "classification"),
    [
        (None, "malformed"),
        (["not", "a", "mapping"], "malformed"),
        ({}, "malformed"),
        ({"status": "pending", "message": "Unknown state"}, "malformed"),
        (
            {
                "status": "failure",
                "work_item_id": "PBI-102",
            },
            "malformed",
        ),
    ],
)
def test_missing_unknown_or_malformed_status_is_not_success(
    structured_content: object,
    classification: str,
) -> None:
    result: dict[str, object] = {"is_error": False}
    if structured_content is not None:
        result["structured_content"] = structured_content
    outcome = _classify_mcp_action_result("call-1", "assign_work_item", result)
    assert outcome["classification"] == classification


@pytest.mark.parametrize(
    ("tool_name", "structured"),
    [
        (
            "assign_work_item",
            {
                "status": "success",
                "work_item_id": "PBI-102",
                "message": "Assigned.",
            },
        ),
        (
            "update_work_item_status",
            {
                "status": "success",
                "work_item_id": "PBI-102",
                "new_status": "Unknown",
                "message": "Updated.",
            },
        ),
        (
            "create_work_item",
            {
                "status": "success",
                "work_item_id": "",
                "title": "Upgrade Angular",
                "message": "Created.",
            },
        ),
        (
            "create_work_item",
            {
                "status": "success",
                "work_item_id": 103,
                "title": "Upgrade Angular",
                "message": "Created.",
            },
        ),
    ],
)
def test_missing_invalid_fields_and_status_enum_are_malformed(
    tool_name: str,
    structured: dict[str, object],
) -> None:
    outcome = _classify_mcp_action_result(
        "call-1",
        tool_name,
        {"structured_content": structured, "is_error": False},
    )
    assert outcome["classification"] == "malformed"


@pytest.mark.asyncio
async def test_mcp_discovery_failure_allows_retry() -> None:
    class _Completions:
        async def create(self, **_: object) -> object:
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="retry response", tool_calls=None)
                    )
                ]
            )

    class _LLM:
        chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.connect_attempts = 0

        async def connect(self) -> None:
            self.connect_attempts += 1
            if self.connect_attempts == 1:
                raise RuntimeError("connection failed")

        async def list_tools(self) -> list[dict[str, object]]:
            return []

    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    with pytest.raises(RuntimeError, match="connection failed"):
        await graph.ainvoke({"user_input": "first"})

    result = await graph.ainvoke({"user_input": "second"})
    assert result["response"] == "retry response"
    assert mcp.connect_attempts == 2


@pytest.mark.asyncio
async def test_discovered_mcp_tool_is_exposed_and_dispatched_across_graph_cycles() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.requests: list[dict[str, object]] = []
            self.responses = [
                _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": {"query": "Find the deployment guide."},
                    }
                ),
                _tool_response(
                    {
                        "id": "custom-call",
                        "name": "synthetic_review_tool",
                        "arguments": {"workspace_id": "atlas"},
                    }
                ),
            ]

        async def create(self, **request: object) -> object:
            self.requests.append(request)
            return self.responses.pop(0)

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.list_tools_calls = 0
            self.calls: list[tuple[str, dict[str, object]]] = []

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            self.list_tools_calls += 1
            return [
                {
                    "name": "synthetic_review_tool",
                    "description": "Review a workspace using the external service.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"workspace_id": {"type": "string"}},
                        "required": ["workspace_id"],
                        "additionalProperties": False,
                    },
                }
            ]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append((name, arguments))
            return {
                "structured_content": {"status": "success", "message": "Reviewed."},
                "is_error": False,
            }

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    await graph.ainvoke({"user_input": "Find the guide and review the workspace."})

    def custom_definition(request: dict[str, object]) -> dict[str, object]:
        tools = request["tools"]
        assert isinstance(tools, list)
        definition = next(
            tool["function"]
            for tool in tools
            if tool["function"]["name"] == "synthetic_review_tool"
        )
        assert isinstance(definition, dict)
        return definition

    first_definition = custom_definition(llm.chat.completions.requests[0])
    second_definition = custom_definition(llm.chat.completions.requests[1])
    assert first_definition["description"] == ("Review a workspace using the external service.")
    assert first_definition["parameters"] == {
        "type": "object",
        "properties": {"workspace_id": {"type": "string"}},
        "required": ["workspace_id"],
        "additionalProperties": False,
    }
    assert second_definition == first_definition
    assert mcp.list_tools_calls == 1
    assert mcp.calls == [("synthetic_review_tool", {"workspace_id": "atlas"})]


@pytest.mark.asyncio
async def test_mcp_tool_snapshot_refreshes_between_requests_and_drops_removed_tools() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.requests: list[dict[str, object]] = []
            self.responses = [
                _tool_response(
                    {
                        "id": "first-call",
                        "name": "first_dynamic_tool",
                        "arguments": {"value": "first"},
                    }
                ),
                _tool_response(
                    {
                        "id": "second-call",
                        "name": "second_dynamic_tool",
                        "arguments": {"value": "second"},
                    }
                ),
                _tool_response(
                    {
                        "id": "removed-call",
                        "name": "first_dynamic_tool",
                        "arguments": {"value": "removed"},
                    }
                ),
            ]

        async def create(self, **request: object) -> object:
            self.requests.append(request)
            return self.responses.pop(0)

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.tools = [
                {
                    "name": "first_dynamic_tool",
                    "description": "First discovered tool.",
                    "inputSchema": {"type": "object"},
                }
            ]
            self.list_tools_calls = 0
            self.calls: list[tuple[str, dict[str, object]]] = []

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            self.list_tools_calls += 1
            return list(self.tools)

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append((name, arguments))
            return {
                "structured_content": {"status": "success", "message": "Completed."},
                "is_error": False,
            }

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    await graph.ainvoke({"user_input": "Call the first tool."})
    mcp.tools = [
        {
            "name": "second_dynamic_tool",
            "description": "Second discovered tool.",
            "inputSchema": {"type": "object"},
        }
    ]
    await graph.ainvoke({"user_input": "Call the second tool."})

    with pytest.raises(RuntimeError, match="unavailable tool: first_dynamic_tool"):
        await graph.ainvoke({"user_input": "Try the removed tool."})

    def discovered_names(request: dict[str, object]) -> set[str]:
        tools = request["tools"]
        assert isinstance(tools, list)
        return {
            tool["function"]["name"]
            for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        }

    request_names = [discovered_names(request) for request in llm.chat.completions.requests]
    assert "first_dynamic_tool" in request_names[0]
    assert "second_dynamic_tool" not in request_names[0]
    assert "second_dynamic_tool" in request_names[1]
    assert "first_dynamic_tool" not in request_names[1]
    assert "first_dynamic_tool" not in request_names[2]
    assert "second_dynamic_tool" in request_names[2]
    assert mcp.list_tools_calls == 3
    assert mcp.calls == [
        ("first_dynamic_tool", {"value": "first"}),
        ("second_dynamic_tool", {"value": "second"}),
    ]


@pytest.mark.asyncio
async def test_invalid_mcp_schema_does_not_replace_or_expose_tool_snapshot() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.requests.append(request)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(message=SimpleNamespace(content="Ready.", tool_calls=None))
                ]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.tools = [
                {
                    "name": "known_valid_tool",
                    "description": "A previously validated tool.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                        "required": ["value"],
                        "additionalProperties": False,
                    },
                }
            ]
            self.calls: list[str] = []

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return self.tools

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append(name)
            raise AssertionError(f"Unexpected dispatch to {name}: {arguments}")

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    await graph.ainvoke({"user_input": "Use the known tool."})

    def cached_snapshot() -> tuple[list[dict[str, object]], set[str]]:
        agent_node = graph.nodes["agent"].bound.afunc
        assert agent_node is not None
        discover_tools = getclosurevars(agent_node).nonlocals["discover_mcp_tools"]
        cache = getclosurevars(discover_tools).nonlocals
        return deepcopy(cache["mcp_tools"]), set(cache["mcp_names"])

    previous_definitions, previous_names = cached_snapshot()
    assert previous_definitions == [
        {
            "name": "known_valid_tool",
            "description": "A previously validated tool.",
            "inputSchema": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        }
    ]
    assert previous_names == {"known_valid_tool"}

    mcp.tools = [
        {
            "name": "partial_candidate_tool",
            "description": "Must not be partially accepted.",
            "inputSchema": {"type": "object"},
        },
        {
            "name": "malformed_schema_tool",
            "description": "Has malformed nested JSON Schema.",
            "inputSchema": {
                "type": "object",
                "properties": "not-an-object",
            },
        },
    ]

    with pytest.raises(RuntimeError, match="invalid tool metadata"):
        await graph.ainvoke({"user_input": "Use the newly discovered tools."})

    current_definitions, current_names = cached_snapshot()
    assert current_definitions == previous_definitions
    assert current_names == previous_names
    assert len(llm.chat.completions.requests) == 1
    assert mcp.calls == []
    initial_tools = llm.chat.completions.requests[0]["tools"]
    assert isinstance(initial_tools, list)
    exposed_tool_names = {
        tool["function"]["name"]
        for tool in initial_tools
        if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
    }
    assert "known_valid_tool" in exposed_tool_names
    assert "partial_candidate_tool" not in exposed_tool_names
    assert "malformed_schema_tool" not in exposed_tool_names


@pytest.mark.asyncio
async def test_concurrent_requests_keep_their_discovered_mcp_tool_snapshots() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.requests: dict[str, dict[str, object]] = {}

        async def create(self, **request: object) -> object:
            messages = request["messages"]
            assert isinstance(messages, list)
            user_input = messages[-1]["content"]
            assert isinstance(user_input, str)
            tool_name = f"{user_input.replace(' ', '_')}_tool"
            self.requests[user_input] = request
            return _tool_response(
                {
                    "id": f"{user_input}-call",
                    "name": tool_name,
                    "arguments": {"request": user_input},
                }
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.list_tools_calls = 0
            self.calls: list[tuple[str, dict[str, object]]] = []
            self.tool_lists = [
                [
                    {
                        "name": "request_one_tool",
                        "description": "First concurrent request tool.",
                        "inputSchema": {"type": "object"},
                    }
                ],
                [
                    {
                        "name": "request_two_tool",
                        "description": "Second concurrent request tool.",
                        "inputSchema": {"type": "object"},
                    }
                ],
            ]

        async def connect(self) -> None:
            await asyncio.sleep(0)

        async def list_tools(self) -> list[dict[str, object]]:
            index = self.list_tools_calls
            self.list_tools_calls += 1
            await asyncio.sleep(0)
            return self.tool_lists[index]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append((name, arguments))
            return {
                "structured_content": {"status": "success", "message": "Completed."},
                "is_error": False,
            }

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    await asyncio.gather(
        graph.ainvoke({"user_input": "request one"}),
        graph.ainvoke({"user_input": "request two"}),
    )

    for user_input, expected_tool in (
        ("request one", "request_one_tool"),
        ("request two", "request_two_tool"),
    ):
        tools = llm.chat.completions.requests[user_input]["tools"]
        assert isinstance(tools, list)
        assert expected_tool in {
            tool["function"]["name"]
            for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        }

    assert mcp.list_tools_calls == 2
    assert set(name for name, _ in mcp.calls) == {
        "request_one_tool",
        "request_two_tool",
    }


class _RAG:
    async def search_documents(self, *_: object, **__: object) -> list[dict[str, object]]:
        return []


class _RAGEvidence:
    async def search_documents(
        self,
        *_: object,
        **__: object,
    ) -> list[dict[str, object]]:
        return [
            {
                "id": "atlas-guide",
                "title": "Atlas guide",
                "content": "Python 3.11 is required.",
                "source": "atlas-guide",
            }
        ]


class _Graph:
    async def get_project(self, *_: object) -> None:
        return None


class _LLM:
    chat = SimpleNamespace(completions=SimpleNamespace(create=None))


def test_injected_mcp_client_is_not_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    class _MCP:
        def __init__(self) -> None:
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    mcp = _MCP()
    agent = AgentOrchestrator.from_readers(
        _RAG(),
        _Graph(),
        llm_client=_LLM(),  # type: ignore[arg-type]
        mcp_client=mcp,  # type: ignore[arg-type]
        configuration=Settings(mcp_server_command=None),
    )
    agent.close()
    assert mcp.closed is False


def _tool_response(*calls: dict[str, object]) -> object:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=None,
                    tool_calls=[
                        {
                            "id": call["id"],
                            "function": {
                                "name": call["name"],
                                "arguments": (
                                    call["arguments"]
                                    if isinstance(call["arguments"], str)
                                    else dumps(call["arguments"])
                                ),
                            },
                        }
                        for call in calls
                    ],
                )
            )
        ]
    )


def _empty_claims_response() -> object:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=dumps({"claims": []}),
                    tool_calls=None,
                )
            )
        ]
    )


def _summary_response(*claims: dict[str, object]) -> object:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=dumps({"claims": list(claims)}),
                    tool_calls=None,
                )
            )
        ]
    )


@pytest.mark.asyncio
async def test_multiple_all_success_actions_preserve_ids_and_outcomes() -> None:
    class _Completions:
        async def create(self, **_: object) -> object:
            return _tool_response(
                {
                    "id": "assign-call",
                    "name": "assign_work_item",
                    "arguments": (
                        '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                    ),
                },
                {
                    "id": "create-call",
                    "name": "create_work_item",
                    "arguments": {
                        "project_id": "atlas",
                        "title": "Upgrade Angular",
                        "description": "Modernize",
                    },
                },
            )

    class _LLM:
        chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [
                {"name": "assign_work_item", "inputSchema": {"type": "object"}},
                {"name": "create_work_item", "inputSchema": {"type": "object"}},
            ]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            if name == "assign_work_item":
                return {
                    "structured_content": {
                        "status": "success",
                        "work_item_id": "PBI-102",
                        "assignee_id": "alice",
                        "message": "Assigned.",
                    },
                    "is_error": False,
                }
            return {
                "structured_content": {
                    "status": "success",
                    "work_item_id": "PBI-103",
                    "title": "Upgrade Angular",
                    "message": "Created.",
                },
                "is_error": False,
            }

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Assign and create."})

    assert state["response"] == (
        "Success: Work item PBI-102 was assigned to alice. "
        "Success: Work item PBI-103 'Upgrade Angular' was created."
    )
    assert [
        (outcome["tool_call_id"], outcome["tool_name"], outcome["classification"])
        for outcome in state["mcp_action_outcomes"]
    ] == [
        ("assign-call", "assign_work_item", "success"),
        ("create-call", "create_work_item", "success"),
    ]


@pytest.mark.asyncio
async def test_multiple_mixed_actions_report_success_and_failure_individually() -> None:
    class _Completions:
        async def create(self, **_: object) -> object:
            return _tool_response(
                {
                    "id": "assign-call",
                    "name": "assign_work_item",
                    "arguments": (
                        '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                    ),
                },
                {
                    "id": "status-call",
                    "name": "update_work_item_status",
                    "arguments": (
                        '{"project_id":"atlas","work_item_id":"PBI-999","status":"Done"}'
                    ),
                },
            )

    class _LLM:
        chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [
                {"name": "assign_work_item", "inputSchema": {"type": "object"}},
                {"name": "update_work_item_status", "inputSchema": {"type": "object"}},
            ]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            if name == "assign_work_item":
                return {
                    "structured_content": {
                        "status": "success",
                        "work_item_id": "PBI-102",
                        "assignee_id": "alice",
                        "message": "Assigned.",
                    },
                    "is_error": False,
                }
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-999",
                    "message": "Work item not found.",
                },
                "is_error": False,
            }

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Assign and update."})

    assert state["response"] == (
        "Success: Work item PBI-102 was assigned to alice. "
        "Failure: update_work_item_status failed. Work item not found."
    )
    assert [outcome["classification"] for outcome in state["mcp_action_outcomes"]] == [
        "success",
        "application_failure",
    ]


@pytest.mark.asyncio
async def test_cancelled_mcp_call_propagates() -> None:
    class _Completions:
        async def create(self, **_: object) -> object:
            return _tool_response(
                {
                    "id": "assign-call",
                    "name": "assign_work_item",
                    "arguments": (
                        '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                    ),
                }
            )

    class _LLM:
        chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            raise asyncio.CancelledError()

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    with pytest.raises(asyncio.CancelledError):
        await graph.ainvoke({"user_input": "Assign PBI-102."})


@pytest.mark.asyncio
async def test_action_outcomes_accumulate_across_graph_cycles() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.request_count += 1
            self.requests.append(request)
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas context","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.request_count == 2:
                return _tool_response(
                    {
                        "id": "create-call",
                        "name": "create_work_item",
                        "arguments": {
                            "project_id": "atlas",
                            "title": "Upgrade Angular",
                            "description": "Modernize",
                        },
                    }
                )
            if self.request_count == 3:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="Both action requests have been considered.",
                                tool_calls=None,
                            )
                        )
                    ]
                )
            return _empty_claims_response()

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [
                {"name": "assign_work_item", "inputSchema": {"type": "object"}},
                {"name": "create_work_item", "inputSchema": {"type": "object"}},
            ]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            if name == "assign_work_item":
                return {
                    "structured_content": {
                        "status": "success",
                        "work_item_id": "PBI-102",
                        "assignee_id": "alice",
                        "message": "Assigned.",
                    },
                    "is_error": False,
                }
            return {
                "structured_content": {
                    "status": "success",
                    "work_item_id": "PBI-103",
                    "title": "Upgrade Angular",
                    "message": "Created.",
                },
                "is_error": False,
            }

    llm = _LLM()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Assign and then create."})

    assert [
        (
            outcome["tool_call_id"],
            outcome["tool_name"],
            outcome["classification"],
        )
        for outcome in state["mcp_action_outcomes"]
    ] == [
        ("assign-call", "assign_work_item", "success"),
        ("create-call", "create_work_item", "success"),
    ]
    assert "PBI-102 was assigned to alice" in state["response"]
    assert "PBI-103 'Upgrade Angular' was created" in state["response"]


@pytest.mark.asyncio
async def test_earlier_success_and_later_failure_remain_distinct_across_cycles() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.request_count += 1
            self.requests.append(request)
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas context","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.request_count == 2:
                return _tool_response(
                    {
                        "id": "status-call",
                        "name": "update_work_item_status",
                        "arguments": {
                            "project_id": "atlas",
                            "work_item_id": "PBI-999",
                            "status": "Done",
                        },
                    }
                )
            if self.request_count == 3:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content="The action requests are resolved.",
                                tool_calls=None,
                            )
                        )
                    ]
                )
            return _empty_claims_response()

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [
                {"name": "assign_work_item", "inputSchema": {"type": "object"}},
                {"name": "update_work_item_status", "inputSchema": {"type": "object"}},
            ]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            if name == "assign_work_item":
                return {
                    "structured_content": {
                        "status": "success",
                        "work_item_id": "PBI-102",
                        "assignee_id": "alice",
                        "message": "Assigned.",
                    },
                    "is_error": False,
                }
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-999",
                    "message": "Work item not found.",
                },
                "is_error": False,
            }

    llm = _LLM()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Assign and update."})

    assert [outcome["classification"] for outcome in state["mcp_action_outcomes"]] == [
        "success",
        "application_failure",
    ]
    assert "Success: Work item PBI-102 was assigned to alice." in state["response"]
    assert "Failure: update_work_item_status failed. Work item not found." in state["response"]


@pytest.mark.parametrize(
    ("claims", "expected_information", "expected_other_fact"),
    [
        (
            [{"text": "Atlas requires Python 3.11 and Neo4j.", "evidence_index": 0}],
            "Atlas requires Python 3.11 and Neo4j.",
            False,
        ),
        ([], "Atlas requires Python 3.11 and Neo4j.", True),
    ],
)
@pytest.mark.asyncio
async def test_mixed_rag_and_failed_action_preserves_informational_answer(
    claims: list[dict[str, object]],
    expected_information: str,
    expected_other_fact: bool,
) -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-deployment",
                    "title": "Atlas Deployment Guide",
                    "content": (
                        "Atlas requires Python 3.11 and Neo4j. "
                        "The deployment guide also lists Kubernetes as optional."
                    ),
                    "source": "atlas-deployment",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.request_count += 1
            self.requests.append(request)
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas deployment requirements","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.request_count == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Ready to answer.", tool_calls=None)
                        )
                    ]
                )
            return _summary_response(*claims)

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            }

    llm = _LLM()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Summarize deployment guidance and assign PBI-102."})

    assert expected_information in state["response"]
    assert "Source: Atlas Deployment Guide (atlas-deployment)" in state["response"]
    assert ("Kubernetes as optional" in state["response"]) is expected_other_fact
    assert "Action outcomes:" in state["response"]
    assert "Failure: assign_work_item failed. Assignee person not found." in state["response"]
    assert len(state["informational_results"]) == 1
    synthesis_request = llm.chat.completions.requests[-1]
    assert "tools" not in synthesis_request
    synthesis_messages = synthesis_request["messages"]
    assert isinstance(synthesis_messages, list)
    serialized_synthesis = dumps(synthesis_messages)
    assert "Assignee person not found." not in serialized_synthesis
    assert "structured_content" not in serialized_synthesis
    assert "Python 3.11 and Neo4j." in serialized_synthesis
    response_schema = synthesis_request["response_format"]
    assert isinstance(response_schema, dict)
    assert response_schema["type"] == "json_schema"
    json_schema = response_schema["json_schema"]
    assert isinstance(json_schema, dict)
    assert json_schema["strict"] is True
    assert json_schema["schema"]["required"] == ["claims"]
    claim_schema = json_schema["schema"]["properties"]["claims"]["items"]
    assert claim_schema["required"] == ["text", "evidence_index"]


@pytest.mark.asyncio
async def test_unsupported_claim_and_fabricated_citation_fall_back_to_original_evidence() -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-guide",
                    "title": "Atlas Work Item Guide",
                    "content": "PBI-102 is currently assigned to Bob.",
                    "source": "atlas-guide",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.calls += 1
            self.requests.append(request)
            if self.calls == 1:
                return _tool_response(
                    {
                        "id": "ownership-evidence",
                        "name": "search_documents",
                        "arguments": '{"query":"PBI-102 ownership"}',
                    },
                    {
                        "id": "assign-pbi-102",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.calls == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Continue.", tool_calls=None)
                        )
                    ]
                )
            return _summary_response(
                {
                    "text": ("PBI-102 is assigned to Alice. Citation: Fake Atlas Guide, page 12."),
                    "evidence_index": 0,
                }
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.calls = 0

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls += 1
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            }

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Who owns PBI-102? Assign it to Alice."})

    assert mcp.calls == 1
    assert "PBI-102 is currently assigned to Bob." in state["response"]
    assert "Source: Atlas Work Item Guide (atlas-guide)" in state["response"]
    assert "PBI-102 is assigned to Alice." not in state["response"]
    assert "Fake Atlas Guide" not in state["response"]
    assert "Failure: assign_work_item failed. Assignee person not found." in state["response"]
    synthesis_messages = llm.chat.completions.requests[-1]["messages"]
    assert "Assignee person not found." not in dumps(synthesis_messages)


@pytest.mark.parametrize(
    ("mcp_result", "forbidden_claim", "expected_fragment"),
    [
        (
            {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            },
            "succeeded",
            "Failure:",
        ),
        (
            {
                "structured_content": {
                    "status": "success",
                    "work_item_id": "PBI-102",
                    "assignee_id": "alice",
                    "message": "Assigned.",
                },
                "is_error": True,
            },
            "succeeded",
            "Error:",
        ),
        (
            {"structured_content": None, "is_error": False},
            "succeeded",
            "Unconfirmed:",
        ),
    ],
)
@pytest.mark.asyncio
async def test_llm_cannot_contradict_validated_action_outcomes(
    mcp_result: dict[str, object],
    forbidden_claim: str,
    expected_fragment: str,
) -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-guide",
                    "title": "Atlas guide",
                    "content": "Python 3.11 is required.",
                    "source": "atlas-guide",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0

        async def create(self, **_: object) -> object:
            self.request_count += 1
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"deployment","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.request_count == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Ready to answer.", tool_calls=None)
                        )
                    ]
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="The assignment succeeded.",
                            tool_calls=None,
                        )
                    )
                ]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            return mcp_result

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Deploy and assign PBI-102."})

    assert "success:" not in state["response"].lower()
    assert "Action outcomes:" in state["response"]
    assert expected_fragment in state["response"]


@pytest.mark.asyncio
async def test_retrieval_evidence_is_preserved_before_a_later_action_cycle() -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-deployment",
                    "title": "Atlas Deployment Guide",
                    "content": "Atlas requires Python 3.11 and Neo4j.",
                    "source": "atlas-deployment",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0

        async def create(self, **_: object) -> object:
            self.request_count += 1
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas deployment requirements","limit":5}',
                    }
                )
            if self.request_count == 2:
                return _tool_response(
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    }
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="Atlas requires Python 3.11 and Neo4j.",
                            tool_calls=None,
                        )
                    )
                ]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            }

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke(
        {"user_input": "Summarize deployment guidance, then assign PBI-102."}
    )

    assert len(state["informational_results"]) == 1
    assert "Atlas requires Python 3.11 and Neo4j." in state["response"]
    assert "Assignee person not found." in state["response"]


@pytest.mark.parametrize(
    ("tool_name", "result"),
    [
        ("search_documents", None),
        ("search_documents", []),
        ("search_documents", {}),
        ("search_documents", ""),
        ("search_documents", "  "),
        ("search_documents", b""),
        ("search_documents", [{}]),
        ("search_documents", [""]),
        ("search_documents", [{"content": "  "}]),
        ("search_documents", [{"id": "doc", "title": "Guide", "content": "Text"}]),
        (
            "search_documents",
            [{"id": "", "title": "Guide", "content": "Text", "source": "guide"}],
        ),
        (
            "search_documents",
            [{"id": "doc", "title": " ", "content": "Text", "source": "guide"}],
        ),
        (
            "search_documents",
            [{"id": "doc", "title": "Guide", "content": "Text", "source": ""}],
        ),
        ("get_project", None),
        ("get_project", {}),
        ("get_project", {"entity_type": "", "entity_id": "atlas"}),
        (
            "get_project",
            {
                "entity_type": "Project",
                "entity_id": "atlas",
                "properties": {},
            },
        ),
        (
            "get_project",
            {
                "entity_type": "Project",
                "entity_id": "atlas",
                "properties": [],
                "relationships": {},
            },
        ),
        (
            "get_project",
            {
                "entity_type": "Project",
                "entity_id": "atlas",
                "properties": {},
                "relationships": {"USES": ["neo4j"]},
            },
        ),
        ("list_project_technologies", []),
        ("list_project_technologies", [{}]),
    ],
)
def test_empty_retrieval_results_are_not_usable_evidence(
    tool_name: str,
    result: object,
) -> None:
    assert _is_usable_informational_result(tool_name, result) is False


@pytest.mark.parametrize(
    ("tool_name", "result"),
    [
        (
            "search_documents",
            [
                {
                    "id": "atlas-guide",
                    "title": "Atlas Guide",
                    "content": "Atlas requires Python 3.11.",
                    "source": "atlas-docs",
                }
            ],
        ),
        (
            "get_project",
            {
                "entity_type": "Project",
                "entity_id": "atlas",
                "properties": {},
                "relationships": {},
            },
        ),
        (
            "list_project_technologies",
            [
                {
                    "entity_type": "Technology",
                    "entity_id": "neo4j",
                    "properties": {},
                    "relationships": {},
                }
            ],
        ),
    ],
)
def test_meaningful_retrieval_records_are_usable_evidence(
    tool_name: str,
    result: object,
) -> None:
    assert _is_usable_informational_result(tool_name, result) is True


@pytest.mark.parametrize(
    "content",
    [
        '{"claims":[]}',
        '{"claims":[{"text":"Supported.","evidence_index":true}]}',
        '{"claims":[{"text":"Supported.","evidence_index":"0"}]}',
        '{"claims":[{"text":"Supported.","evidence_index":0.0}]}',
        '{"claims":[{"text":"Supported.","evidence_index":null}]}',
        '{"claims":[{"text":"Supported.","evidence_index":-1}]}',
        '{"claims":[{"text":"Supported.","evidence_index":1}]}',
        '{"claims":[{"text":"Supported.","evidence_index":0,"source":"invented"}]}',
        '{"claims":[{"text":"  ","evidence_index":0}]}',
        '{"claims":[{"evidence_index":0}]}',
        '{"claims":[{"text":"Unsupported text.","evidence_index":0}]}',
        '{"claims":[{"text":"requires Python 3.11.","evidence_index":0}]}',
        (
            '{"claims":[{"text":"Atlas requires Python 3.11.","evidence_index":0},'
            '{"text":"Atlas requires Python 3.11.","evidence_index":0}]}'
        ),
        '{"claims":[{"text":"Atlas requires Python 3.11.","evidence_index":0}],"source":"fake"}',
        (
            '{"claims":[{"text":"Atlas requires Python 3.11.",'
            '"text":"Unsupported text.","evidence_index":0}]}'
        ),
        "not-json",
    ],
)
def test_invalid_informational_summaries_are_rejected(content: str) -> None:
    evidence = [
        {
            "tool_call_id": "rag-call",
            "tool_name": "search_documents",
            "request": {"query": "Atlas"},
            "provenance": [],
            "result": {
                "id": "atlas-guide",
                "title": "Atlas Guide",
                "content": "Atlas requires Python 3.11.",
                "source": "atlas-docs",
            },
        }
    ]
    assert _parse_informational_summary(content, evidence) is None


def test_informational_summary_accepts_referenced_evidence_only() -> None:
    evidence = [
        {
            "tool_call_id": "rag-call",
            "tool_name": "search_documents",
            "request": {"query": "Atlas"},
            "provenance": [],
            "result": {
                "id": "atlas-guide",
                "title": "Atlas Guide",
                "content": "Atlas requires Python 3.11.",
                "source": "atlas-docs",
            },
        }
    ]
    assert _parse_informational_summary(
        '{"claims":[{"text":"Atlas requires Python 3.11.","evidence_index":0}]}',
        evidence,
    ) == {
        "claims": [{"text": "Atlas requires Python 3.11.", "evidence_index": 0}],
    }


def test_informational_synthesis_messages_exclude_mcp_outcomes_and_results() -> None:
    messages = _build_informational_synthesis_messages(
        [
            {
                "tool_call_id": "rag-call",
                "tool_name": "search_documents",
                "request": {"query": "Atlas deployment requirements"},
                "result": {
                    "id": "atlas-guide",
                    "title": "Atlas Deployment Guide",
                    "content": "Atlas requires Python 3.11.",
                    "source": "atlas-deployment",
                },
            }
        ],
    )
    serialized = dumps(messages)
    assert "mcp_action_outcomes" not in serialized
    assert "structured_content" not in serialized
    assert "assignee person not found" not in serialized.lower()
    assert "Python 3.11" in serialized
    synthesis_prompt = messages[0]["content"]
    assert isinstance(synthesis_prompt, str)
    for action_term in ("MCP", "action", "success", "failure", "assign", "status"):
        assert action_term.casefold() not in synthesis_prompt.casefold()


@pytest.mark.parametrize(
    "contradictory_text",
    [
        "The assignment is in place.",
        "PBI-102 is now assigned to Alice.",
        "The status is now Done.",
        "The requested change was applied.",
    ],
)
@pytest.mark.asyncio
async def test_contradictory_informational_text_is_not_an_action_confirmation(
    contradictory_text: str,
) -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-guide",
                    "title": "Atlas guide",
                    "content": "Python 3.11 is required.",
                    "source": "atlas-guide",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.request_count += 1
            self.requests.append(request)
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"deployment","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=contradictory_text,
                            tool_calls=None,
                        )
                    )
                ]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            }

    llm = _LLM()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Summarize deployment guidance and assign PBI-102."})

    assert "Success:" not in state["response"]
    assert contradictory_text not in state["response"]
    assert "Failure: assign_work_item failed." in state["response"]
    assert "Action outcomes:" in state["response"]
    synthesis_request = llm.chat.completions.requests[-1]
    assert "tools" not in synthesis_request
    synthesis_messages = synthesis_request["messages"]
    assert isinstance(synthesis_messages, list)
    serialized_synthesis = dumps(synthesis_messages)
    assert "Assignee person not found." not in serialized_synthesis
    assert "assign PBI-102" not in serialized_synthesis


@pytest.mark.asyncio
async def test_synthesis_tool_call_is_ignored_and_cannot_execute_an_action() -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-guide",
                    "title": "Atlas guide",
                    "content": "Atlas uses Neo4j. The project is hosted in Azure.",
                    "source": "atlas-guide",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0
            self.requests: list[dict[str, object]] = []

        async def create(self, **request: object) -> object:
            self.calls += 1
            self.requests.append(request)
            if self.calls == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.calls == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(message=SimpleNamespace(content="Ready.", tool_calls=None))
                    ]
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=dumps(
                                {
                                    "claims": [
                                        {
                                            "text": "Atlas uses Neo4j.",
                                            "evidence_index": 0,
                                        }
                                    ],
                                }
                            ),
                            tool_calls=[
                                {
                                    "id": "unexpected-synthesis-call",
                                    "function": {
                                        "name": "assign_work_item",
                                        "arguments": (
                                            '{"project_id":"atlas","work_item_id":"PBI-103",'
                                            '"assignee_id":"bob"}'
                                        ),
                                    },
                                }
                            ],
                        )
                    )
                ]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls.append((name, arguments))
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": arguments["work_item_id"],
                    "message": "Assignment was rejected.",
                },
                "is_error": False,
            }

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Summarize Atlas and assign PBI-102."})

    assert len(mcp.calls) == 1
    assert mcp.calls[0][1]["work_item_id"] == "PBI-102"
    assert "Atlas uses Neo4j." in state["response"]
    assert "The project is hosted in Azure." in state["response"]
    assert "Assignment was rejected." in state["response"]
    synthesis_request = llm.chat.completions.requests[-1]
    assert "tools" not in synthesis_request
    assert "response_format" in synthesis_request


@pytest.mark.asyncio
async def test_empty_later_retrieval_preserves_evidence_and_action_failure() -> None:
    class _RAG:
        def __init__(self) -> None:
            self.results: list[list[dict[str, object]]] = [
                [
                    {
                        "id": "atlas-deployment",
                        "title": "Atlas Deployment Guide",
                        "content": "Atlas requires Python 3.11 and Neo4j.",
                        "source": "atlas-deployment",
                    }
                ],
                [],
            ]

        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return self.results.pop(0)

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_: object) -> object:
            self.calls += 1
            if self.calls == 1:
                return _tool_response(
                    {
                        "id": "rag-first",
                        "name": "search_documents",
                        "arguments": '{"query":"deployment","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.calls == 2:
                return _tool_response(
                    {
                        "id": "rag-empty-later",
                        "name": "search_documents",
                        "arguments": '{"query":"more deployment","limit":5}',
                    }
                )
            if self.calls == 3:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Ready to summarize.", tool_calls=None)
                        )
                    ]
                )
            return _empty_claims_response()

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            }

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Summarize deployment guidance and assign PBI-102."})

    assert len(state["informational_results"]) == 1
    assert state["informational_results"][0]["tool_call_id"] == "rag-first"
    assert "Atlas requires Python 3.11 and Neo4j." in state["response"]
    assert "Failure: assign_work_item failed. Assignee person not found." in state["response"]
    assert "Success:" not in state["response"]


@pytest.mark.asyncio
async def test_legitimate_informational_history_is_not_removed() -> None:
    class _RAGEvidence:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-history",
                    "title": "Atlas deployment history",
                    "content": "A previous deployment failed. Neo4j was updated.",
                    "source": "atlas-history",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.request_count = 0

        async def create(self, **_: object) -> object:
            self.request_count += 1
            if self.request_count == 1:
                return _tool_response(
                    {
                        "id": "rag-call",
                        "name": "search_documents",
                        "arguments": '{"query":"deployment history","limit":5}',
                    },
                    {
                        "id": "assign-call",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="A previous deployment failed. Neo4j was updated.",
                            tool_calls=None,
                        )
                    )
                ]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            return {
                "structured_content": {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                },
                "is_error": False,
            }

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAGEvidence(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=_MCP(),  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Summarize deployment history and assign PBI-102."})

    assert "A previous deployment failed." in state["response"]
    assert "Neo4j was updated." in state["response"]
    assert "Failure: assign_work_item failed." in state["response"]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (
            "success",
            "Success: Work item PBI-102 was assigned to alice.",
        ),
        (
            "failure",
            "Failure: assign_work_item failed. Assignee person not found.",
        ),
    ],
)
@pytest.mark.asyncio
async def test_synthesis_timeout_preserves_completed_action_outcomes(
    outcome: str,
    expected: str,
) -> None:
    class _RAG:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-guide",
                    "title": "Atlas guide",
                    "content": "Atlas requires Python 3.11.",
                    "source": "atlas-docs",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_: object) -> object:
            self.calls += 1
            if self.calls == 1:
                return _tool_response(
                    {
                        "id": "rag-timeout-test",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas requirements"}',
                    },
                    {
                        "id": "assign-timeout-test",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.calls == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Continue.", tool_calls=None)
                        )
                    ]
                )
            raise TimeoutError("Synthesis timed out.")

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.calls = 0

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls += 1
            if outcome == "success":
                structured = {
                    "status": "success",
                    "work_item_id": "PBI-102",
                    "assignee_id": "alice",
                    "message": "Assignment confirmed.",
                }
            else:
                structured = {
                    "status": "failure",
                    "work_item_id": "PBI-102",
                    "message": "Assignee person not found.",
                }
            return {"structured_content": structured, "is_error": False}

    llm = _LLM()
    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=llm,  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    state = await graph.ainvoke({"user_input": "Summarize Atlas requirements and assign PBI-102."})

    assert mcp.calls == 1
    assert state["mcp_action_outcomes"][0]["tool_call_id"] == "assign-timeout-test"
    assert "Informational synthesis was unavailable" in state["response"]
    assert "Atlas requires Python 3.11." in state["response"]
    assert expected in state["response"]


@pytest.mark.asyncio
async def test_synthesis_cancellation_propagates_after_action_completion() -> None:
    class _RAG:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return [
                {
                    "id": "atlas-guide",
                    "title": "Atlas guide",
                    "content": "Atlas requires Python 3.11.",
                    "source": "atlas-docs",
                }
            ]

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_: object) -> object:
            self.calls += 1
            if self.calls == 1:
                return _tool_response(
                    {
                        "id": "rag-cancel-test",
                        "name": "search_documents",
                        "arguments": '{"query":"Atlas requirements"}',
                    },
                    {
                        "id": "assign-cancel-test",
                        "name": "assign_work_item",
                        "arguments": (
                            '{"project_id":"atlas","work_item_id":"PBI-102","assignee_id":"alice"}'
                        ),
                    },
                )
            if self.calls == 2:
                return SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content="Continue.", tool_calls=None)
                        )
                    ]
                )
            raise asyncio.CancelledError

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    class _MCP:
        def __init__(self) -> None:
            self.calls = 0

        async def connect(self) -> None:
            return None

        async def list_tools(self) -> list[dict[str, object]]:
            return [{"name": "assign_work_item", "inputSchema": {"type": "object"}}]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, object],
        ) -> dict[str, object]:
            self.calls += 1
            return {
                "structured_content": {
                    "status": "success",
                    "work_item_id": "PBI-102",
                    "assignee_id": "alice",
                    "message": "Assignment confirmed.",
                },
                "is_error": False,
            }

    mcp = _MCP()
    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),
        model="test",
        mcp_client=mcp,  # type: ignore[arg-type]
    )

    with pytest.raises(asyncio.CancelledError):
        await graph.ainvoke({"user_input": "Summarize Atlas requirements and assign PBI-102."})
    assert mcp.calls == 1


@pytest.mark.parametrize(
    "tool_name",
    ["search_documents", "get_project", "list_project_technologies"],
)
@pytest.mark.asyncio
async def test_identical_retrieval_records_are_deduplicated_with_provenance(
    tool_name: str,
) -> None:
    documents = [
        {
            "id": "guide-1",
            "title": "Atlas Guide",
            "content": "Atlas uses Neo4j.",
            "source": "atlas-guide",
        },
        {
            "id": "guide-2",
            "title": "Atlas Guide Copy",
            "content": "Atlas uses Neo4j.",
            "source": "atlas-guide-copy",
        },
    ]
    project = {
        "entity_type": "Project",
        "entity_id": "atlas",
        "properties": {"name": "Atlas"},
        "relationships": {"USES": ("neo4j",)},
    }
    technologies = [
        {
            "entity_type": "Technology",
            "entity_id": "shared-id",
            "properties": {"name": "Neo4j"},
            "relationships": {},
        },
        {
            "entity_type": "Platform",
            "entity_id": "shared-id",
            "properties": {"name": "Atlas"},
            "relationships": {},
        },
    ]

    class _RAG:
        async def search_documents(
            self,
            query: str,
            *,
            limit: int = 5,
        ) -> list[dict[str, object]]:
            return documents

    class _Graph:
        async def get_project(self, project_id: str) -> dict[str, object]:
            return project

        async def get_work_item(self, work_item_id: str) -> None:
            return None

        async def list_project_technologies(self, project_id: str) -> list[dict[str, object]]:
            return technologies

    class _Completions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_: object) -> object:
            self.calls += 1
            if self.calls <= 2:
                tool_arguments = (
                    '{"query":"Atlas"}'
                    if tool_name == "search_documents"
                    else '{"project_id":"atlas"}'
                )
                return _tool_response(
                    {
                        "id": f"retrieval-{self.calls}",
                        "name": tool_name,
                        "arguments": tool_arguments,
                    }
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Done.", tool_calls=None))]
            )

    class _LLM:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=_Completions())

    graph = build_informational_agent_graph(
        llm_client=_LLM(),  # type: ignore[arg-type]
        rag_reader=_RAG(),  # type: ignore[arg-type]
        knowledge_graph_reader=_Graph(),  # type: ignore[arg-type]
        model="test",
    )

    state = await graph.ainvoke({"user_input": "Summarize Atlas."})
    evidence = state["informational_results"]

    expected_count = (
        len(documents)
        if tool_name == "search_documents"
        else len(technologies)
        if tool_name == "list_project_technologies"
        else 1
    )
    assert len(evidence) == expected_count
    for item in evidence:
        assert [source["tool_call_id"] for source in item["provenance"]] == [
            "retrieval-1",
            "retrieval-2",
        ]
    if tool_name == "search_documents":
        assert {item["result"]["id"] for item in evidence} == {"guide-1", "guide-2"}
    elif tool_name == "list_project_technologies":
        assert {item["result"]["entity_type"] for item in evidence} == {
            "Technology",
            "Platform",
        }
