import contextlib
import io
import os
import secrets
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx
import pandas as pd

from fione_sdk.errors import FioneError
from fione_sdk.jobs import TERMINAL, Job

API = "/api/v1"


class _Body(io.RawIOBase):
    """A binary file object over a streamed response body, for ``pd.read_csv``."""

    def __init__(self, chunks: Iterator[bytes]):
        self._chunks = chunks
        self._rest = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        while not self._rest:
            try:
                self._rest = next(self._chunks)
            except StopIteration:
                return 0
        n = min(len(buffer), len(self._rest))
        buffer[:n] = self._rest[:n]
        self._rest = self._rest[n:]
        return n


def _error(response: httpx.Response) -> FioneError:
    if response.is_redirect:
        where = response.headers.get("location", "somewhere else")
        return FioneError(
            response.status_code, "http", f"redirected to {where}; check that FIONE_URL is right"
        )
    try:
        body = response.json()
        return FioneError(response.status_code, str(body["code"]), str(body["error"]))
    except (ValueError, KeyError, TypeError):
        return FioneError(
            response.status_code, "http", response.text[:200] or response.reason_phrase
        )


def _segment(name: str | int) -> str:
    """``name`` as one URL path segment (``quote`` leaves dots, which a URL normalizes away)."""
    name = str(name)
    return name.replace(".", "%2E") if name in {".", ".."} else quote(name, safe="")


def _project(project_id: str) -> str:
    return f"/projects/{_segment(project_id)}"


class Client:
    """A client of the Fione API. ``url`` and ``token`` default to the environment variables
    ``FIONE_URL`` and ``FIONE_TOKEN``.

    ``http`` is an ``httpx.Client`` to send through instead of one of its own. With it,
    ``url`` and ``timeout`` are ignored (it has its own base URL and timeout) and the token
    goes to wherever that client points. Redirects are never followed. Any response that is
    not a 2xx, or whose body is not what the call needs, raises ``FioneError``; transport
    errors (``httpx.ConnectError``, timeouts) propagate as they are."""

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        *,
        http: httpx.Client | None = None,
        timeout: float = 60.0,
    ):
        token = token or os.environ.get("FIONE_TOKEN")
        if not token:
            raise FioneError(0, "config", "set FIONE_TOKEN or pass token=")
        url = url or os.environ.get("FIONE_URL")
        if http is None:
            if not url:
                raise FioneError(0, "config", "set FIONE_URL or pass url=")
            http = httpx.Client(base_url=url, timeout=timeout)
        self.http = http
        self._headers = {"Authorization": f"Bearer {token}"}

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = self.http.request(
            method, API + path, headers=self._headers, follow_redirects=False, **kwargs
        )
        if not response.is_success:
            raise _error(response)
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._request(method, path, **kwargs)
        try:
            return response.json()
        except ValueError:
            raise FioneError(response.status_code, "http", "response is not JSON") from None

    def tokens(self) -> list[dict]:
        """Your API tokens (never the token itself): ``scopes``, ``expires_at``,
        ``last_used_at`` (UTC; None: not used, or no expiry), ``expired`` and ``revoked``."""
        return self._json("GET", "/tokens")

    def create_token(
        self,
        name: str,
        *,
        scopes: list[Literal["read", "write", "train"]] | None = None,
        expires_at: datetime | None = None,
    ) -> dict:
        """Create an API token; ``token`` in the result is shown only here. It has ``read``
        and ``scopes`` (``write``: change data, ``train``: start a training) and works until
        ``expires_at``, a datetime with a time zone. A token made with a token gets at most its
        scopes and expiry, which are the default."""
        body: dict[str, Any] = {"name": name}
        if scopes is not None:
            body["scopes"] = list(scopes)
        if expires_at is not None:
            body["expires_at"] = expires_at.isoformat()
        return self._json("POST", "/tokens", json=body)

    def projects(self) -> list[dict]:
        return self._json("GET", "/projects")

    def project(self, project_id: str) -> dict:
        return self._json("GET", _project(project_id))

    def create_project(self, name: str) -> dict:
        return self._json("POST", "/projects", json={"name": name})

    def datasets(self, project_id: str) -> list[dict]:
        return self._json("GET", f"{_project(project_id)}/datasets")

    def dataset(self, project_id: str, dataset_id: int) -> dict:
        return self._json("GET", f"{_project(project_id)}/datasets/{_segment(dataset_id)}")

    def upload(
        self,
        project_id: str,
        df: pd.DataFrame | str | os.PathLike,
        name: str,
        type: Literal["train", "test", "predict"] = "train",
    ) -> dict:
        """Add a dataset from a DataFrame, or from a file sent as it is (CSV, JSON, JSON Lines,
        Excel or Parquet, or any of them compressed with gzip, or a ZIP of documents or of
        images). A ZIP with files that could not be read says how many under ``skipped`` in the
        answer. A ZIP of images is read by a job on the server, which this waits for
        (``JobFailed`` if it fails)."""
        fields = {"name": name, "type": type}
        path = f"{_project(project_id)}/datasets"
        if isinstance(df, pd.DataFrame):
            sent = (f"{name}.csv", df.to_csv(index=False).encode(), "text/csv")
            return self._json("POST", path, data=fields, files={"file": sent})
        with open(df, "rb") as f:
            sent = (Path(df).name, f, "application/octet-stream")
            made = self._json("POST", path, data=fields, files={"file": sent})
        if not (isinstance(made, dict) and "job_id" in made):
            return made
        result = self.job(made["job_id"]).wait().result  # a ZIP of images
        dataset = self.dataset(project_id, result["dataset_id"])
        if "skipped" in result:
            dataset["skipped"] = result["skipped"]
        return dataset

    def read(self, project_id: str, dataset_id: int) -> pd.DataFrame:
        path = f"{API}{_project(project_id)}/datasets/{_segment(dataset_id)}/download"
        with self.http.stream(
            "GET", path, headers=self._headers, follow_redirects=False
        ) as response:
            if not response.is_success:
                response.read()
                raise _error(response)
            return pd.read_csv(io.BufferedReader(_Body(response.iter_bytes())))

    def preview(self, project_id: str, dataset_id: int, **params: Any) -> dict:
        return self._json(
            "GET",
            f"{_project(project_id)}/datasets/{_segment(dataset_id)}/preview",
            params=params,
        )

    def profile(self, project_id: str, dataset_id: int) -> dict:
        return self._json("GET", f"{_project(project_id)}/datasets/{_segment(dataset_id)}/profile")

    def column_profile(self, project_id: str, dataset_id: int, column: str) -> dict:
        return self._json(
            "GET",
            f"{_project(project_id)}/datasets/{_segment(dataset_id)}/columns/{_segment(column)}",
        )

    def delete_dataset(self, project_id: str, dataset_id: int) -> None:
        self._request("DELETE", f"{_project(project_id)}/datasets/{_segment(dataset_id)}")

    def train(
        self,
        project_id: str,
        dataset_id: int,
        target: str,
        *,
        name: str | None = None,
        extra_dataset_ids: list[int] | None = None,
        **config,
    ) -> Job:
        """Queue AutoML training on a ``train`` dataset; ``config`` holds the other training
        options (``max_runtime_secs``, ``max_models``, ``nfolds``...). ``extra_dataset_ids`` are
        other ``train`` datasets (with the target and the same columns) whose rows are only
        learned from, never validated; ``extra_weight`` in ``config`` weights them. Returns the
        job: ``job.wait()`` blocks until it is done, then ``job.result["model_id"]`` is the
        model."""
        body: dict[str, Any] = {"dataset_id": dataset_id, "config": {"target": target, **config}}
        if name is not None:
            body["name"] = name
        if extra_dataset_ids:
            body["extra_dataset_ids"] = list(extra_dataset_ids)
        return Job(self, self._json("POST", f"{_project(project_id)}/jobs/automl", json=body))

    def retrain(self, model_id: int, dataset_id: int, *, name: str | None = None) -> Job:
        """Queue training on another ``train`` dataset with the settings of a model; the new
        model records it as ``parent_model_id``. Returns the job."""
        body: dict[str, Any] = {"dataset_id": dataset_id}
        if name is not None:
            body["name"] = name
        return Job(self, self._json("POST", f"/models/{_segment(model_id)}/retrain", json=body))

    def job(self, job_id: int) -> Job:
        return Job(self, self._json("GET", f"/jobs/{_segment(job_id)}"))

    def models(self, project_id: str) -> pd.DataFrame:
        """The project's models, one row each."""
        return pd.DataFrame(self._json("GET", f"{_project(project_id)}/models"))

    def model(self, model_id: int) -> dict:
        return self._json("GET", f"/models/{_segment(model_id)}")

    def update_model(
        self, model_id: int, *, name: str | None = None, description: str | None = None
    ) -> dict:
        """Rename or describe a model; an argument left out stays as it is."""
        body = {"name": name, "description": description}
        return self._json("PATCH", f"/models/{_segment(model_id)}", json=body)

    def model_aliases(self, project_id: str) -> list[dict]:
        """The project's model names, such as ``production``, and the model each points at."""
        return self._json("GET", f"{_project(project_id)}/model-aliases")

    def set_model_alias(self, project_id: str, name: str, model_id: int) -> dict:
        """Point ``name`` at a model; the one it left is kept as ``previous_model_id``."""
        path = f"{_project(project_id)}/model-aliases/{_segment(name)}"
        return self._json("PUT", path, json={"model_id": model_id})

    def revert_model_alias(self, project_id: str, name: str) -> dict:
        """Point ``name`` back at the model it pointed at before."""
        return self._json("POST", f"{_project(project_id)}/model-aliases/{_segment(name)}/revert")

    def delete_model_alias(self, project_id: str, name: str) -> None:
        self._request("DELETE", f"{_project(project_id)}/model-aliases/{_segment(name)}")

    def leaderboard(self, model_id: int) -> pd.DataFrame:
        """The models AutoML tried for this model, best first."""
        return pd.DataFrame(self.model(model_id).get("leaderboard") or [])

    def predict(
        self,
        project_id: str,
        model_id: int | str,
        df: pd.DataFrame,
        *,
        include_columns: list[str] | None = None,
        timeout: float | None = None,
    ) -> pd.DataFrame:
        """Predict the rows of ``df`` with the model on the server and return them, in order,
        with a ``predict`` column. ``model_id`` may be a name such as
        ``"production"``. ``df`` is uploaded as a temporary ``predict`` dataset that
        is removed afterwards; the result dataset stays in the project. ``include_columns``
        names the input columns to copy to the result. After ``timeout`` seconds the job is
        cancelled and ``TimeoutError`` raised."""
        uploaded = self.upload(project_id, df, f"sdk_predict_{secrets.token_hex(4)}", "predict")
        job = None
        try:
            job = Job(
                self,
                self._json(
                    "POST",
                    f"{_project(project_id)}/jobs/batch-predict",
                    json={
                        "model_alias" if isinstance(model_id, str) else "model_id": model_id,
                        "dataset_id": uploaded["id"],
                        "include_columns": include_columns,
                    },
                ),
            )
            job.wait(timeout=timeout)
            dataset_id = (job.result or {}).get("dataset_id")
            if not isinstance(dataset_id, int):
                raise FioneError(200, "http", "unexpected response: the job has no result dataset")
            result = self.read(project_id, dataset_id)
        except BaseException:
            # Do not let a failed clean-up hide why the prediction failed.
            with contextlib.suppress(FioneError, httpx.HTTPError):
                if job is not None and job.status not in TERMINAL:
                    job.cancel()
            with contextlib.suppress(FioneError, httpx.HTTPError):
                self.delete_dataset(project_id, uploaded["id"])
            raise
        self.delete_dataset(project_id, uploaded["id"])
        return result

    def modules(self) -> list[dict]:
        """The modules the server can run: built-in operations such as ``sort`` and ``filter``
        and the ones an administrator uploaded, each with its parameter schema."""
        return self._json("GET", "/modules")

    def run_module(
        self,
        project_id: str,
        module_id: str,
        dataset_id: int,
        params: dict | None = None,
        *,
        name: str | None = None,
    ) -> Job:
        """Queue a module over a dataset. It runs on the server, not in this process. When
        the job is done, ``job.result["dataset_id"]`` is the dataset it made."""
        body: dict[str, Any] = {
            "module_id": module_id,
            "dataset_id": dataset_id,
            "params": params or {},
        }
        if name is not None:
            body["name"] = name
        return Job(self, self._json("POST", f"{_project(project_id)}/jobs/module", json=body))
