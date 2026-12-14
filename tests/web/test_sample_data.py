"""The sample data of the home page: who may create it, what the project holds, and that
training and prediction work on it."""

import csv
import io
import re
from contextlib import closing

import pytest
from test_easyml import follow_job, location

from api_helpers import ASSISTANT_OFF, add_user, connect, login
from fione.auth.roles import Role
from fione.projects import service as projects
from fione.web import easyml, samples
from web_helpers import FAST

PATHS = [f"/ui/projects/sample/{name}" for name in samples.EXAMPLES]


@pytest.fixture
def editor(make_client):
    client = make_client()
    add_user(client, "ed", Role.EDITOR)
    return client, login(client, "ed")


def hx(csrf, **headers) -> dict:
    return {"HX-Request": "true", "X-CSRF-Token": csrf, **headers}


def create(client, csrf, example) -> str:
    r = client.post(f"/ui/projects/sample/{example}", headers=hx(csrf))
    assert r.status_code == 200, r.text
    return re.fullmatch(r"/projects/([\w-]+)", r.headers["HX-Redirect"]).group(1)


def project_count(client) -> int:
    with closing(connect(client)) as conn:
        return conn.execute("SELECT COUNT(*) FROM projects").fetchone()[0]


def datasets_of(client, pid):
    with closing(connect(client)) as conn:
        return projects.list_datasets(conn, pid)


def test_the_files_are_the_same_every_time_and_the_new_rows_lack_the_answer():
    for lang in ("en", "ja"):
        for example in samples.EXAMPLES:
            files = samples.sample_files(example, lang)
            assert files == samples.sample_files(example, lang)
            train, new = (list(csv.reader(io.StringIO(data.decode()))) for _, _, data in files)
            assert len(train) == 1 + samples.TRAIN_ROWS and len(new) == 1 + samples.NEW_ROWS
            assert new[0] == train[0][:-1]
            assert not any("sample." in cell for row in train + new for cell in row)
            assert len({row[-1] for row in train[1:]}) >= 2


def test_home_offers_the_samples_to_an_editor_only(editor):
    client, _ = editor
    page = client.get("/").text
    for path in PATHS:
        assert f'hx-post="{path}"' in page
    assert "Try with sample data" in page
    add_user(client, "vi", Role.VIEWER)
    login(client, "vi")
    assert "/ui/projects/sample/" not in client.get("/").text


@pytest.mark.parametrize("example", list(samples.EXAMPLES))
def test_one_post_creates_the_project_with_both_datasets(editor, example):
    client, csrf = editor
    pid = create(client, csrf, example)
    train, new = datasets_of(client, pid)
    assert (train.type, train.n_rows) == ("train", samples.TRAIN_ROWS)
    assert (new.type, new.n_rows) == ("test", samples.NEW_ROWS)
    assert new.n_cols == train.n_cols - 1
    page = client.get(f"/projects/{pid}").text
    assert f'href="/projects/{pid}/datasets/{train.id}/analyze"' in page
    with closing(connect(client)) as conn:
        row = conn.execute(
            "SELECT username, via, project_id, outcome FROM operation_history"
            " WHERE action = 'POST /ui/projects/sample/{example}'"
        ).fetchone()
    assert tuple(row) == ("ed", "web", pid, "200")


def test_who_cannot_create_a_sample(editor):
    client, csrf = editor
    path = PATHS[0]
    assert client.post(path, headers=hx("forged")).status_code == 403
    assert client.post(path, headers={"HX-Request": "true"}).status_code == 403
    assert client.post(path, headers=hx(csrf, Origin="http://other.test")).status_code == 403
    assert client.post("/ui/projects/sample/nope", headers=hx(csrf)).status_code == 404
    add_user(client, "vi", Role.VIEWER)
    assert client.post(path, headers=hx(login(client, "vi"))).status_code == 403
    client.cookies.clear()
    assert client.post(path, headers=hx(csrf)).status_code == 401
    assert project_count(client) == 0


def test_over_the_upload_limit_no_project_is_left(make_client):
    client = make_client(max_upload_bytes=1000)
    add_user(client, "ed", Role.EDITOR)
    r = client.post(PATHS[0], headers=hx(login(client, "ed")))
    assert r.status_code == 413 and "larger than the upload limit" in r.text
    assert project_count(client) == 0


def test_a_failure_after_the_first_dataset_leaves_nothing(editor, monkeypatch):
    client, csrf = editor
    ingest, stored = samples.ingest_upload, []

    async def second_fails(request, conn, pid, *args):
        if stored:
            raise OSError("storage is gone")
        stored.append(pid)
        return await ingest(request, conn, pid, *args)

    monkeypatch.setattr(samples, "ingest_upload", second_fails)
    with pytest.raises(OSError, match="storage is gone"):
        client.post(PATHS[0], headers=hx(csrf))
    assert project_count(client) == 0
    with closing(connect(client)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0] == 0
    prefix = f"projects/{stored[0]}/"
    assert not list(client.app.state.storage.list(prefix))


@pytest.mark.parametrize(
    ("example", "lang", "task"),
    [("members", "ja", "classification"), ("drinks", "en", "regression")],
)
def test_a_sample_trains_and_predicts(make_client, monkeypatch, example, lang, task):
    monkeypatch.delenv("FIONE_JOB_HANDLER_MODULES", raising=False)
    monkeypatch.setattr(easyml, "EASYML_CONFIG", FAST)
    client = make_client(start_runner=True, **ASSISTANT_OFF)
    add_user(client, "ed", Role.EDITOR)
    csrf = login(client, "ed")
    client.cookies.set("fione_lang", lang)
    pid = create(client, csrf, example)
    train, new = datasets_of(client, pid)
    *inputs, target = [name for name, _ in train.schema]

    analyze = f"/projects/{pid}/datasets/{train.id}/analyze"
    page = client.get(analyze).text
    assert f'<option value="{target}" selected>' in page
    assert f'name="task" value="{task}" checked' in page
    for name in inputs:  # nothing is set aside as an id or a copy of the answer
        assert f'name="inputs" value="{name}" checked' in page

    form = {
        "csrf_token": csrf,
        "target": target,
        "inputs": inputs,
        "task": task,
        "runtime": "1",
    }
    run = analyze.replace("/analyze", "/run")
    job = location(client.post(run, data=form, follow_redirects=False))
    model_id = follow_job(client, job).split("/")[-2]

    predict = f"/projects/{pid}/models/{model_id}/predict"
    assert f'<option value="{new.id}"' in client.get(predict).text  # offered to predict on
    form = {"csrf_token": csrf, "dataset_id": str(new.id)}
    job = location(client.post(predict + "/run", data=form, follow_redirects=False))
    result = client.get(follow_job(client, job)).text
    assert result.count("<tr>") == 1 + samples.NEW_ROWS
