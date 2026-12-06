"""MCP-boundary integration tests for action execution."""

from __future__ import annotations

from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import SecretStr

from projectops_mcp import tools as tools_module
from projectops_mcp.schemas import ACTION_TOOL_SCHEMAS
from projectops_mcp.server import create_server


class _RecordResult:
    def __init__(self, record: dict[str, object] | None) -> None:
        self.record = record

    async def single(self) -> dict[str, object] | None:
        return self.record


class _FakeTransaction:
    def __init__(self, driver: _FakeDriver) -> None:
        self.driver = driver

    async def run(self, query: str, **parameters: object) -> _RecordResult:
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
        self.persistence_failure = False
        self.sessions: list[_FakeSession] = []

    def session(self, *, database: str) -> _FakeSession:
        session = _FakeSession(self, database)
        self.sessions.append(session)
        return session

    async def close(self) -> None:
        return None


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
