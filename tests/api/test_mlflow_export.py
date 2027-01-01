"""A model downloaded as an MLflow model directory, loaded away from the server."""

import io
import json
import re
import subprocess
import sys
import zipfile
from contextlib import closing
from importlib.metadata import (
    Distribution,
    PackageNotFoundError,
    packages_distributions,
    requires,
)
from pathlib import Path

import pandas as pd
import pytest

from api_helpers import add_user, bearer, connect, iris_frame, login, store_model
from fione.auth.roles import Role
from fione.engine.artifact import load_model
from fione.models import mlflow_export
from fione.models import service as models
from fione.predict.batch import batch_predict
from fione.projects import service as projects

ROWS = iris_frame().drop(columns="species").head(5)

# What a program that only has the directory does: put code/ on the path, import the loader
# module the MLmodel file names and call _load_pyfunc with the data directory.
LOAD = """
import json, sys
code, data, rows = sys.argv[1:4]
sys.path.insert(0, code)
import pandas as pd
from fione.pyfunc import _load_pyfunc
out = _load_pyfunc(data).predict(pd.read_json(rows))
import fione
print(json.dumps({
    "predictions": out.to_dict("records"),
    "fione": fione.__file__,
    "modules": sorted(sys.modules),
}))
"""


@pytest.fixture
def world(make_client):
    client = make_client()
    editor = add_user(client, "ed", Role.EDITOR)
    other = add_user(client, "out", Role.EDITOR)
    with closing(connect(client)) as conn:
        p = projects.create_project(conn, editor, "P").id
        record = store_model(
            conn, client.app.state.storage, client.app.state.secret, p, name="Churn: 解約 v2"
        )
    return {
        "client": client,
        "p": p,
        "record": record,
        "path": f"/api/v1/models/{record.id}/export/mlflow",
        "ed": bearer(client, editor.id),
        "out": bearer(client, other.id, name="o"),
    }


def download(world, tmp_path):
    """The zip extracted; returns its single top directory."""
    r = world["client"].get(world["path"], headers=world["ed"])
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        zf.extractall(tmp_path)
    (top,) = tmp_path.iterdir()
    return top


def run_loader(top, tmp_path):
    rows = tmp_path / "rows.json"
    rows.write_text(ROWS.to_json(orient="records"))
    args = [sys.executable, "-c", LOAD, str(top / "code"), str(top / "data"), str(rows)]
    return subprocess.run(args, capture_output=True, text=True, cwd=tmp_path, timeout=240)


def test_the_directory_names_its_loader_and_holds_no_server_paths(world, tmp_path):
    top = download(world, tmp_path / "out")
    flavor = json.loads((top / "MLmodel").read_text())["flavors"]["python_function"]
    assert flavor["loader_module"] == "fione.pyfunc"
    assert (top / flavor["code"] / "fione" / "pyfunc.py").is_file()
    assert {p.name for p in (top / flavor["data"]).iterdir()} == {"manifest.json", "model.joblib"}
    python = f"{sys.version_info.major}.{sys.version_info.minor}."
    assert flavor["python_version"].startswith(python)
    for env in flavor["env"].values():
        assert (top / env).is_file()
    requirements = (top / "requirements.txt").read_text().splitlines()
    assert "mlflow>=3,<4" in requirements
    assert all(re.fullmatch(r"[a-z0-9-]+==[\w.+]+|mlflow>=3,<4", line) for line in requirements)
    assert "Apache License" in (top / "code" / "LICENSE").read_text()
    assert not list(top.rglob("*.pyc"))


def test_the_model_loads_and_predicts_from_the_directory_alone(world, tmp_path):
    top = download(world, tmp_path / "out")
    done = run_loader(top, tmp_path)
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.splitlines()[-1])
    assert result["fione"].startswith(str((top / "code").resolve())) or result["fione"].startswith(
        str(top / "code")
    )
    client = world["client"]
    model = load_model(
        client.app.state.storage, world["record"].storage_prefix, client.app.state.secret
    )
    expected = batch_predict(model, ROWS, [])
    pd.testing.assert_frame_equal(pd.DataFrame(result["predictions"]), expected, check_dtype=False)
    # nothing of the server comes along, and every library used is named in requirements.txt
    loaded = set(result["modules"])
    assert not loaded & {"fione.config", "fione.db", "fione.storage", "boto3", "fastapi"}
    named = {
        line.split("==")[0] for line in (top / "requirements.txt").read_text().splitlines()
    } - {"mlflow>=3,<4"}
    assert not {d for d in used(loaded) if d not in closure(named)}


def used(modules: set[str]) -> set[str]:
    """The distributions the imported modules come from."""
    by_module = packages_distributions()
    names = {m.split(".")[0] for m in modules} - {"fione"}
    found = {canonical(d) for m in names for d in by_module.get(m, [])}
    # requirements.txt names xgboost, whichever build of it this platform installs
    return {"xgboost" if d == "xgboost-cpu" else d for d in found}


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def closure(names: set[str]) -> set[str]:
    """``names`` and everything they require, which installing them brings."""
    seen, todo = set(), [canonical(n) for n in names]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            wanted = requires(name) or []
        except ModuleNotFoundError:  # a requirement for another platform
            continue
        todo += [canonical(re.match(r"[A-Za-z0-9_.-]+", r)[0]) for r in wanted if "extra" not in r]
    return seen


def test_a_changed_model_file_is_not_loaded(world, tmp_path):
    top = download(world, tmp_path / "out")
    model = top / "data" / "model.joblib"
    model.write_bytes(model.read_bytes() + b" ")
    done = run_loader(top, tmp_path)
    assert done.returncode != 0 and "does not match" in done.stderr, done.stderr


def test_the_download_needs_read_access(world):
    assert world["client"].get(world["path"], headers=world["out"]).status_code == 404
    assert world["client"].get(world["path"]).status_code == 401


def test_a_model_without_files_is_an_error_not_a_cut_download(world):
    client = world["client"]
    client.app.state.storage.delete(world["record"].storage_prefix + "model.joblib")
    assert client.get(world["path"], headers=world["ed"]).status_code == 404
    login(client, "ed")
    page = f"/projects/{world['p']}/models/{world['record'].id}/export/mlflow"
    r = client.get(page)
    assert r.status_code == 404 and "text/html" in r.headers["content-type"]


@pytest.mark.parametrize("name", ["model.joblib", "manifest.json"])
def test_files_that_do_not_pass_verification_are_not_exported(world, name):
    """Whoever loads the directory cannot check the signature, so the server does."""
    client = world["client"]
    storage = client.app.state.storage
    key = world["record"].storage_prefix + name
    content = storage.get(key)
    if name == "manifest.json":  # still a valid manifest, no longer the signed one
        content = json.dumps(json.loads(content) | {"target": "other"}).encode()
    else:
        content += b" "
    storage.put(key, content)
    r = client.get(world["path"], headers=world["ed"])
    assert r.status_code == 409 and "does not match" in r.json()["error"], r.text
    login(client, "ed")
    page = client.get(f"/projects/{world['p']}/models/{world['record'].id}/export/mlflow")
    assert page.status_code == 409 and "text/html" in page.headers["content-type"]


def test_the_model_page_offers_the_download(world):
    client = world["client"]
    login(client, "ed")
    base = f"/projects/{world['p']}/models/{world['record'].id}"
    assert f'href="{base}/export/mlflow"' in client.get(base).text
    r = client.get(base + "/export/mlflow")
    assert r.status_code == 200, r.text
    # the zip is named after the folder it holds, the name the guide's commands use
    top = zipfile.ZipFile(io.BytesIO(r.content)).namelist()[0].split("/")[0]
    assert f'filename="{top}.zip"' in r.headers["content-disposition"]
    with closing(connect(client)) as conn:
        assert models.get_model(conn, world["record"].id)  # downloading changes nothing


def test_the_licence_ships_without_package_metadata_and_is_the_repositorys(
    world, tmp_path, monkeypatch
):
    """The server's image runs from the source tree: fione is not an installed distribution."""
    found = Distribution.from_name.__func__

    def from_name(cls, name):
        if name == "fione":
            raise PackageNotFoundError(name)
        return found(cls, name)

    monkeypatch.setattr(Distribution, "from_name", classmethod(from_name))
    top = download(world, tmp_path / "out")
    licence = Path(__file__).parents[2] / "LICENSE"
    assert (top / "code" / "LICENSE").read_bytes() == licence.read_bytes()


def test_a_model_that_needs_a_text_embedding_backend_is_not_exported(world):
    client = world["client"]
    with closing(connect(client)) as conn:
        conn.execute(
            "UPDATE models SET config_json ="
            " json_set(config_json, '$.embedding_backend', 'torch_lm')"
        )
    r = client.get(world["path"], headers=world["ed"])
    assert r.status_code == 409 and "embedding" in r.json()["error"], r.text
    login(client, "ed")
    base = f"/projects/{world['p']}/models/{world['record'].id}"
    assert f"{base}/export/mlflow" not in client.get(base).text
    page = client.get(base + "/export/mlflow")
    assert page.status_code == 409 and "text/html" in page.headers["content-type"]


def test_requirements_name_xgboost_where_only_its_cpu_build_is_installed(monkeypatch):
    """Linux installs ``xgboost-cpu``; the directory asks for ``xgboost``, which every
    platform has, at the same version."""

    def installed(name):
        if name == "xgboost":
            raise PackageNotFoundError(name)
        return {"xgboost-cpu": "9.8.7"}.get(name, "1.0")

    monkeypatch.setattr(mlflow_export, "version", installed)
    assert "xgboost==9.8.7" in mlflow_export._texts()["requirements.txt"].splitlines()
