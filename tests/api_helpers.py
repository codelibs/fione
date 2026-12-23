"""Helpers shared by the API tests (fixtures are in conftest.py)."""

import base64
import hashlib
import time
import uuid
from dataclasses import replace
from functools import cache

from sklearn.datasets import load_iris

from fione import db
from fione.auth import oauth
from fione.auth import service as auth
from fione.auth.roles import ALL_SCOPES, Role
from fione.config import Settings
from fione.engine.artifact import (
    MANIFEST_FILE,
    MODEL_FILE,
    read_manifest,
    resign_manifest,
    save_model,
)
from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.models import service as models

PW = "password-123"
CSV = b"a,b,label\n1,x,yes\n2,y,no\n3,x,yes\n4,z,no\n"


# The settings of a Fione without the assistant (the default outside the tests).
ASSISTANT_OFF = {"llm_provider": "none", "llm_base_url": ""}


def make_settings(data_dir, **overrides) -> Settings:
    values = {
        "data_dir": data_dir,
        "storage_url": "",
        "secret_key_path": None,
        "runner_enabled": False,
        "setup_token": None,
        "cookie_secure": False,
        "trust_proxy": False,
        "explain_after_training": False,
        # A local address nothing listens on (a real Ollama is never probed); tests that need a
        # server pass the fake's.
        "llm_base_url": "http://127.0.0.1:9/v1",
        "llm_provider": "ollama",
        # MCP is on by default; tests that use it say so (test_mcp_switches covers the default)
        "mcp_enabled": False,
        "mcp_write_enabled": False,
        **overrides,
    }
    return Settings(**values)


def connect(client):
    return db.connect(client.app.state.db_path)


def add_user(client, username, role=Role.EDITOR, password=PW):
    conn = connect(client)
    try:
        return auth.create_user(conn, username, password, role)
    finally:
        conn.close()


def login(client, username, password=PW) -> str:
    """Log the client in (its cookie jar keeps the session); returns the CSRF token."""
    r = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def bearer(client, user_id, name="test") -> dict:
    conn = connect(client)
    try:
        return {"Authorization": f"Bearer {auth.issue_token(conn, user_id, name)}"}
    finally:
        conn.close()


def connected_client(conn, user, issuer, scopes=ALL_SCOPES, name="client") -> dict:
    """The token response of an MCP client that registered and that ``user`` approved."""
    uri = "http://127.0.0.1:9999/callback"
    client = oauth.register_client(conn, {"redirect_uris": [uri], "client_name": name})
    verifier = "v" * 43
    digest = hashlib.sha256(verifier.encode()).digest()
    code = oauth.create_code(
        conn,
        client,
        user,
        issuer_url=issuer,
        redirect_uri=uri,
        code_challenge=base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        scopes=scopes,
    )
    tokens = oauth.exchange_code(
        conn, code=code, client_id=client.id, redirect_uri=uri, code_verifier=verifier
    )
    return {**tokens, "client_id": client.id}


def upload(client, project_id, data=CSV, *, name="train", type="train", filename="d.csv", **kw):
    return client.post(
        f"/api/v1/projects/{project_id}/datasets",
        data={"name": name, "type": type},
        files={"file": (filename, data, "text/csv")},
        **kw,
    )


def iris_frame():
    df = load_iris(as_frame=True).frame
    df["species"] = df.pop("target").map({0: "setosa", 1: "versicolor", 2: "virginica"})
    return df


def iris_csv() -> bytes:
    return iris_frame().to_csv(index=False).encode()


# Small enough to train in about a second.
FAST_CONFIG = {"target": "species", "max_runtime_secs": 10, "max_models": 1, "nfolds": 2}


@cache
def tiny_model():
    """An iris classifier (one LightGBM model), trained once per session."""
    return AutoML(TrainConfig(**FAST_CONFIG), lambda event: None, families=["LightGBM"]).fit(
        iris_frame()
    )


def store_model(conn, storage, secret, project_id, name="iris model", model=None):
    """Save ``model`` (the tiny one by default) signed with ``secret`` and record it."""
    model = model or tiny_model()
    prefix = f"projects/{project_id}/models/{uuid.uuid4().hex}/"
    save_model(model, storage, prefix, secret, image_tag="test")
    return models.add_model(
        conn,
        project_id=project_id,
        dataset_id=None,
        job_id=None,
        name=name,
        model=model,
        storage_prefix=prefix,
    )


def wait_job(client, job_id, headers, timeout=60.0) -> dict:
    """Poll ``GET /jobs/{id}`` until the job has finished; returns it."""
    deadline = time.monotonic() + timeout
    while True:
        job = client.get(f"/api/v1/jobs/{job_id}", headers=headers).json()
        if job["status"] in ("done", "failed", "cancelled"):
            return job
        if time.monotonic() > deadline:
            raise AssertionError(f"job {job_id} still {job['status']}")
        time.sleep(0.1)


# What a job, a page or a tool says of a model that only another version can load.
OTHER_VERSION = (
    "this model was made by another version of Fione and cannot be loaded; train it again"
)


def make_unloadable(storage, prefix: str, secret: bytes) -> None:
    """Make the saved model one this code cannot load, as a model of another version may be: a
    correctly signed artifact whose pickle names a module that does not exist."""
    data = b"cfione.engine.no_such_module\nModel\n."
    manifest = read_manifest(storage, prefix)
    files = {**manifest.files, MODEL_FILE: hashlib.sha256(data).hexdigest()}
    changed = resign_manifest(replace(manifest, files=files), secret)
    storage.put(prefix + MODEL_FILE, data)
    storage.put(prefix + MANIFEST_FILE, changed.to_json().encode("utf-8"))
