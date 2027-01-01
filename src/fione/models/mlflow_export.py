"""A model as a zip holding an MLflow model directory (the ``python_function`` flavour).

The directory brings the code that predicts (``code/``), the model files as stored (``data/``)
and the library versions of this server, so what loads it needs neither this server nor the
``fione`` package installed. Writing it needs no MLflow library. ``fione.pyfunc`` loads it.
"""

import hashlib
import hmac
import json
import os
import platform
import re
import tempfile
import zipfile
from collections.abc import Iterator
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import fione
from fione.engine.artifact import (
    MANIFEST_FILE,
    MODEL_FILE,
    Manifest,
    UntrustedArtifactError,
    verify_manifest_hmac,
)
from fione.models.service import ModelNotFound, ModelRecord
from fione.storage.base import Storage

# The libraries loading and predicting import (a test compares them with what is imported),
# pinned to this server's versions, as the pickled model needs.
LIBRARIES = (
    "catboost",
    "joblib",
    "lightgbm",
    "numpy",
    "optuna",
    "pandas",
    "pyarrow",
    "scikit-learn",
    "scipy",
    "threadpoolctl",
    "xgboost",
)
# What of the package loading and predicting import.
CODE = ("__init__.py", "version.py", "pyfunc.py", "data", "engine", "predict")
MLFLOW = "mlflow>=3,<4"  # what serves the directory
MAX_SLUG = 80
CHUNK = 1 << 20


class NotExportable(ValueError):
    """The model would not predict from the directory; the message says why."""


def check_exportable(record: ModelRecord) -> None:
    """``NotExportable`` for a model trained with a text embedding backend: predicting then
    needs that backend's libraries and language model, which the directory does not hold."""
    if record.config.get("embedding_backend"):
        raise NotExportable(
            "a model trained with a text embedding backend cannot be exported for MLflow: "
            "predicting needs the language model, which the export does not hold"
        )


def folder_name(record: ModelRecord) -> str:
    """The zip's one top directory, and its name without ``.zip``."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", record.name)[:MAX_SLUG].strip("-")
    return f"{slug or 'model'}-{record.id}"


def _version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        if name != "xgboost":
            raise
        return version("xgboost-cpu")  # the CPU-only build, which Linux installs


def _texts() -> dict[str, str]:
    """The files that describe the directory, by path. JSON is valid YAML."""
    python = platform.python_version()
    requirements = [f"{name}=={_version(name)}" for name in LIBRARIES] + [MLFLOW]
    mlmodel = {
        "flavors": {
            "python_function": {
                "loader_module": "fione.pyfunc",
                "data": "data",
                "code": "code",
                "env": {"conda": "conda.yaml", "virtualenv": "python_env.yaml"},
                "python_version": python,
            }
        }
    }
    conda = {
        "name": "model",
        "channels": ["conda-forge"],
        "dependencies": [f"python={python}", "pip", {"pip": requirements}],
    }
    python_env = {
        "python": python,
        "build_dependencies": ["pip"],
        "dependencies": ["-r requirements.txt"],
    }
    return {
        "MLmodel": json.dumps(mlmodel, indent=2) + "\n",
        "conda.yaml": json.dumps(conda, indent=2) + "\n",
        "python_env.yaml": json.dumps(python_env, indent=2) + "\n",
        "requirements.txt": "\n".join(requirements) + "\n",
        # the licence the code in code/ is under; a copy in the package, so that it is there
        # however the server is installed
        "code/LICENSE": (Path(fione.__file__).parent / "LICENSE").read_text(encoding="utf-8"),
    }


def _code() -> Iterator[tuple[str, Path]]:
    root = Path(fione.__file__).parent
    for entry in CODE:
        path = root / entry
        for file in sorted(path.rglob("*.py")) if path.is_dir() else [path]:
            yield f"code/fione/{file.relative_to(root).as_posix()}", file


def _open(storage: Storage, record: ModelRecord, name: str):
    try:
        return storage.open_read(record.storage_prefix + name)
    except KeyError as e:
        raise ModelNotFound(f"model {record.id}: {name} is missing from storage") from e


def _write(storage: Storage, record: ModelRecord, secret: bytes, out) -> None:
    top = folder_name(record)

    def info(name: str, compress_type: int = zipfile.ZIP_DEFLATED) -> zipfile.ZipInfo:
        member = zipfile.ZipInfo(f"{top}/{name}", date_time=(1980, 1, 1, 0, 0, 0))
        member.compress_type = compress_type
        member.external_attr = 0o644 << 16
        return member

    with zipfile.ZipFile(out, "w") as zf:
        for name, text in _texts().items():
            zf.writestr(info(name), text)
        for name, file in _code():
            zf.writestr(info(name), file.read_bytes())
        # Whoever loads the directory cannot check the signature, so it is checked here, on the
        # very bytes that go into the zip.
        with _open(storage, record, MANIFEST_FILE) as source:
            text = source.read()
        manifest = Manifest.from_json(text)
        if not verify_manifest_hmac(manifest, secret):
            raise UntrustedArtifactError("manifest signature does not match")
        zf.writestr(info(f"data/{MANIFEST_FILE}"), text)
        digest = hashlib.sha256()
        member = info(f"data/{MODEL_FILE}", zipfile.ZIP_STORED)
        with _open(storage, record, MODEL_FILE) as source:
            with zf.open(member, "w", force_zip64=True) as dest:
                while chunk := source.read(CHUNK):
                    digest.update(chunk)
                    dest.write(chunk)
        if not hmac.compare_digest(digest.hexdigest(), manifest.files.get(MODEL_FILE, "")):
            raise UntrustedArtifactError(f"{MODEL_FILE} does not match its recorded hash")


def export_mlflow(
    storage: Storage, record: ModelRecord, secret: bytes, *, tmp_dir: Path | None = None
) -> Iterator[bytes]:
    """The zip in 1 MiB chunks, built in a temp file when the first chunk is asked for and
    removed when the generator ends. ``ModelNotFound`` if a model file is missing,
    ``UntrustedArtifactError`` if the files fail verification."""
    fd, path = tempfile.mkstemp(prefix="fione-export-", suffix=".zip", dir=tmp_dir)
    try:
        with os.fdopen(fd, "wb") as out:
            _write(storage, record, secret, out)
        with open(path, "rb") as f:
            while chunk := f.read(CHUNK):
                yield chunk
    finally:
        os.unlink(path)
