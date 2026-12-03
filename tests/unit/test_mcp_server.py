from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from projectops_mcp import server as server_module
from projectops_mcp.schemas import ACTION_TOOL_SCHEMAS
from projectops_mcp.server import create_server


@pytest.mark.asyncio
async def test_server_exposes_catalog_metadata_through_mcp_list_tools() -> None:
    async with create_connected_server_and_client_session(create_server()) as session:
        result = await session.list_tools()

    tools_by_name = {tool.name: tool for tool in result.tools}
    assert len(result.tools) == 3
    assert set(tools_by_name) == set(ACTION_TOOL_SCHEMAS)

    for name, metadata in ACTION_TOOL_SCHEMAS.items():
        tool = tools_by_name[name]
        assert isinstance(tool.description, str) and tool.description.strip()
        assert tool.description == metadata["description"]
        assert tool.inputSchema == metadata["input_schema"]


@pytest.mark.parametrize(
    ("name", "arguments", "result"),
    [
        (
            "assign_work_item",
            {
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "assignee_id": "alice",
            },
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
                "project_id": "atlas",
                "work_item_id": "PBI-102",
                "status": "In Progress",
            },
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
                "project_id": "atlas",
                "title": "Upgrade Angular",
                "description": "Modernize the frontend.",
                "status": "Backlog",
            },
            {
                "status": "success",
                "work_item_id": "PBI-103",
                "title": "Upgrade Angular",
                "message": "Work item created successfully.",
            },
        ),
    ],
)
@pytest.mark.asyncio
async def test_server_dispatches_registered_action_tools(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    arguments: dict[str, object],
    result: dict[str, object],
) -> None:
    handler = AsyncMock(return_value=result)
    monkeypatch.setattr(server_module, name, handler)

    async with create_connected_server_and_client_session(create_server()) as session:
        response = await session.call_tool(name, arguments)

    assert response.isError is False
    assert response.structuredContent == result
    handler.assert_awaited_once_with(arguments)
