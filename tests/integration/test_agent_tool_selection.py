"""LLM tool-selection behavior for the informational LangGraph."""

import asyncio
from json import dumps, loads
from types import SimpleNamespace

import pytest
from mcp import ClientSession
from mcp.server.lowlevel import Server
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Tool

from agent.graph import build_informational_agent_graph
from agent.orchestrator import AgentOrchestrator
from projectops_mcp.client import MCPToolDefinition, MCPToolResult
from retrieval.adapters import GraphRecord, RetrievedDocument


class _FakeLLM:
    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, object]] = []
        self.event_loops: list[asyncio.AbstractEventLoop] = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request: object) -> object:
        self.event_loops.append(asyncio.get_running_loop())
        self.requests.append(request)
        return self.responses.pop(0)


class _RAGReader:
    def __init__(self) -> None:
        self.documents: list[RetrievedDocument] = [
            {
                "id": "atlas-deployment",
                "title": "Atlas Deployment Guide",
                "content": "Atlas requires Python 3.11 and Neo4j.",
                "source": "atlas-deployment",
            }
        ]
        self.calls: list[tuple[str, int]] = []
        self.event_loops: list[asyncio.AbstractEventLoop] = []

    async def search_documents(self, query: str, *, limit: int = 5) -> list[RetrievedDocument]:
        self.event_loops.append(asyncio.get_running_loop())
        self.calls.append((query, limit))
        return self.documents[:limit]


class _KnowledgeGraphReader:
    def __init__(self) -> None:
        self.project: GraphRecord = {
            "entity_type": "Project",
            "entity_id": "atlas",
            "properties": {"name": "Atlas"},
            "relationships": {"USES": ("neo4j",)},
        }
        self.work_item: GraphRecord = {
            "entity_type": "WorkItem",
            "entity_id": "PBI-102",
            "properties": {"title": "Upgrade Angular application"},
            "relationships": {"ASSIGNED_TO": ("bob",)},
        }
        self.technologies: list[GraphRecord] = []
        self.calls: list[tuple[str, str]] = []

    async def get_project(self, project_id: str) -> GraphRecord | None:
        self.calls.append(("get_project", project_id))
        return self.project if project_id == "atlas" else None

    async def get_work_item(self, work_item_id: str) -> GraphRecord | None:
        self.calls.append(("get_work_item", work_item_id))
        return self.work_item if work_item_id == "PBI-102" else None

    async def list_project_technologies(self, project_id: str) -> list[GraphRecord]:
        self.calls.append(("list_project_technologies", project_id))
        return self.technologies if project_id == "atlas" else []


class _FakeMCPClient:
    def __init__(self) -> None:
        self.connected = False
        self.closed = False
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.result: dict[str, object] | None = None
        self.results: dict[str, list[dict[str, object]]] = {}
        self.transport_exception: Exception | None = None
        self.cancelled: asyncio.CancelledError | None = None
        self.tools = [
            {
                "name": "assign_work_item",
                "description": "Assign an existing Atlas work item.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "work_item_id": {"type": "string"},
                        "assignee_id": {"type": "string"},
                    },
                    "required": ["project_id", "work_item_id", "assignee_id"],
                },
            },
            {
                "name": "update_work_item_status",
                "description": "Update an existing Atlas work item status.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "work_item_id": {"type": "string"},
                        "status": {"type": "string"},
                    },
                    "required": ["project_id", "work_item_id", "status"],
                },
            },
            {
                "name": "create_work_item",
                "description": "Create an Atlas work item.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_id": {"type": "string"},
                        "title": {"type": "string"},
                        "description": {"type": "string"},
                        "status": {"type": "string"},
                    },
                    "required": ["project_id", "title", "description"],
                },
            },
        ]

    async def connect(self) -> None:
        self.connected = True

    async def list_tools(self) -> list[dict[str, object]]:
        return self.tools

    async def call_tool(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        self.calls.append((name, arguments))
        if self.cancelled is not None:
            raise self.cancelled
        if self.transport_exception is not None:
            raise self.transport_exception
        named_results = self.results.get(name)
        if named_results:
            return named_results.pop(0)
        if self.result is not None:
            return self.result
        if name == "assign_work_item":
            structured: dict[str, object] = {
                "status": "success",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
                "message": "Work item assigned successfully.",
            }
        elif name == "update_work_item_status":
            structured = {
                "status": "success",
                "work_item_id": "PBI-102",
                "new_status": "In Progress",
                "message": "Work item status updated successfully.",
            }
        else:
            structured = {
                "status": "success",
                "work_item_id": "PBI-102",
                "title": "Upgrade Angular",
                "message": "Work item created successfully.",
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": dumps(structured),
                }
            ],
            "structured_content": structured,
            "is_error": False,
        }

    async def close(self) -> None:
        self.closed = True


class _InProcessMCPClient:
    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self.connected = False
        self.list_tools_calls = 0
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def connect(self) -> None:
        self.connected = True

    async def list_tools(self) -> list[MCPToolDefinition]:
        self.list_tools_calls += 1
        result = await self.session.list_tools()
        return [
            {
                "name": tool.name,
                "description": tool.description or "",
                "inputSchema": tool.inputSchema,
            }
            for tool in result.tools
        ]

    async def call_tool(self, name: str, arguments: dict[str, object]) -> MCPToolResult:
        self.calls.append((name, arguments))
        result = await self.session.call_tool(name, arguments)
        structured = getattr(result, "structuredContent", None)
        if structured is None:
            structured = getattr(result, "structured_content", None)
        is_error = getattr(result, "isError", None)
        if is_error is None:
            is_error = getattr(result, "is_error", False)
        return {
            "structured_content": structured,
            "is_error": bool(is_error),
        }


def _response(content: str | None = None, *tool_calls: object) -> object:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=list(tool_calls) or None)
            )
        ]
    )


def _tool_call(name: str, arguments: dict[str, object], call_id: str) -> object:
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=dumps(arguments)),
    )


@pytest.fixture
def agent_factory():
    agents: list[AgentOrchestrator] = []

    def create_agent(
        rag: _RAGReader,
        graph: _KnowledgeGraphReader,
        llm: _FakeLLM,
        mcp: _FakeMCPClient | None = None,
    ) -> AgentOrchestrator:
        agent = AgentOrchestrator.from_readers(
            rag,
            graph,
            llm_client=llm,
            mcp_client=mcp,
        )
        agents.append(agent)
        return agent

    yield create_agent

    for agent in agents:
        agent.close()


def test_llm_selects_rag_and_graph_generates_final_response(agent_factory) -> None:
    request = "What are Atlas's deployment prerequisites?"
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    llm = _FakeLLM(
        _response(None, _tool_call("search_documents", {"query": request}, "rag-call")),
        _response("Atlas requires Python 3.11 and Neo4j."),
    )

    result = agent_factory(rag, graph, llm).invoke(request)

    assert result == "Atlas requires Python 3.11 and Neo4j."
    assert rag.calls == [(request, 5)]
    assert graph.calls == []
    assert llm.requests[0]["messages"][-1] == {  # type: ignore[index]
        "role": "user",
        "content": request,
    }
    assert [
        tool["function"]["name"]
        for tool in llm.requests[0]["tools"]  # type: ignore[index]
    ] == [
        "search_documents",
        "get_project",
        "get_work_item",
        "list_project_technologies",
    ]
    assert llm.requests[1]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "rag-call",
        "content": dumps(rag.documents),
    }


@pytest.mark.parametrize(
    ("tool_name", "arguments", "call_id"),
    [
        (
            "assign_work_item",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
            },
            "assign-call",
        ),
        (
            "update_work_item_status",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "status": "In Progress",
            },
            "status-call",
        ),
        (
            "create_work_item",
            {
                "project_id": "atlas",
                "title": "Upgrade Angular",
                "description": "Modernize the Atlas frontend.",
                "status": "Backlog",
            },
            "create-call",
        ),
    ],
)
def test_llm_selects_mcp_action_and_returns_result(
    agent_factory,
    tool_name: str,
    arguments: dict[str, object],
    call_id: str,
) -> None:
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    mcp = _FakeMCPClient()
    llm = _FakeLLM(
        _response(None, _tool_call(tool_name, arguments, call_id)),
    )

    result = agent_factory(rag, graph, llm, mcp).invoke("Perform the requested Atlas action.")

    if tool_name == "assign_work_item":
        assert result == "Success: Work item PBI-102 was assigned to alice."
    elif tool_name == "update_work_item_status":
        assert result == "Success: Work item PBI-102 status was updated to In Progress."
    else:
        assert result == "Success: Work item PBI-102 'Upgrade Angular' was created."
    assert mcp.connected
    assert mcp.calls == [(tool_name, arguments)]
    assert rag.calls == []
    assert graph.calls == []
    tool_names = [
        tool["function"]["name"]
        for tool in llm.requests[0]["tools"]  # type: ignore[index]
    ]
    assert set(tool_names) >= {
        "search_documents",
        "get_project",
        "get_work_item",
        "list_project_technologies",
        "assign_work_item",
        "update_work_item_status",
        "create_work_item",
    }


@pytest.mark.asyncio
async def test_new_mcp_tool_is_discovered_dispatched_and_confirmed_successfully() -> None:
    tool_name = "add_work_item_comment"
    description = "Add a comment to an existing Atlas work item."
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "project_id": {"type": "string"},
            "work_item_id": {"type": "string"},
            "comment": {"type": "string"},
        },
        "required": ["project_id", "work_item_id", "comment"],
        "additionalProperties": False,
    }
    arguments = {
        "project_id": "atlas",
        "work_item_id": "PBI-102",
        "comment": "Reviewed the acceptance criteria.",
    }
    expected_message = "Comment added to PBI-102."
    received_arguments: list[dict[str, object]] = []
    server: Server = Server("ProjectOps test actions")

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return [
            Tool(
                name=tool_name,
                description=description,
                inputSchema=input_schema,
            )
        ]

    async def add_comment(arguments: dict[str, object]) -> dict[str, object]:
        received_arguments.append(arguments)
        return {"status": "success", "message": expected_message}

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
        if name != tool_name:
            raise ValueError(f"Unknown test action tool: {name}")
        return await add_comment(arguments)

    llm = _FakeLLM(_response(None, _tool_call(tool_name, arguments, "comment-call")))
    rag = _RAGReader()
    knowledge_graph = _KnowledgeGraphReader()

    async with create_connected_server_and_client_session(server) as session:
        mcp = _InProcessMCPClient(session)
        graph = build_informational_agent_graph(
            llm_client=llm,
            rag_reader=rag,
            knowledge_graph_reader=knowledge_graph,
            model="test-model",
            mcp_client=mcp,
        )
        state = await graph.ainvoke({"user_input": "Add a comment to PBI-102."})

    assert mcp.connected
    assert mcp.list_tools_calls == 1
    assert llm.requests[0]["tools"] is not None  # type: ignore[index]
    assert llm.requests[0]["tool_choice"] == "auto"  # type: ignore[index]
    llm_tools = llm.requests[0]["tools"]  # type: ignore[index]
    discovered_tool = next(tool for tool in llm_tools if tool["function"]["name"] == tool_name)
    assert discovered_tool == {
        "type": "function",
        "function": {
            "name": tool_name,
            "description": description,
            "parameters": input_schema,
        },
    }
    assert mcp.calls == [(tool_name, arguments)]
    assert received_arguments == [arguments]
    assert state["mcp_action_outcomes"][0]["classification"] == "success"
    assert state["response"] == f"Success: {expected_message}"
    assert rag.calls == []
    assert knowledge_graph.calls == []


@pytest.mark.parametrize(
    ("tool_result", "expected"),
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
            "Failure: assign_work_item failed. Assignee person not found.",
        ),
        (
            {
                "structured_content": {
                    "status": "success",
                    "work_item_id": "PBI-102",
                    "assignee_id": "alice",
                    "message": "Work item assigned successfully.",
                },
                "is_error": True,
            },
            "Error: MCP tool 'assign_work_item' reported an error; "
            "the action outcome could not be confirmed.",
        ),
        (
            {"structured_content": None, "is_error": False},
            "Unconfirmed: MCP tool 'assign_work_item' returned missing or malformed "
            "structured content; the action outcome could not be confirmed.",
        ),
    ],
)
def test_action_failure_error_or_malformed_result_never_reports_success(
    agent_factory,
    tool_result: dict[str, object],
    expected: str,
) -> None:
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    mcp = _FakeMCPClient()
    mcp.result = tool_result
    llm = _FakeLLM(
        _response(
            None,
            _tool_call(
                "assign_work_item",
                {
                    "project_id": "atlas",
                    "work_item_id": "PBI-102",
                    "assignee_id": "alice",
                },
                "assign-call",
            ),
        ),
    )

    result = agent_factory(rag, graph, llm, mcp).invoke("Assign PBI-102.")

    assert result == expected
    assert "Success:" not in result


def test_transport_exception_reports_unconfirmed_action(agent_factory) -> None:
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    mcp = _FakeMCPClient()
    mcp.transport_exception = RuntimeError("transport unavailable")
    llm = _FakeLLM(
        _response(
            None,
            _tool_call(
                "assign_work_item",
                {
                    "project_id": "atlas",
                    "work_item_id": "PBI-102",
                    "assignee_id": "alice",
                },
                "assign-call",
            ),
        ),
    )

    result = agent_factory(rag, graph, llm, mcp).invoke("Assign PBI-102.")

    assert result == (
        "Error: MCP tool 'assign_work_item' encountered an error; "
        "the action outcome could not be confirmed."
    )


def test_llm_selects_knowledge_graph_and_graph_generates_final_response(agent_factory) -> None:
    request = "Who currently owns responsibility for PBI-102?"
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    llm = _FakeLLM(
        _response(None, _tool_call("get_work_item", {"work_item_id": "PBI-102"}, "graph-call")),
        _response("PBI-102 is assigned to Bob."),
    )

    result = agent_factory(rag, graph, llm).invoke(request)

    assert result == "PBI-102 is assigned to Bob."
    assert graph.calls == [("get_work_item", "PBI-102")]
    assert rag.calls == []
    assert "PBI-102" in llm.requests[1]["messages"][-1]["content"]  # type: ignore[index,operator]


def test_llm_can_select_rag_and_knowledge_graph_together(agent_factory) -> None:
    request = "Summarize the project facts and the related deployment guidance."
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    llm = _FakeLLM(
        _response(
            None,
            _tool_call("get_project", {"project_id": "atlas"}, "project-call"),
            _tool_call("search_documents", {"query": request}, "docs-call"),
        ),
        _response("Atlas uses Neo4j and requires Python 3.11."),
    )

    result = agent_factory(rag, graph, llm).invoke(request)

    assert result == "Atlas uses Neo4j and requires Python 3.11."
    assert graph.calls == [("get_project", "atlas")]
    assert rag.calls == [(request, 5)]
    tool_messages = [
        message
        for message in llm.requests[1]["messages"]
        if message["role"] == "tool"  # type: ignore[index]
    ]
    results_by_call_id = {
        message["tool_call_id"]: loads(message["content"])
        for message in tool_messages  # type: ignore[index]
    }
    assert results_by_call_id == {
        "project-call": loads(dumps(graph.project)),
        "docs-call": rag.documents,
    }


def test_graph_follows_llm_tool_call_not_request_wording(agent_factory) -> None:
    request = "Who is assigned to PBI-102?"
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    llm = _FakeLLM(
        _response(
            None,
            _tool_call("search_documents", {"query": "assignment policy"}, "model-choice"),
        ),
        _response("The documentation describes the assignment policy."),
    )

    result = agent_factory(rag, graph, llm).invoke(request)

    assert result == "The documentation describes the assignment policy."
    assert rag.calls == [("assignment policy", 5)]
    assert graph.calls == []


@pytest.mark.asyncio
async def test_ainvoke_uses_async_graph_inside_an_existing_event_loop(agent_factory) -> None:
    request = "Describe Atlas deployment prerequisites."
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    llm = _FakeLLM(
        _response(None, _tool_call("search_documents", {"query": request}, "rag-call")),
        _response("Atlas requires Python 3.11 and Neo4j."),
    )

    result = await agent_factory(rag, graph, llm).ainvoke(request)

    assert result == "Atlas requires Python 3.11 and Neo4j."
    assert rag.calls == [(request, 5)]
    assert graph.calls == []


def test_llm_selects_project_technology_lookup(agent_factory) -> None:
    request = "Which technologies are currently associated with Atlas?"
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    graph.technologies = [
        {
            "entity_type": "Technology",
            "entity_id": "neo4j",
            "properties": {"name": "Neo4j"},
            "relationships": {"USES": ("atlas",)},
        }
    ]
    llm = _FakeLLM(
        _response(
            None,
            _tool_call("list_project_technologies", {"project_id": "atlas"}, "technology-call"),
        ),
        _response("Atlas uses Neo4j."),
    )

    result = agent_factory(rag, graph, llm).invoke(request)

    assert result == "Atlas uses Neo4j."
    assert graph.calls == [("list_project_technologies", "atlas")]
    assert rag.calls == []
    tool_message = llm.requests[1]["messages"][-1]  # type: ignore[index]
    assert tool_message == {
        "role": "tool",
        "tool_call_id": "technology-call",
        "content": dumps(graph.technologies),
    }


def test_repeated_sync_invocations_reuse_one_event_loop(agent_factory) -> None:
    rag = _RAGReader()
    graph = _KnowledgeGraphReader()
    llm = _FakeLLM(
        _response(None, _tool_call("search_documents", {"query": "first query"}, "first-call")),
        _response("First response."),
        _response(None, _tool_call("search_documents", {"query": "second query"}, "second-call")),
        _response("Second response."),
    )
    agent = agent_factory(rag, graph, llm)

    assert agent.invoke("First request.") == "First response."
    assert agent.invoke("Second request.") == "Second response."
    assert rag.calls == [("first query", 5), ("second query", 5)]
    assert graph.calls == []
    assert len(set(llm.event_loops + rag.event_loops)) == 1
