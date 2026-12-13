"""A ZIP of images uploaded through the API and the screen: a job makes the dataset."""

import importlib.util
import re
import time
from contextlib import closing

import httpx
import pytest

from api_helpers import ASSISTANT_OFF, add_user, bearer, connect, login, upload
from fione.auth.roles import Role
from fione.data.profile import IN_PATH, profile_dataset
from fione.jobs import store, worker
from fione.jobs.store import JobStatus
from fione.projects import service as projects
from fione.projects import upload_tokens
from fione.projects.ingest import read_dataset
from fione.projects.service import DatasetType
from fione.web import easyml
from image_helpers import picture, two_colours, use_tiny_model, zipped
from web_helpers import FAST


@pytest.fixture
def make_setup(make_client, monkeypatch, tmp_path):
    def make(*, model=True, **settings):
        settings.setdefault("start_runner", True)
        if model:
            settings["image_model_path"] = use_tiny_model(monkeypatch, tmp_path)
        client = make_client(**settings, **ASSISTANT_OFF)
        user = add_user(client, "ed", Role.EDITOR)
        with closing(connect(client)) as conn:
            project = projects.create_project(conn, user, "P")
        return client, user, project.id

    return make


def post_zip(client, user, project_id, files, **kwargs):
    headers = bearer(client, user.id, name=str(time.monotonic()))
    return upload(client, project_id, zipped(files), filename="p.zip", headers=headers, **kwargs)


def finished(client, job_id, timeout=60.0) -> store.Job:
    deadline = time.monotonic() + timeout
    while True:
        with closing(connect(client)) as conn:
            job = store.get_job(conn, job_id)
        if job.status in store.TERMINAL:
            return job
        assert time.monotonic() < deadline, f"the job is still {job.status}"
        time.sleep(0.1)


def datasets(client, project_id):
    with closing(connect(client)) as conn:
        return projects.list_datasets(conn, project_id)


def staged(client, project_id) -> list[str]:
    return client.app.state.storage.list(f"projects/{project_id}/uploads/")


def test_the_upload_answers_with_a_job_that_makes_the_dataset(make_setup):
    client, user, pid = make_setup()
    r = post_zip(client, user, pid, {**two_colours(12), "red/notes.gif": b"GIF89a"})
    assert r.status_code == 202, r.text
    job = finished(client, r.json()["job_id"])
    assert job.status is JobStatus.DONE, job.message
    (dataset,) = datasets(client, pid)
    assert job.result == {"dataset_id": dataset.id, "n_rows": 24, "skipped": {"unsupported": 1}}
    assert (dataset.name, dataset.type, dataset.n_cols) == ("train", DatasetType.TRAIN, 386)
    assert staged(client, pid) == []
    shown = client.get(f"/api/v1/jobs/{job.id}", headers=bearer(client, user.id, "j")).json()
    assert "key" not in shown["payload"]
    frame = read_dataset(client.app.state.storage, dataset)
    leaks = profile_dataset(frame, target="folder").leak_suspects
    assert ("path", IN_PATH) in {(s.column, s.reason) for s in leaks}


def test_without_the_model_a_zip_of_images_is_refused(make_setup):
    client, user, pid = make_setup(model=False, start_runner=False)
    r = post_zip(client, user, pid, two_colours(1))
    assert r.status_code == 422, r.text
    assert "image model is not installed" in r.json()["error"]
    assert datasets(client, pid) == [] and staged(client, pid) == []


def test_without_onnxruntime_a_zip_of_images_is_refused(make_setup, monkeypatch):
    client, user, pid = make_setup(start_runner=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    r = post_zip(client, user, pid, two_colours(1))
    assert r.status_code == 422, r.text
    assert "image model is not installed" in r.json()["error"]


def test_a_job_that_reads_no_picture_fails_and_leaves_nothing(make_setup):
    client, user, pid = make_setup()
    r = post_zip(client, user, pid, {"a.png": b"not a picture"})
    job = finished(client, r.json()["job_id"])
    assert job.status is JobStatus.FAILED
    assert job.message.startswith("the zip file holds no image that can be read")
    assert datasets(client, pid) == [] and staged(client, pid) == []


def test_the_zip_of_a_job_cancelled_in_the_queue_goes_with_the_next_job(make_setup):
    client, user, pid = make_setup(start_runner=False)
    first = post_zip(client, user, pid, two_colours(1)).json()["job_id"]
    with closing(connect(client)) as conn:
        store.cancel_queued(conn, first)
    assert len(staged(client, pid)) == 1
    second = post_zip(client, user, pid, two_colours(2)).json()["job_id"]
    with closing(connect(client)) as conn:
        assert store.claim_job(conn, second, "t")  # the runner is off: run it here
        worker._run(conn, store.get_job(conn, second), client.app.state.settings)
        assert store.get_job(conn, second).status is JobStatus.DONE
    assert staged(client, pid) == []


def test_an_upload_url_does_not_take_images(make_setup):
    client, user, pid = make_setup(mcp_enabled=True, mcp_write_enabled=True, start_runner=False)
    with closing(connect(client)) as conn:
        token = upload_tokens.create(conn, user.id, pid, "up", DatasetType.TRAIN)
    r = client.put(f"/api/v1/uploads/{token}", content=zipped(two_colours(1)))
    assert r.status_code == 422, r.text
    assert "REST API" in r.json()["error"]
    assert datasets(client, pid) == [] and staged(client, pid) == []


def test_a_zip_with_documents_beside_pictures_is_still_read_as_documents(make_setup):
    client, user, pid = make_setup(start_runner=False)
    r = post_zip(client, user, pid, {"a.md": b"# a", "b.png": picture()})
    assert r.status_code == 201, r.text
    assert [c["name"] for c in r.json()["schema"]] == ["path", "folder", "text"]


def follow(client, job_url, timeout=60.0) -> str:
    deadline = time.monotonic() + timeout
    while True:
        r = client.get(job_url + "/status", headers={"HX-Request": "true"})
        assert r.status_code == 200, r.text
        if "HX-Redirect" in r.headers:
            return r.headers["HX-Redirect"]
        status = re.search(r'data-job-status="(\w+)"', r.text).group(1)
        assert status in ("queued", "running"), r.text
        assert time.monotonic() < deadline, f"the job is still {status}"
        time.sleep(0.2)


def test_the_screen_goes_to_the_job_and_on_to_the_analysis(make_setup, monkeypatch):
    monkeypatch.setattr(easyml, "EASYML_CONFIG", FAST)
    client, user, pid = make_setup()
    csrf = login(client, "ed")

    def send(path, **data) -> httpx.Response:
        return client.post(
            path,
            data={"csrf_token": csrf, **data},
            files={"file": ("pets.zip", zipped(two_colours(12)), "application/zip")},
            follow_redirects=False,
        )

    r = send(f"/projects/{pid}/upload")
    job_url = r.headers["location"]
    assert re.fullmatch(rf"/projects/{pid}/jobs/\d+", job_url), r.text
    page = client.get(job_url).text
    assert "Reading" in page and f"/projects/{pid}/jobs" in page
    analyze = follow(client, job_url)
    assert f'href="{job_url}"' in client.get(f"/projects/{pid}").text
    (dataset,) = datasets(client, pid)
    assert dataset.name == "pets"
    assert analyze == f"/projects/{pid}/datasets/{dataset.id}/analyze"
    form = client.get(analyze).text
    assert re.search(r'<option value="folder"[^>]*selected', form)  # what to predict
    assert client.get(f"/projects/{pid}/jobs").status_code == 200

    r = send(f"/projects/{pid}/datasets", kind="test")
    plain = follow(client, r.headers["location"])
    assert re.fullmatch(rf"/projects/{pid}/datasets/\d+", plain)
    assert client.get(plain).status_code == 200

    # train on the folder, then a ZIP of new pictures on the model's prediction screen
    r = client.post(
        f"/projects/{pid}/datasets/{dataset.id}/run",
        data={
            "csrf_token": csrf,
            "target": "folder",
            "inputs": [f"image_{i:03d}" for i in range(384)],
            "task": "classification",
            "runtime": "1",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text
    summary = follow(client, r.headers["location"], timeout=120)
    model_id = int(re.search(r"/models/(\d+)/", summary).group(1))
    predict = f"/projects/{pid}/models/{model_id}/predict"
    r = send(predict)
    back = follow(client, r.headers["location"])
    assert re.fullmatch(rf"{predict}\?dataset=\d+", back), back
    assert client.get(back).status_code == 200
