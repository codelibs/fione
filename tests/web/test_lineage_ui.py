"""The fingerprint and lineage on the dataset, model and comparison pages."""

import io
import re
from contextlib import closing

import pandas as pd
import pytest

from api_helpers import connect, iris_frame
from fione.models import service as models
from fione.projects import ingest
from fione.projects import service as projects
from fione.projects.service import DatasetType
from web_helpers import make_world


@pytest.fixture
def world(make_client):
    world = make_world(make_client())
    world.mode = "detailed"
    world.login("vi")
    return world


def get(world, path: str, **params) -> str:
    r = world.client.get(world.path(path), params=params)
    assert r.status_code == 200, r.text
    return r.text


def dataset_page(world, dataset_id: int) -> str:
    """The lineage card of the dataset's page."""
    page = get(world, f"/projects/{{p}}/datasets/{dataset_id}")
    return re.search(r'<section[^>]*id="lineage".*?</section>', page, re.S).group(0)


def made(world, source, name="made") -> int:
    with closing(connect(world.client)) as conn:
        return ingest.ingest_batches(
            world.client.app.state.storage,
            conn,
            world.p,
            name,
            DatasetType.TRAIN,
            [pd.DataFrame({"a": [1, 2]})],
            source=source,
        ).id


def fetch(world, dataset_id):
    with closing(connect(world.client)) as conn:
        return projects.get_dataset(conn, dataset_id)


def delete(world, dataset_id):
    with closing(connect(world.client)) as conn:
        projects.delete_dataset(conn, world.client.app.state.storage, dataset_id)


def trained_on(world, dataset_id: int, extra: list[int] | None = None) -> int:
    """A model row like the project's own, trained on ``dataset_id``."""
    with closing(connect(world.client)) as conn:
        base = models.get_model(conn, world.ids[world.p]["model"])
        return models.insert_model(
            conn,
            project_id=world.p,
            dataset_id=dataset_id,
            job_id=None,
            name=base.name,
            task=base.task,
            target=base.target,
            best_model=base.best_model,
            stop_reason=base.stop_reason,
            storage_prefix=base.storage_prefix,
            trusted=True,
            config=base.config,
            leaderboard=base.leaderboard,
            trials=base.trials,
            metrics=base.metrics,
            importance=base.importance,
            extra_dataset_ids=extra,
        ).id


def href(world, kind: str, item: int) -> str:
    return f'href="/projects/{world.p}/{kind}/{item}"'


def test_a_dataset_shows_its_fingerprint_and_the_models_trained_on_it(world):
    ids = world.ids[world.p]
    model = trained_on(world, ids["train"])
    card = dataset_page(world, ids["train"])

    digest = fetch(world, ids["train"]).digest
    assert digest[:12] in card and digest in card
    assert href(world, "models", model) in card


def test_the_datasets_it_was_made_from_and_into_are_linked(world):
    ids = world.ids[world.p]
    child = made(world, {"kind": "module", "module": "sort", "dataset_ids": [ids["train"]]})

    assert href(world, "datasets", ids["train"]) in dataset_page(world, child)
    assert "sort" in dataset_page(world, child)
    assert href(world, "datasets", child) in dataset_page(world, ids["train"])


def test_a_prediction_names_its_model(world):
    ids = world.ids[world.p]
    source = {"kind": "batch_predict", "model_id": ids["model"], "dataset_ids": [ids["test"]]}

    card = dataset_page(world, made(world, source))

    assert href(world, "models", ids["model"]) in card
    assert href(world, "datasets", ids["test"]) in card


def test_an_import_names_its_connection_only(world):
    card = dataset_page(world, made(world, {"kind": "database", "connection": "sales"}))

    assert "sales" in card


def test_a_source_that_was_deleted_is_named_by_its_number(world):
    base = made(world, None, "base")
    child = made(world, {"kind": "module", "module": "sort", "dataset_ids": [base]})
    delete(world, base)

    card = dataset_page(world, child)

    assert f"#{base}" in card and href(world, "datasets", base) not in card


def test_datasets_with_the_same_data_are_linked(world):
    one, two = made(world, None, "one"), made(world, None, "two")

    assert href(world, "datasets", two) in dataset_page(world, one)


def test_a_model_shows_the_fingerprint_after_its_data_is_deleted(world):
    ids = world.ids[world.p]
    digest = fetch(world, ids["train"]).digest
    model = trained_on(world, ids["train"])
    delete(world, ids["train"])

    assert digest[:12] in get(world, f"/projects/{{p}}/models/{model}")


def test_the_same_data_uploaded_twice_is_not_called_different(world):
    train = world.ids[world.p]["train"]
    with closing(connect(world.client)) as conn:
        again = ingest.ingest_csv(
            world.client.app.state.storage,
            conn,
            world.p,
            "iris again",
            DatasetType.TRAIN,
            io.BytesIO(iris_frame().to_csv(index=False).encode()),
        )
    a, b = trained_on(world, train), trained_on(world, again.id)

    assert "compare-warning" not in get(world, "/projects/{p}/models/compare", a=a, b=b)
    delete(world, train)  # the fingerprints of the two models are still equal
    assert "compare-warning" not in get(world, "/projects/{p}/models/compare", a=a, b=b)


def test_a_dataset_shows_the_models_that_learned_from_it_as_extra_data(world):
    extra = made(world, None, "extra")
    model = trained_on(world, world.ids[world.p]["train"], [extra])

    assert href(world, "models", model) in dataset_page(world, extra)


def test_other_extra_training_data_is_warned_about(world):
    train, extra = world.ids[world.p]["train"], made(world, None, "extra")
    plain, more = trained_on(world, train), trained_on(world, train, [extra])

    assert "compare-warning" in get(world, "/projects/{p}/models/compare", a=plain, b=more)
    again = trained_on(world, train, [extra])
    assert "compare-warning" not in get(world, "/projects/{p}/models/compare", a=more, b=again)
