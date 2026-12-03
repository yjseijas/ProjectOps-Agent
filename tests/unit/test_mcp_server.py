import pytest

from projectops_mcp.server import create_server


@pytest.mark.asyncio
async def test_server_exposes_the_three_action_tools() -> None:
    server = create_server()

    tools = await server.list_tools()

    tools_by_name = {tool.name: tool for tool in tools}
    assert {
        "assign_work_item",
        "update_work_item_status",
        "create_work_item",
    } <= tools_by_name.keys()

    expected_parameters = {
        "assign_work_item": {
            "project_id": "string",
            "work_item_id": "string",
            "assignee_id": "string",
        },
        "update_work_item_status": {
            "project_id": "string",
            "work_item_id": "string",
            "status": "string",
        },
        "create_work_item": {
            "project_id": "string",
            "title": "string",
            "description": "string",
            "status": "string",
        },
    }

    for name, expected_types in expected_parameters.items():
        tool = tools_by_name[name]
        assert getattr(tool, "description", "").strip()
        input_schema = getattr(tool, "parameters", None)
        if input_schema is None:
            input_schema = getattr(tool, "inputSchema", None)
        if input_schema is not None:
            if hasattr(input_schema, "model_dump"):
                input_schema = input_schema.model_dump(by_alias=True, exclude_none=True)
            assert isinstance(input_schema, dict)
            properties = input_schema.get("properties")
            assert isinstance(properties, dict)
            assert set(expected_types) == set(properties)
            for parameter, expected_type in expected_types.items():
                parameter_schema = properties[parameter]
                if hasattr(parameter_schema, "model_dump"):
                    parameter_schema = parameter_schema.model_dump(by_alias=True, exclude_none=True)
                assert isinstance(parameter_schema, dict)
                assert parameter_schema.get("type") == expected_type or parameter_schema.get(
                    "anyOf"
                )
