"""The EasyML wizard through its HTML endpoints: the iris and a regression flow with the job
runner in process, and the refusals (bad files, bad settings, CSRF, other projects, viewers),
escaping, polling, cancelling, error pages and upload limits."""

import csv
import dataclasses
import gzip
import io
import json
import re
import time
import types
import zipfile
from contextlib import closing
from html import escape
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pandas as pd
import pytest

from api_helpers import ASSISTANT_OFF, add_user, connect, iris_csv, iris_frame, login
from fione import i18n
from fione.auth import service as auth
from fione.auth.roles import Role
from fione.data.profile import DerivedTarget, PairedTarget, ProductTarget
from fione.engine import explain
from fione.engine.artifact import save_model
from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.jobs import store
from fione.jobs.store import JobStatus
from fione.models import service as models
from fione.models.rating import Baseline, star_rating
from fione.predict import batch
from fione.projects import documents
from fione.projects import service as projects
from fione.projects.ingest import ingest_csv
from fione.projects.service import DatasetType
from fione.tools import builtin
from fione.web import easyml, uploads, views
from fione.web.headers import CONTENT_SECURITY_POLICY
from web_helpers import FAST, iris_test_csv, make_world

INPUTS = ["sepal length (cm)", "sepal width (cm)", "petal length (cm)", "petal width (cm)"]
XSS = ["<script>alert(1)</script>", '"><img src=x onerror=alert(1)>']
HTML = {"Accept": "text/html,application/xhtml+xml"}
CSP = CONTENT_SECURITY_POLICY


def location(r) -> str:
    assert r.status_code == 303, r.text
    return r.headers["location"]


def upload(client, path, csrf, content, filename="data.csv", **kwargs):
    return client.post(
        path,
        data={"csrf_token": csrf},
        files={"file": (filename, content, "text/csv")},
        follow_redirects=False,
        **kwargs,
    )


def run_form(csrf, target="species", inputs=INPUTS, task="classification", **extra):
    return {
        "csrf_token": csrf,
        "target": target,
        "inputs": inputs,
        "task": task,
        "runtime": "1",
        **extra,
    }


def follow_job(client, job_url, timeout=90.0) -> str:
    """Poll the job's status fragment as HTMX does until it sends us on; returns where."""
    deadline = time.monotonic() + timeout
    while True:
        r = client.get(job_url + "/status", headers={"HX-Request": "true"})
        assert r.status_code == 200, r.text
        if "HX-Redirect" in r.headers:
            assert "hx-trigger" not in r.text  # finished: polling stops
            return r.headers["HX-Redirect"]
        status = re.search(r'data-job-status="(\w+)"', r.text).group(1)
        assert status in ("queued", "running"), r.text
        assert 'hx-trigger="every 2s"' in r.text
        assert time.monotonic() < deadline, f"the job is still {status}"
        time.sleep(0.3)


def stars_of(html: str) -> int:
    found = re.search(r'aria-label="(\d) out of 5 stars" data-stars="(\d)"', html)
    assert found, "no star rating"
    assert found.group(1) == found.group(2)
    return int(found.group(1))


def job_count(client) -> int:
    with closing(connect(client)) as conn:
        return conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


def dataset_count(client) -> int:
    with closing(connect(client)) as conn:
        return conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0]


@pytest.fixture
def owner(make_client):
    """A client signed in as ``ed``, the owner of project ``P``: ``(client, pid, csrf)``."""
    client = make_client()
    user = add_user(client, "ed", Role.EDITOR)
    with closing(connect(client)) as conn:
        project = projects.create_project(conn, user, "P")
    return client, project.id, login(client, "ed")


@pytest.fixture
def runner_owner(make_client, monkeypatch):
    """As ``owner``, with the job runner in process and fast training configs, and the
    assistant off as by default: the whole flow needs no language model."""
    monkeypatch.delenv("FIONE_JOB_HANDLER_MODULES", raising=False)
    monkeypatch.setattr(easyml, "EASYML_CONFIG", FAST)
    client = make_client(start_runner=True, **ASSISTANT_OFF)
    add_user(client, "ed", Role.EDITOR)
    csrf = login(client, "ed")
    r = client.post(
        "/ui/projects", data={"name": "Iris"}, headers={"HX-Request": "true", "X-CSRF-Token": csrf}
    )
    assert r.status_code == 200, r.text
    with closing(connect(client)) as conn:
        pid = conn.execute("SELECT id FROM projects").fetchone()[0]
    return client, pid, csrf


# --- the whole flows ----------------------------------------------------------------------


def test_the_iris_flow_ends_with_a_star_rating_and_a_prediction_download(runner_owner):
    client, pid, csrf = runner_owner
    home = client.get("/").text
    assert f'href="/projects/{pid}"' in home  # project cards link to the dashboard
    dashboard = client.get(f"/projects/{pid}").text
    assert f'href="/projects/{pid}/upload"' in dashboard and "Upload training data" in dashboard

    analysis_url = location(upload(client, f"/projects/{pid}/upload", csrf, iris_csv(), "iris.csv"))
    assert re.fullmatch(rf"/projects/{pid}/datasets/\d+/analyze", analysis_url)
    page = client.get(analysis_url).text
    assert '<option value="species" selected>' in page  # the last column
    assert 'id="task-classification" name="task" value="classification" checked' in page
    for name in INPUTS:
        assert f'name="inputs" value="{name}" checked' in page
    assert page.count('<tr><td class="num">') == 10  # the first 10 rows
    assert "3 different values" in page and "150" in page
    assert 'name="runtime" value="3" checked' in page  # 3 minutes by default

    job_url = location(
        client.post(
            analysis_url.replace("/analyze", "/run"), data=run_form(csrf), follow_redirects=False
        )
    )
    assert re.fullmatch(rf"/projects/{pid}/jobs/\d+", job_url)
    page = client.get(job_url).text
    assert 'aria-live="polite"' in page and "Stop training" in page
    summary_url = follow_job(client, job_url)
    assert re.fullmatch(rf"/projects/{pid}/models/\d+/summary", summary_url)

    summary = client.get(summary_url).text
    assert 1 <= stars_of(summary) <= 5
    assert stars_of(summary) >= 4  # iris is easy: well above always guessing one species
    assert "right about" in summary and "Guide" in summary
    assert "Enough models were tried" in summary  # max_models = 1
    assert "/api/v1/models/" in summary and "docker run" in summary
    model_id = summary_url.split("/")[-2]

    predict_url = f"/projects/{pid}/models/{model_id}/predict"
    page = client.get(predict_url).text
    for name in INPUTS:
        assert f"<code>{name}</code>" in page
    columns_url = location(upload(client, predict_url, csrf, iris_test_csv(), "iris_test.csv"))
    dataset_id = parse_qs(urlsplit(columns_url).query)["dataset"][0]
    page = client.get(columns_url).text
    for name in INPUTS:
        assert f'name="include" value="{name}" checked' in page
    form = {"csrf_token": csrf, "dataset_id": dataset_id, "include": ["petal width (cm)"]}
    job_url = location(client.post(predict_url + "/run", data=form, follow_redirects=False))
    result_url = follow_job(client, job_url)
    assert result_url == job_url + "/result"

    result = client.get(result_url).text
    assert result.count("<tr>") == 1 + 20  # header and the first 20 rows
    assert not re.search(r"\d\.\d{10,}<", result)  # probabilities shown to 6 digits
    download = re.search(r'href="(/api/v1/projects/[^"]+/download)"', result).group(1)
    r = client.get(download)
    assert r.status_code == 200
    assert 'filename="predict_iris_test.csv"' in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["predict", "p_setosa", "p_versicolor", "p_virginica", "petal width (cm)"]
    assert len(rows) == 1 + 150


def test_a_regression_flow(runner_owner):
    client, pid, csrf = runner_owner
    rng = np.random.default_rng(0)
    frame = pd.DataFrame({"size": rng.uniform(20, 200, 80), "rooms": rng.integers(1, 6, 80)})
    frame["price"] = 3 * frame["size"] + 20 * frame["rooms"] + rng.normal(0, 5, 80)
    analysis_url = location(
        upload(client, f"/projects/{pid}/upload", csrf, frame.to_csv(index=False).encode())
    )
    page = client.get(analysis_url).text
    assert '<option value="price" selected>' in page
    assert 'value="regression" checked' in page and "suggests regression" in page
    form = run_form(csrf, "price", ["size", "rooms"], "regression")
    job_url = location(
        client.post(analysis_url.replace("/analyze", "/run"), data=form, follow_redirects=False)
    )
    summary_url = follow_job(client, job_url)
    summary = client.get(summary_url).text
    assert 1 <= stars_of(summary) <= 5
    assert "typically off by about" in summary and "Regression" in summary

    predict_url = summary_url.replace("/summary", "/predict")
    data = frame.drop(columns=["price"]).to_csv(index=False).encode()
    columns_url = location(upload(client, predict_url, csrf, data, "houses.csv"))
    dataset_id = parse_qs(urlsplit(columns_url).query)["dataset"][0]
    assert "“predict_lower” and “predict_upper”" in client.get(columns_url).text
    form = {"csrf_token": csrf, "dataset_id": dataset_id}
    job_url = location(client.post(predict_url + "/run", data=form, follow_redirects=False))
    result = client.get(follow_job(client, job_url)).text
    heads = re.findall(r'<th scope="col"[^>]*>([^<]+)</th>', result)
    assert heads[:3] == ["predict", "predict_lower", "predict_upper"]
    assert "about 9 in 10 true values fall inside" in result
    download = re.search(r'href="(/api/v1/projects/[^"]+/download)"', result).group(1)
    rows = list(csv.reader(io.StringIO(client.get(download).text)))
    assert rows[0] == ["predict", "predict_lower", "predict_upper"]
    assert all(float(low) < float(value) < float(high) for value, low, high in rows[1:])


# --- refusals: nothing is stored or queued ------------------------------------------------


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "The file is empty"),
        (b"a,b\n", "no data rows"),
        (bytes(range(128, 256)) * 50, "could not read the text of this file"),
        (b"a,b\n1,2\n3,4,5\n", "could not read the file as CSV"),
        (b'{"a": 1}\n{"a": 2,\n', "could not read the file as JSON"),
        (b'{"a": 1}\n{"a": "\xff"}\n', "the JSON is not valid UTF-8"),  # JSON, not a CSV
        (b'{"7": [1, 2], "12": [3]}', "one row with a column per ID"),
        (b"\x1f\x8bbroken", "could not unpack this .gz file"),
        (gzip.compress(bytes(257) + b"ustar" + bytes(250), mtime=0), "holds a tar archive"),
        (b"PK\x05\x06" + bytes(18), "This ZIP file has no files"),
        (b"a,b\n1," + b"x" * 3_000_000 + b"\n", "One row of the file is too long to read"),
    ],
)
def test_a_bad_csv_is_refused_in_plain_words(owner, content, message):
    client, pid, csrf = owner
    r = upload(client, f"/projects/{pid}/upload", csrf, content)
    assert r.status_code == 422, r.text
    assert message in r.text and 'role="alert"' in r.text
    assert dataset_count(client) == 0
    assert "/tmp/" not in r.text and str(client.app.state.settings.data_dir) not in r.text


def test_an_upload_without_a_file_is_refused(owner):
    client, pid, csrf = owner
    r = client.post(
        f"/projects/{pid}/upload", data={"csrf_token": csrf}, files={"other": ("x", b"")}
    )
    assert r.status_code == 422 and "Choose a CSV, JSON, Excel or Parquet file" in r.text


def test_a_gzip_upload_is_unpacked_and_named_after_the_file(owner):
    client, pid, csrf = owner
    packed = gzip.compress(iris_csv())
    r = upload(client, f"/projects/{pid}/upload", csrf, packed, filename="iris.csv.gz")
    page = client.get(location(r))
    assert page.status_code == 200
    assert "iris" in page.text and "iris.csv" not in page.text
    assert "petal length (cm)" in page.text


@pytest.mark.parametrize("suffix", [".xlsx", ".parquet"])
def test_an_excel_or_parquet_upload_is_named_after_the_file(owner, suffix):
    client, pid, csrf = owner
    frame = pd.read_csv(io.BytesIO(iris_csv()))
    out = io.BytesIO()
    frame.to_excel(out, index=False) if suffix == ".xlsx" else frame.to_parquet(out)
    r = upload(client, f"/projects/{pid}/upload", csrf, out.getvalue(), filename=f"iris{suffix}")
    page = client.get(location(r))
    assert page.status_code == 200
    assert "iris" in page.text and f"iris{suffix}" not in page.text
    assert "petal length (cm)" in page.text


@pytest.mark.parametrize(
    ("content", "filename", "message"),
    [
        (bytes.fromhex("d0cf11e0a1b11ae1") + bytes(100), "a.xls", "cannot read .xls files"),
        (b"PAR1" + bytes(40) + b"PAR1", "a.parquet", "could not read this Parquet file"),
    ],
)
def test_an_unreadable_excel_or_parquet_file_is_refused_in_plain_words(
    owner, content, filename, message
):
    client, pid, csrf = owner
    r = upload(client, f"/projects/{pid}/upload", csrf, content, filename=filename)
    assert r.status_code == 422, r.text
    assert message in r.text and dataset_count(client) == 0


@pytest.fixture
def analysis(owner):
    client, pid, csrf = owner
    url = location(upload(client, f"/projects/{pid}/upload", csrf, iris_csv()))
    return client, url.replace("/analyze", "/run"), csrf


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"runtime": "custom", "runtime_custom": "0"}, "whole number of minutes"),
        ({"runtime": "custom", "runtime_custom": "abc"}, "whole number of minutes"),
        ({"runtime": "custom", "runtime_custom": "1.5"}, "whole number of minutes"),
        ({"runtime": "custom", "runtime_custom": "1234567"}, "whole number of minutes"),
        ({"runtime": "7"}, "whole number of minutes"),
        ({"runtime": ""}, "whole number of minutes"),
        ({"inputs": []}, "at least one input column"),
        ({"inputs": ["species"]}, "at least one input column"),
        ({"inputs": ["nope"]}, "not in this data"),
        ({"target": "nope"}, "Choose a column to predict"),
        ({"task": "auto"}, "Choose a prediction type"),
    ],
)
def test_bad_settings_go_back_to_the_analysis_with_nothing_queued(analysis, change, message):
    client, run_url, csrf = analysis
    r = client.post(run_url, data=run_form(csrf) | change)
    assert r.status_code == 422, r.text
    assert message in r.text and 'id="run-errors"' in r.text
    assert job_count(client) == 0


def test_a_custom_runtime_is_used_in_minutes(analysis):
    client, run_url, csrf = analysis
    r = client.post(
        run_url, data=run_form(csrf, runtime="custom", runtime_custom="45"), follow_redirects=False
    )
    job_id = int(location(r).rsplit("/", 1)[1])
    with closing(connect(client)) as conn:
        config = store.get_job(conn, job_id).payload["config"]
    assert config["max_runtime_secs"] == 45 * 60
    assert config["task"] == "classification" and config["target"] == "species"
    assert config["ignored_columns"] == []


@pytest.mark.parametrize(
    ("label", "metric"), [(["a"] * 380 + ["b"] * 20, "aucpr"), (["a", "b"] * 200, "auto")]
)
def test_the_ranking_metric_follows_the_data(owner, label, metric):
    client, pid, csrf = owner
    frame = pd.DataFrame({"x": np.random.default_rng(1).normal(size=400), "label": label})
    url = location(
        upload(client, f"/projects/{pid}/upload", csrf, frame.to_csv(index=False).encode())
    )
    form = run_form(csrf, target="label", inputs=["x"])
    r = client.post(url.replace("/analyze", "/run"), data=form, follow_redirects=False)
    job_id = int(location(r).rsplit("/", 1)[1])
    with closing(connect(client)) as conn:
        config = store.get_job(conn, job_id).payload["config"]
    assert config["sort_metric"] == metric


def test_unchecked_inputs_are_ignored_columns(analysis):
    client, run_url, csrf = analysis
    r = client.post(run_url, data=run_form(csrf, inputs=INPUTS[:2]), follow_redirects=False)
    job_id = int(location(r).rsplit("/", 1)[1])
    with closing(connect(client)) as conn:
        config = store.get_job(conn, job_id).payload["config"]
    assert config["ignored_columns"] == INPUTS[2:]


def test_a_settings_error_of_the_service_is_shown_inline(owner):
    client, pid, csrf = owner
    url = location(upload(client, f"/projects/{pid}/upload", csrf, iris_csv()))
    with closing(connect(client)) as conn:  # the dataset is no training data
        conn.execute("UPDATE datasets SET type = 'test'")
    r = client.post(url.replace("/analyze", "/run"), data=run_form(csrf))
    assert r.status_code == 422 and "training needs a train dataset" in r.text
    assert "This is not training data" in r.text
    assert job_count(client) == 0


def test_a_prediction_file_missing_columns_lists_them_and_is_not_kept(make_client):
    world = make_world(make_client())
    csrf = world.login("ed")
    before = dataset_count(world.client)
    content = iris_frame()[["sepal length (cm)", "petal width (cm)"]].to_csv(index=False).encode()
    r = upload(world.client, world.path("/projects/{p}/models/{model}/predict"), csrf, content)
    assert r.status_code == 422, r.text
    assert "missing 2 columns" in r.text
    assert "<li><code>sepal width (cm)</code></li>" in r.text
    assert "<li><code>petal length (cm)</code></li>" in r.text
    assert dataset_count(world.client) == before


def test_a_dataset_of_the_project_with_every_input_can_be_chosen_to_predict(make_client):
    world = make_world(make_client())
    csrf = world.login("ed")
    narrow = iris_frame()[["sepal length (cm)", "petal width (cm)"]]
    with closing(connect(world.client)) as conn:
        short = ingest_csv(
            world.client.app.state.storage, conn, world.p, "too_narrow", DatasetType.TRAIN,
            io.BytesIO(narrow.to_csv(index=False).encode()),
        )  # fmt: skip
    jobs = job_count(world.client)
    page = world.client.get(world.path("/projects/{p}/models/{model}/predict")).text
    assert "Or predict a dataset of this project" in page
    assert world.path('<option value="{test}">iris_test') in page  # every input: listed
    assert f'<option value="{short.id}">' not in page  # an input missing: not listed
    chosen = world.client.get(world.path("/projects/{p}/models/{model}/predict?dataset={test}"))
    assert chosen.status_code == 200 and "has every column the model needs" in chosen.text
    refused = world.client.get(
        world.path("/projects/{p}/models/{model}/predict?dataset=") + str(short.id)
    )
    assert refused.status_code == 422 and "The dataset is missing 2 columns" in refused.text
    assert "<li><code>sepal width (cm)</code></li>" in refused.text
    assert "Choose another dataset" in refused.text
    run = world.client.post(
        world.path("/projects/{p}/models/{model}/predict/run"),
        data={"csrf_token": csrf, "dataset_id": str(short.id)},
    )
    assert run.status_code == 422 and "The dataset is missing 2 columns" in run.text
    assert job_count(world.client) == jobs  # no prediction was queued
    with closing(connect(world.client)) as conn:
        assert projects.get_dataset(conn, short.id)  # an existing dataset is not deleted


def test_extra_columns_of_a_prediction_file_are_noted(make_client):
    world = make_world(make_client())
    csrf = world.login("ed")
    frame = iris_frame().drop(columns=["species"]).assign(note="x")
    url = location(
        upload(
            world.client,
            world.path("/projects/{p}/models/{model}/predict"),
            csrf,
            frame.to_csv(index=False).encode(),
        )
    )
    page = world.client.get(url).text
    assert "1 columns are not used by the model" in page
    assert 'value="note" checked' in page and "Not used by the model" in page


def test_the_predict_form_checkbox_sets_the_payload(make_client, monkeypatch):
    world = make_world(make_client())
    csrf = world.login("ed")
    page = world.client.get(world.path("/projects/{p}/models/{model}/predict?dataset={test}")).text
    assert '<input class="checkbox" type="checkbox" id="contributions" name="contributions"' in page
    assert "Explain each prediction" in page and "Up to 100,000 rows" in page
    assert 'name="contributions" value="true" checked' not in page  # off unless asked for
    url = world.path("/projects/{p}/models/{model}/predict/run")
    form = {"csrf_token": csrf, "dataset_id": world.path("{test}"), "include": [INPUTS[0]]}
    payloads = []
    for extra in ({}, {"contributions": "true"}):
        r = world.client.post(url, data={**form, **extra}, follow_redirects=False)
        job_id = int(location(r).rsplit("/", 1)[1])
        with closing(connect(world.client)) as conn:
            payloads.append(store.get_job(conn, job_id).payload)
    assert [p["include_contributions"] for p in payloads] == [False, True]
    monkeypatch.setattr(batch, "MAX_CONTRIBUTION_ROWS", 1)
    before = job_count(world.client)
    r = world.client.post(url, data={**form, "contributions": "true"})
    assert r.status_code == 422 and "contributions are limited to 1 rows" in r.text
    assert job_count(world.client) == before


@pytest.mark.parametrize(
    ("method", "template", "form"),
    [
        ("POST", "/projects/{p}/datasets/{train}/run", {"target": "species"}),
        ("POST", "/projects/{p}/jobs/{job}/cancel", {}),
        ("POST", "/projects/{p}/models/{model}/predict/run", {"dataset_id": "1"}),
        ("UPLOAD", "/projects/{p}/upload", {}),
        ("UPLOAD", "/projects/{p}/models/{model}/predict", {}),
    ],
)
@pytest.mark.parametrize("token", [None, "wrong"])
def test_a_post_without_the_csrf_token_is_a_403_page(make_client, method, template, form, token):
    world = make_world(make_client())
    world.login("ed")
    before = (job_count(world.client), dataset_count(world.client))
    data = form | ({"csrf_token": token} if token else {})
    path = world.path(template)
    if method == "UPLOAD":
        files = {"file": ("d.csv", iris_csv(), "text/csv")}
        r = world.client.post(path, data=data, files=files)
    else:
        r = world.client.post(path, data=data)
    assert r.status_code == 403
    assert "text/html" in r.headers["content-type"] and "This page has expired" in r.text
    assert (job_count(world.client), dataset_count(world.client)) == before
    with closing(connect(world.client)) as conn:
        assert store.get_job(conn, world.ids[world.p]["job"]).status == JobStatus.QUEUED


def test_a_cross_site_upload_is_refused_before_it_is_read(owner):
    client, pid, csrf = owner
    r = upload(
        client,
        f"/projects/{pid}/upload",
        csrf,
        iris_csv(),
        headers={"Origin": "https://evil.example"},
    )
    assert r.status_code == 403 and dataset_count(client) == 0


# --- cancelling and polling ---------------------------------------------------------------


def test_cancelling_a_queued_training(make_client):
    world = make_world(make_client())
    csrf = world.login("ed")
    job_url = world.path("/projects/{p}/jobs/{job}")
    page = world.client.get(job_url).text
    assert '<details class="confirm"' in page and "Yes, stop" in page
    assert "onclick" not in page and "confirm(" not in page
    assert 'hx-trigger="every 2s"' in page
    r = world.client.post(job_url + "/cancel", data={"csrf_token": csrf}, follow_redirects=False)
    assert location(r) == job_url
    with closing(connect(world.client)) as conn:
        assert store.get_job(conn, world.ids[world.p]["job"]).status == JobStatus.CANCELLED
    page = world.client.get(job_url).text
    assert "This run was stopped" in page and "Back to data analysis" in page
    assert "hx-trigger" not in page and "Yes, stop" not in page
    fragment = world.client.get(job_url + "/status", headers={"HX-Request": "true"})
    assert "hx-trigger" not in fragment.text and "HX-Redirect" not in fragment.headers
    assert 'id="job-cancel" hx-swap-oob="true"' in fragment.text  # the panel goes too
    # Cancelling a finished job again changes nothing.
    r = world.client.post(job_url + "/cancel", data={"csrf_token": csrf}, follow_redirects=False)
    assert location(r) == job_url


def test_an_ended_run_is_not_named_as_running(make_client):
    """Once a job has ended, its page names it in the past and no longer says that it updates
    by itself; the fragment that sees the end replaces the heading too."""
    world = make_world(make_client())
    csrf = world.login("ed")
    job_url = world.path("/projects/{p}/jobs/{job}")
    page = world.client.get(job_url).text
    assert '<h1 class="page-header__title">Training your model</h1>' in page
    assert "This page updates by itself." in page
    world.client.post(job_url + "/cancel", data={"csrf_token": csrf}, follow_redirects=False)
    page = world.client.get(job_url).text
    assert '<h1 class="page-header__title">Model training</h1>' in page
    assert "<title>Model training · " in page
    assert "Training your model" not in page and "updates by itself" not in page
    fragment = world.client.get(job_url + "/status", headers={"HX-Request": "true"}).text
    assert 'id="job-header" hx-swap-oob="true"' in fragment and "Model training" in fragment
    world.client.cookies.set("fione_lang", "ja")
    page = world.client.get(job_url).text
    assert "モデルの学習" in page and "モデルを学習中" not in page


def test_a_viewer_watches_but_cannot_cancel(make_client):
    world = make_world(make_client())
    csrf = world.login("vi")
    job_url = world.path("/projects/{p}/jobs/{job}")
    page = world.client.get(job_url).text
    assert 'hx-trigger="every 2s"' in page and "Yes, stop" not in page
    r = world.client.post(job_url + "/cancel", data={"csrf_token": csrf})
    assert r.status_code == 403
    with closing(connect(world.client)) as conn:
        assert store.get_job(conn, world.ids[world.p]["job"]).status == JobStatus.QUEUED


def test_polling_an_expired_session_sends_htmx_to_the_login_page(make_client):
    world = make_world(make_client())
    path = world.path("/projects/{p}/jobs/{job}/status")
    r = world.client.get(
        path, headers={"HX-Request": "true", "HX-Current-URL": "http://x/projects"}
    )
    assert r.status_code == 401 and r.headers["HX-Redirect"] == "/login?next=%2Fprojects"


def test_a_failed_training_shows_the_redacted_message_and_the_way_back(make_client):
    world = make_world(make_client())
    world.login("ed")
    job_id = world.ids[world.p]["job"]
    message = "target has missing values in 3 rows\nTraceback: /srv/secret/path.py line 1"
    with closing(connect(world.client)) as conn:
        store.claim_job(conn, job_id, "token")
        store.finish_job(conn, job_id, JobStatus.FAILED, message=message)
    page = world.client.get(world.path("/projects/{p}/jobs/{job}")).text
    assert "target has missing values in 3 rows" in page
    assert "Traceback" not in page and "/srv/secret" not in page
    assert "Back to data analysis" in page and "analyze?target=species" in page
    assert 'hx-trigger="every 2s"' not in page  # the status is no longer polled


def test_a_running_job_shows_what_the_engine_does(make_client):
    from fione.engine.events import Event

    world = make_world(make_client())
    world.login("vi")
    job_id = world.ids[world.p]["job"]
    with closing(connect(world.client)) as conn:
        store.claim_job(conn, job_id, "token")
        store.append_event(conn, job_id, Event("started", data={"n_rows": 150}))
        for trial, best in enumerate([0.4, 0.25]):
            data = {"family": "LightGBM", "trial": trial, "state": "complete", "best_so_far": best}
            store.append_event(conn, job_id, Event("trial", data=data))
    fragment = world.client.get(
        world.path("/projects/{p}/jobs/{job}/status"), headers={"HX-Request": "true"}
    ).text
    assert "Trying LightGBM models" in fragment and 'hx-trigger="every 2s"' in fragment
    assert re.search(r"Models tried</dt><dd>2<", fragment) and "0.25" in fragment
    assert re.search(r'<progress class="progress" max="100" value="\d+"', fragment)


# --- leak warnings ------------------------------------------------------------------------


def leak_frame(noise: float, name: str = "noisy", n: int = 300) -> pd.DataFrame:
    """``name`` is a noisy copy of the target ``label``, ``copy`` an identical one."""
    rng = np.random.default_rng(0)
    label = rng.choice(["no", "yes"], n)
    return pd.DataFrame(
        {
            "x": rng.normal(size=n),
            "z": rng.normal(size=n),
            name: (label == "yes") + rng.normal(0, noise, n),
            "copy": label,
            "label": label,
        }
    )


def alerts(page: str) -> dict[str, str]:
    """The text of each note above the columns -> its level."""
    found = re.findall(
        r'<div class="alert alert-(\w+)" role="note">.*?<span>(.*?)</span>', page, re.S
    )
    return {text: level for level, text in found}


def test_score_suspect_stays_selected(owner):
    client, pid, csrf = owner
    content = leak_frame(0.1, XSS[0]).to_csv(index=False).encode()  # scores 0.995
    page = client.get(location(upload(client, f"/projects/{pid}/upload", csrf, content))).text
    assert f'name="inputs" value="{escape(XSS[0])}" checked' in page
    assert "Predicts the answer suspiciously well on its own" in page
    assert "check that it is known at prediction time" in page
    notes = alerts(page)
    scores = next(text for text in notes if "suspiciously well" in text)
    assert notes[scores] == "warning" and scores.startswith("1 columns predict")
    assert "They stay checked" in scores
    leaks = next(text for text in notes if "might give the answer away" in text)
    assert notes[leaks] == "info" and leaks.startswith("1 columns")  # only the exact copy
    assert XSS[0] not in page


def test_a_weaker_score_suspect_is_an_info_note(owner):
    client, pid, csrf = owner
    content = leak_frame(0.3).to_csv(index=False).encode()  # scores 0.96
    page = client.get(location(upload(client, f"/projects/{pid}/upload", csrf, content))).text
    assert 'name="inputs" value="noisy" checked' in page
    notes = alerts(page)
    assert notes[next(text for text in notes if "suspiciously well" in text)] == "info"


def test_exact_suspect_is_still_deselected(owner):
    client, pid, csrf = owner
    content = leak_frame(0.1).to_csv(index=False).encode()
    page = client.get(location(upload(client, f"/projects/{pid}/upload", csrf, content))).text
    assert 'name="inputs" value="copy"' in page and 'value="copy" checked' not in page
    assert "Is identical to the column to predict" in page


def tips_page(owner, frame: pd.DataFrame, detailed: bool = True) -> str:
    client, pid, csrf = owner
    if detailed:
        client.cookies.set("fione_mode", "detailed")
    content = frame.to_csv(index=False).encode()
    return client.get(location(upload(client, f"/projects/{pid}/upload", csrf, content))).text


def tip_frame(label: pd.Series, n: int = 400) -> pd.DataFrame:
    return pd.DataFrame({"x": np.random.default_rng(1).normal(size=n), "label": label})


def test_a_skewed_non_negative_target_suggests_the_logarithm(owner):
    skewed = np.random.default_rng(0).lognormal(0, 1.5, 400)
    page = tips_page(owner, tip_frame(pd.Series(skewed)))
    assert "are 0 or more and skewed" in page and "Logarithm" in page
    negatives = tips_page(owner, tip_frame(pd.Series(skewed - 50)))
    assert "are 0 or more and skewed" not in negatives
    plain = pd.Series(np.random.default_rng(0).normal(10, 1, 400))
    assert "are 0 or more and skewed" not in tips_page(owner, tip_frame(plain))


def test_a_moderately_skewed_target_suggests_the_logarithm_and_a_mild_one_does_not(owner):
    moderate = pd.Series(np.random.default_rng(0).lognormal(0, 0.4, 400))
    mild = pd.Series(np.random.default_rng(0).gamma(16, 1, 400))
    assert 1.0 < moderate.skew() and mild.skew() < 1.0
    assert "are 0 or more and skewed" in tips_page(owner, tip_frame(moderate))
    assert "are 0 or more and skewed" not in tips_page(owner, tip_frame(mild))


def test_a_rare_class_suggests_the_class_size_decision(owner):
    rare = pd.Series(["a"] * 380 + ["b"] * 20)
    page = tips_page(owner, tip_frame(rare))
    assert "only 5% of the rows" in page and "Adjust for class sizes" in page
    even = pd.Series(["a"] * 200 + ["b"] * 200)
    assert "rarest class" not in tips_page(owner, tip_frame(even))


def test_ordered_classes_suggest_the_kappa_besides_the_class_size_decision(owner):
    rng = np.random.default_rng(0)
    rating = pd.Series(rng.choice([1, 2, 3, 4], 400, p=[0.03, 0.1, 0.17, 0.7]))
    page = tips_page(owner, tip_frame(rating))
    assert "The classes are the whole numbers 1 to 4" in page
    assert "Quadratic weighted kappa (classification)" in page
    assert "rarest class" in page  # the rare class is still said
    assert "whole numbers" not in tips_page(owner, tip_frame(pd.Series([1.5, 2.5] * 200)))


def test_a_repeated_id_column_suggests_keeping_its_rows_together(owner):
    label = pd.Series(np.random.default_rng(2).integers(0, 2, 400))
    repeated = tip_frame(label)  # the column to predict stays the last one
    repeated.insert(1, "user_id", np.repeat(np.arange(40), 10))
    page = tips_page(owner, repeated)
    assert "looks like an ID that appears in several rows" in page and "user_id" in page
    assert "Keep related rows together by" in page
    unique = tip_frame(label)
    unique.insert(1, "user_id", np.arange(400))
    assert "appears in several rows" not in tips_page(owner, unique)


def test_a_repeated_id_the_test_data_holds_too_is_not_suggested_for_grouping(owner):
    from fione.projects.ingest import ingest_csv
    from fione.projects.service import DatasetType

    client, pid, _ = owner
    label = pd.Series(np.random.default_rng(2).integers(0, 2, 400))
    repeated = tip_frame(label)
    repeated.insert(1, "user_id", np.repeat(np.arange(40), 10))
    later = repeated.drop(columns="label")
    with closing(connect(client)) as conn:
        content = io.BytesIO(later.to_csv(index=False).encode())
        ingest_csv(client.app.state.storage, conn, pid, "later", DatasetType.TEST, content)
    page = tips_page(owner, repeated)
    assert "has a value that the training data has too" in page and "user_id" in page
    assert "looks like an ID that appears in several rows" not in page


def _persons_by_waves(waves, first_wave=1, rows=10, per_wave=30):
    """Dates of persons in blocks: ``id`` restarts in every wave, ``iid`` is the person."""
    wave = np.repeat(np.arange(first_wave, first_wave + waves), per_wave * rows)
    number = np.tile(np.repeat(np.arange(1, per_wave + 1), rows), waves)
    rng = np.random.default_rng(first_wave)
    return pd.DataFrame(
        {"wave": wave, "id": number, "iid": wave * 100 + number, "x": rng.normal(size=len(wave))}
    ).assign(label=rng.integers(0, 2, len(wave)))


def _add_test_dataset(owner, frame):
    from fione.projects.ingest import ingest_csv
    from fione.projects.service import DatasetType

    client, pid, _ = owner
    with closing(connect(client)) as conn:
        content = io.BytesIO(frame.to_csv(index=False).encode())
        ingest_csv(client.app.state.storage, conn, pid, "later", DatasetType.TEST, content)


def test_the_tip_names_the_person_not_the_number_inside_a_block_for_other_test_persons(owner):
    _add_test_dataset(owner, _persons_by_waves(2, first_wave=9).drop(columns="label"))
    page = tips_page(owner, _persons_by_waves(8))
    assert "looks like an ID that appears in several rows" in page and "“iid”" in page
    assert "has a value that the training data has too" not in page


def test_the_tip_keeps_the_first_column_the_test_data_repeats_when_another_is_lacking(owner):
    train = _persons_by_waves(8)
    _add_test_dataset(owner, train.drop(columns=["label", "iid"]))  # lacks `iid`, repeats `id`
    page = tips_page(owner, train)
    assert "has a value that the training data has too" in page and "“id”" in page


def test_the_tips_are_for_the_detailed_view_where_the_settings_are(owner):
    rare = pd.Series(["a"] * 380 + ["b"] * 20)
    assert "rarest class" not in tips_page(owner, tip_frame(rare), detailed=False)


def test_the_run_time_follows_the_size_of_the_data(owner, monkeypatch):
    frame = tip_frame(pd.Series(["a", "b"] * 200))
    page = tips_page(owner, frame)
    assert 'id="runtime-3" name="runtime" value="3" checked' in page
    assert "so the maximum run time is set" not in page
    monkeypatch.setattr(builtin, "SECS_PER_CELL", 0.001)  # 400 rows as 30 columns: 6 minutes
    page = tips_page(owner, frame)
    assert 'value="10" checked' in page
    assert "400 rows and 2 columns" in page and "set to 10 minutes" in page
    monkeypatch.setattr(builtin, "SECS_PER_CELL", 1)
    page = tips_page(owner, frame)
    assert 'value="120" checked' in page and "even 120 minutes" in page


def test_the_run_time_counts_the_text_of_the_data(owner, monkeypatch):
    comments = [f"free text comment number {i % 300} " + "word " * 40 for i in range(400)]
    frame = pd.DataFrame({"comment": comments, "label": ["a", "b"] * 200})
    assert 'value="3" checked' in tips_page(owner, frame)
    # 400 comments of about 240 characters: 96,000 characters, 7 minutes
    monkeypatch.setattr(builtin, "SECS_PER_TEXT_CHAR", 0.0044)
    page = tips_page(owner, frame)
    assert 'value="10" checked' in page and "set to 10 minutes" in page


def test_the_run_time_of_a_text_counts_its_classes(owner, monkeypatch):
    comments = [f"free text comment number {i % 300} " + "word " * 40 for i in range(400)]
    monkeypatch.setattr(builtin, "SECS_PER_TEXT_CHAR", 0.0044)  # two classes: 7 minutes
    two = pd.DataFrame({"comment": comments, "label": ["a", "b"] * 200})
    assert 'value="10" checked' in tips_page(owner, two)
    many = pd.DataFrame({"comment": comments, "label": [f"c{i % 20}" for i in range(400)]})
    page = tips_page(owner, many)  # ten times that: 70 minutes
    assert 'value="120" checked' in page and "even 120 minutes" not in page
    monkeypatch.setattr(builtin, "SECS_PER_TEXT_CHAR", 0.02)  # past the longest choice
    page = tips_page(owner, many)
    assert 'value="120" checked' in page and "even 120 minutes" in page


def pro_form(owner, frame: pd.DataFrame) -> str:
    """The Pro training form of ``frame`` once uploaded: its URL."""
    client, pid, csrf = owner
    content = frame.to_csv(index=False).encode()
    return location(upload(client, f"/projects/{pid}/upload", csrf, content)).replace(
        "/analyze", "/train"
    )


def test_the_pro_form_shows_the_warnings_and_tips_of_the_analysis(owner):
    client = owner[0]
    rare = client.get(pro_form(owner, tip_frame(pd.Series(["a"] * 380 + ["b"] * 20)))).text
    assert "only 5% of the rows" in rare and "Adjust for class sizes" in rare
    leaky = client.get(pro_form(owner, leak_frame(0.3))).text
    assert "suspiciously well" in leaky
    ids = pd.DataFrame({"x": range(300), "row": [f"r{i}" for i in range(300)]})
    by_id = client.get(pro_form(owner, ids) + "?target=row").text
    assert i18n.t("analysis.warn.target_id", "en") in by_id
    assert by_id.count(i18n.t("analysis.warn.target_id", "en")) == 1


def test_the_pro_form_names_a_target_that_may_be_computed_from_columns(owner):
    rng = np.random.default_rng(0)
    n = 3000
    price = {(g, t): rng.uniform(1, 90) for g in "abcd" for t in "xyz"}
    frame = pd.DataFrame(
        {
            "category": rng.choice(list("abcd"), n),
            "tier": rng.choice(list("xyz"), n),
            "quantity": rng.integers(1, 500, n).astype(float),
        }
    )
    unit = np.array([price[g, t] for g, t in zip(frame.category, frame.tier, strict=True)])
    frame["revenue"] = frame.quantity * unit
    page = owner[0].get(pro_form(owner, frame) + "?target=revenue").text
    assert "multiplied by a rate that depends on “category” and “tier”" in page
    assert "the number in “quantity”" in page
    plain = frame.assign(revenue=np.exp(rng.normal(3, 1, n)))
    assert (
        "multiplied by a rate" not in owner[0].get(pro_form(owner, plain) + "?target=revenue").text
    )


def test_the_pro_form_names_two_number_columns_whose_product_or_ratio_the_target_is(owner):
    rng = np.random.default_rng(0)
    n = 3000
    frame = pd.DataFrame(
        {
            "area": np.exp(rng.normal(5, 0.8, n)),
            "unit_price": np.exp(rng.normal(9, 0.5, n)),
            "minutes": rng.integers(1, 60, n).astype(float),
        }
    )
    frame["price"] = (frame.area * frame.unit_price).round()
    page = owner[0].get(pro_form(owner, frame) + "?target=price").text
    assert "multiplied by the number in" in page and "“unit_price”" in page and "“area”" in page
    ratio = frame.assign(price=frame.unit_price / frame.area * 1000)
    page = owner[0].get(pro_form(owner, ratio) + "?target=price").text
    assert "divided by the number in" in page
    plain = frame.assign(price=np.exp(rng.normal(9, 1, n)))
    page = owner[0].get(pro_form(owner, plain) + "?target=price").text
    assert "multiplied by the number in" not in page and "divided by the number in" not in page


def test_the_derived_target_note_goes_when_its_columns_are_unchecked():
    found = types.SimpleNamespace(
        y=pd.Series(np.arange(1.0, 200.0)),
        target=types.SimpleNamespace(kind="numeric"),
        profile=types.SimpleNamespace(
            columns=[],
            leak_suspects=[],
            leak_partial=False,
            derived=DerivedTarget("quantity", ("category", "tier"), 0.999),
            paired=None,
            products=[],
        ),
    )
    dataset = types.SimpleNamespace(type=DatasetType.TRAIN, n_cols=5, n_rows=199)

    def codes(inputs):
        return [key for _, key, _ in easyml._warnings(dataset, found, "regression", inputs)]

    assert "analysis.warn.leak_derived_pair" in codes({"quantity", "category", "tier", "noise"})
    assert "analysis.warn.leak_derived_pair" in codes({"tier", "noise"})  # one of them stays
    assert "analysis.warn.leak_derived_pair" not in codes({"noise"})
    found.profile.derived = DerivedTarget("quantity", ("category",), 0.999)
    assert "analysis.warn.leak_derived" in codes({"category"})
    found.profile.paired = PairedTarget("decision", "decision_other", 1.0)
    assert "analysis.warn.leak_pair" in codes({"decision", "noise"})  # one of them is checked
    assert "analysis.warn.leak_pair" not in codes({"noise"})
    found.profile.products = [
        ProductTarget("unit_price", "area", "*", 0.95, 1500),
        ProductTarget("mass", "volume", "/", 0.97, 1200),
        ProductTarget("men", "women", "+", 1.0, 3000),
        ProductTarget("reading", "previous", "-", 1.0, 3000),
    ]
    assert "analysis.warn.leak_product" in codes({"unit_price", "area"})
    assert "analysis.warn.leak_product" not in codes({"area"})  # unchecking one breaks the product
    assert "analysis.warn.leak_ratio" in codes({"mass", "volume"})
    assert "analysis.warn.leak_sum" in codes({"men", "women"})
    assert "analysis.warn.leak_difference" in codes({"reading", "previous"})
    assert "analysis.warn.leak_difference" not in codes({"reading"})


def test_the_pro_form_run_time_follows_the_size_of_the_data(owner, monkeypatch):
    client = owner[0]
    url = pro_form(owner, tip_frame(pd.Series(["a", "b"] * 200)))
    assert 'name="max_runtime_minutes" value="3"' in client.get(url).text
    monkeypatch.setattr(builtin, "SECS_PER_CELL", 0.001)  # 400 rows as 30 columns: 6 minutes
    page = client.get(url).text
    assert 'name="max_runtime_minutes" value="10"' in page
    assert "set to 10 minutes" in page
    comments = [f"free text comment number {i % 300} " + "word " * 40 for i in range(400)]
    text_url = pro_form(owner, pd.DataFrame({"comment": comments, "label": ["a", "b"] * 200}))
    monkeypatch.setattr(builtin, "SECS_PER_CELL", 6e-6)
    assert 'name="max_runtime_minutes" value="3"' in client.get(text_url).text
    monkeypatch.setattr(builtin, "SECS_PER_TEXT_CHAR", 0.0044)  # 400 x 228 characters: 7 minutes
    assert 'name="max_runtime_minutes" value="10"' in client.get(text_url).text


def test_the_pro_form_never_points_at_the_wizard_run_time_choices(owner, monkeypatch):
    client = owner[0]
    url = pro_form(owner, tip_frame(pd.Series(["a", "b"] * 200)))
    monkeypatch.setattr(builtin, "SECS_PER_CELL", 1)  # more than 120 minutes
    page = client.get(url).text
    assert 'name="max_runtime_minutes" value="120"' in page
    assert "Choose Other" not in page and "even 120 minutes" not in page


def test_the_pro_form_target_change_recomputes_the_advice(owner):
    client = owner[0]
    url = pro_form(owner, tip_frame(pd.Series(["a"] * 380 + ["b"] * 20)))
    hx = {"HX-Request": "true"}
    assert "only 5% of the rows" in client.get(url + "?target=label", headers=hx).text
    other = client.get(url + "?target=x", headers=hx).text
    assert "only 5% of the rows" not in other
    assert 'name="max_runtime_minutes" value="3"' in other
    body = other[other.index('id="train-body"') :]
    assert 'name="max_runtime_minutes"' in body


def test_iris_keeps_all_four_inputs_selected(owner):
    """Twice the rows, so the score runs: both petal columns then score as high as a leak."""
    client, pid, csrf = owner
    content = pd.concat([iris_frame()] * 2).to_csv(index=False).encode()
    page = client.get(location(upload(client, f"/projects/{pid}/upload", csrf, content))).text
    for name in INPUTS:
        assert f'name="inputs" value="{name}" checked' in page
    assert "Predicts the answer suspiciously well on its own" in page


def test_an_id_in_the_order_of_the_target_stays_unchecked_with_both_notes(owner):
    client, pid, csrf = owner
    rng = np.random.default_rng(0)
    frame = pd.DataFrame({"row": range(300), "x": rng.normal(size=300)})
    frame["label"] = np.where(frame["row"] < 150, "no", "yes")
    content = frame.to_csv(index=False).encode()
    page = client.get(location(upload(client, f"/projects/{pid}/upload", csrf, content))).text
    assert 'value="row" aria-describedby="col-1-why col-1-warn"' in page
    assert "Looks like an ID" in page and "or where they are missing, follow the answer" in page
    assert not any("They stay checked" in text for text in alerts(page))  # it is not


def spy_leak_check(monkeypatch, partial=False, paired_cut=False) -> list[str]:
    """The targets ``leak_check`` runs for; with ``partial``, every check ran out of time, with
    ``paired_cut`` only the search for a pair of columns."""
    calls, original = [], builtin.leak_check

    def spy(df, columns, target, **kwargs):
        calls.append(target)
        check = original(df, columns, target, **kwargs)
        if paired_cut:
            return dataclasses.replace(check, paired_cut=True)
        return dataclasses.replace(check, partial=True) if partial else check

    monkeypatch.setattr(builtin, "leak_check", spy)
    return calls


def test_the_leak_check_runs_once_per_dataset_and_target(owner, monkeypatch):
    client, pid, csrf = owner
    calls = spy_leak_check(monkeypatch)
    content = leak_frame(0.1).to_csv(index=False).encode()
    url = location(upload(client, f"/projects/{pid}/upload", csrf, content))
    base = url.removesuffix("/analyze")
    hx = {"HX-Request": "true"}
    for target in ("label", "label", "x", "label", "x"):  # the HTMX target switch
        assert client.get(url, params={"target": target}, headers=hx).status_code == 200
    assert client.get(url).status_code == 200
    r = client.post(base + "/run", data=run_form(csrf, "label", ["x"], runtime="7"))
    assert r.status_code == 422  # re-rendered
    for path in ("", "?tab=columns", "/columns/noisy", "/train"):
        assert client.get(base + path).status_code == 200
    r = client.post(base + "/train", data={"csrf_token": csrf, "target": "label"})
    assert r.status_code == 422
    assert calls == ["label", "x"]


def _decisions_csv(n=600):
    rng = np.random.default_rng(0)
    frame = pd.DataFrame(
        {
            "decision": rng.integers(0, 2, n),
            "decision_other": rng.integers(0, 2, n),
            "x": rng.normal(size=n),
        }
    )
    frame["match"] = frame.decision & frame.decision_other
    return frame.to_csv(index=False).encode()


PAIR_NOTE = "The answer looks fixed by the columns “decision” and “decision_other” together"


def test_the_pair_note_stays_on_the_cached_second_view(owner):
    client, pid, csrf = owner
    url = location(upload(client, f"/projects/{pid}/upload", csrf, _decisions_csv()))
    for _ in range(2):  # the second view reads the cached leak check
        page = client.get(url, params={"target": "match"}).text
        assert any(text.startswith(PAIR_NOTE) for text in alerts(page))


def test_a_cut_search_for_a_pair_is_checked_again(owner, monkeypatch):
    client, pid, csrf = owner
    calls = spy_leak_check(monkeypatch, paired_cut=True)
    url = location(upload(client, f"/projects/{pid}/upload", csrf, _decisions_csv()))
    for _ in range(2):
        assert client.get(url, params={"target": "match"}).status_code == 200
    assert calls == ["match", "match"]  # not kept


def test_a_partial_leak_check_is_noted_and_checked_again(owner, monkeypatch):
    client, pid, csrf = owner
    calls = spy_leak_check(monkeypatch, partial=True)
    content = leak_frame(0.1).to_csv(index=False).encode()
    url = location(upload(client, f"/projects/{pid}/upload", csrf, content))
    page = client.get(url).text
    assert any("some columns were not checked" in text for text in alerts(page))
    client.get(url)
    assert calls == ["label", "label"]  # not kept


def test_a_re_rendered_form_counts_the_posted_checkboxes(owner):
    client, pid, csrf = owner
    content = leak_frame(0.1).to_csv(index=False).encode()
    url = location(upload(client, f"/projects/{pid}/upload", csrf, content))
    form = run_form(csrf, "label", ["x", "copy"], runtime="7")  # copy back on, noisy off
    page = client.post(url.replace("/analyze", "/run"), data=form).text
    assert 'value="copy" checked' in page and 'value="noisy" checked' not in page
    texts = list(alerts(page))
    assert not any("They stay checked" in t or "They are unchecked" in t for t in texts)


# --- what viewers see ---------------------------------------------------------------------


def test_viewers_see_everything_read_only(make_client):
    world = make_world(make_client())
    world.login("vi")
    dashboard = world.client.get(world.path("/projects/{p}")).text
    assert "View only" in dashboard and "Sharing" not in dashboard  # only owners see members
    assert "/upload" not in dashboard and "/predict" not in dashboard
    analysis = world.client.get(world.path("/projects/{p}/datasets/{train}/analyze")).text
    assert 'id="run-form"' not in analysis and "cannot start training" in analysis
    summary = world.client.get(world.path("/projects/{p}/models/{model}/summary")).text
    assert "/predict" not in summary and "cannot make predictions" in summary
    assert stars_of(summary) >= 1


def test_owners_see_who_the_project_is_shared_with(make_client):
    world = make_world(make_client())
    world.login("ed")
    dashboard = world.client.get(world.path("/projects/{p}")).text
    assert "Shared with 2 people" in dashboard and ">vi<" in dashboard and ">co<" in dashboard


# --- escaping -----------------------------------------------------------------------------


def test_column_names_are_escaped_on_every_screen(make_client):
    client = make_client()
    user = add_user(client, "ed", Role.EDITOR)
    csrf = login(client, "ed")
    rng = np.random.default_rng(0)
    frame = pd.DataFrame({XSS[0]: rng.normal(size=60), XSS[1]: rng.normal(size=60)})
    frame["label"] = np.where(frame[XSS[0]] > 0, "yes", "no")
    with closing(connect(client)) as conn:
        project = projects.create_project(conn, user, XSS[0])
    pid = project.id
    analysis_url = location(
        upload(
            client,
            f"/projects/{pid}/upload",
            csrf,
            frame.to_csv(index=False).encode(),
            XSS[1] + ".csv",
        )
    )
    pages = [client.get(analysis_url).text, client.get(f"/projects/{pid}").text]

    model = AutoML(TrainConfig(target="label", **FAST, max_runtime_secs=10)).fit(frame)
    prefix = f"projects/{pid}/models/xss/"
    save_model(model, client.app.state.storage, prefix, client.app.state.secret, image_tag="test")
    with closing(connect(client)) as conn:
        record = models.add_model(
            conn,
            project_id=pid,
            dataset_id=None,
            job_id=None,
            name=XSS[1],
            model=model,
            storage_prefix=prefix,
        )
    pages.append(client.get(f"/projects/{pid}/models/{record.id}/summary").text)
    predict_url = f"/projects/{pid}/models/{record.id}/predict"
    pages.append(client.get(predict_url).text)
    missing = upload(client, predict_url, csrf, b"other\n1\n")
    assert missing.status_code == 422
    pages.append(missing.text)
    columns_url = location(
        upload(
            client, predict_url, csrf, frame.drop(columns=["label"]).to_csv(index=False).encode()
        )
    )
    pages.append(client.get(columns_url).text)
    for html in pages:
        for payload in XSS + [escape(XSS[1], quote=False)]:
            assert payload not in html
        assert escape(XSS[0]) in html


# --- error pages and limits ---------------------------------------------------------------


def test_unknown_pages_are_an_html_404_for_browsers(owner):
    client, pid, _ = owner
    for path in (
        "/nope",
        "/projects/nope",
        f"/projects/{pid}/datasets/abc/analyze",
        f"/projects/{pid}/models/99999999999999999999/summary",
        f"/projects/{pid}/jobs/0",
    ):
        r = client.get(path, headers=HTML)
        assert r.status_code == 404, path
        assert "text/html" in r.headers["content-type"], path
        assert "We could not find that page" in r.text and 'href="/"' in r.text
        assert r.headers["content-security-policy"].startswith("default-src 'self'")
    api = client.get("/api/v1/nope", headers=HTML)
    assert api.status_code == 404 and api.json()["code"] == "not_found"
    assert client.get("/nope").headers["content-type"] == "application/json"  # not a browser


def test_a_404_page_in_japanese(owner):
    client, _, _ = owner
    r = client.get("/nope", headers={**HTML, "Accept-Language": "ja"})
    assert "ページが見つかりませんでした" in r.text and '<html lang="ja">' in r.text


def test_a_viewer_gets_a_friendly_403_page(make_client):
    world = make_world(make_client())
    world.login("vi")
    r = world.client.get(world.path("/projects/{p}/upload"))
    assert r.status_code == 403
    assert "You do not have permission" in r.text and "edit access" in r.text


def test_an_upload_over_the_limit_is_a_413_page(make_client):
    client = make_client(max_upload_bytes=1000)
    user = add_user(client, "ed", Role.EDITOR)
    csrf = login(client, "ed")
    with closing(connect(client)) as conn:
        pid = projects.create_project(conn, user, "P").id
    r = upload(client, f"/projects/{pid}/upload", csrf, iris_csv())  # 4 KB, under the slack
    assert r.status_code == 413 and "larger than the upload limit" in r.text
    big = b"a,b\n" + b"1,2\n" * 300_000  # over the limit plus the multipart slack
    r = upload(client, f"/projects/{pid}/upload", csrf, big, headers=HTML)
    assert r.status_code == 413
    assert "text/html" in r.headers["content-type"] and "larger than the upload limit" in r.text
    assert "Files up to 1000 B can be uploaded." in r.text
    assert f'href="/projects/{pid}/upload"' in r.text and "Back to the form" in r.text
    assert dataset_count(client) == 0


def test_an_upload_counted_over_the_limit_is_the_same_page(make_client):
    client = make_client(max_upload_bytes=1000)
    user = add_user(client, "ed", Role.EDITOR)
    login(client, "ed")
    with closing(connect(client)) as conn:
        pid = projects.create_project(conn, user, "P").id

    def chunks():  # no Content-Length: the bytes are counted as they arrive
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="d.csv"\r\n\r\n'
        for _ in range(3):
            yield b"a,b\n" + b"1,2\n" * 300_000

    r = client.post(
        f"/projects/{pid}/upload",
        content=chunks(),
        headers=HTML | {"Content-Type": "multipart/form-data; boundary=b", "Accept-Language": "ja"},
    )
    assert r.status_code == 413 and "text/html" in r.headers["content-type"]
    assert "アップロードの上限を超えています" in r.text and "1000 B" in r.text
    assert f'href="/projects/{pid}/upload"' in r.text and dataset_count(client) == 0


def test_uploads_are_spooled_under_the_data_dir(owner, monkeypatch):
    client, pid, csrf = owner
    spooled = []
    original = uploads.SpooledTemporaryFile

    def spy(*args, **kwargs):
        spooled.append(kwargs.get("dir"))
        return original(*args, **kwargs)

    monkeypatch.setattr(uploads, "SpooledTemporaryFile", spy)
    assert upload(client, f"/projects/{pid}/upload", csrf, iris_csv()).status_code == 303
    assert spooled == [client.app.state.settings.data_dir / "tmp"]
    assert list((client.app.state.settings.data_dir / "tmp").iterdir()) == []


def test_pages_have_no_inline_script_or_style(make_client):
    world = make_world(make_client())
    world.login("ed")
    for template in (
        "/projects/{p}",
        "/projects/{p}/upload",
        "/projects/{p}/datasets/{train}/analyze",
        "/projects/{p}/jobs/{job}",
        "/projects/{p}/jobs/{predict_job}/result",
        "/projects/{p}/models/{model}/summary",
        "/projects/{p}/models/{model}/predict",
        "/projects/{p}/models/{model}/predict?dataset={test}",
    ):
        r = world.client.get(world.path(template))
        assert r.status_code == 200, template
        assert "style=" not in r.text and "<style" not in r.text, template
        assert not re.search(r"\son[a-z]+=", r.text), template
        assert not re.search(r"<script(?![^>]*\bsrc=\"/static/)", r.text), template


def test_the_wizard_in_japanese_uses_the_product_terms(make_client):
    world = make_world(make_client())
    world.login("ed")
    ja = {"Accept-Language": "ja"}
    analysis = world.client.get(
        world.path("/projects/{p}/datasets/{train}/analyze"), headers=ja
    ).text
    for term in ("データ分析", "予測する列", "入力する列", "最大実行時間", "実行"):
        assert term in analysis, term
    summary = world.client.get(world.path("/projects/{p}/models/{model}/summary"), headers=ja).text
    assert "予測結果サマリー" in summary and "ガイド" in summary
    assert re.search(r'aria-label="5 段階中 星 \d つ"', summary)


def test_the_language_switch_never_returns_to_a_post_only_path(make_client):
    """Inline errors are rendered by the run posts; switching language must go to a page."""
    world = make_world(make_client())
    csrf = world.login("ed")

    def lang_next(html: str) -> str:
        return re.search(r'<input type="hidden" name="next" value="([^"]+)">', html).group(1)

    r = world.client.post(
        world.path("/projects/{p}/datasets/{train}/run"), data=run_form(csrf, inputs=[])
    )
    assert r.status_code == 422
    assert lang_next(r.text) == world.path("/projects/{p}/datasets/{train}/analyze?target=species")
    r = world.client.post(
        world.path("/projects/{p}/models/{model}/predict/run"),
        data={"csrf_token": csrf, "dataset_id": world.path("{test}"), "include": ["nope"]},
    )
    assert r.status_code == 422 and "unknown columns" in r.text
    assert lang_next(r.text) == world.path("/projects/{p}/models/{model}/predict?dataset={test}")
    for path in (lang_next(r.text).replace("&amp;", "&"),):
        assert world.client.get(path).status_code == 200


# --- fix round 1 ---------------------------------------------------------------------------


def gappy_frame(rows=1200) -> pd.DataFrame:
    """A gap in the column to predict far below the rows the analysis profiles."""
    rng = np.random.default_rng(0)
    frame = pd.DataFrame({"x": rng.normal(size=rows), "z": rng.normal(size=rows)})
    frame["y"] = np.where(frame["x"] > 0, "yes", "no")
    frame.loc[rows - 5, "y"] = None
    return frame


@pytest.mark.parametrize(
    ("frame", "form", "message"),
    [
        (gappy_frame(), {"target": "y", "inputs": ["x", "z"]}, "empty in 1 rows"),
        (
            pd.DataFrame({"x": range(20), "y": ["same"] * 20}),
            {"target": "y", "inputs": ["x"]},
            "same value in every row",
        ),
        (
            pd.DataFrame({"x": range(5), "y": ["a", "b", "a", "b", "a"]}),
            {"target": "y", "inputs": ["x"]},
            "at least 10 rows, and this data has 5",
        ),
        (
            pd.DataFrame({"x": range(20), "y": ["a", "b"] * 10}),
            {"target": "y", "inputs": ["x"], "task": "regression"},
            "Regression predicts numbers",
        ),
    ],
)
def test_a_run_the_engine_would_refuse_goes_back_to_the_analysis(
    owner, monkeypatch, frame, form, message
):
    monkeypatch.setattr(easyml, "PROFILE_MAX_ROWS", 500)  # the gap is beyond the sample
    client, pid, csrf = owner
    url = location(
        upload(client, f"/projects/{pid}/upload", csrf, frame.to_csv(index=False).encode())
    )
    page = client.get(url + "?target=y").text
    if "task" not in form:  # the warning is there before running (for the suggested type)
        assert message in page
    r = client.post(url.replace("/analyze", "/run"), data=run_form(csrf, **form))
    assert r.status_code == 422
    assert message in r.text and "Training would refuse the column to predict" in r.text
    assert job_count(client) == 0


def test_the_column_profile_is_computed_once_per_dataset(owner, monkeypatch):
    client, pid, csrf = owner
    calls = []
    original = easyml.sample_profile

    def counting(*args, **kwargs):
        calls.append(args[1].id)
        return original(*args, **kwargs)

    monkeypatch.setattr(easyml, "sample_profile", counting)
    url = location(upload(client, f"/projects/{pid}/upload", csrf, iris_csv()))
    for target in ("species", "petal width (cm)", "species"):
        assert client.get(url, params={"target": target}).status_code == 200
    client.post(url.replace("/analyze", "/run"), data=run_form(csrf, inputs=[]))  # 422
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("columns", "rows"), [(5, 50_000), (41, 48_780), (1000, 2000), (50_000, 500)]
)
def test_wide_data_is_profiled_on_fewer_rows(columns, rows):
    dataset = projects.Dataset(1, "p", "d", projects.DatasetType.TRAIN, 10**6, columns, [], "k", "")
    assert easyml._profile_rows(dataset) == rows


def test_the_summary_reads_the_training_target_once(make_client, monkeypatch):
    world = make_world(make_client())
    world.login("ed")
    calls = []
    original = easyml.target_baseline

    def counting(*args):
        calls.append(args[2:])
        return original(*args)

    monkeypatch.setattr(easyml, "target_baseline", counting)
    world.client.get(world.path("/projects/{p}/models/{model}/summary"))
    world.client.get(world.path("/projects/{p}/models/{model}/summary"))
    world.client.get(world.path("/projects/{p}"))
    assert len(calls) == 1


def test_importance_bars_are_hidden_from_screen_readers(make_client):
    world = make_world(make_client())
    world.login("ed")
    page = world.client.get(world.path("/projects/{p}/models/{model}/summary")).text
    bars = re.findall(r'<progress class="progress importance__bar"[^>]*>', page)
    assert bars and all('aria-hidden="true"' in bar for bar in bars)
    assert re.search(r'class="importance__value">\d+%<', page)  # the number is read instead


def test_polling_stops_when_the_job_cannot_be_shown(make_client, monkeypatch):
    world = make_world(make_client(raise_server_exceptions=False))
    world.login("vi")
    status = world.path("/projects/{p}/jobs/{job}/status")
    hx = {"HX-Request": "true"}
    with closing(connect(world.client)) as conn:  # access revoked
        projects.unshare_project(conn, models_owner(conn), world.p, "vi")
    r = world.client.get(status, headers=hx)
    assert r.status_code == 286 and "hx-trigger" not in r.text
    assert "We could not find that page" in r.text and 'hx-swap-oob="true"' in r.text
    assert "may have been deleted" in r.text and "Reload the page" not in r.text
    assert world.client.get(status, headers=HTML).status_code == 404  # a page view: 404 page

    world.login("ed")

    def boom(*args):
        raise RuntimeError("database gone")

    monkeypatch.setattr(easyml, "_job_view", boom)
    r = world.client.get(status, headers=hx)
    assert r.status_code == 286 and "Something went wrong" in r.text
    assert "database gone" not in r.text
    assert "may still be going" in r.text and "may have been deleted" not in r.text


def models_owner(conn):
    return next(u for u in auth.list_users(conn) if u.username == "ed")


def test_cancel_and_run_forms_are_protected_against_double_submits(make_client):
    world = make_world(make_client())
    world.login("ed")
    job = world.client.get(world.path("/projects/{p}/jobs/{job}")).text
    assert re.search(r'<form [^>]*/cancel" data-busy-form>', job)
    analysis = world.client.get(world.path("/projects/{p}/datasets/{train}/analyze")).text
    assert "data-run-form" in analysis
    script = world.client.get("/static/js/easyml.js").text
    assert 'document.addEventListener("submit"' in script  # delegated: swapped forms too


def test_a_dataset_with_more_than_1000_columns_can_be_run(owner, monkeypatch):
    client, pid, csrf = owner
    rng = np.random.default_rng(0)
    frame = pd.DataFrame(rng.normal(size=(30, 1100)), columns=[f"c{i}" for i in range(1100)])
    frame["y"] = ["a", "b", "c"] * 10
    url = location(
        upload(client, f"/projects/{pid}/upload", csrf, frame.to_csv(index=False).encode())
    )
    inputs = [f"c{i}" for i in range(1100)]
    r = client.post(
        url.replace("/analyze", "/run"), data=run_form(csrf, "y", inputs), follow_redirects=False
    )
    assert r.status_code == 303, r.text
    monkeypatch.setattr(easyml, "MAX_FORM_FIELDS", 50)
    r = client.post(url.replace("/analyze", "/run"), data=run_form(csrf, "y", inputs))
    assert r.status_code == 422 and "too many columns to choose from" in r.text
    assert job_count(client) == 1


def test_an_unexpected_error_is_an_html_page_for_browsers(make_client):
    world = make_world(make_client(raise_server_exceptions=False))
    world.login("ed")
    with closing(connect(world.client)) as conn:
        key = conn.execute(
            "SELECT storage_key FROM datasets WHERE id = ?", (world.ids[world.p]["train"],)
        ).fetchone()[0]
    world.client.app.state.storage.delete(key)
    path = world.path("/projects/{p}/datasets/{train}/analyze")
    r = world.client.get(path, headers=HTML)
    assert r.status_code == 500 and "text/html" in r.headers["content-type"]
    assert "Something went wrong" in r.text and "Sign out" in r.text  # the header is kept
    assert "Traceback" not in r.text
    # Served outside the UI headers middleware, but with the same headers as every page.
    assert r.headers["content-security-policy"] == CSP
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
    api = world.client.get(
        f"/api/v1/projects/{world.p}/datasets/{world.ids[world.p]['train']}/preview", headers=HTML
    )
    assert api.status_code == 500 and api.json() == {"error": "internal error", "code": "internal"}


def test_error_pages_keep_the_signed_in_header(make_client):
    world = make_world(make_client())
    world.login("vi")
    r = world.client.get(world.path("/projects/{p}/upload"))
    assert r.status_code == 403
    assert "Sign out" in r.text and "Signed in as vi" in r.text
    r = world.client.get("/nope", headers=HTML)
    assert r.status_code == 404 and "Sign out" in r.text


def test_an_editor_member_gets_the_write_controls(make_client):
    world = make_world(make_client())
    world.login("co")
    analysis = world.client.get(world.path("/projects/{p}/datasets/{train}/analyze")).text
    assert 'id="run-form"' in analysis
    summary = world.client.get(world.path("/projects/{p}/models/{model}/summary")).text
    assert world.path('href="/projects/{p}/models/{model}/predict"') in summary
    dashboard = world.client.get(world.path("/projects/{p}")).text
    assert "Sharing" not in dashboard  # only owners see members


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("columns_emptier", "columns that the model learned from are mostly empty: x"),
        ("inputs_outside", "the rows to predict have values outside the range: x"),
    ],
)
def test_the_result_page_warns_of_what_the_rows_to_predict_lack(make_client, kind, message):
    from fione.engine.events import Event

    world = make_world(make_client())
    world.login("ed")
    url = world.path("/projects/{p}/jobs/{predict_job}/result")
    assert "data-prediction-warning" not in world.client.get(url).text
    note = {"message": message, "kind": kind}
    with closing(connect(world.client)) as conn:
        store.append_event(conn, world.ids[world.p]["predict_job"], Event("notice", data=note))
    page = world.client.get(url).text
    assert "data-prediction-warning" in page and escape(note["message"]) in page


@pytest.mark.parametrize(
    ("note", "shown"),
    [
        (
            {
                "kind": "columns_emptier",
                "columns": [{"column": "lag_1", "trained": 0.98, "now": 0.02}],
            },
            ["lag_1(値がある行: 学習データの 98%、今回 2%)"],
        ),
        (
            {
                "kind": "inputs_outside",
                "columns": [{"column": "price", "share": 0.3, "low": 1.0, "high": 12.5}],
            },
            ["price(行の 30%、学習データは 1〜12.5)"],
        ),
        (
            {"kind": "categories_unseen", "columns": [{"column": "color", "share": 0.4}]},
            ["color(行の 40%)"],
        ),
        (
            {"kind": "rows_shifted", "auc": 0.98, "columns": [{"column": c} for c in "abcdefg"]},
            ["(AUC 0.98)", "a、b、c、d、e ほか 2 列"],
        ),
    ],
)
def test_the_result_page_says_its_notices_in_the_readers_language(make_client, note, shown):
    from fione.engine.events import Event

    world = make_world(make_client())
    world.login("ed")
    world.client.cookies.set("fione_lang", "ja")
    note = {"message": "the engine message", **note}
    with closing(connect(world.client)) as conn:
        store.append_event(conn, world.ids[world.p]["predict_job"], Event("notice", data=note))
    page = world.client.get(world.path("/projects/{p}/jobs/{predict_job}/result")).text
    assert "the engine message" not in page
    for part in shown:
        assert escape(part) in page


def test_the_result_page_shows_the_scores_of_labelled_data(make_client):
    world = make_world(make_client())
    world.login("ed")
    url = world.path("/projects/{p}/jobs/{predict_job}/result")
    assert 'id="scores"' not in world.client.get(url).text
    with closing(connect(world.client)) as conn:
        job_id = world.ids[world.p]["predict_job"]
        row = conn.execute("SELECT result_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        withheld = json.loads(row[0]) | {"scores_withheld": True}
        conn.execute("UPDATE jobs SET result_json = ? WHERE id = ?", (json.dumps(withheld), job_id))
        conn.commit()
    assert i18n.t("result.scores.withheld", "en") in world.client.get(url).text
    scores = {"rows": 1500, "rows_left_out": 3, "metrics": {"accuracy": 0.8125, "custom": 2.0}}
    scores["metrics"]["auc_class[0]"] = 0.5
    with closing(connect(world.client)) as conn:
        job_id = world.ids[world.p]["predict_job"]
        row = conn.execute("SELECT result_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        result = json.loads(row[0]) | {"scores": scores}
        conn.execute("UPDATE jobs SET result_json = ? WHERE id = ?", (json.dumps(result), job_id))
        validated = json.dumps({"accuracy": 0.7707})
        model_id = world.ids[world.p]["model"]
        conn.execute("UPDATE models SET metrics_json = ? WHERE id = ?", (validated, model_id))
        conn.commit()
    page = world.client.get(url).text
    assert 'id="scores"' in page and "1,500" in page and "0.8125" in page and "custom" in page
    assert i18n.t("metric.accuracy", "en") in page and "0.7707" in page
    assert i18n.t("result.scores.not_comparable", "en") not in page and "auc_class" not in page

    with closing(connect(world.client)) as conn:
        result["scores"]["not_comparable"] = ["accuracy"]
        conn.execute("UPDATE jobs SET result_json = ? WHERE id = ?", (json.dumps(result), job_id))
        conn.commit()
    page = world.client.get(url).text
    assert "0.7707" not in page and i18n.t("result.scores.not_comparable", "en") in page


def test_the_result_of_a_training_job_is_404(make_client):
    world = make_world(make_client())
    world.login("ed")
    r = world.client.get(world.path("/projects/{p}/jobs/{job}/result"))
    assert r.status_code == 404


def test_objects_of_two_projects_cannot_be_mixed(make_client):
    world = make_world(make_client())
    csrf = world.login("ed")
    q_test = world.ids[world.q]["test"]
    r = world.client.get(world.path("/projects/{p}/models/{model}/predict") + f"?dataset={q_test}")
    assert r.status_code == 404
    form = {"csrf_token": csrf, "dataset_id": str(q_test), "include": ["petal width (cm)"]}
    r = world.client.post(world.path("/projects/{p}/models/{model}/predict/run"), data=form)
    assert r.status_code == 404 and job_count(world.client) == 4


def test_training_on_a_dataset_whose_data_is_gone_is_404(make_client):
    """Not a 500: the target check reads the column, and the file is missing."""
    world = make_world(make_client())
    csrf = world.login("ed")
    train = world.ids[world.p]["train"]
    with closing(connect(world.client)) as conn:
        key = conn.execute("SELECT storage_key FROM datasets WHERE id = ?", (train,)).fetchone()[0]
    world.client.app.state.storage.delete(key)
    r = world.client.post(
        f"/api/v1/projects/{world.p}/jobs/automl",
        json={"dataset_id": train, "config": {"target": "species"}},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 404 and r.json()["error"] == "dataset not found"
    r = world.client.post(world.path("/projects/{p}/datasets/{train}/run"), data=run_form(csrf))
    assert r.status_code == 404 and "text/html" in r.headers["content-type"]
    assert job_count(world.client) == 4


# --- explain jobs -------------------------------------------------------------------------


def explain_job(world, status=None, *, message=None, events=()) -> int:
    """An explain job of project p's model: queued, or claimed with ``events`` and finished
    with ``status``."""
    with closing(connect(world.client)) as conn:
        owner = conn.execute("SELECT id FROM users WHERE username = 'ed'").fetchone()[0]
        payload = {"model_id": world.ids[world.p]["model"], "dataset_id": None}
        job = store.enqueue(conn, "explain", world.p, owner, payload)
        if status is not None or events:
            store.claim_job(conn, job.id, "token")
        for event in events:
            store.append_event(conn, job.id, event)
        if status is not None and status != JobStatus.RUNNING:
            store.finish_job(conn, job.id, status, message=message)
        return job.id


def test_an_explain_job_has_its_own_page_texts(make_client):
    from fione.engine.events import Event

    world = make_world(make_client())
    world.login("co")
    model_tab = world.path("/projects/{p}/models/{model}") + "?tab=explain"
    notice = Event("notice", data={"message": "m", "columns_done": 2, "columns_total": 5})
    running = explain_job(world, JobStatus.RUNNING, events=[Event("started"), notice])
    page = world.client.get(world.path("/projects/{p}/jobs/") + str(running)).text
    assert '<h1 class="page-header__title">Explaining the model</h1>' in page
    assert "Stop explaining" in page and "2 of 5 columns" in page
    assert ">explain<" not in page
    done = explain_job(world, JobStatus.DONE)
    r = world.client.get(
        world.path("/projects/{p}/jobs/") + f"{done}/status", headers={"HX-Request": "true"}
    )
    assert r.headers["HX-Redirect"] == model_tab
    assert "The explanation is ready." in r.text
    failed = explain_job(world, JobStatus.FAILED, message="the dataset no longer exists")
    page = world.client.get(world.path("/projects/{p}/jobs/") + str(failed)).text
    assert "the dataset no longer exists" in page
    assert f'href="{model_tab}"' in page and "Back to the model" in page
    world.client.cookies.set("fione_lang", "ja")
    page = world.client.get(world.path("/projects/{p}/jobs/") + str(running)).text
    assert "モデルを説明中" in page and "5 列中 2 列" in page


def test_the_dashboard_lists_no_explain_jobs(make_client):
    """Every training queues an explain job: the recent list and the running-training
    lookup must not fill up with them."""
    world = make_world(make_client())
    world.login("ed")
    explains = [explain_job(world) for _ in range(easyml.RECENT_JOBS + 2)]
    page = world.client.get(world.path("/projects/{p}")).text
    ids = world.ids[world.p]
    assert f"#{ids['job']}<" in page and f"#{ids['predict_job']}<" in page
    assert not any(f"#{job}<" in page for job in explains)
    assert world.path('href="/projects/{p}/jobs/{job}"') in page  # the training in progress


# --- the per-row "why" on the prediction result -------------------------------------------


def why_fragment(world, job=None) -> str:
    job = world.ids[world.p]["predict_job"] if job is None else job
    r = world.client.get(
        world.path("/projects/{p}/jobs/") + f"{job}/result/why", headers={"HX-Request": "true"}
    )
    assert r.status_code == 200, r.text
    assert "<html" not in r.text and 'id="why"' in r.text
    return r.text


def amount(text: str) -> float:
    return float(text.replace("−", "-").replace(",", "").removesuffix("%"))


class UseSpy:
    def __init__(self, live):
        self.calls, self.real = 0, live.use

    def __call__(self, record):
        self.calls += 1
        return self.real(record)


def test_the_result_page_asks_for_the_reasons(make_client):
    world = make_world(make_client())
    world.login("vi")
    page = world.client.get(world.path("/projects/{p}/jobs/{predict_job}/result")).text
    url = world.path("/projects/{p}/jobs/{predict_job}/result/why")
    assert f'hx-get="{url}" hx-trigger="load"' in page
    assert "Working out why" in page


def test_why_rows_add_up(make_client):
    """Per row: the average prediction plus the shown effects (and the other columns) give
    the shown prediction, to the displayed rounding."""
    world = make_world(make_client())
    world.login("vi")
    html = why_fragment(world)
    rows = re.findall(
        r'<section class="card card-padded stack-tight why-row".*?</section>', html, re.S
    )
    assert len(rows) == easyml.WHY_ROWS
    for row in rows:
        total = amount(re.search(r'<strong class="why-total">([^<]+)</strong>', row).group(1))
        start = amount(re.search(r'<span class="why-start">([^<]+)</span>', row).group(1))
        steps = [amount(a) for a in re.findall(r'<span class="why-amount">([^<]+)</span>', row)]
        assert 1 <= len(steps) <= easyml.WHY_TOP + 1
        assert abs(start + sum(steps) - total) <= 0.05 * (len(steps) + 2) + 1e-9, row
        assert "<meter" in row and ("contrib-up" in row or "contrib-down" in row)
    assert "Predicted setosa" in html  # iris_test starts with setosa rows
    assert "percentage points" in html


def test_why_explains_fewer_rows_of_long_texts(make_client, monkeypatch):
    world = make_world(make_client())
    world.login("vi")
    monkeypatch.setattr(explain, "text_rows", lambda frame, **kw: 2)
    assert why_fragment(world).count('class="card card-padded stack-tight why-row"') == 2


def test_why_says_that_texts_are_too_long_to_explain(make_client, monkeypatch):
    world = make_world(make_client())
    world.login("vi")

    def too_long(frame, **kwargs):
        raise explain.TextTooLong

    monkeypatch.setattr(explain, "text_rows", too_long)
    assert i18n.t("explain.long_text", "en") in why_fragment(world)


def test_why_row_keeps_the_rest_as_other_columns():
    columns = [f"c{i}" for i in range(8)]
    values = np.array([0.01, -0.3, 0.2, 0.0, -0.05, 0.4, 0.02, -0.02])
    row = easyml._why_row(
        columns, values, 0.25, 0.25 + values.sum(), [1.5, None, "x", 2, 3, 4, 5, 6], True
    )
    assert [item["column"] for item in row["items"]] == ["c5", "c1", "c2", "c4", "c6"]
    assert [item["up"] for item in row["items"]] == [True, False, True, False, True]
    assert row["items"][1]["input"] is None and row["items"][1]["text"] == "−30.0"
    assert row["other"] == {"n": 3, "text": "−1.0", "up": False, "meter": 25}
    assert row["start"] == "25.0%" and row["total"] == "51.0%"
    assert row["items"][0]["meter"] == 1000
    regression = easyml._why_row(["a"], np.array([-1234.5]), 200000.0, 198765.5, [7], False)
    assert regression["total"] == "198,766" and regression["items"][0]["text"] == "−1,234"
    assert regression["other"] is None


def test_why_with_deleted_source_dataset(make_client):
    world = make_world(make_client())
    world.login("vi")
    with closing(connect(world.client)) as conn:
        projects.delete_dataset(conn, world.client.app.state.storage, world.ids[world.p]["test"])
    html = why_fragment(world)
    assert "The data these predictions were made from is no longer available." in html
    page = world.client.get(world.path("/projects/{p}/jobs/{predict_job}/result"))
    assert page.status_code == 200


def test_why_messages_instead_of_errors(make_client):
    world = make_world(make_client())
    world.login("vi")
    live = world.client.app.state.live_models
    live.wait_secs = 0.05
    assert live.slot.acquire(timeout=1)
    try:
        html = why_fragment(world)
    finally:
        live.slot.release()
    assert "Another explanation is being computed right now" in html
    url = world.path("/projects/{p}/jobs/{predict_job}/result/why")
    assert f'hx-get="{url}"' in html and "Try again" in html  # a button, not polling
    assert "hx-trigger" not in html
    with closing(connect(world.client)) as conn:
        models.delete_model(conn, world.client.app.state.storage, world.ids[world.p]["model"])
    assert "The model of these predictions no longer exists." in why_fragment(world)


def test_why_does_not_load_an_untrusted_model(make_client):
    world = make_world(make_client())
    world.login("ed")
    with closing(connect(world.client)) as conn:
        conn.execute("UPDATE models SET trusted = 0 WHERE id = ?", (world.ids[world.p]["model"],))
    live = world.client.app.state.live_models
    spy = live.use = UseSpy(live)
    html = why_fragment(world)
    assert "imported without this server&#39;s signature" in html
    assert spy.calls == 0


@pytest.fixture(scope="module")
def hostile_model():
    frame = iris_frame().rename(columns={"petal width (cm)": XSS[0]})
    config = TrainConfig(target="species", max_runtime_secs=10, max_models=1, nfolds=2)
    return AutoML(config, lambda event: None).fit(frame), frame


def test_why_escapes_hostile_column_names(make_client, hostile_model):
    from api_helpers import store_model
    from fione.projects.ingest import ingest_csv
    from fione.projects.service import DatasetType

    model, frame = hostile_model
    world = make_world(make_client())
    with closing(connect(world.client)) as conn:
        storage = world.client.app.state.storage
        record = store_model(conn, storage, world.client.app.state.secret, world.p, model=model)
        data = io.BytesIO(frame.drop(columns=["species"]).to_csv(index=False).encode())
        source = ingest_csv(storage, conn, world.p, "hostile", DatasetType.TEST, data)
        owner = conn.execute("SELECT id FROM users WHERE username = 'ed'").fetchone()[0]
        job = store.enqueue(
            conn, "batch_predict", world.p, owner, {"model_id": record.id, "dataset_id": source.id}
        )
        store.claim_job(conn, job.id, "t")
        store.finish_job(conn, job.id, JobStatus.DONE, result={"dataset_id": source.id})
    world.login("vi")
    html = why_fragment(world, job.id)
    assert "<script>alert" not in html and escape(XSS[0]) in html


def test_the_result_keeps_contribution_columns_apart(make_client):
    from fione.projects.ingest import ingest_csv
    from fione.projects.service import DatasetType

    world = make_world(make_client())
    names = [f"contrib_c{i}" for i in range(easyml.RESULT_CONTRIB_COLUMNS + 5)]
    reasons = ["reason_1", "reason_1_effect"]
    header = ["predict", "p_a", *names, "contrib_bias", *reasons, "x", "input_contrib_c0"]
    line = ["a", "0.5", *["0.1"] * len(names), "0.2", "c0", "0.1", "1", "2"]
    data = io.BytesIO(("\n".join([",".join(header), ",".join(line)]) + "\n").encode())
    with closing(connect(world.client)) as conn:
        storage = world.client.app.state.storage
        result = ingest_csv(storage, conn, world.p, "out", DatasetType.PREDICT, data)
        owner = conn.execute("SELECT id FROM users WHERE username = 'ed'").fetchone()[0]
        payload = {
            "model_id": world.ids[world.p]["model"],
            "dataset_id": world.ids[world.p]["test"],
            "include_contributions": True,
        }
        job = store.enqueue(conn, "batch_predict", world.p, owner, payload)
        store.claim_job(conn, job.id, "t")
        store.finish_job(conn, job.id, JobStatus.DONE, result={"dataset_id": result.id})
    world.login("vi")
    page = world.client.get(world.path("/projects/{p}/jobs/") + f"{job.id}/result").text
    main, details = page.split('<details class="details', 1)
    heads = re.findall(r'<th scope="col"[^>]*>([^<]+)</th>', main)
    assert heads == ["predict", "p_a", *reasons, "x", "input_contrib_c0"]
    assert i18n.t("en", "result.reasons_explain")[:20] in main
    shown = re.findall(r'<th scope="col"[^>]*>([^<]+)</th>', details)
    assert shown == names[: easyml.RESULT_CONTRIB_COLUMNS]
    assert f"and {len(names) + 1 - easyml.RESULT_CONTRIB_COLUMNS} more" in details
    plain = world.client.get(world.path("/projects/{p}/jobs/{predict_job}/result")).text
    assert '<details class="details' not in plain


def test_the_summary_uses_contribution_shares_once_explained(make_client):
    from fione.models import explanations

    world = make_world(make_client())
    world.login("vi")
    url = world.path("/projects/{p}/models/{model}/summary")
    assert "relied on most, as a share of all it used" in world.client.get(url).text
    importance = [
        {"column": "sepal length (cm)", "mean_abs": 0.01, "share": 0.1},
        {"column": "petal width (cm)", "mean_abs": 0.09, "share": 0.9},
        {"column": 7, "share": 0.5},  # unreadable entries are left out
    ]
    payload = {"version": 1, "importance": importance, "partial_dependence": []}
    with closing(connect(world.client)) as conn:
        explanations.save_explanation(conn, world.ids[world.p]["model"], None, None, payload)
    page = world.client.get(url).text
    assert "moved the predictions most" in page
    names = re.findall(r'<span class="importance__name">([^<]+)</span>', page)
    values = re.findall(r'<span class="importance__value">([^<]+)</span>', page)
    assert names == ["petal width (cm)", "sepal length (cm)"] and values == ["90%", "10%"]
    with closing(connect(world.client)) as conn:
        bad = {"version": 1, "importance": "x", "partial_dependence": []}
        explanations.save_explanation(conn, world.ids[world.p]["model"], None, None, bad)
    assert "relied on most, as a share of all it used" in world.client.get(url).text


def predict_job(world, payload: dict) -> int:
    """A finished prediction job of project p with ``payload`` (its result: p's test set)."""
    with closing(connect(world.client)) as conn:
        owner = conn.execute("SELECT id FROM users WHERE username = 'ed'").fetchone()[0]
        job = store.enqueue(conn, "batch_predict", world.p, owner, payload)
        store.claim_job(conn, job.id, "t")
        result = {"dataset_id": world.ids[world.p]["test"]}
        store.finish_job(conn, job.id, JobStatus.DONE, result=result)
        return job.id


def test_why_never_uses_objects_of_another_project(make_client):
    world = make_world(make_client())
    world.login("ed")  # owns both projects
    p, q = world.ids[world.p], world.ids[world.q]
    cases = (
        ({"model_id": q["model"], "dataset_id": p["test"]}, "no longer exists"),
        ({"model_id": p["model"], "dataset_id": q["test"]}, "is no longer available"),
        ({"model_id": p["model"], "dataset_id": str(p["test"])}, "is no longer available"),
        ({"model_id": True, "dataset_id": p["test"]}, "no longer exists"),
    )
    for payload, text in cases:
        assert text in why_fragment(world, predict_job(world, payload)), payload


def test_an_unexpected_error_in_why_is_a_message_with_a_retry(make_client, monkeypatch):
    world = make_world(make_client())
    world.login("vi")

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(easyml.explain, "contributions", broken)
    html = why_fragment(world)
    assert "This could not be computed." in html and "boom" not in html
    assert "Try again" in html and 'hx-get="' in html
    assert '<span id="why-status" hx-swap-oob="innerHTML">This could not be computed.' in html


def test_non_finite_contributions_are_refused():
    with pytest.raises(ValueError):
        easyml._why_row(["a"], np.array([np.inf]), 0.5, 0.5, [1], True)
    with pytest.raises(ValueError):
        easyml._why_row(["a"], np.array([1e307]), 0.5, 0.5, [1], True)  # x100 overflows


def test_the_reasons_wait_or_say_why_instead_of_loading(make_client, monkeypatch):
    world = make_world(make_client())
    world.login("vi")
    url = world.path("/projects/{p}/jobs/{predict_job}/result")
    why = world.path("/projects/{p}/jobs/{predict_job}/result/why")
    page = world.client.get(url).text
    assert f'hx-get="{why}" hx-trigger="load"' in page
    assert '<p class="visually-hidden" role="status" id="why-status"></p>' in page
    # iris: 3 classes x 4 columns = 12 cells a row; 5 rows x 10 = 600
    monkeypatch.setattr(easyml.explain, "CELLS", 599)
    page = world.client.get(url).text
    assert f'hx-get="{why}" hx-trigger="load"' not in page and f'hx-get="{why}"' in page
    assert "Show why" in page
    monkeypatch.setattr(easyml.explain, "CELLS", 11)
    page = world.client.get(url).text
    assert f'hx-get="{why}"' not in page and "too many columns and classes" in page
    monkeypatch.undo()
    world.client.app.state.live_models.max_bytes = 1
    page = world.client.get(url).text
    assert f'hx-get="{why}"' not in page and "too large to explain here" in page
    with closing(connect(world.client)) as conn:
        conn.execute("UPDATE models SET trusted = 0 WHERE id = ?", (world.ids[world.p]["model"],))
    page = world.client.get(url).text
    assert f'hx-get="{why}"' not in page and "without this server&#39;s signature" in page


def test_the_reasons_say_what_they_add_up_to(make_client):
    world = make_world(make_client())
    world.login("vi")
    with closing(connect(world.client)) as conn:
        ensemble = models.get_model(conn, world.ids[world.p]["model"]).best_model == "Ensemble"
    html = why_fragment(world)
    assert "Before rounding, they add up to the prediction." in html
    assert ("combines several models" in html) is ensemble
    assert "The reasons for 5 rows are shown." in html


def test_contribution_shares_keep_one_entry_per_column():
    shares, partial = easyml.contribution_shares(
        {
            "importance": [
                {"column": "a", "share": 0.6},
                {"column": "b", "share": 0.3},
                {"column": "a", "share": 0.1},
                {"column": "c", "share": 1.5},  # not a share
                {"column": "d", "share": True},
            ]
        }
    )
    assert shares == [("a", 0.6), ("b", 0.3)] and partial


def sentence_of(task, metrics, diagnostics=None, majority=0.5):
    record = types.SimpleNamespace(task=task, metrics=metrics, diagnostics=diagnostics)
    baseline = Baseline(majority_rate=majority, target_std=2.0)
    rating = star_rating(task, metrics, majority_rate=majority, target_std=2.0)
    return easyml._score_sentence(record, rating, baseline)


def per_class(rare_support=25, recall=0.6, precision=0.75, total=500, rare_class=1):
    return {
        "labels": ["no", "yes"],
        "per_class": [
            {
                "class": 0,
                "precision": 0.97,
                "recall": 0.99,
                "f1": 0.98,
                "support": total - rare_support,
            },
            {
                "class": rare_class,
                "precision": precision,
                "recall": recall,
                "f1": 0.67,
                "support": rare_support,
            },
        ],
    }


def test_a_rare_class_is_described_by_what_the_model_finds_of_it():
    metrics = {"accuracy": 0.95, "auc": 0.9}
    assert sentence_of("classification", metrics, per_class(), majority=0.9) == (
        "summary.score.rare",
        {"label": "yes", "share": "5", "recall": "60", "precision": "75"},
    )
    assert "found 60% of the “yes” rows" in i18n.t(
        "summary.score.rare", "en", label="yes", share="5", recall="60", precision="75"
    )
    # Without accuracy and AUC, the diagnostics still give a sentence.
    assert (
        sentence_of("classification", {"logloss": 0.2}, per_class(), majority=0.9)[0]
        == "summary.score.rare"
    )


def test_the_rare_class_label_is_escaped_on_the_summary_page():
    hostile = "<b>x</b>"
    sentence = (
        "summary.score.rare",
        {"label": hostile, "share": "10", "recall": "60", "precision": "75"},
    )
    template = views.templates.env.from_string("{{ t(sentence[0], **sentence[1]) }}")
    html = template.render(sentence=sentence, t=lambda key, **v: i18n.t(key, "en", **v))
    assert hostile not in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html


@pytest.mark.parametrize(
    "diagnostics",
    [
        None,
        per_class(rare_support=200),  # 40% of the rows: not rare
        per_class(rare_support=50),  # 10%: at the shared threshold
        per_class(rare_support=0),  # no rare row to find
        per_class(recall=None),
        per_class(precision=None),  # the model found some, so a precision is missing
        per_class(recall=1.5),
        {"labels": ["a", "b", "c"], "per_class": [{"class": i, "support": 5} for i in range(3)]},
    ],
)
def test_other_classifications_keep_their_accuracy_sentence(diagnostics):
    metrics = {"accuracy": 0.95, "auc": 0.9}
    assert (
        sentence_of("classification", metrics, diagnostics, majority=0.6)[0]
        == "summary.score.accuracy"
    )


@pytest.mark.parametrize("precision", [None, 0.0])
def test_a_rare_class_the_model_never_finds_is_said_plainly(precision):
    metrics = {"accuracy": 0.95, "auc": 0.9}
    diagnostics = per_class(recall=0.0, precision=precision)
    assert sentence_of("classification", metrics, diagnostics, majority=0.95) == (
        "summary.score.rare_none",
        {"label": "yes", "share": "5"},
    )
    for lang in i18n.LANGUAGES:
        text = i18n.t("summary.score.rare_none", lang, label="yes", share="5")
        assert "yes" in text and "{" not in text


def test_a_tiny_rare_share_is_not_shown_as_zero():
    diagnostics = per_class(rare_support=2, recall=0.0, precision=None, total=10_000)
    assert sentence_of("classification", {"accuracy": 0.99}, diagnostics)[1]["share"] == "<0.1"


@pytest.mark.parametrize("index", [2, -1, True, 1.0, "1", None])
def test_a_bad_class_index_keeps_the_accuracy_sentence(index):
    metrics = {"accuracy": 0.95, "auc": 0.9}
    diagnostics = per_class(rare_class=index)
    assert sentence_of("classification", metrics, diagnostics, majority=0.6)[0] == (
        "summary.score.accuracy"
    )
    diagnostics = per_class(recall=0.0, precision=None, rare_class=index)
    assert sentence_of("classification", metrics, diagnostics, majority=0.6)[0] == (
        "summary.score.accuracy"
    )


def test_bad_class_labels_keep_the_accuracy_sentence():
    metrics = {"accuracy": 0.95, "auc": 0.9}
    for labels in ("yes", None, []):
        diagnostics = per_class() | {"labels": labels}
        assert sentence_of("classification", metrics, diagnostics, majority=0.6)[0] == (
            "summary.score.accuracy"
        )


def test_the_average_error_is_the_regression_fallback():
    assert sentence_of("regression", {"mae": 1.234}) == ("summary.score.mae", {"error": "1.23"})
    assert sentence_of("regression", {"mae": float("nan")}) is None
    assert sentence_of("regression", {"mae": 1.0, "rmse": 1.5})[0] == "summary.score.rmse"
    assert sentence_of("classification", {"mae": 1.0}) is None


def documents_zip() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for i in range(12):
            for folder, word in (("invoices", "amount"), ("minutes", "agenda")):
                archive.writestr(f"{folder}/{i}.txt", f"the {word} of note number {i} to read")
        archive.writestr("photo.png", b"x")
        archive.writestr("note.png", b"x")
    return out.getvalue()


def test_a_zip_of_documents_says_what_was_not_read_and_leaves_the_path_out(owner):
    client, pid, csrf = owner
    r = upload(client, f"/projects/{pid}/upload", csrf, documents_zip(), filename="文書.zip")
    analyze = location(r)
    page = client.get(f"{analyze}?target=folder")
    assert page.status_code == 200
    assert "Files of the ZIP file that were not read: 2." in page.text
    assert "Not a format that is read: 2" in page.text
    assert re.search(r'name="inputs" value="text"[^>]* checked', page.text)
    assert not re.search(r'name="inputs" value="path"[^>]* checked', page.text)
    assert "文書" in page.text and "文書.zip" not in page.text
    dataset = client.get(analyze.removesuffix("/analyze"))
    assert "Not a format that is read: 2" in dataset.text
    japanese = client.get(analyze, headers={"Accept-Language": "ja"})
    assert "読み取れる形式ではない: 2 件" in japanese.text


def test_a_zip_without_documents_is_refused_in_plain_words(owner):
    client, pid, csrf = owner
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("data.csv", "a\n1\n")
    r = upload(client, f"/projects/{pid}/upload", csrf, out.getvalue(), filename="data.zip")
    assert r.status_code == 422, r.text
    assert "could not read any document in this ZIP file" in r.text
    assert "not read: 1 unsupported type" in r.text
    assert dataset_count(client) == 0


def test_the_documents_of_a_compressed_folder_are_sorted_into_its_folders(runner_owner):
    client, pid, csrf = runner_owner
    words = {"paid": "settled receipt thanks", "unpaid": "overdue reminder outstanding"}

    def compressed(files: dict[str, str]) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name, text in files.items():
                archive.writestr(name, text)
        return out.getvalue()

    train = compressed(
        {
            f"bills/{folder}/{i}.txt": f"{text} of note number {i}"
            for folder, text in words.items()
            for i in range(12)
        }
    )
    analysis_url = location(
        upload(client, f"/projects/{pid}/upload", csrf, train, filename="bills.zip")
    )
    page = client.get(f"{analysis_url}?target=folder").text
    assert re.search(r'name="inputs" value="text"[^>]* checked', page)
    assert not re.search(r'name="inputs" value="path"[^>]* checked', page)

    form = run_form(csrf, target="folder", inputs=["text"])
    run_url = analysis_url.replace("/analyze", "/run")
    job_url = location(client.post(run_url, data=form, follow_redirects=False))
    model_id = follow_job(client, job_url).split("/")[-2]
    new = compressed({f"new/{i}.txt": f"{words['unpaid']} of a new note {i}" for i in range(3)})
    result_url = location(
        upload(
            client,
            f"/projects/{pid}/models/{model_id}/predict",
            csrf,
            new,
            filename="new.zip",
        )
    )
    with closing(connect(client)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM datasets").fetchone()[0] == 2
    assert client.get(result_url).status_code == 200


def test_a_zip_of_documents_is_put_off_while_others_are_read(owner):
    client, pid, csrf = owner
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("a.txt", "a note")
    for _ in range(documents.MAX_AT_ONCE):
        assert documents._reading.acquire(blocking=False)
    try:
        r = upload(client, f"/projects/{pid}/upload", csrf, out.getvalue(), filename="a.zip")
    finally:
        for _ in range(documents.MAX_AT_ONCE):
            documents._reading.release()
    assert r.status_code == 422, r.text
    assert "Wait a few minutes, then upload this one again." in r.text
    assert dataset_count(client) == 0
