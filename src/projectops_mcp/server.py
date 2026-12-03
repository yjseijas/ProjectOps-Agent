"""Independently runnable MCP server for ProjectOps action tools."""

from typing import Literal

from projectops_mcp.tools import (
    assign_work_item,
    create_work_item,
    update_work_item_status,
)


def create_server():
    """Create the MCP server and register the existing action implementations."""
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("ProjectOps Actions")

    @server.tool(
        name="assign_work_item",
        description="Assign an existing Atlas work item to an existing person.",
    )
    async def assign_work_item_tool(
        project_id: str,
        work_item_id: str,
        assignee_id: str,
    ) -> dict[str, object]:
        return await assign_work_item(
            {
                "project_id": project_id,
                "work_item_id": work_item_id,
                "assignee_id": assignee_id,
            }
        )

    @server.tool(
        name="update_work_item_status",
        description="Update the status of an existing Atlas work item.",
    )
    async def update_work_item_status_tool(
        project_id: str,
        work_item_id: str,
        status: Literal["Backlog", "In Progress", "Done", "Blocked"],
    ) -> dict[str, object]:
        return await update_work_item_status(
            {
                "project_id": project_id,
                "work_item_id": work_item_id,
                "status": status,
            }
        )

    @server.tool(
        name="create_work_item",
        description="Create an Atlas work item, optionally with an initial status.",
    )
    async def create_work_item_tool(
        project_id: str,
        title: str,
        description: str,
        status: Literal["Backlog", "In Progress", "Done", "Blocked"] = "Backlog",
    ) -> dict[str, object]:
        return await create_work_item(
            {
                "project_id": project_id,
                "title": title,
                "description": description,
                "status": status,
            }
        )

    return server


def main() -> None:
    """Run the action server over stdio."""
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
