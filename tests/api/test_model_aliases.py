"""Names that point at a project's models ("production"), and a model's name and description."""

import json
from contextlib import closing

import pytest
from test_mcp import call

from api_helpers import ASSISTANT_OFF, add_user, bearer, connect, login, store_model
from fione.auth.roles import Role
from fione.projects import service as projects
from fione.projects.service import ProjectAccess


@pytest.fixture
def world(make_client):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True, **ASSISTANT_OFF)
    editor = add_user(client, "ed", Role.EDITOR)
    viewer = add_user(client, "vi", Role.EDITOR)
    with closing(connect(client)) as conn:
        p = projects.create_project(conn, editor, "P").id
        q = projects.create_project(conn, editor, "Q").id
        projects.share_project(conn, editor, p, "vi", ProjectAccess.VIEWER)
        secret = client.app.state.secret
        storage = client.app.state.storage
        first = store_model(conn, storage, secret, p, name="first").id
        second = store_model(conn, storage, secret, p, name="second").id
        other = store_model(conn, storage, secret, q, name="other").id
    headers = bearer(client, editor.id)
    return {
        "client": client,
        "p": p,
        "first": first,
        "second": second,
        "other": other,
        "ed": headers,
        "vi": bearer(client, viewer.id, name="v"),
    }


def put(world, model_id, name="production", who="ed"):
    return world["client"].put(
        f"/api/v1/projects/{world['p']}/model-aliases/{name}",
        json={"model_id": model_id},
        headers=world[who],
    )


def aliases(world, model_id) -> list[str]:
    r = world["client"].get(f"/api/v1/models/{model_id}", headers=world["ed"])
    return r.json()["aliases"]


def test_a_name_points_at_one_model_and_remembers_the_one_it_left(world):
    r = put(world, world["first"])
    assert r.status_code == 200, r.text
    assert r.json()["model_id"] == world["first"] and r.json()["previous_model_id"] is None
    r = put(world, world["second"])
    assert r.json()["model_id"] == world["second"]
    assert r.json()["previous_model_id"] == world["first"]
    assert aliases(world, world["first"]) == [] and aliases(world, world["second"]) == [
        "production"
    ]
    # setting it where it already is keeps the model to go back to
    assert put(world, world["second"]).json()["previous_model_id"] == world["first"]
    listed = world["client"].get(
        f"/api/v1/projects/{world['p']}/model-aliases", headers=world["vi"]
    )
    assert [(a["name"], a["model_id"]) for a in listed.json()] == [("production", world["second"])]
    models = world["client"].get(f"/api/v1/projects/{world['p']}/models", headers=world["vi"])
    assert {m["name"]: m["aliases"] for m in models.json()} == {
        "first": [],
        "second": ["production"],
    }


def test_going_back_to_the_previous_model(world):
    client, path = world["client"], f"/api/v1/projects/{world['p']}/model-aliases/production"
    put(world, world["first"])
    r = client.post(path + "/revert", headers=world["ed"])
    assert r.status_code == 409 and r.json()["code"] == "conflict", r.text
    put(world, world["second"])
    r = client.post(path + "/revert", headers=world["ed"])
    assert r.json()["model_id"] == world["first"]
    assert r.json()["previous_model_id"] == world["second"]


def test_deleting_a_name_or_its_model(world):
    client, base = world["client"], f"/api/v1/projects/{world['p']}/model-aliases"
    put(world, world["first"])
    put(world, world["second"], "trial")
    assert client.delete(base + "/trial", headers=world["ed"]).status_code == 204
    assert client.delete(base + "/trial", headers=world["ed"]).status_code == 404
    assert client.delete(f"/api/v1/models/{world['first']}", headers=world["ed"]).status_code == 204
    assert client.get(base, headers=world["ed"]).json() == []


def test_deleting_the_model_a_name_left_leaves_nothing_to_go_back_to(world):
    client, base = world["client"], f"/api/v1/projects/{world['p']}/model-aliases"
    put(world, world["first"])
    put(world, world["second"])
    assert client.delete(f"/api/v1/models/{world['first']}", headers=world["ed"]).status_code == 204
    [alias] = client.get(base, headers=world["ed"]).json()
    assert (alias["model_id"], alias["previous_model_id"]) == (world["second"], None)
    assert client.post(base + "/production/revert", headers=world["ed"]).status_code == 409


def test_who_may_name_which_model(world):
    assert put(world, world["first"], who="vi").status_code == 403
    assert put(world, world["other"]).status_code == 404  # a model of another project
    assert put(world, 999999).status_code == 404
    for name in ("Production", "a b", "-x", "a" * 33):
        assert put(world, world["first"], name).status_code == 422, name
    assert aliases(world, world["first"]) == []


def test_renaming_and_describing_a_model(world):
    client, path = world["client"], f"/api/v1/models/{world['first']}"
    r = client.patch(path, json={"description": "trained on May"}, headers=world["ed"])
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["description"]) == ("first", "trained on May")
    r = client.patch(path, json={"name": "  churn  "}, headers=world["ed"])
    assert (r.json()["name"], r.json()["description"]) == ("churn", "trained on May")
    assert client.patch(path, json={"name": " "}, headers=world["ed"]).status_code == 422
    assert client.patch(path, json={"name": "x" * 101}, headers=world["ed"]).status_code == 422
    long = {"description": "x" * 2001}
    assert client.patch(path, json=long, headers=world["ed"]).status_code == 422
    assert client.patch(path, json={"name": "no"}, headers=world["vi"]).status_code == 403
    assert client.get(path, headers=world["vi"]).json()["name"] == "churn"


def test_the_tools_see_and_set_names(world):
    client, headers = world["client"], world["ed"]
    arguments = {"project_id": world["p"], "name": "production", "model_id": world["first"]}
    result = call(client, headers, "set_model_alias", arguments)
    assert not result["isError"], result
    listed = call(client, headers, "list_models", {"project_id": world["p"]})
    found = json.loads(listed["content"][0]["text"])["models"]
    assert {m["name"]: m.get("aliases") for m in found} == {"first": ["production"], "second": None}
    arguments["model_id"] = world["other"]
    assert call(client, headers, "set_model_alias", arguments)["isError"]
    assert call(client, world["vi"], "set_model_alias", arguments | {"model_id": world["second"]})[
        "isError"
    ]


def test_the_model_pages_name_a_model_and_go_back(world):
    client, p = world["client"], world["p"]
    client.headers.pop("Authorization", None)
    csrf = login(client, "ed")
    page = f"/projects/{p}/models/{world['first']}"

    def post(path, **data):
        return client.post(path, data={"csrf_token": csrf, **data}, follow_redirects=False)

    assert 'name="alias"' in client.get(page).text
    assert post(page + "/alias", alias="production").headers["location"] == page
    second = f"/projects/{p}/models/{world['second']}"
    assert post(second + "/alias", alias="production").status_code == 303
    listing = client.get(f"/projects/{p}/models").text
    assert 'class="badge badge-info">production<' in listing
    shown = client.get(second).text
    assert f"{p}/model-aliases/production/revert" in shown
    assert (
        post(f"/projects/{p}/model-aliases/production/revert", model=world["second"]).status_code
        == 303
    )
    assert aliases_of(world, world["first"]) == ["production"]
    assert post(page + "/details", name="renamed", description="<b>note</b>").status_code == 303
    text = client.get(page).text
    assert "renamed" in text and "&lt;b&gt;note&lt;/b&gt;" in text and "<b>note</b>" not in text
    assert post(page + "/alias", alias="Not Valid").status_code == 422
    assert post(page + "/alias", alias="production", csrf_token="x").status_code == 403


def aliases_of(world, model_id) -> list[str]:
    with closing(connect(world["client"])) as conn:
        rows = conn.execute("SELECT name FROM model_aliases WHERE model_id = ?", (model_id,))
        return [r[0] for r in rows]


def test_a_model_id_beyond_the_database_is_refused(world):
    assert put(world, 2**70).status_code == 422


def test_describing_a_model_whose_name_is_longer_than_one_may_give(world):
    long = "x" * 150  # as an imported model may be named
    with closing(connect(world["client"])) as conn:
        conn.execute("UPDATE models SET name = ? WHERE id = ?", (long, world["first"]))
    path = f"/api/v1/models/{world['first']}"
    r = world["client"].patch(path, json={"description": "d"}, headers=world["ed"])
    assert r.status_code == 200, r.text
    r = world["client"].patch(path, json={"name": long, "description": "e"}, headers=world["ed"])
    assert (r.status_code, r.json()["description"]) == (200, "e"), r.text
    r = world["client"].patch(path, json={"name": long + "y"}, headers=world["ed"])
    assert r.status_code == 422


def test_the_tools_show_two_hundred_characters_of_a_description(world):
    path = f"/api/v1/models/{world['first']}"
    world["client"].patch(path, json={"description": "d" * 300}, headers=world["ed"])
    listed = call(world["client"], world["ed"], "list_models", {"project_id": world["p"]})
    found = json.loads(listed["content"][0]["text"])["models"]
    shown = {m["name"]: m.get("description") for m in found}["first"]
    assert 195 <= len(shown) <= 201, len(shown)
