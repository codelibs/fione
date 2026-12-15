"""The operation history: who changed what, and which tools MCP clients called."""

import json
from types import SimpleNamespace

from starlette.requests import Request

from api_helpers import CSV, PW, add_user, connect, login
from fione import db, history
from fione.auth import service as auth_service
from fione.auth.roles import Role, Scope
from fione.web import admin_ui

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


# --- what a security change was about -----------------------------------------------------

NEW_PASSWORD = "another-password-9"


def changed(client) -> list[dict]:
    """The row of every recorded change but the sign-ins."""
    return [row for row in rows(client) if not row["action"].endswith("/login")]


def changes(client) -> list[tuple[str, dict]]:
    """(action, detail) of every recorded change but the sign-ins."""
    return [(row["action"], json.loads(row["detail"])) for row in changed(client)]


def test_a_security_change_through_the_api_says_what_it_was_about(client):
    viewer = add_user(client, "vi", Role.VIEWER)
    headers = signed_in(client, "boss", Role.ADMIN)
    pid = client.post("/api/v1/projects", json={"name": "p"}, headers=headers).json()["id"]
    share = f"/api/v1/projects/{pid}/share"
    client.post(share, json={"username": "vi", "access": "editor"}, headers=headers)
    client.delete(f"{share}/vi", headers=headers)
    new = {"username": "new", "password": PW, "role": "viewer"}
    uid = client.post("/api/v1/users", json=new, headers=headers).json()["id"]
    client.patch(f"/api/v1/users/{uid}", json={"role": "editor"}, headers=headers)
    client.patch(f"/api/v1/users/{uid}", json={"password": NEW_PASSWORD}, headers=headers)
    made = client.post(
        "/api/v1/tokens", json={"name": "nightly   job", "scopes": ["write"]}, headers=headers
    ).json()
    client.delete(f"/api/v1/tokens/{made['id']}", headers=headers)
    conn = connect(client)
    try:
        theirs = auth_service.create_token(conn, viewer.id, "theirs", scopes=[])[0]
    finally:
        conn.close()
    client.delete(f"/api/v1/tokens/{theirs.id}", headers=headers)

    own = {"token_id": made["id"], "token_name": "nightly job", "scopes": "read write"}
    route = "/api/v1/projects/{project_id}/share"
    assert changes(client)[1:] == [
        (f"POST {route}", {"user": "vi", "access": "editor"}),
        (f"DELETE {route}/{{username}}", {"user": "vi", "access": "editor"}),
        ("POST /api/v1/users", {"user": "new", "role": "viewer"}),
        ("PATCH /api/v1/users/{user_id}", {"user_id": str(uid), "user": "new", "role": "editor"}),
        (
            "PATCH /api/v1/users/{user_id}",
            {"user_id": str(uid), "user": "new", "password_reset": True},
        ),
        ("POST /api/v1/tokens", own),
        ("DELETE /api/v1/tokens/{token_id}", own | {"token_id": str(made["id"])}),
        (
            "DELETE /api/v1/tokens/{token_id}",
            {"token_id": str(theirs.id), "token_name": "theirs", "scopes": "read", "user": "vi"},
        ),
    ]
    assert [(r["username"], r["via"], r["outcome"], r["project_id"]) for r in changed(client)] == [
        ("boss", "api", outcome, project)
        for outcome, project in [
            ("201", None),  # the project itself
            ("204", pid),
            ("204", pid),
            ("201", None),
            ("200", None),
            ("200", None),
            ("201", None),
            ("204", None),
            ("204", None),
        ]
    ]
    kept = json.dumps(rows(client))
    assert NEW_PASSWORD not in kept and PW not in kept and made["token"] not in kept


def test_a_role_and_a_password_changed_at_once_are_both_named(client):
    other = add_user(client, "vi", Role.VIEWER)
    headers = signed_in(client, "boss", Role.ADMIN)
    body = {"role": "editor", "password": NEW_PASSWORD}
    assert client.patch(f"/api/v1/users/{other.id}", json=body, headers=headers).status_code == 200
    detail = {"user_id": str(other.id), "user": "vi", "role": "editor", "password_reset": True}
    assert changes(client) == [("PATCH /api/v1/users/{user_id}", detail)]


def test_removing_a_member_under_another_case_changes_nothing_and_is_recorded(client):
    add_user(client, "vi", Role.VIEWER)
    add_user(client, "boss", Role.ADMIN)
    csrf = login(client, "boss")
    headers = {"X-CSRF-Token": csrf}
    pid = client.post("/api/v1/projects", json={"name": "p"}, headers=headers).json()["id"]
    share = f"/api/v1/projects/{pid}/share"
    client.post(share, json={"username": "vi", "access": "viewer"}, headers=headers)

    assert client.delete(f"{share}/VI", headers=headers).status_code == 404
    form = {"csrf_token": csrf, "username": "Vi"}
    assert client.post(f"/projects/{pid}/members/remove", data=form).status_code == 404

    last = changed(client)[-2:]
    assert [(r["outcome"], r["via"], json.loads(r["detail"])) for r in last] == [
        ("404", "api", {}),
        ("404", "web", {}),
    ]
    members = client.get(f"/api/v1/projects/{pid}", headers=headers).json()["members"]
    assert [m["username"] for m in members] == ["vi"]


def test_a_refused_security_change_names_no_target(client):
    headers = signed_in(client, "boss", Role.ADMIN)
    pid = client.post("/api/v1/projects", json={"name": "p"}, headers=headers).json()["id"]
    share = f"/api/v1/projects/{pid}/share"
    body = {"username": "ghost", "access": "editor"}
    assert client.post(share, json=body, headers=headers).status_code == 422
    assert client.delete(f"{share}/ghost", headers=headers).status_code == 404
    assert [detail for _, detail in changes(client)[1:]] == [{}, {}]


def test_the_first_administrator_is_recorded_by_name(make_client):
    client = make_client(setup_token="setup-token-for-the-test")
    body = {"username": "root", "password": PW, "setup_token": "setup-token-for-the-test"}
    assert client.post("/api/v1/auth/first-admin", json=body).status_code == 200
    assert changes(client) == [("POST /api/v1/auth/first-admin", {"user": "root", "role": "admin"})]
    assert "setup-token-for-the-test" not in json.dumps(rows(client))


def test_a_security_change_through_the_web_says_what_it_was_about(client, monkeypatch):
    add_user(client, "vi", Role.VIEWER)
    add_user(client, "boss", Role.ADMIN)
    csrf = login(client, "boss")

    def post(url, **form):
        r = client.post(url, data={"csrf_token": csrf, **form}, follow_redirects=False)
        assert r.status_code == 303, r.text

    made = client.post("/api/v1/projects", json={"name": "p"}, headers={"X-CSRF-Token": csrf})
    pid = made.json()["id"]
    post(f"/projects/{pid}/members", username="vi", access="viewer")
    post(f"/projects/{pid}/members/remove", username="vi")
    post("/admin/users", username="new", password=PW, role="viewer")
    conn = connect(client)
    try:
        uid = next(u.id for u in auth_service.list_users(conn) if u.username == "new")
    finally:
        conn.close()
    post(f"/admin/users/{uid}/role", role="editor")
    post(f"/admin/users/{uid}/password", password=NEW_PASSWORD)
    post("/account/tokens", name="laptop", train="on")
    conn = connect(client)
    try:
        users = auth_service.list_users(conn)
        (token,) = [t for u in users for t in auth_service.list_tokens(conn, u.id)]
    finally:
        conn.close()
    post(f"/account/tokens/{token.id}/revoke")
    post("/admin/system/mcp", name="mcp_write", enabled="false")
    connection = {
        "name": "warehouse",
        "kind": "postgresql",
        "host": "db.example.com",
        "port": "",
        "database": "sales",
        "user": "reader",
        "password": "database-secret-7",
        "tls": "verify",
        "timeout_secs": "300",
    }
    post("/admin/databases", **connection)
    post("/admin/databases/1", **connection)
    post("/admin/databases/1/delete")
    monkeypatch.setattr(admin_ui, "needs_consent", lambda request: True)
    monkeypatch.setattr(admin_ui, "llm_status", lambda request: SimpleNamespace(host="llm.invalid"))
    post("/admin/setup/assistant", host="llm.invalid")

    found = changed(client)[1:]
    assert {(r["username"], r["via"], r["outcome"]) for r in found} == {("boss", "web", "303")}
    assert [r["project_id"] for r in found] == [pid, pid] + [None] * 10
    mine = {"token_id": token.id, "token_name": "laptop", "scopes": "read train"}
    assert changes(client)[1:] == [
        ("POST /projects/{pid}/members", {"user": "vi", "access": "viewer"}),
        ("POST /projects/{pid}/members/remove", {"user": "vi", "access": "viewer"}),
        ("POST /admin/users", {"user": "new", "role": "viewer"}),
        ("POST /admin/users/{uid}/role", {"uid": str(uid), "user": "new", "role": "editor"}),
        (
            "POST /admin/users/{uid}/password",
            {"uid": str(uid), "user": "new", "password_reset": True},
        ),
        ("POST /account/tokens", mine),
        ("POST /account/tokens/{tid}/revoke", mine | {"tid": str(token.id)}),
        ("POST /admin/system/mcp", {"switch": "mcp_write", "enabled": False}),
        ("POST /admin/databases", {"connection": "warehouse"}),
        ("POST /admin/databases/{cid}", {"cid": "1", "connection": "warehouse"}),
        ("POST /admin/databases/{cid}/delete", {"cid": "1", "connection": "warehouse"}),
        ("POST /admin/setup/assistant", {"llm_host": "llm.invalid"}),
    ]
    kept = json.dumps(rows(client))
    for secret in (PW, NEW_PASSWORD, "database-secret-7", "db.example.com", csrf):
        assert secret not in kept
    page = client.get("/admin/history").text
    assert '<div>user="new"</div><div>password_reset=True</div>' in page


def test_what_a_change_names_is_cleaned_and_bounded():
    request = Request({"type": "http", "state": {}})
    history.note_target(request, user="a\nb\x00 " + "c" * 500, enabled=True)
    history.note_target(request, role="viewer")
    noted = request.state.history_target
    assert noted["user"].startswith("a b c") and len(noted["user"]) == 80
    assert (noted["enabled"], noted["role"]) == (True, "viewer")


def test_a_name_cannot_pass_for_another_pair_on_the_history_page(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True)
    add_user(client, "boss", Role.ADMIN)
    headers = {"X-CSRF-Token": login(client, "boss")}
    name = 'ci", user="root\\'
    body = {"name": name, "scopes": []}
    assert client.post("/api/v1/tokens", json=body, headers=headers).status_code == 201
    conn = connect(client)
    try:
        token = auth_service.create_token(conn, auth_service.list_users(conn)[0].id, "t")[1]
    finally:
        conn.close()
    arguments = {'a="1", user': "x, role=admin"}
    rpc(client, token, "tools/call", {"name": "nothing_here", "arguments": arguments})

    page = client.get("/admin/history").text
    # quoted, the quotes and backslashes of the value escaped: each pair on a line of its own
    assert '<div>token_name="ci\\&#34;, user=\\&#34;root\\\\"</div>' in page
    assert '<div>"a=\\&#34;1\\&#34;, user"="&lt;13 chars&gt;"</div>' in page
