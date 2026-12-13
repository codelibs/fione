"""The page that compares two of a project's models."""

import re
from contextlib import closing

import pytest

from api_helpers import connect
from fione.models import service as models
from web_helpers import make_world

XSS = "</script><img src=x onerror=alert(1)>"


@pytest.fixture
def world(make_client):
    world = make_world(make_client())
    world.mode = "detailed"
    world.login("vi")
    return world


def model(world, project=None, **changes) -> int:
    """A model row like the project's own, with some fields changed."""
    project = project or world.p
    with closing(connect(world.client)) as conn:
        base = models.get_model(conn, world.ids[project]["model"])
        fields = {
            "project_id": project,
            "dataset_id": world.ids[project]["train"],
            "job_id": None,
            "name": base.name,
            "task": base.task,
            "target": base.target,
            "best_model": base.best_model,
            "stop_reason": base.stop_reason,
            "storage_prefix": base.storage_prefix,
            "trusted": True,
            "config": base.config,
            "leaderboard": base.leaderboard,
            "trials": base.trials,
            "metrics": base.metrics,
            "importance": base.importance,
        } | changes
        return models.insert_model(conn, **fields).id


def compare(world, a, b) -> str:
    r = world.client.get(world.path("/projects/{p}/models/compare"), params={"a": a, "b": b})
    assert r.status_code == 200, r.text
    return r.text


def row(page: str, table: str, name: str) -> list[str]:
    """The cells' text of the row headed ``name`` in the table with id ``table``."""
    body = re.search(rf'<table[^>]*id="{table}".*?</table>', page, re.S).group(0)
    for found in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
        cells = [
            " ".join(re.sub(r"<[^>]+>", " ", c).split())
            for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", found, re.S)
        ]
        if cells and cells[0] == name:
            return cells[1:]
    raise AssertionError(f"no row {name!r} in {table}")


def test_metrics_side_by_side_with_the_better_one_marked(world):
    a = model(world, name="first", metrics={"accuracy": 0.8, "logloss": 0.5})
    b = model(world, name="second", metrics={"accuracy": 0.9, "logloss": 0.7})
    page = compare(world, a, b)
    assert "first" in page and "second" in page
    assert row(page, "compare-metrics", "Accuracy") == ["0.8", "0.9 Better", "+0.1"]
    # a lower log loss is better, so the first model is the better one there
    assert row(page, "compare-metrics", "Log loss") == ["0.5 Better", "0.7", "+0.2"]


def test_scores_are_shown_as_precisely_as_on_the_model_page(world):
    a = model(world, metrics={"accuracy": 0.85001, "rmse": 34567.8})
    b = model(world, metrics={"accuracy": 0.85002, "rmse": 22222.2})
    page = compare(world, a, b)
    assert row(page, "compare-metrics", "Accuracy") == ["0.85001", "0.85002 Better", "+1e-05"]
    assert row(page, "compare-metrics", "RMSE") == ["34567.8", "22222.2 Better", "-12345.6"]


def test_equal_or_missing_values_mark_neither(world):
    a = model(world, metrics={"accuracy": 0.8, "logloss": 0.5})
    b = model(world, metrics={"accuracy": 0.8})
    page = compare(world, a, b)
    assert row(page, "compare-metrics", "Accuracy") == ["0.8", "0.8", "0"]
    assert row(page, "compare-metrics", "Log loss") == ["0.5", "—", "—"]


def test_only_the_settings_that_differ_are_listed(world):
    with closing(connect(world.client)) as conn:
        config = models.get_model(conn, world.ids[world.p]["model"]).config
    a = model(world, config=config | {"nfolds": 3})
    b = model(world, config=config | {"nfolds": 5})
    page = compare(world, a, b)
    table = re.search(r'<table[^>]*id="compare-settings".*?</table>', page, re.S).group(0)
    assert re.findall(r'<th scope="row">([^<]+)</th>', table) == ["Cross-validation folds"]
    assert "same settings" not in page
    twin = model(world, config=config | {"nfolds": 3})
    assert "same settings" in compare(world, a, twin)


def test_a_setting_one_model_leaves_empty_and_the_other_lacks_is_not_a_difference(world):
    with closing(connect(world.client)) as conn:
        config = models.get_model(conn, world.ids[world.p]["model"]).config
    older = {k: v for k, v in config.items() if k != "max_runtime_secs_per_model"}
    a = model(world, config=config | {"max_runtime_secs_per_model": None})
    b = model(world, config=older)
    assert "same settings" in compare(world, a, b)


def test_input_columns_of_only_one_model(world):
    a = model(world, importance={"width": 0.6, "height": 0.4})
    b = model(world, importance={"width": 0.5, "color": 0.5})
    page = compare(world, a, b)
    assert row(page, "compare-columns", "height") == ["Yes", "—"]
    assert row(page, "compare-columns", "color") == ["—", "Yes"]
    assert "compare-columns" not in compare(
        world, a, model(world, importance={"width": 1.0, "height": 0})
    )


def test_a_different_target_or_data_is_warned_about(world):
    a, b = model(world), model(world)
    assert "compare-warning" not in compare(world, a, b)
    other_target = model(world, target="other")
    page = compare(world, a, other_target)
    assert "different column to predict" in page
    assert "compare-metrics" not in page
    other_data = model(world, dataset_id=world.ids[world.p]["test"])
    assert "different data" in compare(world, a, other_data)
    # the training data of one of them is gone: nothing says the data is the same
    assert "different data" in compare(world, a, model(world, dataset_id=None))


def test_scores_of_different_tasks_are_not_set_side_by_side(world):
    a = model(world)
    b = model(world, task="regression", metrics={"rmse": 1.0})
    page = compare(world, a, b)
    assert "compare-metrics" not in page
    assert "different kinds of prediction" in page


def test_picking_models(world):
    a = model(world, name=XSS)
    path = world.path("/projects/{p}/models/compare")
    page = world.client.get(path).text
    assert 'name="a"' in page and 'name="b"' in page and "compare-metrics" not in page
    assert XSS not in page
    assert "Choose two different models" in compare(world, a, a)
    assert world.client.get(path, params={"a": a, "b": "x"}).status_code == 404
    elsewhere = world.ids[world.q]["model"]
    assert world.client.get(path, params={"a": a, "b": elsewhere}).status_code == 404


def test_the_models_page_leads_to_the_comparison(world):
    link = world.path("/projects/{p}/models/compare")
    assert link not in world.client.get(world.path("/projects/{p}/models")).text  # one model only
    model(world)
    assert link in world.client.get(world.path("/projects/{p}/models")).text


def test_only_members_may_compare(world):
    a, b = model(world), model(world)
    path = world.path("/projects/{p}/models/compare")
    world.login("st")
    assert world.client.get(path, params={"a": a, "b": b}).status_code == 404
    world.client.cookies.clear()
    r = world.client.get(path, params={"a": a, "b": b}, follow_redirects=False,
                         headers={"Accept": "text/html"})  # fmt: skip
    assert r.status_code in (303, 401)
