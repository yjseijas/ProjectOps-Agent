"""MCP-boundary integration tests for action execution."""

from __future__ import annotations

import re
from copy import deepcopy
from json import dumps
from types import SimpleNamespace
from typing import Any

import pytest
from mcp import ClientSession
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import SecretStr

from agent.graph import build_informational_agent_graph
from config.settings import Settings
from projectops_mcp import tools as tools_module
from projectops_mcp.client import MCPToolDefinition, MCPToolResult
from projectops_mcp.schemas import ACTION_TOOL_SCHEMAS
from projectops_mcp.server import create_server
from retrieval.graph import Neo4jKnowledgeGraphReader
from retrieval.rag import QdrantRAGReader

_WRITE_CLAUSE = re.compile(r"\b(?:CREATE|MERGE|SET|DELETE|REMOVE|CALL)\b", re.IGNORECASE)


class _RecordResult:
    def __init__(self, record: dict[str, object] | None) -> None:
        self.record = record

    async def single(self) -> dict[str, object] | None:
        return self.record


class _ReadResult:
    def __init__(self, records: list[dict[str, object]]) -> None:
        self.records = records

    async def single(self) -> dict[str, object] | None:
        return self.records[0] if self.records else None

    async def data(self) -> list[dict[str, object]]:
        return self.records


class _FakeTransaction:
    def __init__(self, driver: _FakeDriver) -> None:
        self.driver = driver

    async def run(self, query: str, **parameters: object) -> _RecordResult:
        self.driver.transaction_queries.append(query)
        if self.driver.persistence_failure and (
            "SET work_item." in query or "CREATE (work_item:WorkItem" in query
        ):
            raise RuntimeError("simulated Neo4j write failure")

        if "SET project._projectops_work_item_id_lock" in query:
            project_id = str(parameters["project_id"])
            if project_id in self.driver.projects:
                return _RecordResult({"project_id": project_id})
            return _RecordResult(None)

        if "AS assignee_exists" in query:
            project_id = str(parameters["project_id"])
            work_item_id = str(parameters["work_item_id"])
            work_item = self.driver.work_items.get(work_item_id)
            return _RecordResult(
                {
                    "project_exists": project_id in self.driver.projects,
                    "work_item_exists": work_item is not None,
                    "work_item_belongs": (
                        work_item is not None and work_item["project_id"] == project_id
                    ),
                    "assignee_exists": parameters["assignee_id"] in self.driver.people,
                }
            )

        if "AS work_item_exists" in query:
            project_id = str(parameters["project_id"])
            work_item_id = str(parameters["work_item_id"])
            work_item = self.driver.work_items.get(work_item_id)
            return _RecordResult(
                {
                    "project_exists": project_id in self.driver.projects,
                    "work_item_exists": work_item is not None,
                    "work_item_belongs": (
                        work_item is not None and work_item["project_id"] == project_id
                    ),
                }
            )

        if "RETURN project IS NOT NULL AS project_exists" in query:
            project_id = str(parameters["project_id"])
            return _RecordResult({"project_exists": project_id in self.driver.projects})

        if "WITH project, max(" in query:
            project_id = str(parameters["project_id"])
            existing_ids = [
                work_item_id
                for work_item_id, work_item in self.driver.work_items.items()
                if work_item["project_id"] == project_id
                and work_item_id.startswith("PBI-")
                and work_item_id[4:].isdigit()
            ]
            next_id = max((int(item_id[4:]) for item_id in existing_ids), default=100) + 1
            return _RecordResult({"work_item_id": f"PBI-{next_id}", "duplicate": False})

        if "CREATE (work_item:WorkItem {" in query:
            work_item_id = str(parameters["work_item_id"])
            self.driver.work_items[work_item_id] = {
                "project_id": parameters["project_id"],
                "title": parameters["title"],
                "description": parameters["description"],
                "status": parameters["status"],
                "assignee_id": None,
            }
            return _RecordResult({"work_item_id": work_item_id})

        if "SET work_item.assignee_id" in query:
            work_item_id = str(parameters["work_item_id"])
            work_item = self.driver.work_items.get(work_item_id)
            if work_item is None:
                return _RecordResult(None)
            work_item["assignee_id"] = parameters["assignee_id"]
            return _RecordResult({"work_item_id": work_item_id})

        if "SET work_item.status" in query:
            work_item_id = str(parameters["work_item_id"])
            work_item = self.driver.work_items.get(work_item_id)
            if work_item is None:
                return _RecordResult(None)
            work_item["status"] = parameters["status"]
            return _RecordResult({"work_item_id": work_item_id})

        raise AssertionError(f"Unexpected Neo4j query: {query}")


class _FakeSession:
    def __init__(self, driver: _FakeDriver, database: str) -> None:
        self.driver = driver
        self.database = database
        self.transaction = _FakeTransaction(driver)
        self.closed = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed = True

    async def run(self, query: str, **parameters: object) -> _ReadResult:
        return _ReadResult(self.driver.read(query, parameters))

    async def execute_write(self, callback: Any) -> bool:
        return await callback(self.transaction)


class _FakeDriver:
    def __init__(self) -> None:
        self.projects = {"atlas"}
        self.people = {"alice"}
        self.work_items: dict[str, dict[str, object]] = {
            "PBI-102": {
                "project_id": "atlas",
                "title": "Upgrade Angular application",
                "description": "Modernize the frontend.",
                "status": "Backlog",
                "assignee_id": None,
            }
        }
        self.technologies = {"atlas": [{"id": "neo4j", "name": "Neo4j", "category": "database"}]}
        self.persistence_failure = False
        self.sessions: list[_FakeSession] = []
        self.read_queries: list[str] = []
        self.read_operations: list[str] = []
        self.transaction_queries: list[str] = []

    def session(self, *, database: str) -> _FakeSession:
        session = _FakeSession(self, database)
        self.sessions.append(session)
        return session

    def read(
        self,
        query: str,
        parameters: dict[str, object],
    ) -> list[dict[str, object]]:
        if _WRITE_CLAUSE.search(query):
            raise AssertionError(f"Write-capable clause in Neo4j retrieval query: {query}")

        self.read_queries.append(query)
        if "RETURN technology," in query:
            self.read_operations.append("list_project_technologies")
            project_id = str(parameters["project_id"])
            return [
                {"technology": technology, "project_ids": [project_id]}
                for technology in self.technologies.get(project_id, [])
            ]
        if "RETURN work_item," in query:
            self.read_operations.append("get_work_item")
            work_item_id = str(parameters["work_item_id"])
            work_item = self.work_items.get(work_item_id)
            if work_item is None:
                return []
            assignee_id = work_item["assignee_id"]
            return [
                {
                    "work_item": {"id": work_item_id, **work_item},
                    "project_ids": [str(work_item["project_id"])],
                    "assignee_ids": [assignee_id] if isinstance(assignee_id, str) else [],
                    "owner_ids": [],
                    "dependency_ids": [],
                }
            ]
        if "RETURN project," in query:
            self.read_operations.append("get_project")
            project_id = str(parameters["project_id"])
            if project_id not in self.projects:
                return []
            work_item_ids = [
                work_item_id
                for work_item_id, work_item in self.work_items.items()
                if work_item["project_id"] == project_id
            ]
            return [
                {
                    "project": {"id": project_id, "name": "Atlas"},
                    "technology_ids": [
                        str(technology["id"])
                        for technology in self.technologies.get(project_id, [])
                    ],
                    "document_ids": ["atlas-overview"],
                    "work_item_ids": work_item_ids,
                }
            ]
        raise AssertionError(f"Unexpected Neo4j retrieval query: {query}")

    async def close(self) -> None:
        return None


class _FakeEmbeddingClient:
    def __init__(self) -> None:
        self.embeddings = self

    async def create(self, *, model: str, input: list[str]) -> SimpleNamespace:
        return SimpleNamespace(
            data=[
                SimpleNamespace(index=index, embedding=[float(index), 1.0])
                for index, _ in enumerate(input)
            ]
        )


class _FakeQdrantClient:
    def __init__(self) -> None:
        self.corpus: list[dict[str, object]] = [
            {
                "id": "atlas-overview",
                "title": "Atlas Overview",
                "content": "Atlas uses Neo4j.",
                "source": "atlas-overview",
            }
        ]
        self.calls: list[str] = []
        self.collection_created = True

    async def collection_exists(self, collection_name: str) -> bool:
        self.calls.append("collection_exists")
        return self.collection_created

    async def create_collection(self, **kwargs: object) -> None:
        self.calls.append("create_collection")
        self.collection_created = True

    async def upsert(self, *, points: list[object], **kwargs: object) -> None:
        self.calls.append("upsert")
        self.corpus.extend(
            dict(payload)
            for point in points
            if isinstance((payload := getattr(point, "payload", None)), dict)
        )

    async def query_points(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append("query_points")
        return SimpleNamespace(
            points=[SimpleNamespace(payload=dict(payload)) for payload in self.corpus]
        )


class _FakeLLM:
    def __init__(self, *responses: object) -> None:
        self.responses = list(responses)
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs: object) -> object:
        return self.responses.pop(0)


class _InProcessMCPClient:
    def __init__(self, session: ClientSession) -> None:
        self.session = session
        self.connected = False
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def connect(self) -> None:
        self.connected = True

    async def list_tools(self) -> list[MCPToolDefinition]:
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
        return {
            "structured_content": getattr(result, "structuredContent", None),
            "is_error": bool(getattr(result, "isError", False)),
        }

    async def close(self) -> None:
        return None


def _llm_response(content: str | None = None, *tool_calls: object) -> object:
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
def fake_driver(monkeypatch: pytest.MonkeyPatch) -> _FakeDriver:
    driver = _FakeDriver()
    monkeypatch.setattr(
        tools_module.AsyncGraphDatabase,
        "driver",
        lambda *_args, **_kwargs: driver,
    )
    monkeypatch.setattr(
        tools_module.settings,
        "neo4j_password",
        SecretStr("integration-test-password"),
    )
    return driver


def _assert_action_response(
    response: object,
    tool_name: str,
    expected_status: str,
) -> dict[str, object]:
    assert response.isError is False  # type: ignore[attr-defined]
    structured = response.structuredContent  # type: ignore[attr-defined]
    assert isinstance(structured, dict)

    schema = ACTION_TOOL_SCHEMAS[tool_name]["output_schema"]
    properties = schema["properties"]
    required = schema["required"]
    assert isinstance(properties, dict)
    assert isinstance(required, list)
    assert set(required) <= structured.keys()
    assert structured.keys() <= properties.keys()
    assert structured["status"] == expected_status

    for name, value in structured.items():
        property_schema = properties[name]
        assert isinstance(property_schema, dict)
        if property_schema["type"] == "string":
            assert isinstance(value, str)
        if "enum" in property_schema:
            assert value in property_schema["enum"]

    return structured


@pytest.mark.asyncio
async def test_all_actions_execute_successfully_through_mcp(fake_driver: _FakeDriver) -> None:
    async with create_connected_server_and_client_session(create_server()) as session:
        tools = await session.list_tools()
        expected_tool_names = {
            "assign_work_item",
            "update_work_item_status",
            "create_work_item",
        }
        assert len(tools.tools) == len(expected_tool_names)
        assert {tool.name for tool in tools.tools} == expected_tool_names
        for tool in tools.tools:
            metadata = ACTION_TOOL_SCHEMAS[tool.name]
            assert tool.description == metadata["description"]
            assert tool.inputSchema == metadata["input_schema"]

        assignment = await session.call_tool(
            "assign_work_item",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
            },
        )
        status_update = await session.call_tool(
            "update_work_item_status",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "status": "In Progress",
            },
        )
        creation = await session.call_tool(
            "create_work_item",
            {
                "project_id": "atlas",
                "title": "Upgrade Angular",
                "description": "Modernize the frontend.",
            },
        )

    assert _assert_action_response(assignment, "assign_work_item", "success") == {
        "status": "success",
        "work_item_id": "PBI-102",
        "assignee_id": "alice",
        "message": "Work item assigned successfully.",
    }
    assert _assert_action_response(
        status_update,
        "update_work_item_status",
        "success",
    ) == {
        "status": "success",
        "work_item_id": "PBI-102",
        "new_status": "In Progress",
        "message": "Work item status updated successfully.",
    }
    assert _assert_action_response(creation, "create_work_item", "success") == {
        "status": "success",
        "work_item_id": "PBI-103",
        "title": "Upgrade Angular",
        "message": "Work item created successfully.",
    }
    assert fake_driver.work_items["PBI-102"]["assignee_id"] == "alice"
    assert fake_driver.work_items["PBI-102"]["status"] == "In Progress"
    assert fake_driver.work_items["PBI-103"]["status"] == "Backlog"
    assert all(db_session.closed for db_session in fake_driver.sessions)


@pytest.mark.asyncio
async def test_informational_retrieval_is_read_only_and_actions_use_mcp(
    fake_driver: _FakeDriver,
) -> None:
    configuration = Settings(
        neo4j_database="atlas-test",
        embedding_provider="openai",
        embedding_model="test-embedding-model",
        qdrant_collection="atlas-documents",
    )
    graph_reader = Neo4jKnowledgeGraphReader(configuration, driver=fake_driver)  # type: ignore[arg-type]
    qdrant = _FakeQdrantClient()
    rag_reader = QdrantRAGReader(
        configuration,
        openai_client=_FakeEmbeddingClient(),  # type: ignore[arg-type]
        qdrant_client=qdrant,  # type: ignore[arg-type]
    )
    action_arguments = {
        "project_id": "atlas",
        "title": "Upgrade Angular",
        "description": "Modernize the Atlas frontend.",
    }
    llm = _FakeLLM(
        _llm_response(
            None,
            _tool_call("search_documents", {"query": "Atlas overview"}, "rag-call"),
            _tool_call("get_project", {"project_id": "atlas"}, "project-call"),
            _tool_call("get_work_item", {"work_item_id": "PBI-102"}, "work-item-call"),
            _tool_call(
                "list_project_technologies",
                {"project_id": "atlas"},
                "technology-call",
            ),
        ),
        _llm_response("Retrieved the Atlas information."),
        _llm_response(
            None,
            _tool_call("create_work_item", action_arguments, "create-call"),
        ),
    )
    graph_state_before = (
        set(fake_driver.projects),
        set(fake_driver.people),
        deepcopy(fake_driver.work_items),
        deepcopy(fake_driver.technologies),
    )
    corpus_before = deepcopy(qdrant.corpus)

    async with create_connected_server_and_client_session(create_server()) as session:
        mcp_client = _InProcessMCPClient(session)
        graph = build_informational_agent_graph(
            llm_client=llm,
            rag_reader=rag_reader,
            knowledge_graph_reader=graph_reader,
            model=configuration.llm_model,
            mcp_client=mcp_client,
        )
        await graph.ainvoke({"user_input": "Retrieve the Atlas project and its documentation."})

        assert fake_driver.read_operations == [
            "get_project",
            "get_work_item",
            "list_project_technologies",
        ]
        assert fake_driver.transaction_queries == []
        assert qdrant.calls == ["query_points"]
        assert qdrant.corpus == corpus_before
        assert graph_state_before == (
            set(fake_driver.projects),
            set(fake_driver.people),
            fake_driver.work_items,
            fake_driver.technologies,
        )
        assert mcp_client.calls == []

        await graph.ainvoke({"user_input": "Create the requested Atlas work item."})

    assert mcp_client.calls == [("create_work_item", action_arguments)]
    assert set(fake_driver.work_items) == {"PBI-102", "PBI-103"}
    assert fake_driver.work_items["PBI-103"] == {
        "project_id": "atlas",
        "title": "Upgrade Angular",
        "description": "Modernize the Atlas frontend.",
        "status": "Backlog",
        "assignee_id": None,
    }
    assert any("CREATE (work_item:WorkItem {" in query for query in fake_driver.transaction_queries)
    assert fake_driver.read_operations == [
        "get_project",
        "get_work_item",
        "list_project_technologies",
    ]
    assert qdrant.corpus == corpus_before


@pytest.mark.asyncio
async def test_invalid_action_input_returns_contract_failure_without_database_access(
    fake_driver: _FakeDriver,
) -> None:
    async with create_connected_server_and_client_session(create_server()) as session:
        response = await session.call_tool(
            "update_work_item_status",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "status": "Unknown",
            },
        )

    result = _assert_action_response(response, "update_work_item_status", "failure")
    assert result["work_item_id"] == "PBI-102"
    assert "status" in str(result["message"]).lower()
    assert fake_driver.sessions == []


@pytest.mark.asyncio
async def test_missing_work_item_returns_failure_through_mcp(fake_driver: _FakeDriver) -> None:
    async with create_connected_server_and_client_session(create_server()) as session:
        response = await session.call_tool(
            "assign_work_item",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-999",
                "assignee_id": "alice",
            },
        )

    result = _assert_action_response(response, "assign_work_item", "failure")
    assert result["work_item_id"] == "PBI-999"
    assert "Work item not found" in str(result["message"])
    assert len(fake_driver.sessions) == 1
    assert all(db_session.closed for db_session in fake_driver.sessions)


@pytest.mark.asyncio
async def test_persistence_failure_returns_safe_mcp_failure(fake_driver: _FakeDriver) -> None:
    fake_driver.persistence_failure = True

    async with create_connected_server_and_client_session(create_server()) as session:
        response = await session.call_tool(
            "assign_work_item",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
            },
        )

    result = _assert_action_response(response, "assign_work_item", "failure")
    assert result["work_item_id"] == "PBI-102"
    assert result["message"] == "Unable to complete the work-item assignment."
    assert "simulated Neo4j" not in str(result["message"])
    assert fake_driver.work_items["PBI-102"]["assignee_id"] is None
    assert len(fake_driver.sessions) == 1
    assert all(db_session.closed for db_session in fake_driver.sessions)


@pytest.mark.asyncio
async def test_create_work_item_missing_project_returns_failure_without_persisting(
    fake_driver: _FakeDriver,
) -> None:
    fake_driver.projects.clear()

    async with create_connected_server_and_client_session(create_server()) as session:
        response = await session.call_tool(
            "create_work_item",
            {
                "project_id": "atlas",
                "title": "Upgrade Angular",
                "description": "Modernize the frontend.",
            },
        )

    result = _assert_action_response(response, "create_work_item", "failure")
    assert "Project not found" in str(result["message"])
    assert set(fake_driver.work_items) == {"PBI-102"}
    assert len(fake_driver.sessions) == 1
    assert all(db_session.closed for db_session in fake_driver.sessions)


@pytest.mark.asyncio
async def test_status_update_missing_work_item_returns_failure_and_closes_session(
    fake_driver: _FakeDriver,
) -> None:
    original_status = fake_driver.work_items["PBI-102"]["status"]

    async with create_connected_server_and_client_session(create_server()) as session:
        response = await session.call_tool(
            "update_work_item_status",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-999",
                "status": "Done",
            },
        )

    result = _assert_action_response(response, "update_work_item_status", "failure")
    assert result["work_item_id"] == "PBI-999"
    assert "Work item not found" in str(result["message"])
    assert fake_driver.work_items["PBI-102"]["status"] == original_status
    assert len(fake_driver.sessions) == 1
    assert all(db_session.closed for db_session in fake_driver.sessions)
