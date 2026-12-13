"""Predicting with the model a name points at, and training again with a model's settings."""

import io
import json
import re
from contextlib import closing

import pytest
from test_mcp import call

from api_helpers import (
    ASSISTANT_OFF,
    add_user,
    bearer,
    connect,
    iris_csv,
    iris_frame,
    login,
    store_model,
    wait_job,
)
from fione.auth.roles import Role
from fione.jobs import store
from fione.models import aliases
from fione.models import service as models
from fione.projects import service as projects
from fione.projects.ingest import ingest_csv
from fione.projects.service import DatasetType, ProjectAccess

CONFIG = {"target": "species", "max_runtime_secs": 30, "max_models": 1, "nfolds": 2, "seed": 7}
ROWS = iris_frame().drop(columns="species").head(3).to_dict("records")


def build(make_client, **settings):
    client = make_client(mcp_enabled=True, mcp_write_enabled=True, **ASSISTANT_OFF, **settings)
    editor = add_user(client, "ed", Role.EDITOR)
    viewer = add_user(client, "vi", Role.EDITOR)
    with closing(connect(client)) as conn:
        storage = client.app.state.storage
        p = projects.create_project(conn, editor, "P").id
        projects.share_project(conn, editor, p, "vi", ProjectAccess.VIEWER)
        data = ingest_csv(storage, conn, p, "iris", DatasetType.TRAIN, io.BytesIO(iris_csv()))
        newer = ingest_csv(storage, conn, p, "newer", DatasetType.TRAIN, io.BytesIO(iris_csv()))
        wrong = ingest_csv(
            storage, conn, p, "wrong", DatasetType.TRAIN, io.BytesIO(b"a,b\n" + b"1,2\n" * 20)
        )
        model = store_model(conn, storage, client.app.state.secret, p, name="churn").id
        conn.execute("UPDATE models SET dataset_id = ? WHERE id = ?", (data.id, model))
        # as if a job of these settings had trained it
        job = store.enqueue(
            conn, "automl", p, editor.id, {"dataset_id": data.id, "config": CONFIG, "name": None}
        )
        store.claim_job(conn, job.id, "seed")
        store.finish_job(conn, job.id, store.JobStatus.DONE)
        conn.execute("UPDATE models SET job_id = ? WHERE id = ?", (job.id, model))
        aliases.set_alias(conn, editor, p, "production", model)
    return {
        "client": client,
        "p": p,
        "model": model,
        "data": data.id,
        "newer": newer.id,
        "wrong": wrong.id,
        "ed": bearer(client, editor.id),
        "vi": bearer(client, viewer.id, name="v"),
    }


@pytest.fixture
def world(make_client):
    return build(make_client)


def payload(world, job_id) -> dict:
    with closing(connect(world["client"])) as conn:
        return store.get_job(conn, job_id).payload


def tool(world, name, arguments, who="ed") -> tuple[bool, str]:
    result = call(world["client"], world[who], name, {"project_id": world["p"], **arguments})
    return result["isError"], result["content"][0]["text"]


def test_the_tools_predict_with_the_model_a_name_points_at(world):
    error, text = tool(world, "predict", {"model_alias": "production", "rows": ROWS})
    assert not error, text
    assert len(json.loads(text)["predictions"]) == 3
    error, text = tool(
        world, "start_batch_predict", {"model_alias": "production", "dataset_id": world["data"]}
    )
    assert not error, text
    assert payload(world, json.loads(text)["job_id"])["model_id"] == world["model"]


@pytest.mark.parametrize(
    "named", [{}, {"model_alias": "nope"}, {"model_alias": "production", "model_id": 1}]
)
def test_a_prediction_names_exactly_one_model_that_exists(world, named):
    error, _ = tool(world, "predict", {**named, "rows": ROWS})
    assert error
    path = f"/api/v1/projects/{world['p']}/jobs/batch-predict"
    body = {**named, "dataset_id": world["data"]}
    r = world["client"].post(path, json=body, headers=world["ed"])
    assert r.status_code == (404 if named == {"model_alias": "nope"} else 422), r.text


def test_batch_prediction_by_name_over_rest(world):
    path = f"/api/v1/projects/{world['p']}/jobs/batch-predict"
    body = {"model_alias": "production", "dataset_id": world["data"]}
    r = world["client"].post(path, json=body, headers=world["ed"])
    assert r.status_code == 201, r.text
    assert r.json()["payload"]["model_id"] == world["model"]


def test_retraining_takes_the_settings_of_the_model_to_new_data(world):
    path = f"/api/v1/models/{world['model']}/retrain"
    r = world["client"].post(path, json={"dataset_id": world["newer"]}, headers=world["ed"])
    assert r.status_code == 201, r.text
    queued = payload(world, r.json()["id"])
    assert queued["dataset_id"] == world["newer"]
    assert queued["parent_model_id"] == world["model"]
    assert queued["name"] == "churn"
    assert (queued["config"]["seed"], queued["config"]["max_models"]) == (7, 1)


def test_retraining_without_the_job_uses_the_settings_the_model_records(world):
    with closing(connect(world["client"])) as conn:
        conn.execute("UPDATE models SET job_id = NULL")
        recorded = models.get_model(conn, world["model"]).config
    error, text = tool(
        world, "retrain_model", {"model_id": world["model"], "dataset_id": world["newer"]}
    )
    assert not error, text
    assert payload(world, json.loads(text)["job_id"])["config"] == recorded


def test_retraining_without_the_job_keeps_the_extra_data_the_model_records(world):
    with closing(connect(world["client"])) as conn:
        storage = world["client"].app.state.storage
        extra = ingest_csv(
            storage, conn, world["p"], "extra", DatasetType.TRAIN, io.BytesIO(iris_csv())
        ).id
        conn.execute(
            "UPDATE models SET job_id = NULL, extra_dataset_ids_json = ?", (json.dumps([extra]),)
        )
    path = f"/api/v1/models/{world['model']}/retrain"
    r = world["client"].post(path, json={"dataset_id": world["newer"]}, headers=world["ed"])
    assert r.status_code == 201, r.text
    assert payload(world, r.json()["id"])["extra_dataset_ids"] == [extra]


def test_retraining_checks_the_data_and_the_user(world):
    path = f"/api/v1/models/{world['model']}/retrain"
    client = world["client"]
    r = client.post(path, json={"dataset_id": world["wrong"]}, headers=world["ed"])
    assert r.status_code == 422 and "species" in r.json()["error"], r.text
    r = client.post(path, json={"dataset_id": world["newer"]}, headers=world["vi"])
    assert r.status_code == 403
    r = client.post(path, json={"dataset_id": 999999}, headers=world["ed"])
    assert r.status_code == 404
    error, _ = tool(
        world, "retrain_model", {"model_id": world["model"], "dataset_id": world["newer"]}, "vi"
    )
    assert error


def test_the_model_trained_again_remembers_its_parent(make_client):
    world = build(make_client, start_runner=True)
    client = world["client"]
    path = f"/api/v1/models/{world['model']}/retrain"
    r = client.post(path, json={"dataset_id": world["newer"]}, headers=world["ed"])
    job = wait_job(client, r.json()["id"], world["ed"], timeout=240)
    assert job["status"] == "done", job
    made = client.get(f"/api/v1/models/{job['result']['model_id']}", headers=world["ed"]).json()
    assert made["parent_model_id"] == world["model"] and made["name"] == "churn"
    # the name stays where it was until someone moves it
    assert made["aliases"] == []
    client.delete(f"/api/v1/models/{world['model']}", headers=world["ed"])
    r = client.get(f"/api/v1/models/{made['id']}", headers=world["ed"])
    assert r.json()["parent_model_id"] is None


def test_the_model_page_trains_again_on_chosen_data(world):
    client, p = world["client"], world["p"]
    csrf = login(client, "ed")
    page = f"/projects/{p}/models/{world['model']}"
    assert f'action="{page}/retrain"' in client.get(page).text
    data = {"csrf_token": csrf, "train_dataset_id": str(world["newer"])}
    r = client.post(page + "/retrain", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text
    job_id = int(r.headers["location"].rsplit("/", 1)[1])
    assert payload(world, job_id)["parent_model_id"] == world["model"]
    data["train_dataset_id"] = str(world["wrong"])
    assert client.post(page + "/retrain", data=data).status_code == 422


@pytest.mark.parametrize("retrain_on", ["iris", "extra"])
def test_extra_data_that_is_deleted_or_chosen_is_not_carried_over(world, retrain_on):
    with closing(connect(world["client"])) as conn:
        storage = world["client"].app.state.storage
        extra, gone = (
            ingest_csv(storage, conn, world["p"], n, DatasetType.TRAIN, io.BytesIO(iris_csv())).id
            for n in ("extra", "gone")
        )
        body = {"dataset_id": world["data"], "config": CONFIG, "extra_dataset_ids": [extra, gone]}
        conn.execute("UPDATE jobs SET payload_json = ?", (json.dumps(body),))
        projects.delete_dataset(conn, storage, gone)
    chosen = {"iris": world["data"], "extra": extra}[retrain_on]
    path = f"/api/v1/models/{world['model']}/retrain"
    r = world["client"].post(path, json={"dataset_id": chosen}, headers=world["ed"])
    assert r.status_code == 201, r.text
    carried = payload(world, r.json()["id"]).get("extra_dataset_ids", [])
    assert carried == ([extra] if retrain_on == "iris" else [])


def test_the_model_page_answers_with_a_page_when_the_data_file_is_gone(world):
    client = world["client"]
    csrf = login(client, "ed")
    with closing(connect(client)) as conn:
        client.app.state.storage.delete(projects.get_dataset(conn, world["newer"]).key)
    path = f"/projects/{world['p']}/models/{world['model']}/retrain"
    r = client.post(path, data={"csrf_token": csrf, "train_dataset_id": str(world["newer"])})
    assert r.status_code == 404 and "text/html" in r.headers["content-type"], r.text


def test_the_model_page_offers_data_with_the_target_newest_first_chosen(world):
    client = world["client"]
    login(client, "ed")
    html = client.get(f"/projects/{world['p']}/models/{world['model']}").text
    select = re.search(r'<select[^>]*name="train_dataset_id".*?</select>', html, re.S).group(0)
    assert re.findall(r'<option value="(\d+)"', select) == [str(world["data"]), str(world["newer"])]
    assert re.findall(r'<option value="(\d+)" selected', select) == [str(world["newer"])]
