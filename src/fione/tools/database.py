"""The MCP tool that makes a dataset from a query on a configured database. For MCP clients only,
like the other action tools; it names the connections and never gives their settings."""

from fione.projects import databases
from fione.projects.service import DatasetType
from fione.tools.actions import _PROJECT, _schema, _writable
from fione.tools.registry import Tool, ToolContext, ToolError, register_action


def _import_from_database(ctx: ToolContext, args: dict) -> dict:
    project_id = args["project_id"]
    _writable(ctx, project_id)
    if ctx.settings is None:
        raise ToolError("database imports are not available")
    if "connection" not in args:
        return {"connections": databases.names(ctx.conn, ctx.settings, project_id)}
    if missing := [k for k in ("query", "name", "type") if k not in args]:
        raise ToolError(f"missing argument '{missing[0]}'")
    try:
        job = databases.submit_import(
            ctx.conn,
            ctx.settings,
            ctx.user,
            project_id,
            args["connection"],
            args["query"],
            args["name"],
            args["type"],
        )
    except databases.ImportRefused as e:  # fixed texts: no data in them
        raise ToolError(str(e)) from None
    return {"job_id": job.id, "status": job.status.value}


register_action(
    Tool(
        "import_from_database",
        "Queue a job making a dataset from one SELECT on a configured database; its result "
        "has dataset_id. Without connection: lists the connection names.",
        _schema(
            {
                "project_id": _PROJECT,
                "connection": {"type": "string"},
                "query": {"type": "string"},
                "name": {"type": "string"},
                "type": {"type": "string", "enum": [t.value for t in DatasetType]},
            },
            ["project_id"],
        ),
        False,
        _import_from_database,
    )
)
