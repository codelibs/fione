"""Database imports over the REST API, the runner and MCP: who may, and that no setting of a
connection is ever given out."""

import json
from contextlib import closing

import pytest
from test_mcp import bearer, call, post, rpc

from api_helpers import ASSISTANT_OFF, add_user, connect, wait_job
from database_fakes import HOST, SECRET, USER, connections
from fione.auth.roles import ProjectAccess, Role
from fione.jobs import store
from fione.projects import service as projects
from fione.tools import list_tools

BODY = {"connection": "sales", "query": "SELECT 1", "name": "d", "type": "train"}


def setup(client):
    owner = add_user(client, "ed", Role.EDITOR)
    reader = add_user(client, "vi", Role.EDITOR)
    with closing(connect(client)) as conn:
        project = projects.create_project(conn, owner, "P").id
        projects.share_project(conn, owner, project, "vi", ProjectAccess.VIEWER)
    return owner, reader, project


def jobs(client, project):
    with closing(connect(client)) as conn:
        return store.list_jobs(conn, project)


def test_listing_and_queueing(make_client):
    client = make_client(database_connections=connections())
    owner, reader, project = setup(client)
    headers = bearer(client, owner)
    base = f"/api/v1/projects/{project}"
    listed = client.get(f"{base}/database-connections", headers=headers)
    assert listed.json() == [{"name": "sales"}, {"name": "shop"}]
    r = client.post(f"{base}/jobs/database-import", json=BODY, headers=headers)
    assert r.status_code == 201, r.text
    assert r.json()["kind"] == "database_import" and r.json()["payload"] == BODY
    for response in (listed, r, client.get("/api/v1/jobs", headers=headers)):
        assert not any(value in response.text for value in (SECRET, HOST, USER))
    for change in ({"connection": "nope"}, {"query": "DROP TABLE t"}, {"type": "x"}, {"host": "h"}):
        bad = client.post(f"{base}/jobs/database-import", json=BODY | change, headers=headers)
        assert bad.status_code == 422, (change, bad.text)
    viewer = bearer(client, reader)
    assert client.get(f"{base}/database-connections", headers=viewer).status_code == 403
    r = client.post(f"{base}/jobs/database-import", json=BODY, headers=viewer)
    assert r.status_code == 403
    assert len(jobs(client, project)) == 1


def test_a_worker_connects_with_the_settings(make_client, tmp_path):
    """Through the runner and a worker process: nothing listens on port 1."""
    settings = connections(host="127.0.0.1", port=1, tls="off")
    client = make_client(database_connections=settings, start_runner=True)
    owner, _, project = setup(client)
    headers = bearer(client, owner)
    url = f"/api/v1/projects/{project}/jobs/database-import"
    for connection in ("sales", "shop"):
        r = client.post(url, json=BODY | {"connection": connection}, headers=headers)
        job = wait_job(client, r.json()["id"], headers)
        assert job["status"] == "failed", job
        assert job["message"].startswith(
            f"could not connect to the database of connection '{connection}'"
        )
        log = (tmp_path / "data" / "jobs" / f"{job['id']}.log").read_text()
        assert "could not connect" in log and SECRET not in log


@pytest.fixture
def mcp(make_client):
    client = make_client(
        mcp_enabled=True,
        mcp_write_enabled=True,
        database_connections=connections(),
        **ASSISTANT_OFF,
    )
    return client, *setup(client)


def test_the_mcp_tool(mcp):
    client, owner, reader, project = mcp
    headers = bearer(client, owner)
    listed = post(client, rpc("tools/list"), headers).json()["result"]["tools"]
    (tool,) = [t for t in listed if t["name"] == "import_from_database"]
    assert tool["annotations"]["readOnlyHint"] is False
    # only for MCP: the assistant in the chat never gets it
    assert "import_from_database" not in {t["function"]["name"] for t in list_tools()}

    def tool_call(headers, **arguments):
        arguments = {"project_id": project, **arguments}
        return call(client, headers, "import_from_database", arguments)

    names = tool_call(headers)
    assert names["structuredContent"]["connections"] == ["sales", "shop"]
    queued = tool_call(headers, **BODY)
    (job,) = jobs(client, project)
    assert queued["structuredContent"]["job_id"] == job.id and job.payload == BODY
    for result in (names, queued):
        assert not any(value in json.dumps(result) for value in (SECRET, HOST, USER))
    missing = tool_call(headers, connection="sales")
    assert missing["isError"] and missing["content"][0]["text"] == "missing argument 'query'"
    unknown = tool_call(headers, **BODY | {"connection": "nope"})
    assert unknown["content"][0]["text"] == "unknown database connection"
    refused = tool_call(bearer(client, reader), **BODY)
    assert refused["content"][0]["text"] == "write access to the project is required"
    assert len(jobs(client, project)) == 1


def test_the_query_is_not_logged(mcp, caplog):
    client, owner, _, project = mcp
    arguments = {"project_id": project, **BODY, "query": "SELECT 'a-cell-value'"}
    with caplog.at_level("INFO", logger="fione.tools"):
        call(client, bearer(client, owner), "import_from_database", arguments)
    assert "tool=import_from_database" in caplog.text and "a-cell-value" not in caplog.text
