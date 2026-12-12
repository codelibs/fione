"""OAuth for MCP clients: discovery, registration, the authorization code flow with its
consent page, the tokens and everything each step refuses."""

import base64
import hashlib
import html
import json
import re
import secrets
from contextlib import closing
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import pytest
from test_mcp import post, rpc
from test_token_scopes import mutating_routes

from api_helpers import (
    ASSISTANT_OFF,
    PW,
    add_user,
    bearer,
    connect,
    connected_client,
    login,
)
from fione.auth import oauth
from fione.auth import service as auth_service
from fione.auth.roles import Role, Scope

ISSUER = "https://fione.example"
RESOURCE = ISSUER + "/mcp"
CALLBACK = "http://127.0.0.1:43210/callback"
REMOTE = "https://client.example/oauth/callback"
AUTH_METADATA = "/.well-known/oauth-authorization-server"
RESOURCE_METADATA = "/.well-known/oauth-protected-resource"
EVIL = {"Origin": "https://evil.example"}


@pytest.fixture
def make(make_client):
    def factory(**settings):
        values = {"public_url": ISSUER, "mcp_enabled": True, "mcp_write_enabled": True}
        return make_client(**{**values, **ASSISTANT_OFF, **settings})

    return factory


@pytest.fixture
def client(make):
    client = make()
    add_user(client, "ed", Role.EDITOR)
    add_user(client, "vi", Role.VIEWER)
    add_user(client, "admin", Role.ADMIN)
    return client


def user_of(client, username):
    with closing(connect(client)) as conn:
        (user_id,) = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        return auth_service.get_user(conn, user_id)


def count(client, table) -> int:
    with closing(connect(client)) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def sql(client, statement, *values):
    with closing(connect(client)) as conn:
        conn.execute(statement, values)


def register(client, uris=(CALLBACK,), name="Test client", **more):
    body = {"redirect_uris": list(uris), "client_name": name, **more}
    return client.post("/oauth/register", json=body)


def new_client(client, uris=(CALLBACK,), name="Test client") -> str:
    r = register(client, uris, name)
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def authorize_path(client_id, challenge, /, **changes) -> str:
    """The authorization URL's path; a change to None leaves the parameter out."""
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CALLBACK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "state-123",
        "scope": "read write train",
        "resource": RESOURCE,
        **changes,
    }
    return "/oauth/authorize?" + urlencode({k: v for k, v in params.items() if v is not None})


def get(client, path, **kw):
    return client.get(path, follow_redirects=False, **kw)


def form_action(page: str) -> str:
    action = re.search(r'<form[^>]*action="(/oauth/authorize\?[^"]*)"', page)
    return html.unescape(action.group(1))


def decide(client, path, csrf, *, scopes=("write", "train"), decision="approve", **kw):
    form = {"csrf_token": csrf, "decision": decision, **dict.fromkeys(scopes, "on")}
    return client.post(path, data=form, follow_redirects=False, **kw)


def answer(response) -> dict:
    """The parameters a redirect to the client carries."""
    assert response.status_code == 303, response.text
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def approve(client, client_id, username="ed", scopes=("write", "train"), **changes):
    """Sign in, approve the client; returns the code and the verifier."""
    csrf = login(client, username)
    verifier, challenge = pkce()
    path = authorize_path(client_id, challenge, **changes)
    params = answer(decide(client, path, csrf, scopes=scopes))
    client.cookies.clear()
    return params["code"], verifier


def token_request(client, **form):
    return client.post("/oauth/token", data=form)


def exchange(client, client_id, code, verifier, /, **changes):
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": CALLBACK,
        "resource": RESOURCE,
        **changes,
    }
    return token_request(client, **{k: v for k, v in form.items() if v is not None})


def refresh(client, client_id, refresh_token, **more):
    return token_request(
        client,
        grant_type="refresh_token",
        client_id=client_id,
        refresh_token=refresh_token,
        **more,
    )


def connected(client, username="ed", scopes=("write", "train")) -> dict:
    client_id = new_client(client)
    code, verifier = approve(client, client_id, username, scopes)
    r = exchange(client, client_id, code, verifier)
    assert r.status_code == 200, r.text
    return {**r.json(), "client_id": client_id}


def auth(tokens) -> dict:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def mcp(client, tokens):
    return post(client, rpc("tools/list"), auth(tokens))


def tool_names(client, tokens) -> set[str]:
    r = mcp(client, tokens)
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["result"]["tools"]}


# --- discovery ---------------------------------------------------------------


def test_a_401_from_mcp_says_where_to_learn_how_to_sign_in(client):
    r = post(client, rpc("tools/list"))
    assert r.status_code == 401
    metadata = f"{ISSUER}{RESOURCE_METADATA}/mcp"
    assert r.headers["www-authenticate"] == (
        f'Bearer resource_metadata="{metadata}", scope="read write train"'
    )
    r = post(client, rpc("tools/list"), {"Authorization": "Bearer wrong"})
    assert r.status_code == 401 and r.headers["www-authenticate"].endswith('error="invalid_token"')


def test_the_metadata_documents_come_from_the_public_url_not_the_host(client):
    headers = {"Host": "evil.example", "X-Forwarded-Host": "evil.example"}
    for path in (RESOURCE_METADATA, RESOURCE_METADATA + "/mcp"):
        body = get(client, path, headers=headers).json()
        assert body["resource"] == RESOURCE
        assert body["authorization_servers"] == [ISSUER]
        assert body["scopes_supported"] == ["read", "write", "train"]
    body = get(client, AUTH_METADATA, headers=headers).json()
    assert body["issuer"] == ISSUER
    for key, path in (
        ("authorization_endpoint", "/oauth/authorize"),
        ("token_endpoint", "/oauth/token"),
        ("registration_endpoint", "/oauth/register"),
    ):
        assert body[key] == ISSUER + path
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["token_endpoint_auth_methods_supported"] == ["none"]
    assert "evil" not in json.dumps(body)


@pytest.mark.parametrize(
    "settings",
    [
        {"public_url": None},
        {"public_url": "http://fione.example"},
        {"public_url": "http://192.168.1.10:8080"},
        {"mcp_enabled": False},
    ],
)
def test_oauth_is_off(make, settings):
    client = make(**settings)
    add_user(client, "ed", Role.EDITOR)
    for path in (AUTH_METADATA, RESOURCE_METADATA, RESOURCE_METADATA + "/mcp"):
        assert get(client, path).status_code == 404
    assert register(client).status_code == 404
    assert token_request(client, grant_type="authorization_code").status_code == 404
    login(client, "ed")
    assert get(client, "/oauth/authorize?client_id=x").status_code == 404
    assert "Connected MCP clients" not in client.get("/account").text
    r = post(client, rpc("tools/list"))
    if settings.get("mcp_enabled", True):
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
        with closing(connect(client)) as conn:  # a token from when it was on is not taken
            tokens = connected_client(conn, user_of(client, "ed"), "http://fione.example")
        client.cookies.clear()
        assert mcp(client, tokens).status_code == 401
    else:
        assert r.status_code == 404


@pytest.mark.parametrize("url", ["http://localhost:8080", "http://127.0.0.1:8080"])
def test_http_works_on_this_machine(make, url):
    client = make(public_url=url)
    assert get(client, AUTH_METADATA).json()["issuer"] == url


def test_tokens_stop_when_the_public_url_changes(client, make):
    tokens = connected(client)
    moved = make(public_url="https://other.example")
    assert mcp(moved, tokens).status_code == 401
    assert mcp(client, tokens).status_code == 200


# --- registration ------------------------------------------------------------


def test_registering_a_public_client(client):
    r = register(
        client,
        [CALLBACK, REMOTE],
        "  Evil‮\x00 client " + "x" * 200,
        token_endpoint_auth_method="client_secret_post",
    )
    assert r.status_code == 201
    body = r.json()
    assert body["token_endpoint_auth_method"] == "none" and "client_secret" not in body
    assert body["redirect_uris"] == [CALLBACK, REMOTE]
    assert body["client_name"].startswith("Evil client x") and len(body["client_name"]) == 100
    assert r.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "uri",
    [
        "http://client.example/callback",
        "http://127.0.0.2:80/callback",
        "myapp://callback",
        "javascript:alert(1)",
        "https://user@client.example/callback",
        "http://localhost:1@evil.example/callback",
        "https://client.example/callback#x",
        "https://client.example;script-src/callback",
        "https://client.example/a b",
        "https://client.example:99999/callback",
        "https://client.example/" + "a" * 600,
        "/callback",
        "",
    ],
)
def test_redirect_uris_that_are_not_registered(client, uri):
    r = register(client, [uri])
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    assert count(client, "oauth_clients") == 0


@pytest.mark.parametrize(
    "body",
    [
        [],
        {},
        {"redirect_uris": []},
        {"redirect_uris": [CALLBACK] * 6},
        {"redirect_uris": CALLBACK},
        {"redirect_uris": [CALLBACK], "grant_types": ["client_credentials"]},
        {"redirect_uris": [CALLBACK], "response_types": ["token"]},
        {"redirect_uris": [CALLBACK], "client_name": 5},
    ],
)
def test_metadata_that_is_refused(client, body):
    r = client.post("/oauth/register", json=body)
    assert r.status_code == 400, r.text
    assert count(client, "oauth_clients") == 0


def test_registration_takes_only_small_json(client):
    text = json.dumps({"redirect_uris": [CALLBACK]})
    r = client.post("/oauth/register", content=text, headers={"Content-Type": "text/plain"})
    assert r.status_code == 400
    headers = {"Content-Type": "application/json"}
    r = client.post("/oauth/register", content="[" * 100_000, headers=headers)
    assert r.status_code == 400
    r = client.post("/oauth/register", content=b"x" * (1 << 21), headers=headers)
    assert r.status_code == 413
    assert count(client, "oauth_clients") == 0


def test_an_address_can_only_register_so_often(client):
    for _ in range(20):
        assert register(client).status_code == 201
    r = register(client)
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert count(client, "oauth_clients") == 20


def test_unapproved_clients_are_bounded_and_approved_ones_stay(client, monkeypatch):
    monkeypatch.setattr(oauth, "MAX_PENDING_CLIENTS", 3)
    approved = connected(client)["client_id"]
    ids = [new_client(client) for _ in range(5)]
    with closing(connect(client)) as conn:
        left = {r[0] for r in conn.execute("SELECT id FROM oauth_clients")}
    assert left == {approved, *ids[-3:]}
    sql(client, "UPDATE oauth_clients SET created_at = created_at - 90000")
    latest = new_client(client)
    with closing(connect(client)) as conn:
        left = {r[0] for r in conn.execute("SELECT id FROM oauth_clients")}
    assert left == {approved, latest}


# --- the whole flow ----------------------------------------------------------


def test_the_flow_from_401_to_tools(client):
    client_id = new_client(client)
    verifier, challenge = pkce()
    path = authorize_path(client_id, challenge, state="s" * 300 + "=&%2F+ x")

    # anonymous: to the sign-in page, which comes back to the same request
    r = get(client, path)
    assert r.status_code == 303
    location = r.headers["location"]
    assert location.startswith("/login?next=")
    page = client.get(location).text
    target = html.unescape(re.search(r'data-next="([^"]*)"', page).group(1))
    assert parse_qs(urlsplit(target).query) == parse_qs(urlsplit(path).query)
    csrf = login(client, "ed")

    r = get(client, target)
    assert r.status_code == 200
    policy = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy
    assert "form-action 'self' http://127.0.0.1:43210;" in policy + ";"
    assert "Test client" in r.text and CALLBACK in r.text and "on your own computer" in r.text

    params = answer(decide(client, form_action(r.text), csrf))
    assert params["state"] == "s" * 300 + "=&%2F+ x" and params["iss"] == ISSUER
    client.cookies.clear()

    r = exchange(client, client_id, params["code"], verifier)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    tokens = {**r.json(), "client_id": client_id}
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600
    assert tokens["scope"] == "read write train"
    assert {"create_project", "start_training", "list_projects"} <= tool_names(client, tokens)

    stored = [r for t in ("oauth_grants", "oauth_tokens") for r in dump(client, t)]
    for secret in (params["code"], tokens["access_token"], tokens["refresh_token"]):
        assert secret not in str(stored)


def dump(client, table):
    with closing(connect(client)) as conn:
        return [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]


def test_the_consent_page_in_japanese_escapes_the_name(client):
    client_id = new_client(client, [REMOTE], name="<img src=x onerror=alert(1)>")
    login(client, "ed")
    client.cookies.set("fione_lang", "ja")
    r = get(client, authorize_path(client_id, pkce()[1], redirect_uri=REMOTE))
    assert r.status_code == 200
    assert "<img src=x" not in r.text and "&lt;img src=x" in r.text
    assert "MCP クライアントの接続" in r.text and "client.example" in r.text
    assert "そのサイトを信頼できる場合にだけ" in r.text
    assert (
        "form-action 'self' https://client.example;" in r.headers["content-security-policy"] + ";"
    )
    # other pages keep the strict policy
    assert "form-action 'self';" in client.get("/").headers["content-security-policy"] + ";"


def test_an_ipv6_loopback_redirect(client):
    uri = "http://[::1]:5000/callback"
    client_id = new_client(client, [uri])
    login(client, "ed")
    r = get(client, authorize_path(client_id, pkce()[1], redirect_uri=uri))
    assert "form-action 'self' http:;" in r.headers["content-security-policy"] + ";"


def test_the_oauth_token_opens_mcp_and_nothing_else(client):
    tokens = connected(client, "admin")
    assert mcp(client, tokens).status_code == 200
    headers = auth(tokens)
    for path in ("/api/v1/auth/me", "/api/v1/projects", "/api/v1/tokens", "/api/v1/users"):
        assert client.get(path, headers=headers).status_code == 401
    for method, path in sorted(mutating_routes(client.app)):
        if path.endswith(("/login", "/first-admin", "/{token}")):
            continue  # they take no bearer token
        r = client.request(method, re.sub(r"\{\w+\}", "999999", path), headers=headers)
        assert r.status_code == 401, (method, path)
    assert get(client, "/account", headers=headers).status_code == 303
    # a refresh token is not an access token
    swapped = {"access_token": tokens["refresh_token"]}
    assert mcp(client, swapped).status_code == 401


def test_api_tokens_keep_working(client):
    headers = bearer(client, user_of(client, "ed").id)
    assert post(client, rpc("tools/list"), headers).status_code == 200


def test_the_user_can_narrow_the_scopes(client):
    tokens = connected(client, scopes=())
    assert tokens["scope"] == "read"
    names = tool_names(client, tokens)
    assert "list_projects" in names and not names & {"create_project", "start_training"}
    tokens = connected(client, scopes=("train",))
    assert tokens["scope"] == "read train"


def test_consent_cannot_add_a_scope_that_was_not_asked_for(client):
    client_id = new_client(client)
    code, verifier = approve(client, client_id, scope="read")
    assert exchange(client, client_id, code, verifier).json()["scope"] == "read"


def test_scopes_never_exceed_the_role(client):
    client_id = new_client(client)
    login(client, "vi")
    page = get(client, authorize_path(client_id, pkce()[1])).text
    assert re.search(r'id="scope-write"[^>]*disabled', page)
    assert "more than your role allows" in page
    tokens = connected(client, "vi")
    assert tokens["scope"] == "read"
    tokens = connected(client, "ed")
    sql(client, "UPDATE users SET role = 'viewer' WHERE username = 'ed'")
    assert "create_project" not in tool_names(client, tokens)
    assert refresh(client, tokens["client_id"], tokens["refresh_token"]).json()["scope"] == "read"


def test_deny(client):
    client_id = new_client(client)
    csrf = login(client, "ed")
    r = decide(client, authorize_path(client_id, pkce()[1]), csrf, decision="deny")
    assert answer(r) == {"error": "access_denied", "state": "state-123", "iss": ISSUER}
    assert count(client, "oauth_grants") == 0


# --- the authorization request -----------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"client_id": "nobody"},
        {"client_id": None},
        {"redirect_uri": None},
        {"redirect_uri": "https://evil.example/callback"},
        {"redirect_uri": "http://127.0.0.1:43210/other"},
        {"redirect_uri": "http://127.0.0.1:43210/callback?x=1"},
        {"redirect_uri": "http://localhost:43210/callback"},
        {"redirect_uri": "https://127.0.0.1:43210/callback"},
        {"redirect_uri": "http://127.0.0.1:43210@evil.example/callback"},
    ],
)
def test_no_redirect_to_what_was_not_registered(client, changes):
    client_id = new_client(client)
    csrf = login(client, "ed")
    # also with an error the client would otherwise be told about
    for extra in ({}, {"response_type": "token"}):
        path = authorize_path(client_id, pkce()[1], **changes, **extra)
        for r in (get(client, path), decide(client, path, csrf)):
            assert r.status_code == 400 and "location" not in r.headers
    client.cookies.clear()
    assert "location" not in get(client, path).headers
    assert count(client, "oauth_grants") == 0


def test_a_loopback_redirect_may_use_another_port(client):
    client_id = new_client(client, ["http://localhost/callback"])
    other = "http://localhost:51515/callback"
    code, verifier = approve(client, client_id, redirect_uri=other)
    assert exchange(client, client_id, code, verifier, redirect_uri=other).status_code == 200


def test_an_https_redirect_must_match_exactly(client):
    client_id = new_client(client, [REMOTE])
    login(client, "ed")
    for uri in (REMOTE.replace(".example", ".example:8443"), REMOTE + "/"):
        r = get(client, authorize_path(client_id, pkce()[1], redirect_uri=uri))
        assert r.status_code == 400


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"response_type": None}, "unsupported_response_type"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge": "short"}, "invalid_request"),
        ({"code_challenge_method": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"resource": "https://evil.example/mcp"}, "invalid_target"),
        ({"resource": ISSUER}, "invalid_target"),
        ({"resource": ISSUER + "/api/v1"}, "invalid_target"),
        ({"state": "x" * 2000}, "invalid_request"),
    ],
)
def test_a_faulty_request(client, changes, error):
    path = authorize_path(new_client(client), pkce()[1], **changes)
    params = answer(get(client, path))
    assert params["error"] == error and params["iss"] == ISSUER and "code" not in params
    if "state" not in changes:
        assert params["state"] == "state-123"
    remote = new_client(client, [REMOTE])
    path = authorize_path(remote, pkce()[1], redirect_uri=REMOTE, response_type="token")
    r = get(client, path)  # an https client is not redirected to without the user's answer
    assert r.status_code == 400 and "location" not in r.headers


def test_a_repeated_parameter(client):
    path = authorize_path(new_client(client), pkce()[1])
    assert answer(get(client, path + "&scope=read"))["error"] == "invalid_request"
    r = get(client, path + "&redirect_uri=" + quote(CALLBACK, safe=""))
    assert r.status_code == 400 and "location" not in r.headers
    other = quote("https://evil.example/mcp", safe="")
    assert answer(get(client, f"{path}&resource={other}"))["error"] == "invalid_target"


@pytest.mark.parametrize("resource", [None, RESOURCE + "/", "HTTPS://FIONE.EXAMPLE:443/mcp"])
def test_resource_forms_that_name_this_server(client, resource):
    client_id = new_client(client)
    code, verifier = approve(client, client_id, resource=resource)
    r = exchange(client, client_id, code, verifier, resource=resource)
    assert r.status_code == 200, r.text


def test_the_consent_form_needs_the_session_and_its_csrf_token(client):
    path = authorize_path(new_client(client), pkce()[1])
    assert decide(client, path, "x").status_code == 401
    csrf = login(client, "ed")
    assert decide(client, path, "").status_code == 403
    assert decide(client, path, "x" * 43).status_code == 403
    assert decide(client, path, csrf, headers=EVIL).status_code == 403
    assert decide(client, path, csrf, decision="other").status_code == 400
    assert count(client, "oauth_grants") == 0
    assert "code" in answer(decide(client, path, csrf))


def test_signing_in_is_throttled(make):
    client = make(login_max_failures=2)
    add_user(client, "ed", Role.EDITOR)
    for _ in range(2):
        client.post("/api/v1/auth/login", json={"username": "ed", "password": "wrong-pass"})
    r = client.post("/api/v1/auth/login", json={"username": "ed", "password": PW})
    assert r.status_code == 429


# --- the token endpoint ------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"code_verifier": "w" * 43},
        {"code_verifier": "short"},
        {"code_verifier": "é" * 43},
        {"redirect_uri": "http://127.0.0.1:9/callback"},
        {"client_id": "other"},
    ],
)
def test_a_code_is_spent_by_a_wrong_attempt(client, changes):
    client_id = new_client(client)
    if changes.get("client_id") == "other":
        changes = {"client_id": new_client(client)}
    code, verifier = approve(client, client_id)
    r = exchange(client, client_id, code, verifier, **changes)
    assert r.status_code == 400 and r.json()["error"] in ("invalid_grant", "invalid_request")
    if "é" not in changes.get("code_verifier", ""):  # that one never reached the code
        assert exchange(client, client_id, code, verifier).json()["error"] == "invalid_grant"
    assert count(client, "oauth_tokens") == 0


def test_an_expired_code(client):
    client_id = new_client(client)
    code, verifier = approve(client, client_id)
    with closing(connect(client)) as conn:
        (left,) = conn.execute("SELECT code_expires_at - unixepoch() FROM oauth_grants").fetchone()
    assert 0 < left <= 300
    sql(client, "UPDATE oauth_grants SET code_expires_at = unixepoch() - 1")
    assert exchange(client, client_id, code, verifier).json()["error"] == "invalid_grant"
    assert count(client, "oauth_tokens") == 0


def test_a_code_used_again_revokes_what_it_issued(client):
    client_id = new_client(client)
    code, verifier = approve(client, client_id)
    tokens = exchange(client, client_id, code, verifier).json()
    other = connected(client)
    assert mcp(client, tokens).status_code == 200
    assert exchange(client, client_id, code, verifier).json()["error"] == "invalid_grant"
    assert mcp(client, tokens).status_code == 401
    assert refresh(client, client_id, tokens["refresh_token"]).status_code == 400
    assert mcp(client, other).status_code == 200


def test_refresh_tokens_rotate_and_a_reuse_revokes_the_family(client):
    first = connected(client)
    client_id = first["client_id"]
    second = refresh(client, client_id, first["refresh_token"], resource=RESOURCE).json()
    assert second["refresh_token"] != first["refresh_token"]
    assert mcp(client, second).status_code == 200
    third = refresh(client, client_id, second["refresh_token"]).json()
    assert mcp(client, third).status_code == 200

    r = refresh(client, client_id, first["refresh_token"])
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    for tokens in (first, second, third):
        assert mcp(client, tokens).status_code == 401
        assert refresh(client, client_id, tokens["refresh_token"]).status_code == 400
    assert count(client, "oauth_grants") == count(client, "oauth_tokens") == 0


def test_a_refresh_is_bound_to_its_client_and_scopes(client):
    tokens = connected(client, scopes=())
    stranger = new_client(client)
    r = refresh(client, stranger, tokens["refresh_token"])
    assert r.json()["error"] == "invalid_grant"
    r = refresh(client, tokens["client_id"], tokens["refresh_token"], scope="read write")
    assert r.json()["error"] == "invalid_scope"
    r = refresh(client, tokens["client_id"], tokens["refresh_token"], resource=ISSUER)
    assert r.json()["error"] == "invalid_target"
    # none of these spent it
    assert refresh(client, tokens["client_id"], tokens["refresh_token"]).status_code == 200


def test_expired_tokens(client):
    tokens = connected(client)
    sql(client, "UPDATE oauth_tokens SET expires_at = unixepoch() - 1 WHERE kind = 'access'")
    r = mcp(client, tokens)
    assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
    new = refresh(client, tokens["client_id"], tokens["refresh_token"]).json()
    assert mcp(client, new).status_code == 200
    sql(client, "UPDATE oauth_tokens SET expires_at = unixepoch() - 1")
    assert refresh(client, tokens["client_id"], new["refresh_token"]).status_code == 400


@pytest.mark.parametrize(
    ("form", "error"),
    [
        ({}, "invalid_request"),
        ({"grant_type": "password"}, "unsupported_grant_type"),
        ({"grant_type": "client_credentials"}, "unsupported_grant_type"),
        ({"grant_type": "authorization_code"}, "invalid_request"),
        ({"grant_type": "authorization_code", "client_id": "nobody"}, "invalid_client"),
    ],
)
def test_a_token_request_that_is_refused(client, form, error):
    r = token_request(client, **form)
    assert r.status_code == 400 and r.json()["error"] == error


def test_a_token_request_is_a_form_with_each_parameter_once(client):
    client_id = new_client(client)
    r = client.post("/oauth/token", json={"grant_type": "refresh_token"})
    assert r.json()["error"] == "invalid_request"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    body = f"grant_type=refresh_token&client_id={client_id}&client_id={client_id}"
    r = client.post("/oauth/token", content=body, headers=headers)
    assert r.json()["error"] == "invalid_request"
    r = client.post("/oauth/token", content="&".join(["a=1"] * 100), headers=headers)
    assert r.json()["error"] == "invalid_request"


# --- the account page, passwords and users -----------------------------------


def test_the_account_page_lists_and_disconnects_clients(client):
    tokens = connected(client)
    csrf = login(client, "ed")
    page = client.get("/account").text
    assert "Connected MCP clients" in page and "Test client" in page
    assert "127.0.0.1:43210" in page and RESOURCE in page
    assert tokens["access_token"] not in page
    gid = re.search(r"/account/clients/(\d+)/revoke", page).group(1)
    path = f"/account/clients/{gid}/revoke"
    assert client.post(path, data={"csrf_token": "no"}).status_code == 403

    for name in ("vi", "admin"):  # one's own only
        other = login(client, name)
        assert client.post(path, data={"csrf_token": other}).status_code == 404
        assert "Test client" not in client.get("/account").text
    assert mcp(client, tokens).status_code == 200

    csrf = login(client, "ed")
    r = client.post(path, data={"csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/account?done=disconnected"
    assert "No client is connected." in client.get("/account").text
    client.cookies.clear()
    assert mcp(client, tokens).status_code == 401
    assert refresh(client, tokens["client_id"], tokens["refresh_token"]).status_code == 400


def test_an_approval_that_was_never_redeemed_is_not_listed(client):
    approve(client, new_client(client))
    login(client, "ed")
    assert "No client is connected." in client.get("/account").text


def change_own(client, tokens_user):
    csrf = login(client, tokens_user)
    body = {"current_password": PW, "new_password": "another-password-1"}
    r = client.post("/api/v1/auth/password", json=body, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200


def reset_by_admin(client, tokens_user):
    csrf = login(client, "admin")
    uid = user_of(client, tokens_user).id
    r = client.post(
        f"/admin/users/{uid}/password",
        data={"csrf_token": csrf, "password": "another-password-1"},
        follow_redirects=False,
    )
    assert r.status_code == 303


def reset_by_api(client, tokens_user):
    headers = bearer(client, user_of(client, "admin").id)
    uid = user_of(client, tokens_user).id
    body = {"password": "another-password-1"}
    assert client.patch(f"/api/v1/users/{uid}", json=body, headers=headers).status_code == 200


@pytest.mark.parametrize("change", [change_own, reset_by_admin, reset_by_api])
def test_a_new_password_disconnects_the_clients(client, change):
    tokens, others = connected(client), connected(client, "vi")
    client_id = tokens["client_id"]
    code, verifier = approve(client, client_id)  # not redeemed yet
    api_token = bearer(client, user_of(client, "ed").id)
    change(client, "ed")
    client.cookies.clear()
    assert mcp(client, tokens).status_code == 401
    assert refresh(client, client_id, tokens["refresh_token"]).status_code == 400
    assert exchange(client, client_id, code, verifier).status_code == 400
    assert mcp(client, others).status_code == 200
    assert post(client, rpc("tools/list"), api_token).status_code == 200  # as before


def test_deleting_the_user_ends_the_grants(client):
    tokens = connected(client, "vi")
    csrf = login(client, "admin")
    uid = user_of(client, "vi").id
    r = client.delete(f"/api/v1/users/{uid}", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 204
    client.cookies.clear()
    assert count(client, "oauth_grants") == count(client, "oauth_tokens") == 0
    assert mcp(client, tokens).status_code == 401
    assert refresh(client, tokens["client_id"], tokens["refresh_token"]).status_code == 400


def test_the_granted_scopes_are_stored_capped(client):
    with closing(connect(client)) as conn:
        connected_client(conn, user_of(client, "vi"), ISSUER, {Scope.READ, Scope.WRITE})
        assert conn.execute("SELECT scopes FROM oauth_grants").fetchone()[0] == "read"


def test_startup_says_why_oauth_is_off(make, caplog):
    make(public_url="http://fione.example")
    assert "OAuth for MCP is off" in caplog.text
