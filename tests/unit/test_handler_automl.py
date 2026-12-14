import io
import os
import signal
import sqlite3
import subprocess
import sys
import time
import zipfile

import numpy as np
import pandas as pd
import pytest
from sklearn.datasets import load_iris

from fione import db
from fione.auth import service as auth
from fione.auth.roles import Role
from fione.config import Settings, load_secret
from fione.engine import search
from fione.engine.config import TrainConfig
from fione.engine.families import XGBoost
from fione.jobs import automl_handler, store, worker
from fione.jobs.runner import JobRunner
from fione.jobs.store import JobStatus
from fione.models import service as models
from fione.models.bundle import make_serving_bundle
from fione.projects import service as projects
from fione.projects.ingest import ingest_csv
from fione.projects.service import DatasetType
from fione.storage import LocalStorage, open_storage
from fione_serving import loader

TERMINAL = {JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELLED}
CONFIG = {"target": "species", "max_runtime_secs": 20, "max_models": 4, "nfolds": 3}


def iris_frame():
    df = load_iris(as_frame=True).frame
    df["species"] = df.pop("target").map({0: "setosa", 1: "versicolor", 2: "virginica"})
    return df


def wait_for(predicate, timeout=90.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(interval)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # The built-in handlers must be there without any extra handler modules.
    monkeypatch.delenv("FIONE_JOB_HANDLER_MODULES", raising=False)
    return Settings(data_dir=tmp_path / "data")


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "fione.db"


@pytest.fixture
def conn(db_path):
    c = db.connect(db_path)
    db.migrate(c)
    yield c
    c.close()


@pytest.fixture
def storage(settings):
    return open_storage(settings)


@pytest.fixture
def owner(conn):
    return auth.create_user(conn, "owner", "pw-owner-1", Role.EDITOR)


@pytest.fixture
def project(conn, owner):
    return projects.create_project(conn, owner, "iris")


def add_dataset(conn, storage, project, df, name="iris"):
    data = df.to_csv(index=False).encode()
    return ingest_csv(storage, conn, project.id, name, DatasetType.TRAIN, io.BytesIO(data))


@pytest.fixture
def dataset(conn, storage, project):
    return add_dataset(conn, storage, project, iris_frame())


@pytest.fixture
def runner(settings, db_path):
    made = JobRunner(settings, db_path, poll_secs=0.05)
    made.start()
    yield made
    made.shutdown(kill_running=True)


def wait_done(conn, job_id):
    return wait_for(lambda: (j := store.get_job(conn, job_id)).status in TERMINAL and j)


def event_types(conn, job_id):
    return [e.type for _, e in store.events_since(conn, job_id)]


def model_count(conn):
    return conn.execute("SELECT COUNT(*) FROM models").fetchone()[0]


# --- through the runner and a worker subprocess ---------------------------------


def test_a_training_job_runs_end_to_end(conn, runner, owner, project, dataset, storage, settings):
    job = models.submit_training(conn, storage, owner, project.id, dataset.id, CONFIG)
    done = wait_done(conn, job.id)
    assert done.status is JobStatus.DONE, done.message

    assert set(done.result) == {
        "model_id",
        "stop_reason",
        "best_model",
        "metrics",
        "elapsed",
        "explain_job_id",
    }
    assert done.result["explain_job_id"] is None  # off in the tests (conftest)
    record = models.get_model(conn, done.result["model_id"])
    assert (record.project_id, record.dataset_id, record.job_id) == (project.id, dataset.id, job.id)
    assert record.name.startswith("species model ")
    assert record.storage_prefix.startswith(f"projects/{project.id}/models/")
    assert storage.list(record.storage_prefix)
    assert done.result["stop_reason"] == record.stop_reason
    assert done.result["best_model"] == record.best_model
    assert done.result["metrics"] == record.metrics and done.result["elapsed"] > 0
    assert record.task == "classification" and record.target == "species"
    assert any(row["model"] == "Ensemble" for row in record.leaderboard)
    assert sum(record.importance.values()) == pytest.approx(1.0)
    assert record.trials and record.config["max_models"] == 4

    trained = models.load_trained(storage, record, load_secret(settings))
    frame = iris_frame()
    predicted = trained.predict(frame.drop(columns=["species"]))
    assert (predicted.to_numpy() == frame["species"].to_numpy()).mean() > 0.9

    types = event_types(conn, job.id)
    assert types[0] == "started" and types[-1] == "finished"
    assert "trial" in types and types.index("stopped") < types.index("ensemble")


def test_extra_datasets_are_learned_from_and_never_validated(conn, runner, owner, project, storage):
    frame = iris_frame().sample(frac=1, random_state=0).reset_index(drop=True)
    main = add_dataset(conn, storage, project, frame.iloc[:90], "main")
    more = add_dataset(conn, storage, project, frame.iloc[90:], "more")
    job = models.submit_training(
        conn, storage, owner, project.id, main.id, CONFIG, extra_dataset_ids=[more.id]
    )
    assert store.get_job(conn, job.id).payload["extra_dataset_ids"] == [more.id]
    done = wait_done(conn, job.id)
    assert done.status is JobStatus.DONE, done.message
    events = [e for _, e in store.events_since(conn, job.id)]
    started = next(e for e in events if e.type == "started")
    notices = {e.data.get("kind"): e.data for e in events if e.type == "notice"}
    dropped = notices.get("extra_duplicates", {}).get("dropped", 0)  # iris repeats some rows
    assert started.data["n_rows"] == 90
    assert started.data["n_extra_rows"] + dropped == 60
    assert "extra_rows" in notices
    record = models.get_model(conn, done.result["model_id"])
    assert record.dataset_id == main.id  # the model belongs to the main dataset


def test_a_deleted_extra_dataset_fails_the_job_plainly(conn, runner, owner, project, storage):
    frame = iris_frame()
    main = add_dataset(conn, storage, project, frame, "main")
    payload = {"dataset_id": main.id, "config": TrainConfig(**CONFIG).to_dict(), "name": None}
    job = store.enqueue(
        conn, "automl", project.id, owner.id, {**payload, "extra_dataset_ids": [999999]}
    )
    done = wait_done(conn, job.id)
    assert done.status is JobStatus.FAILED
    assert done.message == "an extra dataset no longer exists"


def test_extra_datasets_that_do_not_fit_are_refused_before_a_job_is_queued(
    conn, owner, project, storage
):
    frame = iris_frame()
    main = add_dataset(conn, storage, project, frame, "main")
    narrow = add_dataset(conn, storage, project, frame.drop(columns=["petal width (cm)"]), "narrow")
    with pytest.raises(Exception, match="lacks columns.*petal width"):
        models.submit_training(
            conn, storage, owner, project.id, main.id, CONFIG, extra_dataset_ids=[narrow.id]
        )
    with pytest.raises(Exception, match="time column"):
        models.submit_training(
            conn,
            storage,
            owner,
            project.id,
            main.id,
            {**CONFIG, "time_column": "sepal length (cm)"},
            extra_dataset_ids=[narrow.id],
        )
    ignoring = {**CONFIG, "ignored_columns": ["petal width (cm)"]}  # the column is not read
    job = models.submit_training(
        conn, storage, owner, project.id, main.id, ignoring, extra_dataset_ids=[narrow.id]
    )
    assert store.get_job(conn, job.id).payload["extra_dataset_ids"] == [narrow.id]


def test_missing_target_values_fail_the_job_with_a_plain_message(
    conn, runner, owner, project, storage
):
    df = iris_frame()
    df.loc[:4, "species"] = None
    dataset = add_dataset(conn, storage, project, df, "gaps")
    # submit_training refuses this up front; a job queued anyway still fails plainly
    payload = {"dataset_id": dataset.id, "config": TrainConfig(**CONFIG).to_dict(), "name": None}
    job = store.enqueue(conn, "automl", project.id, owner.id, payload)
    done = wait_done(conn, job.id)
    assert done.status is JobStatus.FAILED
    assert done.message.startswith("target has missing values")
    assert "Error" not in done.message and "Traceback" not in done.message
    assert model_count(conn) == 0 and storage.list(f"projects/{project.id}/models/") == []


def test_cancelling_mid_run_leaves_no_model_and_no_objects(
    conn, runner, owner, project, dataset, storage
):
    config = {**CONFIG, "max_runtime_secs": 120, "max_models": None}
    job = models.submit_training(conn, storage, owner, project.id, dataset.id, config)

    def first_trial():
        return "trial" in event_types(conn, job.id)

    wait_for(first_trial)
    assert runner.cancel(job.id)
    assert store.get_job(conn, job.id).status is JobStatus.CANCELLED
    assert model_count(conn) == 0
    assert storage.list(f"projects/{project.id}/models/") == []


def test_builtin_handlers_are_registered_without_extra_modules():
    env = {k: v for k, v in os.environ.items() if k != "FIONE_JOB_HANDLER_MODULES"}
    code = (
        "from fione.jobs import worker; worker._import_handler_modules();"
        "from fione.jobs.handlers import HANDLERS; print(sorted(HANDLERS))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    assert "'automl'" in out.stdout


# --- the handler run in this process, so failures can be injected -------------------


@pytest.fixture
def run_job(conn, settings):
    """Run a queued job through the worker's own ``_run`` in this process."""
    before = signal.getsignal(signal.SIGTERM)

    def run(job):
        assert store.claim_job(conn, job.id, "token")
        worker._run(conn, store.get_job(conn, job.id), settings)
        return store.get_job(conn, job.id)

    yield run
    signal.signal(signal.SIGTERM, before)


@pytest.fixture
def quick_job(conn, storage, owner, project, dataset):
    config = {**CONFIG, "max_runtime_secs": 15, "max_models": 3}
    return models.submit_training(
        conn, storage, owner, project.id, dataset.id, config, name="quick"
    )


def test_a_failing_save_leaves_nothing_behind(
    conn, run_job, quick_job, storage, project, monkeypatch
):
    def fail(model, storage, prefix, secret, *, image_tag):
        storage.put(prefix + "model.joblib", b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(automl_handler, "save_model", fail)
    done = run_job(quick_job)
    assert done.status is JobStatus.FAILED and "disk full" in done.message
    assert model_count(conn) == 0
    assert storage.list(f"projects/{project.id}/models/") == []


def test_a_failing_insert_removes_the_saved_objects(
    conn, run_job, quick_job, storage, project, monkeypatch
):
    def fail(conn, **kwargs):
        raise sqlite3.IntegrityError("no such project")

    monkeypatch.setattr(models, "add_model", fail)
    done = run_job(quick_job)
    assert done.status is JobStatus.FAILED and "no such project" in done.message
    assert model_count(conn) == 0
    assert storage.list(f"projects/{project.id}/models/") == []


def test_a_degraded_run_still_records_the_model(
    conn, storage, run_job, owner, project, dataset, monkeypatch
):
    def boom(self, *args, **kwargs):
        raise ValueError("library failure")

    monkeypatch.setattr(XGBoost, "_fit", boom)
    monkeypatch.setattr(search, "STARTUP_TRIALS", 0)  # every family stops after a few trials
    # A long budget: the run ends when every family stagnates, and a slow machine must not run
    # a family out of time first.
    config = {**CONFIG, "max_runtime_secs": 60, "max_models": None}
    config |= {"stopping_rounds": 1, "stopping_tolerance": 0.5, "cv_repeats": 1}
    job = models.submit_training(conn, storage, owner, project.id, dataset.id, config, name="quick")
    done = run_job(job)
    assert done.status is JobStatus.DONE, done.message
    assert done.result["stop_reason"] == "error" and done.result["degraded"] is True
    record = models.get_model(conn, done.result["model_id"])
    assert record.name == "quick" and "XGBoost" not in {r["family"] for r in record.leaderboard}
    notices = [e for _, e in store.events_since(conn, job.id) if e.type == "notice"]
    assert any(e.data.get("kind") == "family_error" for e in notices)


def test_diagnostics_go_to_the_record_not_the_artifact_or_its_serving_bundle(
    conn, run_job, quick_job, storage, settings, monkeypatch, tmp_path
):
    added = []
    real_add = models.add_model

    def spy(conn, **kwargs):
        added.append(kwargs["model"])
        return real_add(conn, **kwargs)

    monkeypatch.setattr(models, "add_model", spy)
    done = run_job(quick_job)
    assert done.status is JobStatus.DONE, done.message
    (model,) = added
    record = models.get_model(conn, done.result["model_id"])
    assert model.diagnostics is not None and record.diagnostics == model.diagnostics
    assert models.load_trained(storage, record, load_secret(settings)).diagnostics is None

    secret = load_secret(settings)
    bundle = make_serving_bundle(storage, record, settings, secret, tmp_dir=tmp_path)
    with zipfile.ZipFile(io.BytesIO(b"".join(bundle.open()))) as zf:
        zf.extractall(tmp_path / "bundle")
    served = loader.load(tmp_path / "bundle" / "model", settings.image_tag).model
    assert served.diagnostics is None
    frame = iris_frame().drop(columns=["species"])
    pd.testing.assert_frame_equal(served.predict_proba(frame), model.predict_proba(frame))


def test_a_job_abort_during_training_passes_through_the_handler(
    conn, run_job, quick_job, storage, project, monkeypatch
):
    def fail(conn, job_id, event):
        raise sqlite3.DatabaseError("disk I/O error")

    monkeypatch.setattr(store, "append_event", fail)
    done = run_job(quick_job)
    assert done.status is JobStatus.FAILED
    assert done.message.startswith("could not record progress")
    assert model_count(conn) == 0
    assert storage.list(f"projects/{project.id}/models/") == []


def test_a_deleted_dataset_is_a_plain_failure(conn, run_job, quick_job, dataset, storage):
    projects.delete_dataset(conn, storage, dataset.id)
    done = run_job(quick_job)
    assert done.status is JobStatus.FAILED and done.message == "the dataset no longer exists"
    assert model_count(conn) == 0


def test_a_dataset_that_was_replaced_by_one_of_another_project_is_refused(
    conn, run_job, owner, project, storage
):
    other = projects.create_project(conn, owner, "other")
    foreign = add_dataset(conn, storage, other, iris_frame())
    job = store.enqueue(
        conn, "automl", project.id, owner.id, {"dataset_id": foreign.id, "config": CONFIG}
    )
    done = run_job(job)
    assert done.status is JobStatus.FAILED and done.message == "the dataset no longer exists"


def test_unknown_ignored_columns_in_a_payload_fail_the_job_plainly(
    conn, run_job, owner, project, dataset
):
    config = {**CONFIG, "ignored_columns": ["nope"]}
    job = store.enqueue(
        conn, "automl", project.id, owner.id, {"dataset_id": dataset.id, "config": config}
    )
    done = run_job(job)
    assert done.status is JobStatus.FAILED
    assert done.message == "unknown columns in ignored_columns: ['nope']"
    assert model_count(conn) == 0


def test_a_cancel_that_arrives_while_saving_takes_the_model_back_out(
    conn, run_job, quick_job, storage, project, monkeypatch
):
    real_save = automl_handler.save_model

    def save_then_cancel(*args, **kwargs):
        manifest = real_save(*args, **kwargs)
        store.request_cancel(conn, quick_job.id)
        return manifest

    monkeypatch.setattr(automl_handler, "save_model", save_then_cancel)
    done = run_job(quick_job)
    assert done.status is JobStatus.CANCELLED
    assert model_count(conn) == 0
    assert storage.list(f"projects/{project.id}/models/") == []


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (sqlite3.IntegrityError("no such project"), "IntegrityError: no such project"),
        (worker.JobAbort("progress lost"), "could not record progress: progress lost"),
    ],
)
def test_a_failing_rollback_does_not_mask_the_original_error(
    conn, run_job, quick_job, monkeypatch, error, message
):
    def fail_insert(conn, **kwargs):
        raise error

    def fail_cleanup(self, prefix):
        raise OSError("storage down")

    monkeypatch.setattr(models, "add_model", fail_insert)
    monkeypatch.setattr(LocalStorage, "delete_prefix", fail_cleanup)
    done = run_job(quick_job)
    assert done.status is JobStatus.FAILED and done.message == message


def test_a_job_on_a_whole_number_date_column_trains_and_predicts(
    conn, runner, owner, project, storage, settings
):
    rng = np.random.default_rng(0)
    n = 600
    when = pd.Timestamp("2014-10-21") + pd.to_timedelta(np.sort(rng.integers(0, 240, n)), unit="h")
    df = pd.DataFrame({"hour": when.strftime("%y%m%d%H").astype("int64"), "x": rng.normal(size=n)})
    df["click"] = np.where(rng.random(n) < np.where(when.hour < 6, 0.8, 0.1), "yes", "no")
    data = add_dataset(conn, storage, project, df, "clicks")
    config = {"target": "click", "max_runtime_secs": 30, "max_models": 3, "nfolds": 3}
    done = wait_done(
        conn, models.submit_training(conn, storage, owner, project.id, data.id, config).id
    )
    assert done.status is JobStatus.DONE, done.message
    record = models.get_model(conn, done.result["model_id"])
    assert set(record.importance) == {"hour", "x"}  # the parts count for their column
    kinds = [e.data.get("kind") for _, e in store.events_since(conn, done.id) if e.type == "notice"]
    assert "time_hint" in kinds
    trained = models.load_trained(storage, record, load_secret(settings))
    assert trained.prep.integer_dates == {"hour": "%y%m%d%H"}
    job = models.submit_batch_predict(conn, owner, project.id, record.id, data.id)
    predicted = wait_done(conn, job.id)
    assert predicted.status is JobStatus.DONE, predicted.message
    out = projects.get_dataset(conn, predicted.result["dataset_id"])
    assert out.n_rows == n
