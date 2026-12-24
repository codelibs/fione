"""Running a module from the web UI: a form built from the module's parameter schema, the job
it queues and the dataset it makes."""

import io
import re
from contextlib import closing
from html import unescape

import numpy as np
import pandas as pd
import pytest

from api_helpers import add_user, bearer, connect, login, wait_job
from fione.auth.roles import ProjectAccess, Role
from fione.jobs import store as jobs
from fione.models import service as models
from fione.modules import registry
from fione.modules import service as modules
from fione.projects import service as projects
from fione.projects.ingest import ingest_csv, read_dataset
from fione.projects.service import DatasetType
from fione.schema import check_schema
from fione.tools.registry import ToolContext, call_tool

POINTS = pd.DataFrame(
    {
        "id": range(1, 21),
        "x": [0.0, 0.1, 0.2, 0.3, 0.4] * 2 + [9.0, 9.1, 9.2, 9.3, 9.4] * 2,
        "y": [1.0, 1.1, 1.2, 1.3, 1.4] * 2 + [8.0, 8.1, 8.2, 8.3, 8.4] * 2,
        "name": ["a", "b"] * 10,
    }
)
EXTRA = pd.DataFrame({"code": range(1, 21), "weight": range(100, 120)})

UPLOADED = b"""
MODULE = {"name": "Scale", "kind": "frame", "params": {"type": "object", "properties": {
    "column": {"type": "string", "column_of": "dataset", "description": "what to scale"},
    "factor": {"type": "number", "default": 2},
    "keep": {"type": "boolean", "default": True},
    "csrf_token": {"type": "string"},
}, "required": ["column"]}}


def run(df, params, ctx):
    out = df[[params["column"]]] * params["factor"]
    if params["keep"]:
        out = out.assign(kept=df[params["column"]])
    return out
"""


def ingest(client, pid, name, frame, kind=DatasetType.TRAIN) -> int:
    with closing(connect(client)) as conn:
        data = io.BytesIO(frame.to_csv(index=False).encode())
        return ingest_csv(client.app.state.storage, conn, pid, name, kind, data).id


class Lab:
    """Project ``Lab`` of ``ed`` (``vi`` may view it) holding two tables; ``ed`` is logged in."""

    def __init__(self, client):
        self.client = client
        self.owner = add_user(client, "ed", Role.EDITOR)
        add_user(client, "vi", Role.EDITOR)
        with closing(connect(client)) as conn:
            self.pid = projects.create_project(conn, self.owner, "Lab").id
            projects.share_project(conn, self.owner, self.pid, "vi", ProjectAccess.VIEWER)
        self.points = ingest(client, self.pid, "points", POINTS)
        self.extra = ingest(client, self.pid, "extra", EXTRA)
        self.csrf = login(client, "ed")

    def url(self, module_id: str, dataset_id: int | None = None) -> str:
        return f"/projects/{self.pid}/datasets/{dataset_id or self.points}/modules/{module_id}"

    def form(self, module_id: str, **params) -> str:
        r = self.client.get(self.url(module_id), params=params)
        assert r.status_code == 200, r.text
        return r.text

    def post(self, module_id: str, **fields):
        data = {"csrf_token": self.csrf} | {f"p.{name}": value for name, value in fields.items()}
        return self.client.post(self.url(module_id), data=data, follow_redirects=False)

    def run(self, module_id: str, **fields) -> dict:
        """Post the form and wait for its job; the job as the API shows it."""
        r = self.post(module_id, **fields)
        assert r.status_code == 303, r.text
        job_id = int(r.headers["location"].rsplit("/", 1)[1])
        assert r.headers["location"] == f"/projects/{self.pid}/jobs/{job_id}"
        return wait_job(self.client, job_id, bearer(self.client, self.owner.id, f"t{job_id}"))

    def made(self, job: dict) -> pd.DataFrame:
        assert job["status"] == "done", job
        with closing(connect(self.client)) as conn:
            dataset = projects.get_dataset(conn, job["result"]["dataset_id"])
        return read_dataset(self.client.app.state.storage, dataset)

    def job_count(self) -> int:
        with closing(connect(self.client)) as conn:
            return len(jobs.list_jobs(conn, self.pid, limit=100))

    def upload_module(self, module_id="scale", source=UPLOADED) -> None:
        admin = add_user(self.client, "admin", Role.ADMIN)
        with closing(connect(self.client)) as conn:
            storage = self.client.app.state.storage
            modules.upload_module(conn, storage, admin, module_id, source)


@pytest.fixture
def lab(make_client):
    return Lab(make_client())


@pytest.fixture
def running(make_client):
    """As ``lab``, with the job runner on."""
    return Lab(make_client(start_runner=True))


def field_names(html: str) -> list[str]:
    return re.findall(r'name="p\.([^"]*)"', html)


def shown(html: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def options(html: str, name: str) -> list[str]:
    """The values of the ``select`` of the parameter ``name``."""
    select = re.search(rf'<select [^>]*name="p\.{name}".*?</select>', html, re.S)
    assert select, name
    return re.findall(r'<option value="([^"]+)"', select[0])


# --- the forms ----------------------------------------------------------------------------


@pytest.mark.parametrize("module", registry.builtin_modules(), ids=lambda m: m.id)
def test_every_builtin_module_has_a_form_with_its_parameters(lab, module):
    check_schema(module.params)
    for language in ("en", "ja"):
        r = lab.client.get(lab.url(module.id), headers={"Accept-Language": language})
        assert r.status_code == 200, r.text
        assert field_names(r.text) == list(module.params["properties"])
        assert "modules." not in shown(r.text)  # no text is missing its translation


def test_fields_follow_the_schema(lab):
    html = lab.form("kmeans_train")
    assert re.search(r'name="p\.k" value="3" step="1" min="1" max="1000"', html)
    assert options(html, "init") == ["k-means++", "random"]
    assert re.search(r'name="p\.standardize" checked', html)
    assert '<textarea class="input input-mono" id="param-1" name="p.columns"' in html
    assert '<option value="x">x</option>' in html  # offered for the list of columns
    assert options(lab.form("sort"), "column") == ["id", "x", "y", "name"]
    assert options(lab.form("concat"), "axis") == ["0", "1"]


def test_the_columns_of_the_other_dataset_are_offered_once_it_is_chosen(lab):
    html = lab.form("join")
    assert 'name="other_dataset_id"' in html and "weight</option>" not in html
    html = lab.form("join", other_dataset_id=lab.extra)
    assert f'<input type="hidden" name="p.other_dataset_id" value="{lab.extra}">' in html
    assert options(html, "other_key") == ["code", "weight"]
    assert options(html, "key") == ["id", "x", "y", "name"]


def test_the_way_in(lab):
    base = f"/projects/{lab.pid}/datasets/{lab.points}"
    assert f'href="{base}/modules"' in lab.client.get(base).text
    listed = lab.client.get(f"{base}/modules").text
    assert all(f'href="{base}/modules/{m.id}"' in listed for m in registry.builtin_modules())
    page = lab.client.get("/modules").text
    assert 'href="/modules/cslice/run"' in page and "through the API" not in page
    assert f'href="{base}/modules/cslice"' in lab.client.get("/modules/cslice/run").text
    assert lab.client.get("/modules/nope/run").status_code == 404
    assert lab.client.get(lab.url("nope")).status_code == 404
    login(lab.client, "vi")  # a viewer of the project
    assert f"{base}/modules" not in lab.client.get(base).text
    assert f"{base}/modules" not in lab.client.get("/modules/cslice/run").text


# --- refusals -----------------------------------------------------------------------------


def test_a_refused_argument_stays_on_the_form(lab):
    r = lab.post("kmeans_train", k="two", columns="x\r\ny\r\n", init="random")
    assert r.status_code == 422
    assert "argument 'k' must be of type integer" in unescape(r.text)
    assert 'name="p.columns" rows="3" aria-describedby="param-1-hint">\nx\ny\n</textarea>' in r.text
    assert re.search(r'<option value="random" selected>', r.text)
    assert not re.search(r'name="p\.standardize" checked', r.text)  # left unticked
    r = lab.post("kmeans_train", k="0")
    assert "argument 'k' must be at least 1" in unescape(r.text)
    assert 'value="0"' in r.text
    r = lab.post("sort", column="")
    assert "missing argument 'column'" in unescape(r.text)
    r = lab.post("kmeans_predict", module_model_id="999")
    assert "unknown module model" in r.text
    r = lab.post("cbind", other_dataset_id="999")
    assert r.status_code == 422 and "not in this project" in r.text
    assert lab.job_count() == 0


def test_an_unticked_box_says_false_and_an_empty_field_takes_the_default(lab):
    r = lab.post("kmeans_train", k="2", seed="", columns="")
    assert r.status_code == 303, r.text
    with closing(connect(lab.client)) as conn:
        (job,) = jobs.list_jobs(conn, lab.pid)
    params = job.payload["params"]
    assert params["standardize"] is False and params["seed"] == 0 and params["columns"] == []


def test_running_needs_the_session_token(lab):
    lab.csrf = "wrong"
    assert lab.post("cslice", columns="x").status_code == 403
    lab.csrf = login(lab.client, "vi")
    assert lab.post("cslice", columns="x").status_code == 403
    assert lab.job_count() == 0


def test_another_project_is_out_of_reach(lab):
    with closing(connect(lab.client)) as conn:
        other = projects.create_project(conn, lab.owner, "Other").id
    foreign = ingest(lab.client, other, "foreign", EXTRA)
    r = lab.post("join", other_dataset_id=str(foreign), key="id", other_key="code", stats="mean")
    assert r.status_code == 422, r.text
    select = re.search(r'<select [^>]*id="other-dataset".*?</select>', r.text, re.S)
    assert re.findall(r'<option value="([^"]+)"', select[0]) == [str(lab.points), str(lab.extra)]
    assert "weight" not in r.text  # nor are its columns offered
    assert lab.post("kmeans_predict", module_model_id="999").status_code == 422
    assert lab.client.get(lab.url("cslice", foreign)).status_code == 404
    assert lab.job_count() == 0


# --- end to end ---------------------------------------------------------------------------


def test_a_frame_operation_and_its_result(running):
    job = running.run("cslice", columns="y\r\nx")
    assert list(running.made(job).columns) == ["y", "x"]
    page = running.client.get(f"/projects/{running.pid}/jobs/{job['id']}").text
    link = f"/projects/{running.pid}/datasets/{job['result']['dataset_id']}?tab=data"
    assert f'href="{link}"' in page and "See the result" in page
    preview = running.client.get(link).text
    assert 'id="panel-data" aria-labelledby="tab-data" tabindex="0">' in preview
    assert "cslice_points" in preview


def test_an_operation_on_two_datasets(running):
    job = running.run(
        "join",
        other_dataset_id=str(running.extra),
        key="id",
        other_key="code",
        columns="weight",
        stats="mean",
    )
    made = running.made(job)
    assert list(made.columns) == ["id", "x", "y", "name", "weight"] and len(made) == 20


def test_train_then_predict(running):
    html = running.form("kmeans_predict")
    assert "no trained model" in html and running.url("kmeans_train") in html
    trained = running.run("kmeans_train", k="2", columns="x\r\ny", standardize="on")
    model_id = str(trained["result"]["module_model_id"])
    assert options(running.form("kmeans_predict"), "module_model_id") == [model_id]
    assert options(running.form("gmm_predict"), "module_model_id") == []  # another kind's
    job = running.run("kmeans_predict", module_model_id=model_id, output_columns="id")
    made = running.made(job)
    assert list(made.columns) == ["cluster", "id"] and made["cluster"].nunique() == 2


def test_a_job_that_failed_leads_back_to_its_form(running):
    job = running.run("kmeans_train", k="50", columns="x", init="random")
    assert job["status"] == "failed"
    back = f"{running.url('kmeans_train')}?job={job['id']}"
    page = running.client.get(f"/projects/{running.pid}/jobs/{job['id']}").text
    assert f'href="{back}"' in page
    html = unescape(running.client.get(back).text)
    assert "k=50 is more than the 20 rows" in html
    assert 'name="p.k" value="50"' in html and ">\nx</textarea>" in html
    assert re.search(r'<option value="random" selected>', html)
    other = f"{running.url('gmm_train')}?job={job['id']}"  # not a job of that module
    assert running.client.get(other).status_code == 404


def test_an_uploaded_module_runs_the_same_way(running):
    running.upload_module()
    html = running.form("scale")
    assert field_names(html) == ["column", "factor", "keep", "csrf_token"]
    assert options(html, "column") == ["id", "x", "y", "name"]
    assert "what to scale" in html and "Uploaded" in html
    assert "Uploaded modules are not sandboxed" in html
    assert "not sandboxed" not in running.form("sort")
    job = running.run("scale", column="x", factor="1.5", csrf_token="")
    made = running.made(job)
    assert list(made.columns) == ["x"]  # the box was not ticked
    assert made["x"].iloc[-1] == pytest.approx(14.1)


def test_column_of_is_checked_on_upload(lab):
    bad = UPLOADED.replace(b'"column_of": "dataset"', b'"column_of": "model"')
    with pytest.raises(modules.ModuleError, match="invalid column_of"):
        lab.upload_module(source=bad)


def test_the_training_screens_keep_the_inputs_of_forecast_rows(running):
    dates = pd.date_range("2018-01-01", periods=72, freq="MS").strftime("%Y-%m-%d")
    t, rng = np.arange(72), np.random.default_rng(0)
    season = 30 * np.sin(2 * np.pi * t / 12)
    history = pd.concat(
        pd.DataFrame(
            {"month": dates, "shop": f"s{s}", "sales": 100 + 20 * s + season + rng.normal(0, 8, 72)}
        )
        for s in range(12)
    )
    running.points = ingest(running.client, running.pid, "history", history)
    job = running.run(
        "forecast_rows", time="month", target="sales", by="shop", horizon="12",
        mode="train", lags="7", season="0",
    )  # fmt: skip
    assert job["status"] == "done", job
    did = job["result"]["dataset_id"]
    base = f"/projects/{running.pid}/datasets/{did}"
    for page in ("analyze", "train"):
        r = running.client.get(f"{base}/{page}?target=sales")
        assert r.status_code == 200, r.text
        box = re.search(r'<input[^>]*name="inputs" value="sales_season12"[^>]*>', r.text)
        assert box and "checked" in box[0], (page, box and box[0])


def test_a_known_column_that_repeats_the_target_is_left_out_on_the_training_screens(running):
    dates = pd.date_range("2024-01-01", periods=200, freq="D").strftime("%Y-%m-%d")
    rng = np.random.default_rng(0)
    sales = rng.integers(0, 1000, 200)
    history = pd.DataFrame(
        {"day": dates, "sales": sales, "price": rng.integers(1, 9, 200), "actual": sales}
    )
    running.points = ingest(running.client, running.pid, "history", history)
    job = running.run(
        "forecast_rows", time="day", target="sales", by="", known="price\nactual",
        horizon="3", mode="train", lags="2", season="0",
    )  # fmt: skip
    assert job["status"] == "done", job
    base = f"/projects/{running.pid}/datasets/{job['result']['dataset_id']}"
    for page in ("analyze", "train"):
        r = running.client.get(f"{base}/{page}?target=sales")
        assert r.status_code == 200, r.text
        for name, kept in (("price", True), ("actual", False), ("sales_season7", True)):
            box = re.search(rf'<input[^>]*name="inputs" value="{name}"[^>]*>', r.text)
            assert box and ("checked" in box[0]) is kept, (page, name, box and box[0])


def test_a_proposed_config_keeps_the_inputs_of_forecast_rows(running):
    """As the training screens do: one series, so its date alone "determines" the target."""
    dates = pd.date_range("2024-01-01", periods=200, freq="D").strftime("%Y-%m-%d")
    sales = np.random.default_rng(0).integers(0, 1000, 200)
    history = pd.DataFrame({"day": dates, "sales": sales, "actual": sales})
    running.points = ingest(running.client, running.pid, "history", history)
    job = running.run(
        "forecast_rows", time="day", target="sales", by="", known="actual",
        horizon="3", mode="train", lags="2", season="0",
    )  # fmt: skip
    assert job["status"] == "done", job
    did = job["result"]["dataset_id"]
    with closing(connect(running.client)) as conn:
        context = ToolContext(conn, running.client.app.state.storage, running.owner)
        out = call_tool("propose_training_config", {"dataset_id": did, "target": "sales"}, context)
    ignored = out["config"].get("ignored_columns", [])
    assert "day" not in ignored and "actual" in ignored


def test_the_forecast_date_is_not_reported_as_a_leak(running):
    """The same rule where leaks are described; a "known" column that copies the target is one."""
    dates = pd.date_range("2024-01-01", periods=400, freq="D").strftime("%Y-%m-%d")
    sales = np.random.default_rng(0).integers(0, 1000, 400)
    history = pd.DataFrame({"day": dates, "sales": sales, "actual": sales})
    running.points = ingest(running.client, running.pid, "history", history)
    job = running.run(
        "forecast_rows", time="day", target="sales", by="", known="actual",
        horizon="3", mode="train", lags="2", season="0",
    )  # fmt: skip
    assert job["status"] == "done", job
    did = job["result"]["dataset_id"]
    client = running.client
    headers = bearer(client, running.owner.id, "leaks")

    with closing(connect(client)) as conn:
        context = ToolContext(conn, client.app.state.storage, running.owner)
        out = call_tool("describe_dataset", {"dataset_id": did, "target": "sales"}, context)
    assert [s["column"] for s in out["leak_suspects"]] == ["actual"]

    r = client.get(
        f"/api/v1/projects/{running.pid}/datasets/{did}/profile",
        params={"target": "sales"},
        headers=headers,
    )
    assert r.status_code == 200, r.text
    assert [s["column"] for s in r.json()["leak_suspects"]] == ["actual"]

    base = f"/projects/{running.pid}/datasets/{did}"
    r = client.get(f"{base}?tab=columns&target=sales")
    assert r.status_code == 200, r.text
    assert r.text.count("May give the answer away") == 1
    for name, warned in (("day", False), ("actual", True)):
        r = client.get(f"{base}/columns/{name}?target=sales")
        assert r.status_code == 200, r.text
        assert ("might give away" in r.text) is warned, name

    with closing(connect(client)) as conn:
        config = {"target": "sales", "algorithms": ["Linear"], "max_models": 1}
        queued = models.submit_training(
            conn, client.app.state.storage, running.owner, running.pid, did, config
        )
    trained = wait_job(client, queued.id, headers)
    assert trained["status"] == "done", trained
    with closing(connect(client)) as conn:
        events = jobs.events_since(conn, queued.id, 0)
    named = [e.data["columns"] for _, e in events if e.data.get("kind") == "leak_suspects"]
    assert named == [["actual"]]


def test_forecast_rows_run_from_its_form(running):
    dates = pd.date_range("2024-01-01", periods=20, freq="D").strftime("%Y-%m-%d")
    history = pd.DataFrame({"day": dates, "sales": range(20)})
    did = ingest(running.client, running.pid, "history", history)
    running.points = did  # the dataset the form runs on
    job = running.run(
        "forecast_rows", time="day", target="sales", by="", horizon="5",
        mode="forecast", lags="2", season="0",
    )  # fmt: skip
    rows = running.made(job)
    assert rows["day"].astype(str).tolist() == [f"2024-01-{d}" for d in range(21, 26)]
    assert rows["sales_season7"].tolist() == [13.0, 14.0, 15.0, 16.0, 17.0]
