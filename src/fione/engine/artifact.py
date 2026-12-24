"""The model artifact: ``model.joblib`` plus a signed ``manifest.json`` under one storage prefix.

A model file is a pickle, and unpickling untrusted bytes runs arbitrary code. The trust
boundary is therefore the manifest: it carries the sha256 of every file and an HMAC-SHA256,
keyed by the server secret, over the rest of the manifest (so over those hashes too).
``load_model`` checks the HMAC, then the hash, and only then unpickles; every failure raises
``UntrustedArtifactError`` before ``joblib.load`` is reached.

The HMAC covers the canonical JSON (sorted keys, no whitespace, UTF-8) of the manifest
without its ``hmac`` field. ``Manifest.from_json`` rejects unknown fields, so no field can be
added to a signed manifest without being covered. ``vouched`` is written only when true, so a
manifest without it has no such field.
"""

import hashlib
import hmac
import io
import json
import logging
import os
import re
import tempfile
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any

import joblib

from fione.engine.model import TrainedModel
from fione.storage.base import Storage
from fione.version import __version__

log = logging.getLogger(__name__)

FORMAT_VERSION = 1
MODEL_FILE = "model.joblib"
MANIFEST_FILE = "manifest.json"

_CHUNK = 1 << 20
_DTYPES = {"int": int, "float": float, "bool": bool, "str": str}
_UNSUPPORTED = "unsupported artifact format"
_MIN_SECRET_BYTES = 32
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


class UntrustedArtifactError(Exception):
    """The artifact is missing, corrupt, tampered with or signed with another secret."""


@dataclass
class Manifest:
    format_version: int
    fione_version: str
    image_tag: str
    files: dict[str, str]  # file name -> sha256 hex
    hmac: str  # hex
    task: str
    classes: list | None  # JSON-native labels; None for regression
    classes_dtype: str | None  # "int", "float", "bool" or "str"; None for regression
    columns: list[str]
    target: str
    created_at: str  # UTC, ISO 8601
    # This install exported the model as one it trusts (see models.transfer): signed with the
    # rest, so a file that lacks it, or whose copy of it was edited, is never taken as trusted.
    vouched: bool = False

    def to_json(self) -> str:
        return json.dumps(_written(asdict(self)), sort_keys=True, indent=2)

    @classmethod
    def from_json(cls, text: str | bytes) -> "Manifest":
        """Parse and schema-check a manifest; raise ``UntrustedArtifactError`` if it is not one."""
        try:
            raw = json.loads(text)
        except (ValueError, RecursionError) as e:  # bad JSON or UTF-8, absurd nesting
            raise UntrustedArtifactError("manifest is not valid JSON") from e
        if not isinstance(raw, dict):
            raise UntrustedArtifactError("manifest is not a JSON object")
        version = raw.get("format_version")
        if isinstance(version, int) and not isinstance(version, bool) and version != FORMAT_VERSION:
            raise UntrustedArtifactError(_UNSUPPORTED)
        _check_schema(raw)
        return cls(**raw)


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _check_schema(raw: dict) -> None:
    classes, dtype = raw.get("classes"), raw.get("classes_dtype")
    files = raw.get("files")
    version = raw.get("format_version")
    valid = (
        set(raw) | {"vouched"} == {f.name for f in Manifest.__dataclass_fields__.values()}
        and raw.get("vouched", True) is True
        and isinstance(version, int)
        and not isinstance(version, bool)
        and all(isinstance(raw[k], str) for k in ("fione_version", "image_tag", "task", "target"))
        and isinstance(raw["created_at"], str)
        and isinstance(raw["hmac"], str)
        and _SHA256_HEX.fullmatch(raw["hmac"])
        and isinstance(files, dict)
        and all(isinstance(k, str) and k for k in files)
        and all(isinstance(v, str) and _SHA256_HEX.fullmatch(v) for v in files.values())
        and _is_str_list(raw["columns"])
        and (
            (classes is None and dtype is None)
            or (isinstance(classes, list) and dtype in _DTYPES and _classes_match(classes, dtype))
        )
    )
    if not valid or not _encodable(raw):
        raise UntrustedArtifactError("manifest does not match the expected schema")


def _encodable(raw: dict) -> bool:
    """False if the manifest holds text (a lone surrogate) that cannot be signed as UTF-8."""
    try:
        json.dumps(raw, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _classes_match(classes: list, dtype: str) -> bool:
    kind = _DTYPES[dtype]
    if kind is float:  # JSON has no separate int type for whole floats
        return all(isinstance(c, int | float) and not isinstance(c, bool) for c in classes)
    return all(type(c) is kind for c in classes)


def _classes_to_json(classes: list | None) -> tuple[list | None, str | None]:
    if classes is None:
        return None, None
    plain = [c.item() if hasattr(c, "item") else c for c in classes]
    for name, kind in _DTYPES.items():
        if name != "str" and all(type(c) is kind for c in plain):
            return plain, name
    if all(isinstance(c, int | float) and not isinstance(c, bool) for c in plain):
        return [float(c) for c in plain], "float"
    return [str(c) for c in plain], "str"


def _written(raw: dict) -> dict:
    """The fields of a manifest as its JSON has them: ``vouched`` only when true."""
    return {k: v for k, v in raw.items() if k != "vouched" or v is not False}


def _sign(raw: dict, secret: bytes) -> str:
    if not isinstance(secret, bytes | bytearray) or len(secret) < _MIN_SECRET_BYTES:
        raise ValueError(f"secret must be at least {_MIN_SECRET_BYTES} bytes")
    body = {k: v for k, v in _written(raw).items() if k != "hmac"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hmac.new(secret, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_manifest_hmac(manifest: Manifest, secret: bytes) -> bool:
    return hmac.compare_digest(_sign(asdict(manifest), secret), manifest.hmac)


def set_vouched(text: bytes, secret: bytes, vouched: bool) -> bytes:
    """The manifest ``text`` signed with ``vouched`` as given, for an export of a model that the
    database trusts (or does not). A manifest that this install did not sign stays as it is:
    signing it would vouch for it."""
    try:
        manifest = Manifest.from_json(text)
    except UntrustedArtifactError:
        return text
    if not verify_manifest_hmac(manifest, secret):
        return text
    return resign_manifest(replace(manifest, vouched=vouched), secret).to_json().encode("utf-8")


def _sha256_of(fileobj) -> str:
    digest = hashlib.sha256()
    while chunk := fileobj.read(_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def save_model(
    model: TrainedModel, storage: Storage, prefix: str, secret: bytes, *, image_tag: str
) -> Manifest:
    """Write ``model.joblib`` and then the signed ``manifest.json`` under ``prefix``.

    The model is dumped with zlib level 1: on an Adult model (2.7 MB raw) that is 2.5x smaller
    for about 10 ms more to dump and load; higher levels gain little more (level 6: 2.9x, 70 ms).
    On any failure the objects written so far are deleted and the error is re-raised.
    """
    if not prefix.endswith("/"):
        raise ValueError(f"prefix must end with '/': {prefix!r}")
    classes, dtype = _classes_to_json(model.classes_)
    fd, tmp_path = tempfile.mkstemp(prefix="fione-model-", suffix=".joblib")
    written: list[str] = []
    try:
        with os.fdopen(fd, "wb") as out:
            joblib.dump(model, out, compress=1)
        with open(tmp_path, "rb") as f:
            digest = _sha256_of(f)
        manifest = Manifest(
            format_version=FORMAT_VERSION,
            fione_version=__version__,
            image_tag=image_tag,
            files={MODEL_FILE: digest},
            hmac="",
            task=model.task,
            classes=classes,
            classes_dtype=dtype,
            columns=list(model.columns),
            target=model.target,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        manifest.hmac = _sign(asdict(manifest), secret)
        written.append(prefix + MODEL_FILE)
        with open(tmp_path, "rb") as f:
            storage.put(prefix + MODEL_FILE, f)
        written.append(prefix + MANIFEST_FILE)
        storage.put(prefix + MANIFEST_FILE, manifest.to_json().encode("utf-8"))
        return manifest
    except BaseException:
        for key in written:
            storage.delete(key)
        raise
    finally:
        os.unlink(tmp_path)


def read_manifest(storage: Storage, prefix: str) -> Manifest:
    """Parse the manifest under ``prefix``. This verifies nothing: see ``load_model``."""
    try:
        text = storage.get(prefix + MANIFEST_FILE)
    except KeyError as e:
        raise UntrustedArtifactError("manifest is missing") from e
    return Manifest.from_json(text)


def _read_verified(storage: Storage, prefix: str, manifest: Manifest, names: list[str]) -> dict:
    """Read each named file once and check it against the manifest; return the bytes by name."""
    contents = {}
    for name in names:
        expected = manifest.files.get(name)
        if expected is None:
            raise UntrustedArtifactError(f"{name} is not part of the artifact")
        try:
            data = storage.get(prefix + name)
        except (KeyError, ValueError) as e:
            raise UntrustedArtifactError(f"{name} is missing") from e
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected):
            raise UntrustedArtifactError(f"{name} does not match its recorded hash")
        contents[name] = data
    return contents


class IncompatibleModelError(ValueError):
    """The model's files are intact, but this code cannot load them: a model is a pickle of the
    code of the version that trained it, Fione's and its libraries'."""


def _unpickle(data: bytes) -> TrainedModel:
    # The bytes that were hashed are the bytes that are loaded, so the file cannot change
    # between the check and the use.
    try:
        return joblib.load(io.BytesIO(data))
    except MemoryError:
        raise
    except Exception as e:  # a pickle of other code fails in many ways
        log.warning("a model could not be unpickled", exc_info=True)
        raise IncompatibleModelError(
            "this model was made by another version of Fione and cannot be loaded; train it again"
        ) from e


def resign_manifest(manifest: Manifest, secret: bytes) -> Manifest:
    """``manifest`` with a fresh HMAC under ``secret``; every other field is kept."""
    return replace(manifest, hmac=_sign(asdict(manifest), secret))


def verify_artifact(
    storage: Storage, prefix: str, secret: bytes, *, require_hmac: bool = True
) -> Manifest:
    """Check an artifact without unpickling anything; ``UntrustedArtifactError`` if it fails.

    The manifest must parse, its HMAC must match ``secret`` (unless ``require_hmac`` is
    false), and every file it lists must exist and match its sha256, which is computed by
    streaming. Returns the manifest.
    """
    manifest = read_manifest(storage, prefix)
    if require_hmac and not verify_manifest_hmac(manifest, secret):
        raise UntrustedArtifactError("manifest signature does not match")
    if MODEL_FILE not in manifest.files:
        raise UntrustedArtifactError(f"{MODEL_FILE} is not part of the artifact")
    for name, expected in manifest.files.items():
        try:
            with storage.open_read(prefix + name) as f:
                actual = _sha256_of(f)
        except (KeyError, ValueError) as e:
            raise UntrustedArtifactError(f"{name} is missing") from e
        if not hmac.compare_digest(actual, expected):
            raise UntrustedArtifactError(f"{name} does not match its recorded hash")
    return manifest


def load_model(storage: Storage, prefix: str, secret: bytes) -> TrainedModel:
    """Load a model after verifying the manifest's HMAC and the model file's sha256.

    Nothing is unpickled unless both checks pass; otherwise ``UntrustedArtifactError``.
    """
    manifest = read_manifest(storage, prefix)
    if not verify_manifest_hmac(manifest, secret):
        raise UntrustedArtifactError("manifest signature does not match")
    data = _read_verified(storage, prefix, manifest, [MODEL_FILE])[MODEL_FILE]
    return _unpickle(data)


def load_model_unverified_hash_only(storage: Storage, prefix: str) -> TrainedModel:
    """Load a model after checking only the sha256 of every file the manifest lists.

    For the serving image, which has no secret and so cannot check the HMAC. This guards
    against corruption and accidental mix-ups, not against an attacker: whoever can write
    the artifact can write a matching manifest, and unpickling it runs their code. The
    operator is trusted to deploy only artifacts they trained themselves (integrity, not
    authenticity). Use ``load_model`` wherever the secret is available.
    """
    manifest = read_manifest(storage, prefix)
    data = _read_verified(storage, prefix, manifest, sorted({MODEL_FILE, *manifest.files}))
    return _unpickle(data[MODEL_FILE])
