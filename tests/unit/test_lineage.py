"""A dataset keeps a fingerprint of its stored data and what it was made from."""

import io

import pandas as pd
import pytest

from fione import db
from fione.auth import service as auth
from fione.auth.roles import Role
from fione.projects import ingest, service
from fione.projects.service import DatasetType
from fione.storage import LocalStorage

CSV = b"id,name,score\n1,alice,1.5\n2,bob,2.5\n3,carol,\n"


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "fione.db")
    db.migrate(c)
    yield c
    c.close()


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(tmp_path / "storage")


@pytest.fixture
def project(conn):
    owner = auth.create_user(conn, "owner", "pw-owner-1", Role.EDITOR)
    return service.create_project(conn, owner, "demo")


def upload(conn, storage, project, data=CSV, name="data.csv"):
    return ingest.ingest_csv(storage, conn, project.id, name, DatasetType.TRAIN, io.BytesIO(data))


def test_the_same_file_uploaded_twice_has_the_same_digest(conn, storage, project):
    first = upload(conn, storage, project)
    again = upload(conn, storage, project, name="again.csv")

    assert first.digest is not None and len(first.digest) == 64
    assert again.digest == first.digest
    assert service.get_dataset(conn, first.id).digest == first.digest


def test_other_values_have_another_digest(conn, storage, project):
    first = upload(conn, storage, project)
    other = upload(conn, storage, project, CSV.replace(b"2.5", b"2.6"))

    assert other.digest != first.digest


def test_an_upload_was_made_from_nothing(conn, storage, project):
    assert upload(conn, storage, project).source is None


def test_a_dataset_keeps_what_it_was_made_from(conn, storage, project):
    base = upload(conn, storage, project)
    source = {"kind": "module", "dataset_ids": [base.id], "module": "calc"}

    made = ingest.ingest_batches(
        storage,
        conn,
        project.id,
        "made",
        DatasetType.TRAIN,
        [pd.DataFrame({"a": [1, 2]})],
        source=source,
    )

    assert service.get_dataset(conn, made.id).source == source
    assert [d.id for d in service.datasets_made_from(conn, base)] == [made.id]
    assert service.datasets_made_from(conn, made) == []


def test_what_was_made_from_a_dataset_is_known_after_it_is_deleted(conn, storage, project):
    base = upload(conn, storage, project)
    made = ingest.ingest_batches(
        storage,
        conn,
        project.id,
        "made",
        DatasetType.TRAIN,
        [pd.DataFrame({"a": [1]})],
        source={"kind": "module", "dataset_ids": [base.id], "module": "calc"},
    )

    service.delete_dataset(conn, storage, base.id)

    assert service.get_dataset(conn, made.id).source["dataset_ids"] == [base.id]


def test_datasets_with_the_same_data_find_each_other(conn, storage, project):
    first = upload(conn, storage, project)
    upload(conn, storage, project, CSV.replace(b"2.5", b"2.6"))
    again = upload(conn, storage, project, name="again.csv")

    assert [d.id for d in service.datasets_with_same_data(conn, first)] == [again.id]
