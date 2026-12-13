"""The operation history: who changed what, and which tools MCP clients called."""

import json

from api_helpers import CSV, PW, add_user, connect, login
from fione import db, history
from fione.auth import service as auth_service
from fione.auth.roles import Role, Scope

HISTORY = "/api/v1/system/history"


def rows(client) -> list[dict]:
    conn = connect(client)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM operation_history ORDER BY id")]
    finally:
        conn.close()


def signed_in(client, username="ed", role=Role.EDITOR) -> dict:
    add_user(client, username, role)
    return {"X-CSRF-Token": login(client, username)}


def token_for(client, username="ed", role=Role.EDITOR) -> str:
    user = add_user(client, username, role)
    conn = connect(client)
    try:
        return auth_service.create_token(conn, user.id, "t")[1]
    finally:
        conn.close()


def rpc(client, token, method, params=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers={"Authorization": f"Bearer {token}"})


def test_an_api_change_is_recorded_by_its_route_template(client):
    headers = signed_in(client)
    project = client.post("/api/v1/projects", json={"name": "p"}, headers=headers).json()
    dataset = client.post(
        f"/api/v1/projects/{project['id']}/datasets",
        data={"name": "d", "type": "train"},
        files={"file": ("a.csv", CSV)},
        headers=headers,
    ).json()
    client.delete(f"/api/v1/projects/{project['id']}/datasets/{dataset['id']}", headers=headers)

    recorded = rows(client)
    sign_in, created, uploaded, deleted = recorded
    assert sign_in["action"] == "POST /api/v1/auth/login"
    assert created["action"] == "POST /api/v1/projects"
    assert (created["username"], created["via"], created["outcome"]) == ("ed", "api", "201")
    assert uploaded["action"] == "POST /api/v1/projects/{project_id}/datasets"
    assert uploaded["project_id"] == project["id"]
    assert deleted["action"] == "DELETE /api/v1/projects/{project_id}/datasets/{dataset_id}"
    assert json.loads(deleted["detail"]) == {"dataset_id": str(dataset["id"])}


def test_reads_and_unidentified_requests_are_not_recorded(client):
    signed_in(client)
    before = len(rows(client))
    assert client.get("/api/v1/projects").status_code == 200
    assert client.get("/").status_code == 200
    client.cookies.clear()
    assert client.post("/api/v1/projects", json={"name": "p"}).status_code == 401
    wrong = client.post("/api/v1/auth/login", json={"username": "ed", "password": "not-it-at-all"})
    assert wrong.status_code == 401
    assert len(rows(client)) == before


def test_a_refused_change_is_recorded_with_its_status(client):
    headers = signed_in(client, "vi", Role.VIEWER)
    assert client.post("/api/v1/projects", json={"name": "p"}, headers=headers).status_code == 403
    assert rows(client)[-1]["outcome"] == "403"


def test_a_web_form_is_recorded(client):
    add_user(client, "ed")
    token = login(client, "ed")
    client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    last = rows(client)[-1]
    assert (last["via"], last["action"], last["username"]) == ("web", "POST /logout", "ed")


def test_an_mcp_tool_call_is_one_row_without_the_data(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True)
    token = token_for(client)
    rpc(client, token, "initialize")
    rpc(client, token, "tools/list")
    assert rows(client) == []
    params = {"name": "create_project", "arguments": {"name": "p"}}
    rpc(client, token, "tools/call", params)
    project_id = client.get(
        "/api/v1/projects", headers={"Authorization": f"Bearer {token}"}
    ).json()[0]["id"]
    arguments = {"project_id": project_id, "name": "d", "csv_text": "secret,b\n1,2\n"}
    rpc(client, token, "tools/call", {"name": "upload_dataset", "arguments": arguments})
    rpc(client, token, "tools/call", {"name": "nothing_here", "arguments": {}})

    created, uploaded, unknown = rows(client)
    assert (created["via"], created["action"], created["outcome"]) == (
        "mcp",
        "create_project",
        "ok",
    )
    assert uploaded["project_id"] == project_id
    assert "secret" not in uploaded["detail"]
    assert unknown["outcome"] == "error"


def test_a_one_time_upload_url_is_recorded_without_its_token(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True)
    token = token_for(client)
    call = {"name": "create_project", "arguments": {"name": "p"}}
    project_id = rpc(client, token, "tools/call", call).json()["result"]["structuredContent"][
        "project_id"
    ]
    call = {
        "name": "create_upload_url",
        "arguments": {"project_id": project_id, "name": "d", "type": "train"},
    }
    result = rpc(client, token, "tools/call", call).json()["result"]["structuredContent"]
    secret = result["url"].rsplit("/", 1)[1]
    assert client.put(f"/api/v1/uploads/{secret}", content=CSV).status_code == 201

    last = rows(client)[-1]
    assert (last["action"], last["username"]) == ("PUT /api/v1/uploads/{token}", "ed")
    assert secret not in json.dumps(rows(client))


def test_a_failing_history_never_fails_the_request(client, monkeypatch, caplog):
    headers = signed_in(client)

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(history, "record", broken)
    assert client.post("/api/v1/projects", json={"name": "p"}, headers=headers).status_code == 201
    assert "operation history" in caplog.text


def test_old_rows_are_pruned_and_a_deleted_user_stays(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    db.migrate(conn)
    user = auth_service.create_user(conn, "gone", PW, Role.EDITOR)
    history.record(conn, user, "api", "POST /a", retention_days=1)
    conn.execute("UPDATE operation_history SET ts = ts - 2 * 86400")
    history.record(conn, user, "api", "POST /b", retention_days=1)
    auth_service.delete_user(conn, user.id, actor_id=0)
    kept = conn.execute("SELECT user_id, username, action FROM operation_history").fetchall()
    assert [tuple(r) for r in kept] == [(None, "gone", "POST /b")]
    conn.close()


def test_history_is_for_administrators(client):
    headers = signed_in(client)
    client.post("/api/v1/projects", json={"name": "p"}, headers=headers)
    assert client.get(HISTORY).status_code == 403
    assert client.get("/admin/history").status_code == 403
    client.cookies.clear()
    signed_in(client, "boss", Role.ADMIN)

    answer = client.get(HISTORY, params={"limit": 2, "offset": 1}).json()
    assert answer["total"] == 3
    assert [item["action"] for item in answer["items"]] == [
        "POST /api/v1/projects",
        "POST /api/v1/auth/login",
    ]
    assert answer["items"][0]["username"] == "ed"
    page = client.get("/admin/history")
    assert page.status_code == 200
    assert "POST /api/v1/projects" in page.text


def test_what_a_token_lacks_the_scope_for_is_recorded_as_refused(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True)
    user = add_user(client, "ed")
    conn = connect(client)
    try:
        token = auth_service.create_token(conn, user.id, "t", scopes={Scope.READ})[1]
    finally:
        conn.close()
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post("/api/v1/projects", json={"name": "p"}, headers=headers).status_code == 403
    rpc(client, token, "tools/call", {"name": "create_project", "arguments": {"name": "p"}})

    assert [(r["via"], r["outcome"]) for r in rows(client)] == [("api", "403"), ("mcp", "error")]


def test_a_string_sent_under_the_wrong_name_is_not_kept(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True)
    token = token_for(client)
    data = "secret,b\n1,2\n"
    for name, arguments in (
        ("upload_dataset", {"project_id": "x", "name": "d", "type": "train", "data": data}),
        ("predict", {"project_id": "x", "model_id": 1, "rows": data}),
        ("nothing_here", {"anything": data}),
    ):
        rpc(client, token, "tools/call", {"name": name, "arguments": arguments})

    uploaded, predicted, unknown = [json.loads(r["detail"]) for r in rows(client)]
    assert "secret" not in json.dumps(rows(client))
    assert (uploaded["name"], uploaded["type"]) == ("d", "train")  # what the tool declares
    assert uploaded["data"] == predicted["rows"] == unknown["anything"] == f"<{len(data)} chars>"
