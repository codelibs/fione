"""API token scopes and expiry: every REST route and MCP tool that changes things is closed to
a token without the scope, and a token cannot give out more than it has."""

import re
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from test_mcp import call, post, rpc

from api_helpers import ASSISTANT_OFF, PW, add_user, connect
from fione.auth import service as auth
from fione.auth.roles import ALL_SCOPES, Role, Scope
from fione.tools import list_actions, list_tools, registry

READ_ONLY = {Scope.READ}
NO_TRAIN = {Scope.READ, Scope.WRITE}
NO_WRITE = {Scope.READ, Scope.TRAIN}

# Routes with a method that could change things, which a read-only token is not refused:
COMPUTE_ONLY = {  # they store nothing
    ("POST", "/api/v1/auth/logout"),
    ("POST", "/api/v1/models/{model_id}/contributions"),
    ("POST", "/api/v1/models/{model_id}/input-search"),
    ("POST", "/api/v1/models/{model_id}/partial-dependence"),
}
NO_API_TOKEN = {  # a password, the setup token or a one-time URL is the credential
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/first-admin"),
    ("PUT", "/api/v1/uploads/{token}"),
    ("POST", "/api/v1/runs/{token}"),
}
TRAINS = {
    ("POST", "/api/v1/projects/{project_id}/jobs/automl"),
    ("POST", "/api/v1/models/{model_id}/retrain"),
}
# what could give out more than the token has: they need every scope
ALL_NEEDED = {
    ("POST", "/api/v1/users"),
    ("PATCH", "/api/v1/users/{user_id}"),
    ("POST", "/api/v1/modules"),
    ("POST", "/api/v1/projects/{project_id}/models/import"),
}


def token(client, user_id, scopes=ALL_SCOPES, *, expires_at=None, name="t") -> dict:
    with closing(connect(client)) as conn:
        _, secret = auth.create_token(conn, user_id, name, scopes=scopes, expires_at=expires_at)
    return {"Authorization": f"Bearer {secret}"}


def rows_of(client) -> dict:
    """Rows per table. A refused request still leaves its line in the operation history."""
    skip = {"operation_history", "sqlite_sequence"}
    with closing(connect(client)) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {
            t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            for t in tables
            if t not in skip
        }


def mutating_routes(app) -> set[tuple[str, str]]:
    """Read from the OpenAPI schema, which every /api/v1 route is in (test_permissions)."""
    return {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method != "get"
    }


def refused_for_scope(client, headers) -> set[tuple[str, str]]:
    refused = set()
    for method, path in sorted(mutating_routes(client.app)):
        if (method, path) in NO_API_TOKEN:
            continue
        # ids of nothing: a route the token does reach must not revoke the token it came with
        r = client.request(method, re.sub(r"\{\w+\}", "999999", path), headers=headers)
        assert r.status_code != 401, (method, path)
        if r.status_code == 403 and r.json()["code"] == "insufficient_scope":
            refused.add((method, path))
    return refused


@pytest.fixture
def admin(make_client):
    """An admin, so that no role check refuses before a scope check does."""
    client = make_client()
    return client, add_user(client, "admin", Role.ADMIN).id


def test_a_read_only_token_reaches_no_route_that_changes_things(admin):
    client, user = admin
    headers = token(client, user, READ_ONLY)
    before = rows_of(client)
    routes = mutating_routes(client.app)
    assert COMPUTE_ONLY | NO_API_TOKEN | TRAINS | ALL_NEEDED <= routes  # no stale entry
    # every other route, and so every route added later, is refused
    assert refused_for_scope(client, headers) == routes - COMPUTE_ONLY - NO_API_TOKEN
    assert rows_of(client) == before


@pytest.mark.parametrize(
    ("scopes", "refused"),
    [
        (ALL_SCOPES, lambda routes: set()),
        (NO_TRAIN, lambda routes: TRAINS | ALL_NEEDED),
        (NO_WRITE, lambda routes: routes - COMPUTE_ONLY - NO_API_TOKEN - TRAINS),
    ],
)
def test_what_each_scope_opens(admin, scopes, refused):
    client, user = admin
    routes = mutating_routes(client.app)
    assert refused_for_scope(client, token(client, user, scopes)) == refused(routes)


def test_a_read_only_token_reads(admin):
    client, user = admin
    headers = token(client, user, READ_ONLY)
    for path in ("/api/v1/auth/me", "/api/v1/projects", "/api/v1/tokens", "/api/v1/modules"):
        assert client.get(path, headers=headers).status_code == 200


def test_a_session_has_every_scope(admin):
    client, _ = admin
    r = client.post("/api/v1/auth/login", json={"username": "admin", "password": PW})
    headers = {"X-CSRF-Token": r.json()["csrf_token"]}
    r = client.post("/api/v1/projects", json={"name": "p"}, headers=headers)
    assert r.status_code == 201


def test_a_bearer_token_does_not_open_the_web_ui(admin):
    client, user = admin
    headers = token(client, user)
    before = rows_of(client)
    r = client.post("/account/tokens", data={"name": "x"}, headers=headers, follow_redirects=False)
    assert r.status_code >= 300
    assert rows_of(client) == before


def test_scopes_never_exceed_the_role(make_client):
    client = make_client()
    user = add_user(client, "gv", Role.VIEWER)
    r = client.post("/api/v1/projects", json={"name": "p"}, headers=token(client, user.id))
    assert r.status_code == 403 and r.json()["code"] == "forbidden"


def test_an_expired_token_is_rejected(admin):
    client, user = admin
    headers = token(client, user, expires_at=datetime.now(UTC) + timedelta(hours=1))
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
    with closing(connect(client)) as conn:
        conn.execute("UPDATE api_tokens SET expires_at = CURRENT_TIMESTAMP")
    assert client.get("/api/v1/auth/me", headers=headers).status_code == 401


def test_last_use_is_written_at_most_once_a_minute(admin):
    client, user = admin
    headers = token(client, user)

    def last_used():
        with closing(connect(client)) as conn:
            return conn.execute("SELECT last_used_at FROM api_tokens").fetchone()[0]

    def set_last_used(value):
        with closing(connect(client)) as conn:
            conn.execute(f"UPDATE api_tokens SET last_used_at = {value}")

    assert last_used() is None
    client.get("/api/v1/auth/me", headers=headers)
    assert last_used() is not None
    set_last_used("datetime('now', '-30 seconds')")
    recent = last_used()
    client.get("/api/v1/auth/me", headers=headers)
    assert last_used() == recent
    set_last_used("datetime('now', '-2 minutes')")
    old = last_used()
    client.get("/api/v1/auth/me", headers=headers)
    assert last_used() > old


def create(client, headers, **body):
    return client.post("/api/v1/tokens", json={"name": "made", **body}, headers=headers)


def test_creating_a_token_with_scopes_and_expiry(admin):
    client, user = admin
    headers = token(client, user)
    full = create(client, headers).json()
    assert full["scopes"] == ["read", "write", "train"] and full["expires_at"] is None
    assert full["last_used_at"] is None and full["expired"] is False
    r = create(client, headers, scopes=["train"], expires_at="2999-01-02T03:04:05+09:00")
    assert r.status_code == 201
    assert r.json()["scopes"] == ["read", "train"]
    assert r.json()["expires_at"] == "2999-01-01 18:04:05"
    assert create(client, headers, scopes=[]).json()["scopes"] == ["read"]
    listed = client.get("/api/v1/tokens", headers=headers).json()
    assert listed[0]["last_used_at"] is not None
    assert {"scopes", "expires_at", "expired"} <= set(listed[0])


@pytest.mark.parametrize(
    "body",
    [
        {"scopes": ["admin"]},
        {"expires_at": "2000-01-01T00:00:00Z"},
        {"expires_at": "2999-01-01T00:00:00"},  # no time zone
        {"expires_at": "9999-12-31T23:59:59-10:00"},  # beyond the calendar in UTC
    ],
)
def test_a_token_that_cannot_be_made(admin, body):
    client, user = admin
    r = create(client, token(client, user), **body)
    assert r.status_code == 422, r.text


def test_a_token_cannot_make_a_token_with_more_than_it_has(admin):
    client, user = admin
    limit = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
    headers = token(client, user, NO_TRAIN, expires_at=limit)
    made = create(client, headers).json()  # the default is what the caller has
    assert made["scopes"] == ["read", "write"]
    assert made["expires_at"] == limit.strftime("%Y-%m-%d %H:%M:%S")
    r = create(client, headers, scopes=["train"])
    assert r.status_code == 403 and r.json()["code"] == "insufficient_scope"
    later = (limit + timedelta(seconds=1)).isoformat()
    assert create(client, headers, expires_at=later).status_code == 403
    sooner = (limit - timedelta(hours=1)).isoformat()
    assert create(client, headers, scopes=["read"], expires_at=sooner).status_code == 201


# --- MCP ---------------------------------------------------------------------

# Every tool by the scopes it needs: a tool that is added has to be put in one of these.
MCP_READ = {t["function"]["name"] for t in list_tools()} | {
    "list_modules",
    "get_job",
    "wait_for_job",
    "list_jobs",
    "predict",
    "search_inputs",
    "get_predictions",
}
MCP_WRITE = {
    "create_project",
    "upload_dataset",
    "create_upload_url",
    "import_from_database",
    "start_batch_predict",
    "run_module",
    "cancel_job",
    "set_model_alias",
}
MCP_TRAIN = {"start_training", "retrain_model"}
MCP_WRITE_AND_TRAIN = {"train_and_predict"}


def test_every_tool_needs_the_scopes_listed_here():
    needed = {t.name: t.scopes for t in [*registry._TOOLS.values(), *list_actions()]}
    expected = (
        dict.fromkeys(MCP_READ, READ_ONLY)
        | dict.fromkeys(MCP_WRITE, {Scope.WRITE})
        | dict.fromkeys(MCP_TRAIN, {Scope.TRAIN})
        | dict.fromkeys(MCP_WRITE_AND_TRAIN, {Scope.WRITE, Scope.TRAIN})
    )
    assert needed == expected


@pytest.fixture
def mcp(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True, **ASSISTANT_OFF)
    return client, add_user(client, "ed", Role.EDITOR).id


@pytest.mark.parametrize(
    ("scopes", "allowed"),
    [
        (ALL_SCOPES, MCP_READ | MCP_WRITE | MCP_TRAIN | MCP_WRITE_AND_TRAIN),
        (READ_ONLY, MCP_READ),
        (NO_TRAIN, MCP_READ | MCP_WRITE),
        (NO_WRITE, MCP_READ | MCP_TRAIN),
    ],
)
def test_mcp_lists_and_calls_what_the_scopes_allow(mcp, scopes, allowed):
    client, user = mcp
    headers = token(client, user, scopes)
    listed = post(client, rpc("tools/list"), headers).json()["result"]["tools"]
    assert {t["name"] for t in listed} == allowed
    before = rows_of(client)
    for name in MCP_READ | MCP_WRITE | MCP_TRAIN | MCP_WRITE_AND_TRAIN:
        text = call(client, headers, name, {})["content"][0]["text"]
        if name in allowed:
            assert "lacks the scope" not in text, name
        else:
            assert "lacks the scope" in text, name
    if scopes == READ_ONLY:  # with good arguments too, nothing changes
        result = call(client, headers, "create_project", {"name": "p"})
        assert result["isError"] is True
        assert result["content"][0]["text"] == "this API token lacks the scope: write"
        assert rows_of(client) == before


@pytest.mark.parametrize("scopes", [ALL_SCOPES, READ_ONLY, NO_TRAIN, NO_WRITE])
def test_mcp_instructions_name_only_tools_the_token_has(mcp, scopes):
    client, user = mcp
    headers = token(client, user, scopes)
    init = post(client, rpc("initialize", {"protocolVersion": "2025-06-18"}), headers)
    text = init.json()["result"]["instructions"]
    listed = post(client, rpc("tools/list"), headers).json()["result"]["tools"]
    names = {t["name"] for t in listed}
    properties = {p for t in listed for p in t["inputSchema"]["properties"]}  # not tools
    assert set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", text)) - properties <= names


def test_mcp_rejects_an_expired_token(mcp):
    client, user = mcp
    headers = token(client, user, expires_at=datetime.now(UTC) + timedelta(hours=1))
    assert post(client, rpc("tools/list"), headers).status_code == 200
    with closing(connect(client)) as conn:
        assert conn.execute("SELECT last_used_at FROM api_tokens").fetchone()[0] is not None
        conn.execute("UPDATE api_tokens SET expires_at = CURRENT_TIMESTAMP")
    assert post(client, rpc("tools/list"), headers).status_code == 401
