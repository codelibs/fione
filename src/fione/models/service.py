"""Trained-model records (the ``models`` table), their artifacts in storage, and training jobs."""

import json
import logging
import sqlite3
import time
from dataclasses import dataclass

from fione import db
from fione.assistant import store as assistant_store
from fione.auth.roles import User, can_access_project
from fione.engine import metrics
from fione.engine.artifact import load_model
from fione.engine.config import ConfigError, TrainConfig
from fione.engine.events import jsonable
from fione.engine.model import TrainedModel
from fione.engine.prep import infer_task, validate_target
from fione.jobs import store
from fione.jobs.store import Job
from fione.predict import batch
from fione.projects import service as projects
from fione.projects.ingest import read_dataset
from fione.projects.service import Dataset, DatasetNotFound, DatasetType
from fione.storage import Storage

log = logging.getLogger(__name__)

ENSEMBLE = "Ensemble"
MAX_DIAGNOSTICS_BYTES = 256 * 1024  # of UTF-8 JSON; typical diagnostics take 13-42 KB


class ModelNotFound(KeyError):
    pass


@dataclass(frozen=True)
class ModelRecord:
    id: int
    project_id: str
    dataset_id: int | None
    job_id: int | None
    name: str
    task: str
    target: str
    best_model: str
    stop_reason: str
    storage_prefix: str
    trusted: int
    config: dict
    leaderboard: list[dict]  # best first; NaN as None
    trials: list[dict]
    metrics: dict
    importance: dict[str, float]
    created_at: float
    diagnostics: dict | None = None  # fione.engine.diagnostics; None when they could not be stored
    description: str = ""
    aliases: tuple[str, ...] = ()  # the names pointing here (fione.models.aliases), sorted
    parent_model_id: int | None = None  # the model whose settings this one was trained with
    dataset_digest: str | None = None  # of the training data, kept when the dataset is deleted
    extra_dataset_ids: tuple[int, ...] = ()  # other datasets it learned from


# the names pointing at the model of the row; they hold no spaces
_ALIASES = "(SELECT group_concat(name, ' ') FROM model_aliases WHERE model_id = models.id)"
_ALL = f"SELECT *, {_ALIASES} AS alias_names FROM models"
MAX_NAME_CHARS = 100
MAX_DESCRIPTION_CHARS = 2000


def _names(value: str | None) -> tuple[str, ...]:
    return tuple(sorted((value or "").split()))


def _record(row: sqlite3.Row) -> ModelRecord:
    diagnostics = row["diagnostics_json"]
    return ModelRecord(
        id=row["id"],
        project_id=row["project_id"],
        dataset_id=row["dataset_id"],
        job_id=row["job_id"],
        name=row["name"],
        task=row["task"],
        target=row["target"],
        best_model=row["best_model"],
        stop_reason=row["stop_reason"],
        storage_prefix=row["storage_prefix"],
        trusted=row["trusted"],
        config=json.loads(row["config_json"]),
        leaderboard=json.loads(row["leaderboard_json"]),
        trials=json.loads(row["trials_json"]),
        metrics=json.loads(row["metrics_json"]),
        importance=json.loads(row["importance_json"]),
        created_at=row["created_at"],
        diagnostics=None if diagnostics is None else json.loads(diagnostics),
        description=row["description"],
        aliases=_names(row["alias_names"]),
        parent_model_id=row["parent_model_id"],
        dataset_digest=row["dataset_digest"],
        extra_dataset_ids=tuple(json.loads(row["extra_dataset_ids_json"] or "[]")),
    )


def _dumps(value) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False, allow_nan=False)


def _diagnostics_json(diagnostics) -> str | None:
    """``diagnostics`` as strict JSON, or None when it cannot be stored (a warning is logged):
    diagnostics are a by-product, and must never stop a trained model from being recorded."""
    if diagnostics is None:
        return None
    try:
        if not isinstance(diagnostics, dict):
            raise TypeError(f"an object is expected, not {type(diagnostics).__name__}")
        text = json.dumps(diagnostics, ensure_ascii=False, allow_nan=False)
        size = len(text.encode("utf-8"))  # a lone surrogate fails here, not in sqlite
    except (TypeError, ValueError, RecursionError) as e:
        log.warning("the model's diagnostics are not stored: %s: %s", type(e).__name__, e)
        return None
    if size > MAX_DIAGNOSTICS_BYTES:
        log.warning("the model's diagnostics are not stored: %d bytes of JSON", size)
        return None
    return text


def best_model_name(leaderboard: list[dict]) -> str:
    """The leaderboard's leader: ``Ensemble`` when several members carry weight, else the one
    member that does (the model's predictions are the weighted blend of its members).

    ``leaderboard`` is best first, as ``AutoML`` returns it. A dropped or zero-weight family
    is never the answer, even when its score would rank it above the blend.
    """
    members = [r["model"] for r in leaderboard if r["model"] != ENSEMBLE and (r["weight"] or 0) > 0]
    return members[0] if len(members) == 1 else ENSEMBLE


def add_model(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    dataset_id: int | None,
    job_id: int | None,
    name: str,
    model: TrainedModel,
    storage_prefix: str,
    trusted: bool = True,
    parent_model_id: int | None = None,
    extra_dataset_ids: list[int] | None = None,
) -> ModelRecord:
    """Record a model whose artifact is already saved under ``storage_prefix``."""
    leaderboard = jsonable(model.leaderboard.to_dict("records"))
    return insert_model(
        conn,
        project_id=project_id,
        dataset_id=dataset_id,
        job_id=job_id,
        name=name,
        task=model.task,
        target=model.target,
        best_model=best_model_name(leaderboard),
        stop_reason=model.stop_reason,
        storage_prefix=storage_prefix,
        trusted=trusted,
        config=model.config.to_dict(),
        leaderboard=leaderboard,
        trials=model.trials.to_dict("records"),
        metrics=model.metrics,
        importance=model.feature_importance.to_dict(),
        diagnostics=model.diagnostics,
        parent_model_id=parent_model_id,
        extra_dataset_ids=extra_dataset_ids,
    )


def insert_model(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    dataset_id: int | None,
    job_id: int | None,
    name: str,
    task: str,
    target: str,
    best_model: str,
    stop_reason: str,
    storage_prefix: str,
    trusted: bool,
    config: dict,
    leaderboard: list[dict],
    trials: list[dict],
    metrics: dict,
    importance: dict,
    diagnostics: dict | None = None,
    parent_model_id: int | None = None,
    extra_dataset_ids: list[int] | None = None,
) -> ModelRecord:
    """Insert a ``models`` row from already-validated fields; ``diagnostics`` that cannot be
    stored as JSON (or exceed ``MAX_DIAGNOSTICS_BYTES``) become NULL."""
    cur = conn.execute(
        "INSERT INTO models (project_id, dataset_id, job_id, name, task, target, best_model,"
        " stop_reason, storage_prefix, trusted, config_json, leaderboard_json, trials_json,"
        " metrics_json, importance_json, created_at, diagnostics_json, extra_dataset_ids_json,"
        " parent_model_id, dataset_digest)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
        " (SELECT id FROM models WHERE id = ?),"  # a parent deleted meanwhile is none
        " (SELECT digest FROM datasets WHERE id = ?))",
        (
            project_id,
            dataset_id,
            job_id,
            name,
            task,
            target,
            best_model,
            stop_reason,
            storage_prefix,
            int(trusted),
            _dumps(config),
            _dumps(leaderboard),
            _dumps(trials),
            _dumps(metrics),
            _dumps(importance),
            time.time(),
            _diagnostics_json(diagnostics),
            _dumps(extra_dataset_ids) if extra_dataset_ids else None,
            parent_model_id,
            dataset_id,
        ),
    )
    return get_model(conn, cur.lastrowid)


def get_model(conn: sqlite3.Connection, model_id: int) -> ModelRecord:
    row = conn.execute(f"{_ALL} WHERE id = ?", (model_id,)).fetchone()
    if row is None:
        raise ModelNotFound(model_id)
    return _record(row)


def list_models(conn: sqlite3.Connection, project_id: str) -> list[ModelRecord]:
    """The project's models, newest first."""
    rows = conn.execute(
        f"{_ALL} WHERE project_id = ? ORDER BY created_at DESC, id DESC",
        (project_id,),
    ).fetchall()
    return [_record(r) for r in rows]


def list_models_brief(conn: sqlite3.Connection, project_id: str) -> list[ModelRecord]:
    """The project's models, newest first, for lists: ``config``, ``leaderboard``, ``trials``
    and ``importance`` (the large fields) are left empty, and ``diagnostics`` is None."""
    rows = conn.execute(
        "SELECT id, project_id, dataset_id, job_id, name, task, target, best_model, stop_reason,"
        " storage_prefix, trusted, metrics_json, created_at, description, parent_model_id,"
        f" {_ALIASES} AS alias_names"
        " FROM models WHERE project_id = ?"
        " ORDER BY created_at DESC, id DESC",
        (project_id,),
    ).fetchall()
    return [
        ModelRecord(
            id=r["id"],
            project_id=r["project_id"],
            dataset_id=r["dataset_id"],
            job_id=r["job_id"],
            name=r["name"],
            task=r["task"],
            target=r["target"],
            best_model=r["best_model"],
            stop_reason=r["stop_reason"],
            storage_prefix=r["storage_prefix"],
            trusted=r["trusted"],
            config={},
            leaderboard=[],
            trials=[],
            metrics=json.loads(r["metrics_json"]),
            importance={},
            created_at=r["created_at"],
            description=r["description"],
            aliases=_names(r["alias_names"]),
            parent_model_id=r["parent_model_id"],
        )
        for r in rows
    ]


def update_model(
    conn: sqlite3.Connection,
    user: User,
    model_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
) -> ModelRecord:
    """Rename or describe a model (None leaves it as it is); needs write access."""
    with db.immediate(conn):  # the field left out is written back as it is now
        record = get_model(conn, model_id)
        if not can_access_project(conn, user, record.project_id, "write"):
            raise PermissionError("write access to the project is required")
        name = record.name if name is None else name.strip()
        # a name it already has may be longer: an import allows one
        if name != record.name and not 1 <= len(name) <= MAX_NAME_CHARS:
            raise ValueError(f"the name must be 1-{MAX_NAME_CHARS} characters")
        description = record.description if description is None else description.strip()
        if len(description) > MAX_DESCRIPTION_CHARS:
            raise ValueError(f"the description may be at most {MAX_DESCRIPTION_CHARS} characters")
        conn.execute(
            "UPDATE models SET name = ?, description = ? WHERE id = ?",
            (name, description, model_id),
        )
    return get_model(conn, model_id)


def load_trained(storage: Storage, record: ModelRecord, secret: bytes) -> TrainedModel:
    """Load the model's artifact. Nothing is unpickled unless its signature and hash verify
    (``UntrustedArtifactError`` otherwise), whatever ``record.trusted`` says."""
    return load_model(storage, record.storage_prefix, secret)


def delete_model(conn: sqlite3.Connection, storage: Storage, model_id: int) -> None:
    """Delete the objects and the assistant's comments on the model, then the row, so a
    failure never leaves a row pointing at deleted data nor comments without their model (the
    retry finds the row and removes what is left). A concurrent ``list_models`` can therefore
    briefly show a row whose objects are going away."""
    record = get_model(conn, model_id)
    storage.delete_prefix(record.storage_prefix)
    assistant_store.delete_notes_of(conn, "model", model_id)
    conn.execute("DELETE FROM models WHERE id = ?", (model_id,))


def submit_training(
    conn: sqlite3.Connection,
    storage: Storage,
    user: User,
    project_id: str,
    dataset_id: int,
    config: TrainConfig | dict,
    *,
    name: str | None = None,
    extra_dataset_ids: list[int] | None = None,
    parent_model_id: int | None = None,
) -> Job:
    """Queue the ``automl`` job of ``prepare_training``."""
    payload = prepare_training(
        conn,
        storage,
        user,
        project_id,
        dataset_id,
        config,
        name=name,
        extra_dataset_ids=extra_dataset_ids,
        parent_model_id=parent_model_id,
    )
    return store.enqueue(conn, "automl", project_id, user.id, payload)


def queue_trainings(
    conn: sqlite3.Connection, user: User, project_id: str, payloads: list[dict]
) -> list[Job]:
    """Queue one ``automl`` job per payload of ``prepare_training``, all of them or none."""
    with db.immediate(conn):
        return [store.enqueue(conn, "automl", project_id, user.id, p) for p in payloads]


def prepare_training(
    conn: sqlite3.Connection,
    storage: Storage,
    user: User,
    project_id: str,
    dataset_id: int,
    config: TrainConfig | dict,
    *,
    name: str | None = None,
    extra_dataset_ids: list[int] | None = None,
    parent_model_id: int | None = None,
) -> dict:
    """The payload of an ``automl`` job, after checking everything the user can get wrong up
    front, the target column included: the whole column goes through the engine's own
    ``validate_target`` (``TargetError`` for gaps, a single value, too few rows...), and the
    metrics must apply to the resolved task (``ConfigError``).

    ``extra_dataset_ids``: train datasets of the project whose rows are only learned from, never
    validated (``AutoML.fit``'s ``extra``). Each must hold the target and every column the model
    reads."""
    projects.require_project(conn, project_id)
    if not can_access_project(conn, user, project_id, "write"):
        raise PermissionError("write access to the project is required")
    dataset = projects.get_dataset(conn, dataset_id)
    if dataset.project_id != project_id:
        raise DatasetNotFound(dataset_id)
    if dataset.type != DatasetType.TRAIN:
        raise ValueError("training needs a train dataset")
    config = config.validate() if isinstance(config, TrainConfig) else TrainConfig.from_dict(config)
    columns = {column for column, _ in dataset.schema}
    if config.target not in columns:
        raise ConfigError(f"target column '{config.target}' is not in the data")
    unknown = [c for c in config.ignored_columns if c not in columns]
    if unknown:
        raise ConfigError(f"unknown columns in ignored_columns: {unknown}")
    if config.cv_group_column is not None and config.cv_group_column not in columns:
        raise ConfigError(f"cv_group_column '{config.cv_group_column}' is not in the data")
    if config.base_column is not None and config.base_column not in columns:
        raise ConfigError(f"base_column '{config.base_column}' is not in the data")
    if config.weight_column is not None and config.weight_column not in columns:
        raise ConfigError(f"weight column '{config.weight_column}' is not in the data")
    unknown = [c for c in config.monotone_constraints if c not in columns]
    if unknown:
        raise ConfigError(f"unknown columns in monotone_constraints: {unknown}")
    dtypes = dict(dataset.schema)
    weight = config.weight_column
    if weight is not None and not dtypes[weight].startswith((*_NUMBER_TYPES, "bool")):
        raise ConfigError(f"weight column '{weight}' is not a column of numbers")
    text = [c for c in config.monotone_constraints if not dtypes[c].startswith(_NUMBER_TYPES)]
    if text:
        raise ConfigError(f"monotone_constraints name columns that are not numbers: {text}")
    if config.time_column is not None and config.time_column not in columns:
        raise ConfigError(f"time column '{config.time_column}' is not in the data")
    if config.event_column is not None and config.event_column not in columns:
        raise ConfigError(f"event column '{config.event_column}' is not in the data")
    check_target(storage, dataset, config.target, config.task, config.nfolds, config)
    extra_ids = _check_extra_datasets(conn, config, dataset, columns, extra_dataset_ids)
    payload = {"dataset_id": dataset_id, "config": config.to_dict(), "name": name}
    if extra_ids:
        payload["extra_dataset_ids"] = extra_ids
    if parent_model_id is not None:
        payload["parent_model_id"] = parent_model_id
    return payload


def submit_retrain(
    conn: sqlite3.Connection,
    storage: Storage,
    user: User,
    model_id: int,
    dataset_id: int,
    *,
    name: str | None = None,
) -> Job:
    """Queue a training on ``dataset_id`` with the settings ``model_id`` was trained with; the
    model it makes records that one as its parent.

    The settings are those of the request that trained the model while its job is kept; else
    (the job was deleted, or the model was imported) the ones the model records. Its extra
    training datasets are used too, those still there. Checked as any training is."""
    record = get_model(conn, model_id)
    config, extra_ids = record.config, list(record.extra_dataset_ids)
    if record.job_id is not None:
        try:
            payload = store.get_job(conn, record.job_id).payload
        except KeyError:
            payload = {}
        if "config" in payload:
            config, extra_ids = payload["config"], payload.get("extra_dataset_ids")
    if extra_ids:  # not the ones deleted since, nor the one now chosen to train on
        train = {
            d.id
            for d in projects.list_datasets(conn, record.project_id)
            if d.type == DatasetType.TRAIN
        }
        extra_ids = [i for i in extra_ids if i in train and i != dataset_id]
    return submit_training(
        conn,
        storage,
        user,
        record.project_id,
        dataset_id,
        config,
        name=name or record.name,
        extra_dataset_ids=extra_ids,
        parent_model_id=record.id,
    )


MAX_EXTRA_DATASETS = 10
# how the schema of a dataset names its columns of numbers
_NUMBER_TYPES = ("int", "uint", "float", "double", "halffloat", "decimal")


def _check_extra_datasets(
    conn: sqlite3.Connection,
    config: TrainConfig,
    dataset: Dataset,
    columns: set[str],
    ids: list[int] | None,
) -> list[int]:
    """The ids of the extra datasets, each once, after checking that they are train datasets of
    the project other than ``dataset`` that hold the target and the columns the model reads."""
    ids = list(dict.fromkeys(ids or []))
    if not ids:
        return []
    if len(ids) > MAX_EXTRA_DATASETS:
        raise ConfigError(f"at most {MAX_EXTRA_DATASETS} extra datasets can be used")
    if config.time_column is not None or config.event_column is not None:
        raise ConfigError("extra datasets cannot be used with a time column or an event column")
    if config.weight_column is not None:
        raise ConfigError("extra datasets cannot be used with a weight column")
    ignored = {config.target, *config.ignored_columns}
    needed = [name for name in columns if name not in ignored]
    for extra_id in ids:
        extra = projects.get_dataset(conn, extra_id)
        if extra.project_id != dataset.project_id:
            raise DatasetNotFound(extra_id)
        if extra.type != DatasetType.TRAIN or extra.id == dataset.id:
            raise ValueError("extra datasets must be other train datasets of the project")
        have = {column for column, _ in extra.schema}
        lacking = [name for name in [config.target, *needed] if name not in have]
        if lacking:
            raise ConfigError(
                f"extra dataset '{extra.name}' lacks columns of the data: {', '.join(lacking[:5])}"
            )
    return ids


def check_target(
    storage: Storage,
    dataset,
    target: str,
    task: str,
    nfolds: int = 5,
    config: TrainConfig | None = None,
) -> str:
    """The task training ``dataset`` on ``target`` would have (``auto`` resolved as the engine
    does); ``TargetError`` if the engine would refuse the whole target column, and
    ``DatasetNotFound`` if the dataset's data is gone from storage. With ``config``, also
    ``ConfigError`` if its metrics or decision do not fit the task and the target's values."""
    try:
        y = read_dataset(storage, dataset, [target])[target]
    except KeyError:  # storage: no such object
        raise DatasetNotFound(dataset.id) from None
    resolved = infer_task(y) if task == "auto" else task
    if config is not None and config.base_column is not None:
        resolved = "regression"  # (as AutoML.fit reads the difference, however few its values)
    encoded, classes, _ = validate_target(y, resolved, nfolds)
    if config is not None:
        if config.quantile is not None and resolved != "regression":
            raise ConfigError("quantile needs a regression, but the target is a classification")
        survival = config.event_column is not None
        if survival and resolved != "regression":
            raise ConfigError("event_column needs a regression, but the target is a classification")
        chosen = {}
        for field in ("stopping_metric", "sort_metric"):  # as AutoML.fit resolves them
            chosen[field] = metrics.resolve(
                getattr(config, field), resolved, field, config.quantile, survival
            )
            metrics.check(chosen[field], encoded, len(classes), field)
        if config.decision == "tuned" and resolved == "classification":
            metrics.check_tuned(chosen["sort_metric"], len(classes))
        if config.decision == "cost" and resolved == "classification":
            metrics.check_cost(len(classes))
    return resolved


def submit_batch_predict(
    conn: sqlite3.Connection,
    user: User,
    project_id: str,
    model_id: int,
    dataset_id: int,
    include_columns: list[str] | None = None,
    name: str | None = None,
    include_contributions: bool = False,
) -> Job:
    """Queue a ``batch_predict`` job: ``dataset_id`` (of any type) through ``model_id``, with
    each row's contributions when ``include_contributions`` (``PredictInputError`` over
    ``MAX_CONTRIBUTION_ROWS`` rows)."""
    projects.require_project(conn, project_id)
    if not can_access_project(conn, user, project_id, "write"):
        raise PermissionError("write access to the project is required")
    if get_model(conn, model_id).project_id != project_id:
        raise ModelNotFound(model_id)
    dataset = projects.get_dataset(conn, dataset_id)
    if dataset.project_id != project_id:
        raise DatasetNotFound(dataset_id)
    batch.check_include_columns([column for column, _ in dataset.schema], include_columns)
    if include_contributions:
        batch.check_contribution_rows(dataset.n_rows)
    payload = {
        "model_id": model_id,
        "dataset_id": dataset_id,
        "include_columns": include_columns,
        "name": name,
        "include_contributions": include_contributions,
    }
    return store.enqueue(conn, "batch_predict", project_id, user.id, payload)
