"""The administrators' page of database connections: what it stores, what it never gives back,
and that everything importing from a database sees those connections."""

import json
import logging
import os
import signal
from contextlib import closing

import pg8000.native
import pymysql
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient
from pymysql.constants import FIELD_TYPE

from api_helpers import ASSISTANT_OFF, add_user, bearer, connect, login, wait_job
from database_fakes import HOST, SECRET, USER, FakeMy, FakePg, connections
from fione import db
from fione.auth.roles import Role
from fione.config import DatabaseConnection
from fione.jobs import builtin, database_import_handler, store, worker  # noqa: F401
from fione.jobs.store import JobStatus
from fione.projects import database_connections as registry
from fione.projects import databases
from fione.projects import service as projects

PAGE = "/admin/databases"
FORM = {
    "name": "warehouse",
    "kind": "postgresql",
    "host": HOST,
    "port": "",
    "database": "sales",
    "user": USER,
    "password": SECRET,
    "tls": "verify",
    "timeout_secs": "300",
}


def world(make_client, **settings):
    client = make_client(**settings)
    add_user(client, "admin", Role.ADMIN)
    owner = add_user(client, "ed", Role.EDITOR)
    with closing(connect(client)) as conn:
        project = projects.create_project(conn, owner, "P").id
    csrf = login(client, "admin")
    return client, csrf, project


def post(client, csrf, path=PAGE, **form):
    return client.post(path, data={"csrf_token": csrf, **form}, follow_redirects=False)


def add(client, csrf, **changes):
    r = post(client, csrf, **FORM | changes)
    assert r.status_code == 303, r.text
    return stored(client, changes.get("name", FORM["name"]))


def stored(client, name):
    with closing(connect(client)) as conn:
        return registry.by_name(conn, name)


def resolved(client, name, project):
    with closing(connect(client)) as conn:
        return databases.find(conn, client.app.state.settings, name, project)


def listed(client, project):
    r = client.get(f"/api/v1/projects/{project}/database-connections")
    return [c["name"] for c in r.json()]


def submit(client, csrf, project, connection="warehouse"):
    body = {"connection": connection, "query": "SELECT 1", "name": "d", "type": "train"}
    url = f"/api/v1/projects/{project}/jobs/database-import"
    return client.post(url, json=body, headers={"X-CSRF-Token": csrf})


def run(client, job_id):
    """The queued job through the worker's own ``_run`` in this process."""
    before = signal.getsignal(signal.SIGTERM)
    with closing(db.connect(client.app.state.db_path)) as conn:
        try:
            assert store.claim_job(conn, job_id, "token")
            worker._run(conn, store.get_job(conn, job_id), client.app.state.settings)
        finally:
            signal.signal(signal.SIGTERM, before)
        return store.get_job(conn, job_id)


def test_an_added_connection_is_stored_encrypted_and_never_given_back(make_client, caplog):
    client, csrf, project = world(make_client)
    assert "There are no connections yet" in client.get(PAGE).text
    with caplog.at_level(logging.DEBUG):
        row = add(client, csrf)
    assert SECRET.encode() not in row.password and SECRET not in json.dumps(row.values)
    connection = resolved(client, "warehouse", project)
    assert connection.password.get_secret_value() == SECRET
    assert (connection.port, connection.tls, connection.projects) == (None, "verify", None)
    for path in (PAGE, f"{PAGE}/{row.id}", f"{PAGE}?done=added"):
        page = client.get(path)
        assert page.status_code == 200 and "warehouse" in page.text
        assert SECRET not in page.text
    assert SECRET not in caplog.text
    # not under the key that signs models
    key = client.app.state.settings.secret_key_path.read_bytes()
    with pytest.raises(InvalidTag):
        bound_to = registry._bound_to(row.name, row.values)
        AESGCM(key).decrypt(row.password[:12], row.password[12:], bound_to)


def test_everything_that_lists_or_resolves_connections_sees_it(make_client, monkeypatch):
    client, csrf, project = world(
        make_client, mcp_enabled=True, mcp_write_enabled=True, **ASSISTANT_OFF
    )
    base = f"/projects/{project}"
    assert "database-import" not in client.get(f"{base}/datasets").text
    add(client, csrf)
    assert listed(client, project) == ["warehouse"]
    page = client.get(f"{base}/datasets?import=database").text
    assert 'value="warehouse"' in page and not any(v in page for v in (SECRET, HOST, USER))
    assert f"{base}/datasets?import=database" in client.get(f"{base}/upload").text
    with closing(connect(client)) as conn:
        admin_id = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    params = {"name": "import_from_database", "arguments": {"project_id": project}}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    r = TestClient(client.app).post("/mcp", json=message, headers=bearer(client, admin_id))
    assert r.json()["result"]["structuredContent"]["connections"] == ["warehouse"]
    fake = FakePg([("a", 23)], [(1,), (2,)])
    monkeypatch.setattr(pg8000.native, "Connection", fake)
    r = submit(client, csrf, project)
    assert r.status_code == 201 and SECRET not in r.text
    job = run(client, r.json()["id"])
    assert job.status == JobStatus.DONE, job.message
    assert fake.arguments["password"] == SECRET and fake.arguments["host"] == HOST


def test_a_worker_process_decrypts_the_password(make_client, tmp_path):
    """Through the runner: nothing listens on port 1, so the worker got as far as connecting."""
    client, csrf, project = world(make_client, start_runner=True)
    add(client, csrf, host="127.0.0.1", port="1", tls="off")
    r = submit(client, csrf, project)
    job = wait_job(client, r.json()["id"], {})
    assert job["status"] == "failed", job
    assert job["message"].startswith("could not connect to the database of connection 'warehouse'")
    log = (tmp_path / "data" / "jobs" / f"{job['id']}.log").read_text()
    assert "could not connect" in log and SECRET not in log


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"name": ""}, "Enter a name of 1 to 64 characters."),
        ({"name": "x" * 65}, "Enter a name of 1 to 64 characters."),
        ({"kind": "oracle"}, "Choose a database type."),
        ({"host": " "}, "Enter the host."),
        ({"port": "70000"}, "Enter a port from 1 to 65535"),
        ({"database": ""}, "Enter the database name."),
        ({"user": ""}, "Enter the user."),
        ({"tls": "maybe"}, "Choose a TLS mode."),
        ({"timeout_secs": "0"}, "Enter a time limit from 1 to 3600 seconds."),
        ({"projects": "nope"}, "Choose from the listed projects."),
        ({"name": "sales"}, "A connection with this name already exists."),
    ],
)
def test_a_wrong_form_is_refused_without_echoing_the_password(make_client, change, message):
    client, csrf, _ = world(make_client, database_connections=connections())
    r = post(client, csrf, **FORM | change)
    assert r.status_code == 422 and message in r.text, r.text
    assert SECRET not in r.text
    with closing(connect(client)) as conn:
        assert registry.list_stored(conn) == []


def test_a_name_is_taken_once_and_the_page_needs_the_csrf_token(make_client):
    client, csrf, _ = world(make_client)
    row = add(client, csrf)
    r = post(client, csrf, **FORM | {"host": "other"})
    assert r.status_code == 422 and "already exists" in r.text
    for path in (PAGE, f"{PAGE}/{row.id}", f"{PAGE}/{row.id}/delete", f"{PAGE}/test"):
        assert post(client, "no", path, **FORM | {"name": "b"}).status_code == 403
    assert stored(client, "b") is None
    assert stored(client, "warehouse").values["host"] == HOST
    assert client.get(f"{PAGE}/999").status_code == 404


def test_only_administrators_are_linked_to_the_page(make_client):
    client, _, _ = world(make_client)
    assert f'href="{PAGE}"' in client.get("/").text
    login(client, "ed")
    assert f'href="{PAGE}"' not in client.get("/").text
    assert client.get(PAGE).status_code == 403


@pytest.mark.parametrize(
    "change",
    [
        {"host": "elsewhere.example"},
        {"port": "6000"},
        {"kind": "mysql"},
        {"user": "someone"},
        {"tls": "require"},
        {"tls": "off"},
    ],
)
def test_a_stored_password_cannot_be_redirected(make_client, change):
    client, csrf, project = world(make_client)
    row = add(client, csrf)
    url = f"{PAGE}/{row.id}"
    form = FORM | {"password": ""} | change
    r = post(client, csrf, url, **form)
    assert r.status_code == 422 and "Type the password again" in r.text
    assert stored(client, "warehouse") == row
    assert post(client, csrf, url, **form | {"password": "new-pw"}).status_code == 303
    assert resolved(client, "warehouse", project).password.get_secret_value() == "new-pw"


def test_other_changes_keep_a_blank_password(make_client):
    client, csrf, project = world(make_client)
    row = add(client, csrf, tls="off")
    url = f"{PAGE}/{row.id}"
    # the name is not changed by an edit
    form = FORM | {"password": "", "name": "renamed", "database": "other", "tls": "verify"}
    r = post(client, csrf, url, **form | {"timeout_secs": "60", "projects": project})
    assert r.status_code == 303, r.text
    connection = resolved(client, "warehouse", project)
    assert connection.password.get_secret_value() == SECRET
    assert (connection.database, connection.tls, connection.timeout_secs) == ("other", "verify", 60)
    assert connection.projects == [project] and stored(client, "renamed") is None
    # without a stored password there is nothing to redirect
    empty = add(client, csrf, name="open", password="")
    form = FORM | {"password": "", "host": "elsewhere.example"}
    assert post(client, csrf, f"{PAGE}/{empty.id}", **form).status_code == 303


@pytest.mark.parametrize(("key", "value"), [("host", "elsewhere.example"), ("tls", "off")])
def test_a_row_changed_in_the_database_does_not_give_up_its_password(make_client, key, value):
    client, csrf, project = world(make_client)
    row = add(client, csrf)
    with closing(connect(client)) as conn:
        conn.execute(
            "UPDATE database_connections SET settings_json = ? WHERE id = ?",
            (json.dumps(row.values | {key: value}), row.id),
        )
    r = submit(client, csrf, project)
    assert r.status_code == 422 and "stored password" in r.text


def test_a_replaced_server_secret_makes_the_connection_unusable(make_client):
    client, csrf, project = world(make_client)
    row = add(client, csrf)
    queued = submit(client, csrf, project).json()["id"]
    client.app.state.settings.secret_key_path.write_bytes(os.urandom(32))
    job = run(client, queued)
    assert job.status == JobStatus.FAILED and "stored password" in job.message
    r = submit(client, csrf, project)
    assert r.status_code == 422 and "stored password" in r.text
    form = {"connection": "warehouse", "query": "SELECT 1", "name": "d", "kind": "train"}
    r = post(client, csrf, f"/projects/{project}/datasets/database", **form)
    assert r.status_code == 422 and "cannot be read" in r.text
    assert listed(client, project) == ["warehouse"]
    for path in (PAGE, f"{PAGE}/{row.id}"):
        page = client.get(path)
        assert page.status_code == 200 and "cannot be read" in page.text
    r = post(client, csrf, f"{PAGE}/test", name="warehouse")
    assert r.status_code == 200 and "cannot be read" in r.text
    url = f"{PAGE}/{row.id}"
    assert post(client, csrf, url, **FORM).status_code == 303
    assert resolved(client, "warehouse", project).password.get_secret_value() == SECRET


def test_configured_connections_are_read_only_and_win(make_client):
    client, csrf, project = world(make_client)
    row = add(client, csrf, name="sales", host="stored.example")
    configured = DatabaseConnection(**connections(projects=["other-1"])["sales"])
    client.app.state.settings.database_connections["sales"] = configured
    assert listed(client, project) == []  # its restriction, not the stored one's
    assert resolved(client, "sales", "other-1").host == HOST
    page = client.get(PAGE).text
    assert "Server configuration" in page and "Not used" in page and SECRET not in page
    assert f'action="{PAGE}/{row.id}/delete"' in page
    assert page.count(f'href="{PAGE}/') == 1  # the stored one alone is edited
    assert post(client, csrf, f"{PAGE}/{row.id}/delete").status_code == 303
    assert stored(client, "sales") is None


def test_deleting_a_project_leaves_its_connection_restricted(make_client):
    client, csrf, project = world(make_client)
    row = add(client, csrf, projects=project)
    with closing(connect(client)) as conn:
        owner = add_user(client, "boss", Role.ADMIN)
        other = projects.create_project(conn, owner, "Q").id
        assert listed(client, other) == []
        projects.delete_project(conn, client.app.state.storage, owner, project)
    assert listed(client, other) == []
    assert stored(client, "warehouse").projects == [project]
    page = client.get(f"{PAGE}/{row.id}").text
    assert f'value="{project}" checked' in page and "deleted project" in page
    # saving the form as it stands keeps the restriction
    form = FORM | {"password": "", "projects": project}
    assert post(client, csrf, f"{PAGE}/{row.id}", **form).status_code == 303
    assert listed(client, other) == []


def test_testing_a_connection(make_client, monkeypatch, caplog):
    client, csrf, _ = world(make_client)
    add(client, csrf)
    fake = FakePg([("?column?", 23)], [(1,)])
    monkeypatch.setattr(pg8000.native, "Connection", fake)
    r = post(client, csrf, f"{PAGE}/test", name="warehouse")
    assert r.status_code == 200 and "answered a read-only test query" in r.text
    assert "BEGIN READ ONLY" in fake.sent and fake.closed
    assert fake.arguments["password"] == SECRET and SECRET not in r.text
    error = RuntimeError(f"no route to {HOST} for {USER} with {SECRET}")
    monkeypatch.setattr(pg8000.native, "Connection", FakePg(fail_connect=error))
    with caplog.at_level(logging.WARNING):
        r = post(client, csrf, f"{PAGE}/test", name="warehouse")
    assert r.status_code == 200 and "could not connect to the database" in r.text
    assert "no route to" not in r.text and SECRET not in r.text
    assert "no route to" in caplog.text and SECRET not in caplog.text
    assert post(client, csrf, f"{PAGE}/test", name="nope").status_code == 404
    add(client, csrf, name="shop", kind="mysql")
    fake = FakeMy([("1", FIELD_TYPE.LONGLONG, 0)], [(1,)])
    monkeypatch.setattr(pymysql, "connect", fake)
    r = post(client, csrf, f"{PAGE}/test", name="shop")
    assert r.status_code == 200 and "answered a read-only test query" in r.text
    assert "START TRANSACTION READ ONLY" in fake.sent and fake.closed


@pytest.mark.parametrize(
    ("failure", "shown"),
    [
        ({"fail_connect": RuntimeError("no route")}, "のデータベースに接続できませんでした"),
        ({"fail_query": RuntimeError("reset")}, "10 秒を超える時間がかかりました（RuntimeError）"),
        (
            {"fail_query": RuntimeError({"C": "42501", "M": "not allowed"})},
            "データベースがクエリを拒否しました: not allowed",
        ),
    ],
)
def test_a_failed_connection_test_is_explained_in_japanese(
    make_client, monkeypatch, failure, shown
):
    client, csrf, _ = world(make_client)
    add(client, csrf)
    monkeypatch.setattr(pg8000.native, "Connection", FakePg(**failure))
    client.cookies.set("fione_lang", "ja")
    r = post(client, csrf, f"{PAGE}/test", name="warehouse")
    assert r.status_code == 200 and shown in r.text


def test_deleting_a_connection(make_client):
    client, csrf, project = world(make_client)
    row = add(client, csrf)
    r = post(client, csrf, f"{PAGE}/{row.id}/delete")
    assert r.status_code == 303 and r.headers["location"] == f"{PAGE}?done=deleted"
    assert listed(client, project) == [] and stored(client, "warehouse") is None
    assert post(client, csrf, f"{PAGE}/{row.id}/delete").status_code == 404
