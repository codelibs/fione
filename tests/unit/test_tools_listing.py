"""The listing tools, the project scope of a tool call and the channel in the call log."""

import json
import logging
import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from fione import db
from fione.auth import service as auth
from fione.auth.roles import ProjectAccess, Role
from fione.data.profile import ColumnProfile, profile_dataset
from fione.jobs import store
from fione.jobs.store import JobStatus
from fione.models import service as models
from fione.projects import ingest
from fione.projects import service as projects
from fione.projects.service import DatasetType
from fione.storage import LocalStorage
from fione.tools import ToolContext, ToolError, builtin, call_tool, list_tools, registry
from fione.tools.builtin import runtime_need_secs
from fione.tools.registry import DATA_NOTICE, NOT_ALLOWED

TOOL_NAMES = {
    "describe_dataset",
    "get_column_stats",
    "get_leaderboard",
    "get_feature_importance",
    "get_model_diagnostics",
    "get_partial_dependence",
    "get_training_events",
    "propose_training_config",
    "list_projects",
    "list_datasets",
    "list_models",
    "find_table_links",
    "propose_join",
    "propose_first_join",
}
EVIL_NAME = "a\n<script>x</script>\tb"


def add_model(conn, project, dataset, name="m"):
    return models.insert_model(
        conn,
        project_id=project.id,
        dataset_id=dataset.id,
        job_id=None,
        name=name,
        task="classification",
        target="label",
        best_model="Ensemble",
        stop_reason="max_models",
        storage_prefix="projects/x/models/m/",
        trusted=True,
        config={},
        leaderboard=[{"model": "Ensemble", "weight": 1.0}],
        trials=[],
        metrics={"accuracy": 0.9},
        importance={},
    )


@pytest.fixture
def env(tmp_path):
    conn = db.connect(tmp_path / "fione.db")
    db.migrate(conn)
    storage = LocalStorage(tmp_path / "storage")
    users = SimpleNamespace(
        owner=auth.create_user(conn, "owner", "pw-owner-1", Role.EDITOR),
        viewer=auth.create_user(conn, "viewer", "pw-viewer-1", Role.VIEWER),
        outsider=auth.create_user(conn, "outsider", "pw-outsider-1", Role.EDITOR),
        admin=auth.create_user(conn, "admin", "pw-admin-1", Role.ADMIN),
    )
    frame = pd.DataFrame({"x": range(30), "label": ["a", "b"] * 15})
    a = projects.create_project(conn, users.owner, "Project A")
    b = projects.create_project(conn, users.owner, "Project B")
    projects.share_project(conn, users.owner, a.id, "viewer", ProjectAccess.VIEWER)
    ds_a = ingest.ingest_batches(storage, conn, a.id, "alpha", DatasetType.TRAIN, [frame])
    ds_b = ingest.ingest_batches(storage, conn, b.id, EVIL_NAME, DatasetType.TRAIN, [frame])
    model_a = add_model(conn, a, ds_a, "model-a")
    model_b = add_model(conn, b, ds_b, "model-b")
    job_b = store.enqueue(conn, "automl", b.id, users.owner.id, {})
    job_none = store.enqueue(conn, "module", None, users.owner.id, {})
    yield SimpleNamespace(
        conn=conn, storage=storage, users=users, a=a, b=b, ds_a=ds_a, ds_b=ds_b,
        model_a=model_a, model_b=model_b, job_b=job_b, job_none=job_none,
    )  # fmt: skip
    conn.close()


def call(env, name, args, user=None, **ctx):
    context = ToolContext(env.conn, env.storage, user or env.users.owner, **ctx)
    return call_tool(name, args, context)


def test_registry_has_the_thirteen_flat_tools():
    tools = {t["function"]["name"]: t["function"] for t in list_tools()}
    assert set(tools) == TOOL_NAMES and len(list_tools()) == 14
    for name, fn in tools.items():
        assert registry._TOOLS[name].read_only is True
        schema = fn["parameters"]
        assert schema["additionalProperties"] is False
        assert all(
            p["type"] in {"string", "integer", "number", "boolean"}
            for p in schema["properties"].values()
        )
    assert tools["list_projects"]["parameters"]["properties"] == {}
    for name in ("list_datasets", "list_models"):
        project_id = tools[name]["parameters"]["properties"]["project_id"]
        assert project_id["type"] == "string" and project_id["maxLength"] == 64
        assert tools[name]["parameters"]["required"] == ["project_id"]


def test_find_table_links_reports_keys_shared_by_datasets(env):
    keys = pd.DataFrame({"Id": range(1, 41), "label": ["a", "b"] * 20})
    events = pd.DataFrame({"id": [i % 40 + 1 for i in range(120)], "amount": range(120)})
    stranger = pd.DataFrame({"id": range(1000, 1040), "z": range(40)})
    for name, frame in (("keys", keys), ("events", events), ("stranger", stranger)):
        ingest.ingest_batches(env.storage, env.conn, env.a.id, name, DatasetType.TRAIN, [frame])
    by_name = {d.name: d.id for d in projects.list_datasets(env.conn, env.a.id)}
    found = call(env, "find_table_links", {"project_id": env.a.id}, user=env.users.viewer)
    assert [link["datasets"] for link in found["links"]] == [[by_name["keys"], by_name["events"]]]
    assert "propose_first_join" in found["next_step"] and "describe_dataset" in found["next_step"]
    link = found["links"][0]
    assert link["columns"] == ["Id", "id"]  # names match without case
    assert link["shared"] == 1.0 and link["relation"] == "one_to_many"
    assert link["one_row_per_key"] == by_name["keys"]
    assert found["sampled"] is False and len(found["datasets"]) == 4
    listed = {d["name"]: d for d in found["datasets"]}
    assert listed["events"]["columns"] == ["id", "amount"]  # which table holds what
    assert "n_more_columns" not in listed["events"]
    outsider = ToolContext(env.conn, env.storage, env.users.outsider)
    with pytest.raises(ToolError, match=NOT_ALLOWED):
        call_tool("find_table_links", {"project_id": env.a.id}, outsider)


def test_find_table_links_samples_a_large_dataset_and_reports_repeating_keys(env, monkeypatch):
    monkeypatch.setattr(builtin, "_LINK_FULL_ROWS", 100)
    monkeypatch.setattr(builtin, "_LINK_SAMPLE_ROWS", 60)
    parents = pd.DataFrame({"k": range(1000, 1060), "p": range(60)})
    children = pd.DataFrame({"k": [1000 + i % 60 for i in range(300)], "c": range(300)})
    days = pd.DataFrame({"day": [i % 30 for i in range(100)], "d": range(100)})
    more = pd.DataFrame({"day": [i % 30 for i in range(90)], "m": range(90)})
    for name, frame in (
        ("parents", parents),
        ("children", children),
        ("days", days),
        ("more", more),
    ):
        ingest.ingest_batches(env.storage, env.conn, env.b.id, name, DatasetType.TRAIN, [frame])
    by_name = {d.name: d.id for d in projects.list_datasets(env.conn, env.b.id)}
    found = call(env, "find_table_links", {"project_id": env.b.id})
    relations = {
        (link["column"], link["relation"], link["one_row_per_key"]) for link in found["links"]
    }
    assert relations == {
        ("k", "one_to_many", by_name["parents"]),
        ("day", "many_to_many", None),
    }
    repeating = next(link for link in found["links"] if link["relation"] == "many_to_many")
    assert repeating["one_row_per_key"] is None
    assert found["sampled"] is True


def test_find_table_links_reads_a_key_with_gaps_and_ranks_real_keys_first(env):
    customers = pd.DataFrame({"cid": range(1, 61), "region": ["a", "b", "c"] * 20})
    orders = pd.DataFrame(
        {"cid": pd.array([1 + i % 60 if i % 10 else None for i in range(200)], dtype="Int64")}
    )
    for name, frame in (("customers", customers), ("orders", orders)):
        ingest.ingest_batches(env.storage, env.conn, env.b.id, name, DatasetType.TRAIN, [frame])
    found = call(env, "find_table_links", {"project_id": env.b.id})
    assert [(link["column"], link["relation"]) for link in found["links"]] == [
        ("cid", "one_to_many")
    ]


def test_find_table_links_ranks_one_row_per_key_before_repeating_keys(env):
    wide = {f"f{i}": [j % 40 for j in range(120)] for i in range(8)}
    train = pd.DataFrame({"cid": [1 + j % 50 for j in range(120)], **wide})
    test = pd.DataFrame({"cid": [1 + j % 50 for j in range(120)], **wide})
    people = pd.DataFrame({"cid": range(1, 51), "age": range(50)})
    for name, frame in (("train", train), ("test", test), ("people", people)):
        ingest.ingest_batches(env.storage, env.conn, env.b.id, name, DatasetType.TRAIN, [frame])
    found = call(env, "find_table_links", {"project_id": env.b.id})
    relations = [link["relation"] for link in found["links"]]
    assert relations[:2] == ["one_to_many", "one_to_many"]
    assert relations.count("many_to_many") == 2  # the least certain links are capped


def test_find_table_links_names_the_first_columns_of_a_wide_dataset(env):
    wide = pd.DataFrame({f"c{i}": range(30) for i in range(builtin._LINK_COLUMNS + 5)})
    ingest.ingest_batches(env.storage, env.conn, env.b.id, "wide", DatasetType.TRAIN, [wide])
    found = call(env, "find_table_links", {"project_id": env.b.id})
    block = next(d for d in found["datasets"] if d["name"] == "wide")
    assert block["columns"] == [f"c{i}" for i in range(builtin._LINK_COLUMNS)]
    assert block["n_more_columns"] == 5


def test_find_table_links_cuts_column_names_before_it_cuts_datasets(env):
    for i in range(builtin._LINK_DATASETS):
        frame = pd.DataFrame(
            {f"a_long_column_name_number_{j}": range(30) for j in range(builtin._LINK_COLUMNS)}
        )
        ingest.ingest_batches(env.storage, env.conn, env.b.id, f"d{i}", DatasetType.TRAIN, [frame])
    found = call(env, "find_table_links", {"project_id": env.b.id}, max_result_bytes=3900)
    assert len(found["datasets"]) == builtin._LINK_DATASETS  # every id a link may name is kept
    assert "truncated" not in found and "columns" not in found["datasets"][0]
    full = call(env, "find_table_links", {"project_id": env.b.id})
    assert len(full["datasets"][1]["columns"]) == builtin._LINK_COLUMNS


def test_find_table_links_keeps_a_key_with_stray_repeats_before_categories(env):
    ids = [f"m{i}" for i in range(300)]
    shops = pd.DataFrame(
        {
            "mid": ids + ["m0", "m1"],
            "city": [i % 25 for i in range(302)],
            "zone": [i % 30 for i in range(302)],
        }
    )
    sales = pd.DataFrame(
        {
            "mid": [ids[i % 300] for i in range(600)],
            "city": [i % 25 for i in range(600)],
            "zone": [i % 30 for i in range(600)],
        }
    )
    for name, frame in (("shops", shops), ("sales", sales)):
        ingest.ingest_batches(env.storage, env.conn, env.b.id, name, DatasetType.TRAIN, [frame])
    found = call(env, "find_table_links", {"project_id": env.b.id})
    assert found["links"][0]["column"] == "mid"  # not city or zone, which only a few values share


def _ingest(env, project, **frames):
    for name, frame in frames.items():
        ingest.ingest_batches(env.storage, env.conn, project.id, name, DatasetType.TRAIN, [frame])
    return {d.name: d.id for d in projects.list_datasets(env.conn, project.id)}


def test_find_table_links_matches_a_key_named_for_its_table(env):
    customers = pd.DataFrame({"id": range(1, 61), "city": ["a", "b", "c"] * 20})
    orders = pd.DataFrame({"customer_id": [i % 60 + 1 for i in range(200)], "total": range(200)})
    by_name = _ingest(env, env.b, customers=customers, orders=orders)
    (link,) = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert link["datasets"] == [by_name["customers"], by_name["orders"]]
    assert link["columns"] == ["id", "customer_id"] and link["basis"] == "table_id"
    assert link["relation"] == "one_to_many" and link["one_row_per_key"] == by_name["customers"]


def test_find_table_links_matches_the_id_of_a_table_that_a_small_share_of_its_rows_uses(env):
    rng = np.random.default_rng(0)
    ids = rng.choice(np.arange(10 * 5000), 5000, replace=False)  # not a run of numbers
    customers = pd.DataFrame({"id": ids, "city": ["a", "b"] * 2500})
    # 150 customers of 5,000 (3%) have orders
    orders = pd.DataFrame({"customer_id": ids[:150][np.arange(600) % 150], "total": range(600)})
    by_name = _ingest(env, env.b, customers=customers, orders=orders)
    (link,) = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert link["datasets"] == [by_name["customers"], by_name["orders"]]
    assert link["columns"] == ["id", "customer_id"] and link["basis"] == "table_id"


def test_find_table_links_does_not_match_the_id_of_a_table_with_a_run_of_numbers_or_few_keys(env):
    customers = pd.DataFrame({"id": range(5000), "city": ["a", "b"] * 2500})
    rows = pd.DataFrame({"customer_id": [i % 150 for i in range(600)], "total": range(600)})
    _ingest(env, env.b, customers=customers, orders=rows)
    assert call(env, "find_table_links", {"project_id": env.b.id})["links"] == []  # a run of ids
    few = pd.DataFrame({"id": range(0, 50000, 10), "city": ["a", "b"] * 2500})
    fewer = pd.DataFrame({"customer_id": [i % 20 * 10 for i in range(200)], "total": range(200)})
    other = projects.create_project(env.conn, env.users.owner, "Few keys")
    _ingest(env, other, customers=few, orders=fewer)
    assert call(env, "find_table_links", {"project_id": other.id})["links"] == []  # 20 keys


def test_find_table_links_matches_similar_names_and_leaves_same_names_unmarked(env):
    people = pd.DataFrame({"cust_id": range(1, 61), "pid": range(100, 160)})
    visits = pd.DataFrame({"customer_id": [i % 60 + 1 for i in range(200)], "pid": range(100, 300)})
    by_name = _ingest(env, env.b, people=people, visits=visits)
    links = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    similar = next(link for link in links if "basis" in link)
    assert similar["columns"] == ["cust_id", "customer_id"] and similar["basis"] == "similar_name"
    same = next(link for link in links if "column" in link)
    assert same["column"] == "pid" and "basis" not in same
    assert {tuple(link["datasets"]) for link in links} == {(by_name["people"], by_name["visits"])}


def test_find_table_links_matches_text_keys_by_their_values_when_the_names_differ(env):
    codes = pd.DataFrame({"serial": [f"s{i:03d}" for i in range(120)], "grade": ["x", "y"] * 60})
    readings = pd.DataFrame({"unit": [f"s{i % 120:03d}" for i in range(360)], "v": range(360)})
    by_name = _ingest(env, env.b, codes=codes, readings=readings)
    (link,) = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert link["columns"] == ["serial", "unit"] and link["basis"] == "values"
    assert link["one_row_per_key"] == by_name["codes"] and link["shared"] == 1.0


def test_find_table_links_does_not_match_small_integers_or_unrelated_values(env):
    ranks = pd.DataFrame({"rank": range(40), "name": [f"n{i}" for i in range(40)]})
    counts = pd.DataFrame({"n_items": [i % 40 for i in range(200)], "label": ["q"] * 200})
    ids = pd.DataFrame({"user_id": range(1000, 1060), "age": range(60)})
    other = pd.DataFrame({"item_id": range(2000, 2060), "age2": range(60)})
    _ingest(env, env.b, ranks=ranks, counts=counts, ids=ids, other=other)
    assert call(env, "find_table_links", {"project_id": env.b.id})["links"] == []


def test_find_table_links_does_not_match_a_count_with_ids_that_start_at_one(env):
    customers = pd.DataFrame({"id": range(1, 1001), "city": ["a", "b"] * 500})
    orders = pd.DataFrame({"quantity": [i % 30 + 1 for i in range(400)], "label": ["q"] * 400})
    _ingest(env, env.b, customers=customers, orders=orders)
    assert call(env, "find_table_links", {"project_id": env.b.id})["links"] == []


def test_find_table_links_does_not_match_a_few_small_ids_with_a_long_id_column(env):
    sales = pd.DataFrame(
        {"shop_id": [i % 50 for i in range(6000)], "item_id": [i % 2000 for i in range(6000)]}
    )
    items = pd.DataFrame(
        {"item_id": range(2000), "item_category_id": [i % 40 for i in range(2000)]}
    )
    shops = pd.DataFrame({"shop_id": range(50), "city": ["c"] * 50})
    categories = pd.DataFrame({"item_category_id": range(40), "name": [f"n{i}" for i in range(40)]})
    by_name = _ingest(env, env.b, sales=sales, items=items, shops=shops, categories=categories)
    found = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    real = {
        (by_name["sales"], by_name["items"], "item_id"),
        (by_name["sales"], by_name["shops"], "shop_id"),
        (by_name["items"], by_name["categories"], "item_category_id"),
    }
    # the shop ids lie inside the item ids, and the item ids inside nothing: not links
    assert {(*link["datasets"], link["column"]) for link in found} == real


def test_find_table_links_does_not_match_ids_with_a_row_number_by_their_values(env):
    sales = pd.DataFrame({"item_id": [i % 500 + 7 for i in range(3000)], "n": range(3000)})
    rows = pd.DataFrame({"ID": range(5000), "shop": ["s"] * 5000})
    _ingest(env, env.b, sales=sales, rows=rows)
    assert call(env, "find_table_links", {"project_id": env.b.id})["links"] == []


def test_find_table_links_matches_an_auto_increment_key_the_other_column_mostly_covers(env):
    customers = pd.DataFrame({"id": range(1, 1001), "age": [i % 60 + 18 for i in range(1000)]})
    orders = pd.DataFrame({"client_id": [i % 1000 + 1 for i in range(3000)], "n": range(3000)})
    by_name = _ingest(env, env.b, customers=customers, orders=orders)
    (link,) = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert link["datasets"] == [by_name["customers"], by_name["orders"]]
    assert link["columns"] == ["id", "client_id"] and link["basis"] == "values"


def _persons_and_ratings(n_persons=1_200):
    rng = np.random.default_rng(0)
    numbers = rng.choice(np.arange(2 * n_persons), n_persons, replace=False)  # not a run
    persons = pd.DataFrame({"PersonNo": numbers, "AGE": rng.integers(18, 80, n_persons)})
    raters = np.r_[numbers[: int(n_persons * 0.95)], np.arange(5 * n_persons, 5 * n_persons + 60)]
    ratings = pd.DataFrame(
        {"User": np.repeat(raters, 3), "Track": np.tile([1, 2, 3], len(raters))}
    ).assign(Rating=lambda d: d.Track * 10)
    return persons, ratings


def test_find_table_links_matches_a_whole_number_key_whose_names_say_nothing(env):
    persons, ratings = _persons_and_ratings()
    by_name = _ingest(env, env.b, persons=persons, ratings=ratings)
    (link,) = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert link["datasets"] == [by_name["persons"], by_name["ratings"]]
    assert link["columns"] == ["PersonNo", "User"] and link["basis"] == "values"
    assert link["one_row_per_key"] == by_name["persons"]
    first = call(env, "propose_first_join", {"project_id": env.b.id, "target": "Rating"})
    assert first["dataset_id"] == by_name["ratings"]
    assert first["config"]["other_dataset_id"] == by_name["persons"]


def test_find_table_links_wants_a_whole_number_key_not_named_id_long_and_mostly_shared(env):
    persons, ratings = _persons_and_ratings(600)  # too few values to say they are a key
    rng = np.random.default_rng(1)
    flats = pd.DataFrame({"id": rng.choice(31_000, 30_000, replace=False)})  # a long id column
    # counts of 0 to 1,600 lie inside it, but are 5% of its values
    nearby = pd.DataFrame({"cafe_count": rng.integers(0, 1_600, 30_000), "n": range(30_000)})
    _ingest(env, env.b, persons=persons, ratings=ratings, flats=flats, nearby=nearby)
    assert call(env, "find_table_links", {"project_id": env.b.id})["links"] == []


def _ratings_and_opinions(rows=3_000):
    """Ratings of tracks by persons, and each person's opinion of each artist they rated: one
    row per person and artist on the side of the opinions only."""
    rng = np.random.default_rng(0)
    ratings = pd.DataFrame(
        {
            "User": rng.integers(0, 300, rows),
            "Artist": rng.integers(0, 40, rows),
            "Track": rng.integers(0, 200, rows),
        }
    ).assign(Rating=lambda d: d.Track % 100)
    opinions = ratings[["User", "Artist"]].drop_duplicates().assign(likes=1)
    return ratings, opinions


def test_find_table_links_links_two_columns_that_together_have_one_row_each(env):
    ratings, opinions = _ratings_and_opinions()
    by_name = _ingest(env, env.b, ratings=ratings, opinions=opinions)
    found = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    (pair,) = [link for link in found if "keys" in link]
    assert pair["keys"] == ["Artist", "User"] and pair["relation"] == "one_to_many"
    assert pair["one_row_per_key"] == by_name["opinions"] and pair["shared"] == 1.0
    first = call(env, "propose_first_join", {"project_id": env.b.id, "target": "Rating"})
    assert first["dataset_id"] == by_name["ratings"]
    assert first["config"]["other_dataset_id"] == by_name["opinions"]
    assert first["config"]["keys"] == ["Artist", "User"] and first["config"]["summarize"] is False


def test_find_table_links_does_not_link_the_same_rows_or_other_days_by_two_columns(env):
    ratings, _ = _ratings_and_opinions()
    pairs = ratings[["User", "Artist"]].drop_duplicates()
    rng = np.random.default_rng(1)
    days = pd.DataFrame({"store": np.repeat(range(50), 40), "day": np.tile(range(40), 50)})
    later = days.assign(day=days.day + 100)  # other days: no pair of store and day shared
    _ingest(
        env,
        env.b,
        # the same pairs, one row each, in two files that repeat another column too
        copy_a=pairs.assign(a=rng.normal(size=len(pairs))),
        copy_b=pairs.assign(a=rng.normal(size=len(pairs)), b=rng.normal(size=len(pairs))),
        sales=pd.concat([days] * 2).assign(n=1),
        forecast=later,
    )
    found = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert [link for link in found if "keys" in link] == []


def _yearly_and_reference(rows_per_name=5):
    """A yearly table of 150 countries over 5 years, 30 of them spelt otherwise than in a
    reference table of 200 countries over 80 years: one row per country and year on both sides,
    no other column in common."""
    rng = np.random.default_rng(0)
    names = [f"c{i:03d}" for i in range(200)]
    spelt = names[:120] + [f"other {i}" for i in range(30)]
    yearly = pd.DataFrame(
        [(c, y) for y in range(2015, 2015 + rows_per_name) for c in spelt],
        columns=["country", "year"],
    ).assign(score=lambda d: rng.normal(5, 1, len(d)))
    reference = pd.DataFrame(
        [(c, y) for c in names for y in range(1950, 2030)], columns=["country", "year"]
    ).assign(gdp=lambda d: rng.lognormal(8, 1, len(d)))
    return yearly, reference


def test_find_table_links_links_two_tables_with_one_row_each_and_no_other_column_in_common(env):
    yearly, reference = _yearly_and_reference()
    by_name = _ingest(env, env.b, yearly=yearly, reference=reference)
    found = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    (pair,) = [link for link in found if "keys" in link]
    assert pair["keys"] == ["country", "year"] and pair["relation"] == "one_to_one"
    assert pair["one_row_per_key"] == by_name["reference"] and pair["shared"] == 0.8
    first = call(env, "propose_first_join", {"project_id": env.b.id, "target": "score"})
    assert first["dataset_id"] == by_name["yearly"]
    assert first["config"]["other_dataset_id"] == by_name["reference"]
    assert first["config"]["keys"] == ["country", "year"] and first["config"]["summarize"] is False


def test_find_table_links_links_two_files_that_split_the_columns_of_the_same_pairs(env):
    ratings, _ = _ratings_and_opinions()
    pairs = ratings[["User", "Artist"]].drop_duplicates()
    rng = np.random.default_rng(1)
    by_name = _ingest(
        env,
        env.b,
        left=pairs.assign(a=rng.normal(size=len(pairs))),
        right=pairs.assign(b=rng.normal(size=len(pairs))),
    )
    found = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    (pair,) = [link for link in found if "keys" in link]
    assert pair["keys"] == ["Artist", "User"] and pair["relation"] == "one_to_one"
    assert pair["datasets"] == [by_name["left"], by_name["right"]] and pair["shared"] == 1.0
    assert pair["one_row_per_key"] == by_name["left"]  # as long: the first of the two
    first = call(env, "propose_first_join", {"project_id": env.b.id, "target": "a"})
    assert first["dataset_id"] == by_name["left"]
    assert first["config"]["other_dataset_id"] == by_name["right"]
    assert first["config"]["keys"] == ["Artist", "User"] and first["config"]["summarize"] is False


def test_find_table_links_does_not_link_one_row_each_when_another_column_repeats(env):
    yearly, reference = _yearly_and_reference()
    _ingest(env, env.b, yearly=yearly.assign(gdp=1.0), reference=reference)
    assert [link for link in call(env, "find_table_links", {"project_id": env.b.id})["links"]
            if "keys" in link] == []  # fmt: skip


def test_find_table_links_puts_a_link_by_name_before_one_by_values(env):
    codes = [f"s{i:03d}" for i in range(120)]
    customers = pd.DataFrame({"cid": range(1, 121), "serial": codes})
    orders = pd.DataFrame(
        {"cid": [i % 120 + 61 for i in range(360)], "unit": [codes[i % 120] for i in range(360)]}
    )
    _ingest(env, env.b, customers=customers, orders=orders)
    links = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert [link.get("basis") for link in links] == [None, "values"]
    assert links[0]["shared"] < links[1]["shared"] == 1.0


def test_find_table_links_says_what_it_did_not_examine(env, monkeypatch):
    frame = pd.DataFrame({"k": range(30), "v": range(30)})
    for i in range(3):
        ingest.ingest_batches(env.storage, env.conn, env.b.id, f"d{i}", DatasetType.TRAIN, [frame])
    monkeypatch.setattr(builtin, "_LINK_DATASETS", 2)
    found = call(env, "find_table_links", {"project_id": env.b.id})
    assert found["n_datasets_not_examined"] == 2 and len(found["datasets"]) == 2  # b has 4
    monkeypatch.setattr(builtin, "_LINK_DATASETS", 8)
    monkeypatch.setattr(builtin, "_LINK_SECS", -1.0)
    found = call(env, "find_table_links", {"project_id": env.b.id})
    assert found["truncated"] is True and found["links"] == []


def test_find_table_links_ignores_constant_float_and_barely_shared_columns(env):
    one = pd.DataFrame({"k": range(40), "f": [0.5 * i for i in range(40)], "c": ["x"] * 40})
    two = pd.DataFrame({"k": range(30, 70), "f": [0.5 * i for i in range(40)], "c": ["x"] * 40})
    for name, frame in (("one", one), ("two", two)):
        ingest.ingest_batches(env.storage, env.conn, env.b.id, name, DatasetType.TRAIN, [frame])
    found = call(env, "find_table_links", {"project_id": env.b.id})
    assert found["links"] == []  # k shares 25% of its values, f is a float, c is constant


def _stores_and_sales(env, project):
    stores = pd.DataFrame({"shop": range(1, 55), "city": ["a", "b", "c"] * 18})
    sales = pd.DataFrame(
        {"store_nbr": [i % 54 + 1 for i in range(300)], "units": range(1000, 1300)}
    )
    return _ingest(env, project, sales=sales, stores=stores)


class Asked:
    """A model that answers a tool's question with ``links`` and keeps the questions."""

    def __init__(self, links):
        self.links, self.questions = links, []

    def __call__(self, question, tool):
        self.questions.append((question, tool["function"]["name"]))
        return None if self.links is None else {"links": self.links}


def _fresh(env):
    return projects.create_project(env.conn, env.users.owner, "Shops")


def _pair(table_a, column_a, table_b, column_b):
    return {"table_a": table_a, "column_a": column_a, "table_b": table_b, "column_b": column_b}


def test_find_table_links_asks_the_model_about_a_dataset_no_link_reaches(env):
    project = _fresh(env)
    by_name = _stores_and_sales(env, project)
    asked = Asked([_pair("stores", "shop", "sales", "store_nbr")])  # either order
    found = call(env, "find_table_links", {"project_id": project.id}, ask_model=asked)
    (link,) = found["links"]
    assert link["datasets"] == [by_name["sales"], by_name["stores"]]
    assert link["columns"] == ["store_nbr", "shop"] and link["basis"] == "meaning"
    assert link["relation"] == "one_to_many" and link["one_row_per_key"] == by_name["stores"]
    ((question, tool),) = asked.questions
    assert tool == "report_links" and "sales, stores" in question and "shop" in question
    assert call(env, "find_table_links", {"project_id": project.id})["links"] == []  # no model


def test_find_table_links_does_not_ask_when_the_names_linked_every_dataset(env):
    project = _fresh(env)
    customers = pd.DataFrame({"id": range(1, 61), "city": ["a", "b", "c"] * 20})
    orders = pd.DataFrame({"customer_id": [i % 60 + 1 for i in range(200)], "total": range(200)})
    _ingest(env, project, customers=customers, orders=orders)
    asked = Asked([])
    found = call(env, "find_table_links", {"project_id": project.id}, ask_model=asked)
    assert [link["basis"] for link in found["links"]] == ["table_id"] and asked.questions == []


def test_find_table_links_asks_about_a_dataset_with_only_repeating_links(env):
    project = _fresh(env)
    facts = pd.DataFrame({"k": [i % 40 for i in range(120)], "u": range(120)})
    more = pd.DataFrame({"k": [i % 40 for i in range(80)], "v": range(80)})
    _ingest(env, project, facts=facts, more=more)
    asked = Asked([])
    found = call(env, "find_table_links", {"project_id": project.id}, ask_model=asked)
    assert [link["relation"] for link in found["links"]] == ["many_to_many"]
    assert len(asked.questions) == 1


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        [_pair("stores", "shop", "stores", "city")],  # one dataset
        [_pair("stores", "no such", "sales", "store_nbr")],  # a column that is not there
        [_pair("shops", "shop", "sales", "store_nbr")],  # a dataset that is not there
        [_pair("sales", "units", "stores", "shop")],  # values that do not overlap
        [_pair("sales", "store_nbr", "stores", "city")],  # a column of another kind
        ["stores.shop = sales.store_nbr", 3, {"table_a": "stores"}],  # not pairs
    ],
)
def test_find_table_links_drops_what_the_model_got_wrong(env, answer):
    project = _fresh(env)
    _stores_and_sales(env, project)
    found = call(env, "find_table_links", {"project_id": project.id}, ask_model=Asked(answer))
    assert found["links"] == []


def test_find_table_links_does_not_take_two_repeating_columns_for_one_key(env):
    project = _fresh(env)
    one = pd.DataFrame({"grade": [i % 30 for i in range(120)], "u": range(120)})
    two = pd.DataFrame({"level": [i % 30 for i in range(90)], "q": range(90)})
    _ingest(env, project, one=one, two=two)
    found = call(
        env,
        "find_table_links",
        {"project_id": project.id},
        ask_model=Asked([_pair("one", "grade", "two", "level")]),
    )
    assert found["links"] == []


def test_find_table_links_wants_most_values_of_the_other_column_in_the_asked_key(env):
    project = _fresh(env)
    parents = pd.DataFrame({"member": range(1, 101), "name": [f"n{i}" for i in range(100)]})
    # 1,000 distinct values, 100 of them members: 10% of the column, above the 5% floor
    visits = pd.DataFrame({"person": [i % 1000 + 1 for i in range(3000)], "n": range(3000)})
    _ingest(env, project, parents=parents, visits=visits)
    found = call(
        env,
        "find_table_links",
        {"project_id": project.id},
        ask_model=Asked([_pair("parents", "member", "visits", "person")]),
    )
    assert found["links"] == []


def test_find_table_links_does_not_ask_about_a_test_dataset_or_names_all_shared(env):
    project = _fresh(env)
    train = pd.DataFrame({"a": range(1, 41), "b": range(41, 81)})
    test = pd.DataFrame({"a": range(200, 240), "b": range(300, 340)})
    ingest.ingest_batches(env.storage, env.conn, project.id, "t1", DatasetType.TRAIN, [train])
    ingest.ingest_batches(env.storage, env.conn, project.id, "t2", DatasetType.TEST, [test])
    asked = Asked([])
    call(env, "find_table_links", {"project_id": project.id}, ask_model=asked)
    assert asked.questions == []  # t2 is a test set; every name of t1 is in t2


def test_find_table_links_asks_about_train_datasets_only(env):
    project = _fresh(env)
    train = pd.DataFrame({"id": range(1, 41), "f": range(40), "label": ["a", "b"] * 20})
    test = pd.DataFrame({"id": range(100, 140), "f": range(40), "extra": range(40)})
    ingest.ingest_batches(env.storage, env.conn, project.id, "t1", DatasetType.TRAIN, [train])
    ingest.ingest_batches(env.storage, env.conn, project.id, "t2", DatasetType.TEST, [test])
    asked = Asked([_pair("t1", "label", "t2", "extra")])
    found = call(env, "find_table_links", {"project_id": project.id}, ask_model=asked)
    assert asked.questions == [] and all("basis" not in x for x in found["links"])


def test_find_table_links_takes_table_names_in_any_case_and_refuses_hidden_columns(env):
    project = _fresh(env)
    _stores_and_sales(env, project)
    found = call(
        env,
        "find_table_links",
        {"project_id": project.id},
        ask_model=Asked([_pair("Stores", "SHOP", "SALES", "Store_Nbr")]),
    )
    assert [x["basis"] for x in found["links"]] == ["meaning"]
    # a name that another dataset also has was left out of the question: it is not taken, though
    # its values would agree
    other = _fresh(env)
    sales = pd.DataFrame({"id": [i % 54 + 1 for i in range(300)], "u": range(300)})
    stores = pd.DataFrame({"id": range(1000, 1054), "shop": range(1, 55)})
    _ingest(env, other, sales=sales, stores=stores)
    hidden = Asked([_pair("sales", "id", "stores", "shop")])
    found = call(env, "find_table_links", {"project_id": other.id}, ask_model=hidden)
    assert len(hidden.questions) == 1
    assert all(x.get("basis") != "meaning" for x in found["links"])


def test_find_table_links_does_not_take_two_row_numbers_for_one_key(env):
    project = _fresh(env)
    one = pd.DataFrame({"row_a": range(500), "p": [f"p{i}" for i in range(500)]})
    two = pd.DataFrame({"row_b": range(300), "q": [f"q{i}" for i in range(300)]})
    _ingest(env, project, one=one, two=two)
    found = call(
        env,
        "find_table_links",
        {"project_id": project.id},
        ask_model=(asked := Asked([_pair("one", "row_a", "two", "row_b")])),
    )
    assert found["links"] == [] and len(asked.questions) == 1


def test_listing_follows_permissions(env):
    owner = call(env, "list_projects", {})
    assert owner["_data_notice"] == DATA_NOTICE
    by_id = {p["id"]: p for p in owner["projects"]}
    assert by_id[env.a.id] == {
        "id": env.a.id,
        "name": "Project A",
        "access": "owner",
        "n_datasets": 1,
        "n_models": 1,
    }
    assert {p["id"]: p["access"] for p in owner["projects"]} == {
        env.a.id: "owner",
        env.b.id: "owner",
    }

    viewer = call(env, "list_projects", {}, user=env.users.viewer)
    assert [(p["id"], p["access"]) for p in viewer["projects"]] == [(env.a.id, "viewer")]
    admin = call(env, "list_projects", {}, user=env.users.admin)
    assert {p["access"] for p in admin["projects"]} == {"admin"}
    assert call(env, "list_projects", {}, user=env.users.outsider)["projects"] == []

    outsider = ToolContext(env.conn, env.storage, env.users.outsider)
    for name in ("list_datasets", "list_models"):
        with pytest.raises(ToolError, match=NOT_ALLOWED):
            call_tool(name, {"project_id": env.a.id}, outsider)
        with pytest.raises(ToolError, match=NOT_ALLOWED):
            call_tool(name, {"project_id": "no-such-project"}, outsider)
    datasets = call(env, "list_datasets", {"project_id": env.a.id}, user=env.users.viewer)
    assert datasets["datasets"] == [
        {"id": env.ds_a.id, "name": "alpha", "type": "train", "n_rows": 30, "n_cols": 2}
    ]
    listed = call(env, "list_models", {"project_id": env.a.id}, user=env.users.viewer)["models"]
    assert listed == [
        {
            "id": env.model_a.id,
            "name": "model-a",
            "task": "classification",
            "target": "label",
            "dataset_id": env.ds_a.id,
            "best_model": "Ensemble",
        }
    ]


def test_project_scope_refuses_other_projects(env):
    kw = {"project_id": env.a.id}
    refused = [
        ("describe_dataset", {"dataset_id": env.ds_b.id}),
        ("get_leaderboard", {"model_id": env.model_b.id}),
        ("get_feature_importance", {"model_id": env.model_b.id}),
        ("get_model_diagnostics", {"model_id": env.model_b.id}),
        ("get_partial_dependence", {"model_id": env.model_b.id, "column": "x"}),
        ("list_datasets", {"project_id": env.b.id}),
        ("list_models", {"project_id": env.b.id}),
        ("get_training_events", {"job_id": env.job_b.id}),
        ("get_training_events", {"job_id": env.job_none.id}),
        ("propose_training_config", {"dataset_id": env.ds_b.id, "target": "label"}),
    ]
    for name, args in refused:
        with pytest.raises(ToolError, match=NOT_ALLOWED):
            call(env, name, args, **kw)
    # the same calls without a scope: the owner may read the project's objects
    assert call(env, "describe_dataset", {"dataset_id": env.ds_b.id})["dataset"]["id"]
    assert call(env, "get_leaderboard", {"model_id": env.model_b.id})["model"]["id"]
    assert call(env, "list_datasets", {"project_id": env.b.id})["datasets"]

    assert [p["id"] for p in call(env, "list_projects", {}, **kw)["projects"]] == [env.a.id]
    assert call(env, "describe_dataset", {"dataset_id": env.ds_a.id}, **kw)["dataset"]["id"]
    assert call(env, "list_datasets", {"project_id": env.a.id}, **kw)["datasets"]

    # an admin is held to the scope too, and a project-less job is never reachable
    with pytest.raises(ToolError, match=NOT_ALLOWED):
        call(env, "get_training_events", {"job_id": env.job_none.id}, env.users.admin, **kw)
    assert call(env, "get_training_events", {"job_id": env.job_none.id}, env.users.admin)["job"]

    # losing read access ends the scope's reach
    projects.unshare_project(env.conn, env.users.owner, env.a.id, "viewer")
    viewer = ToolContext(env.conn, env.storage, env.users.viewer, project_id=env.a.id)
    assert call_tool("list_projects", {}, viewer)["projects"] == []
    with pytest.raises(ToolError, match=NOT_ALLOWED):
        call_tool("list_datasets", {"project_id": env.a.id}, viewer)


def test_listing_names_are_cleaned(env):
    result = call(env, "list_datasets", {"project_id": env.b.id})
    assert result["_data_notice"] == DATA_NOTICE
    assert result["datasets"][0]["name"] == "a <script>x</script> b"
    projects.create_project(env.conn, env.users.owner, "p\nq\tr")
    names = [p["name"] for p in call(env, "list_projects", {})["projects"]]
    assert "p q r" in names
    add_model(env.conn, env.b, env.ds_b, "m\n<b>x</b>")
    assert "m <b>x</b>" in [
        m["name"] for m in call(env, "list_models", {"project_id": env.b.id})["models"]
    ]


def test_listings_are_cut(env, monkeypatch):
    for i in range(3):
        projects.create_project(env.conn, env.users.owner, f"extra {i}")
        ingest.ingest_batches(
            env.storage,
            env.conn,
            env.b.id,
            f"more {i}",
            DatasetType.TRAIN,
            [pd.DataFrame({"x": [1]})],
        )
        add_model(env.conn, env.b, env.ds_b, f"more {i}")
    monkeypatch.setattr("fione.tools.builtin._MAX_PROJECTS", 3)
    monkeypatch.setattr("fione.tools.builtin._MAX_DATASETS", 2)
    monkeypatch.setattr("fione.tools.builtin._MAX_MODELS", 2)
    projects_ = call(env, "list_projects", {})
    assert len(projects_["projects"]) == 3 and projects_["truncated_lists"] == ["projects"]
    datasets = call(env, "list_datasets", {"project_id": env.b.id})
    assert len(datasets["datasets"]) == 2 and datasets["truncated_lists"] == ["datasets"]
    listed = call(env, "list_models", {"project_id": env.b.id})
    assert len(listed["models"]) == 2 and listed["truncated_lists"] == ["models"]
    # the rest is counted, as describe_dataset does for the columns it leaves out
    assert projects_["n_more_projects"] == 5 - 3  # a, b and three extras
    assert datasets["n_more_datasets"] == 4 - 2
    assert listed["n_more_models"] == 4 - 2


def test_the_access_label_is_the_effective_level(env):
    """A global viewer is held to viewer even in a project they own; an administrator who
    owns a project is its owner; one who has no part in it is labelled admin."""
    maker = auth.create_user(env.conn, "maker", "pw-maker-1", Role.EDITOR)
    mine = projects.create_project(env.conn, maker, "Maker's")
    assert call(env, "list_projects", {}, user=maker)["projects"][0]["access"] == "owner"
    auth.set_role(env.conn, maker.id, Role.VIEWER)
    demoted = auth.get_user(env.conn, maker.id)
    assert [p["access"] for p in call(env, "list_projects", {}, user=demoted)["projects"]] == [
        "viewer"
    ]
    boss = projects.create_project(env.conn, env.users.admin, "Admin's")
    labels = {
        p["id"]: p["access"]
        for p in call(env, "list_projects", {}, user=env.users.admin)["projects"]
    }
    assert labels[boss.id] == "owner" and labels[mine.id] == "admin"


def test_log_names_the_channel(env, caplog):
    with caplog.at_level(logging.INFO, logger="fione.tools"):
        call(env, "list_projects", {}, via="mcp")
        call(env, "list_projects", {})
    lines = [r.getMessage() for r in caplog.records if r.name == "fione.tools"]
    assert "via=mcp" in lines[0] and "via=test" in lines[1]


def _two_tables(env, project, other_rows=None):
    keys = pd.DataFrame({"Id": range(1, 41), "label": ["a", "b"] * 20})
    events = pd.DataFrame(
        {"id": [i % 40 + 1 for i in range(120)], "amount": range(120), "tag": ["t"] * 120}
    )
    if other_rows is not None:
        events = events.iloc[:other_rows]
    for name, frame in (("keys", keys), ("events", events)):
        ingest.ingest_batches(env.storage, env.conn, project.id, name, DatasetType.TRAIN, [frame])
    return {d.name: d for d in projects.list_datasets(env.conn, project.id)}


def test_propose_join_returns_the_parameters_of_a_join(env):
    by_name = _two_tables(env, env.a)
    args = {"dataset_id": by_name["keys"].id, "other_dataset_id": by_name["events"].id}
    found = call(env, "propose_join", {**args, "key": "Id", "other_key": "id", "notes": "why"})
    assert found["proposal"] is True and found["kind"] == "join" and found["rationale"] == "why"
    assert found["config"] == {
        "other_dataset_id": by_name["events"].id,
        "key": "Id",
        "other_key": "id",
        "summarize": False,
        "columns": [],
    }
    # the events repeat their key: asked for as they are, the join would be refused
    assert [w["code"] for w in found["warnings"]] == ["join_key_repeats"]
    found = call(
        env,
        "propose_join",
        {
            **args,
            "key": "Id",
            "other_key": "id",
            "summarize": True,
            "columns": "amount, tag,amount",
        },
    )
    assert found["config"]["columns"] == ["amount", "tag"] and found["warnings"] == []


def test_propose_join_by_several_key_columns(env):
    sales = pd.DataFrame(
        {"Shop": [i % 4 for i in range(80)], "Item": [i % 5 for i in range(80)], "n": range(80)}
    )
    history = pd.DataFrame(
        {
            "shop": [s for s in range(4) for _ in range(5)],
            "item": list(range(5)) * 4,
            "m": range(20),
        }
    )
    by_name = _ingest(env, env.b, sales=sales, history=history)
    args = {"dataset_id": by_name["sales"], "other_dataset_id": by_name["history"]}
    found = call(env, "propose_join", {**args, "key": "Shop, Item", "other_key": "shop,item"})
    assert found["config"] == {
        "other_dataset_id": by_name["history"],
        "key": "",
        "keys": ["Shop", "Item"],
        "other_key": "",
        "other_keys": ["shop", "item"],
        "summarize": False,
        "columns": [],
    }
    # each pair is once in the history: nothing to warn about, though each column alone repeats
    assert found["warnings"] == []
    single = call(env, "propose_join", {**args, "key": "Shop", "other_key": "shop"})
    assert [w["code"] for w in single["warnings"]] == ["join_key_repeats"]
    assert "keys" not in single["config"]
    with pytest.raises(ToolError, match="names a column twice"):
        call(env, "propose_join", {**args, "key": "Shop,Shop"})
    with pytest.raises(ToolError, match="same number"):
        call(env, "propose_join", {**args, "key": "Shop,Item", "other_key": "shop"})
    with pytest.raises(ToolError, match="name the key"):
        call(env, "propose_join", args)


def _shop(env):
    customers = pd.DataFrame({"id": range(1, 61), "churned": [0, 1, 0] * 20})
    orders = pd.DataFrame({"id": range(100, 220), "customer_id": [i % 60 + 1 for i in range(120)]})
    items = pd.DataFrame({"order_id": [100 + i % 120 for i in range(300)], "qty": range(300)})
    return _ingest(env, env.b, items=items, orders=orders, customers=customers)


def test_propose_first_join_starts_from_the_dataset_with_the_column_to_predict(env):
    by_name = _shop(env)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "Churned"})
    assert found["proposal"] is True and found["kind"] == "join"
    assert found["dataset_id"] == by_name["customers"]
    assert found["config"] == {
        "other_dataset_id": by_name["orders"],
        "key": "id",
        "other_key": "customer_id",
        "summarize": True,  # the orders repeat their customer
        "columns": [],
    }
    assert found["warnings"] == []
    with pytest.raises(ToolError, match=NOT_ALLOWED):
        call(
            env,
            "propose_first_join",
            {"project_id": env.b.id, "target": "x"},
            user=env.users.outsider,
        )


def _scored(env):
    """customers, visits, train and then test: both of the last hold the column to predict, empty
    in the test data."""
    customers = pd.DataFrame({"customer_id": range(1, 91), "age": [i % 7 for i in range(90)]})
    visits = pd.DataFrame({"customer_id": [i % 90 + 1 for i in range(360)], "spend": range(360)})
    train = pd.DataFrame({"customer_id": range(1, 61), "score": [1500 + i for i in range(60)]})
    new = pd.DataFrame({"customer_id": range(61, 91), "score": [float("nan")] * 30})
    _ingest(env, env.b, customers=customers, visits=visits, train=train)
    ingest.ingest_batches(env.storage, env.conn, env.b.id, "test", DatasetType.TEST, [new])
    return train, new, {d.name: d.id for d in projects.list_datasets(env.conn, env.b.id)}


def test_propose_first_join_starts_from_the_training_data_when_the_test_data_has_the_column_too(
    env,
):
    train, new, by_name = _scored(env)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "score"})
    assert found["dataset_id"] == by_name["train"]
    first = found["config"]["other_dataset_id"]
    assert first in (by_name["customers"], by_name["visits"])
    second = by_name["customers"] + by_name["visits"] - first
    # the join is repeated on the test data; a Join job stores that as training data too
    joined = _joined(env, by_name["train"], first, train.assign(extra=1), "train_joined")
    repeated = _joined(env, by_name["test"], first, new.assign(extra=1), "test_joined")
    # the next table is joined into the joined training data first
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "score"})
    assert found["dataset_id"] == joined
    assert found["config"]["other_dataset_id"] == second
    # a column added to the joined test data does not make it training data either
    _made(env, "calc", repeated, new.assign(extra=1, double=2), "test_added")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "score"})
    assert found["dataset_id"] == joined
    assert found["config"]["other_dataset_id"] == second


@pytest.mark.parametrize("table", ["customers", "visits"])
def test_propose_first_join_offers_the_training_data_a_table_joined_into_the_test_data(env, table):
    train, new, by_name = _scored(env)
    other = by_name["customers"] + by_name["visits"] - by_name[table]
    _joined(env, by_name["test"], by_name[table], new.assign(extra=1), "test_joined")
    offered = set()
    base, made = by_name["train"], train
    for step in range(2):
        found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "score"})
        assert found["dataset_id"] == base
        offered.add(found["config"]["other_dataset_id"])
        made = made.assign(**{f"extra{step}": 1})
        base = _joined(env, base, found["config"]["other_dataset_id"], made, f"train_{step}")
    assert offered == {by_name[table], other}


def test_propose_first_join_looks_up_the_one_row_per_key_side_of_a_fact_table(env):
    by_name = _shop(env)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "qty"})
    # the items hold the column to predict: the orders are looked up, not summarized into one row
    assert found["dataset_id"] == by_name["items"]
    assert found["config"]["other_dataset_id"] == by_name["orders"]
    assert found["config"]["key"] == "order_id" and found["config"]["other_key"] == "id"
    assert found["config"]["summarize"] is False and found["warnings"] == []


def test_propose_first_join_does_not_summarize_a_one_to_one_link(env):
    left = pd.DataFrame({"k": range(1, 61), "a": range(60)})
    right = pd.DataFrame({"k": range(1, 61), "b": range(60)})
    by_name = _ingest(env, env.b, left=left, right=right)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "b"})
    assert found["dataset_id"] == by_name["right"]
    assert found["config"]["other_dataset_id"] == by_name["left"]
    assert found["config"]["summarize"] is False and found["config"]["other_key"] == ""


def test_propose_first_join_does_not_join_on_the_column_to_predict(env):
    classes = ["a", "b", "c", "d"]
    users = pd.DataFrame({"id": range(1, 81), "dest": [classes[i % 4] for i in range(80)]})
    described = pd.DataFrame({"dest": classes, "width": [3.5, 1.5, 9.0, 4.0]})
    visits = pd.DataFrame({"user_id": [i % 80 + 1 for i in range(400)], "secs": range(400)})
    by_name = _ingest(env, env.b, users=users, described=described, visits=visits)
    links = call(env, "find_table_links", {"project_id": env.b.id})["links"]
    assert any(link.get("column") == "dest" for link in links)  # the link is found
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "Dest"})
    # the table of classes is not joined (its columns follow from the answer): the visits are
    assert found["dataset_id"] == by_name["users"]
    assert found["config"]["other_dataset_id"] == by_name["visits"]
    assert found["config"]["key"] == "id" and found["config"]["other_key"] == "user_id"


def _joined(env, base_id, other_id, frame, name):
    """The dataset a done Join job of ``other_id`` into ``base_id`` made, holding ``frame``."""
    made = ingest.ingest_batches(env.storage, env.conn, env.b.id, name, DatasetType.TRAIN, [frame])
    payload = {"module_id": "join", "dataset_id": base_id, "params": {"other_dataset_id": other_id}}
    job = store.enqueue(env.conn, "module", env.b.id, env.users.owner.id, payload)
    assert store.claim_job(env.conn, job.id, "token")
    store.finish_job(env.conn, job.id, JobStatus.DONE, result={"dataset_id": made.id})
    return made.id


def test_propose_first_join_goes_on_from_the_joined_dataset(env):
    by_name = _shop(env)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "qty"})
    assert (found["dataset_id"], found["config"]["other_dataset_id"]) == (
        by_name["items"],
        by_name["orders"],
    )
    items = pd.DataFrame({"order_id": [100 + i % 120 for i in range(300)], "qty": range(300)})
    joined = items.assign(customer_id=lambda d: (d.order_id - 100) % 60 + 1)
    made = _joined(env, by_name["items"], by_name["orders"], joined, "items_orders")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "qty"})
    # the joined dataset is the base, and the customers come next, not the orders again
    assert found["dataset_id"] == made
    assert found["config"]["other_dataset_id"] == by_name["customers"]
    assert found["config"]["key"] == "customer_id" and found["config"]["other_key"] == "id"


def _made(env, module_id, source_id, frame, name, kind=DatasetType.TRAIN):
    """The dataset a done module job made from ``source_id``, holding ``frame``."""
    made = ingest.ingest_batches(env.storage, env.conn, env.b.id, name, kind, [frame])
    payload = {"module_id": module_id, "dataset_id": source_id, "params": {}}
    job = store.enqueue(env.conn, "module", env.b.id, env.users.owner.id, payload)
    assert store.claim_job(env.conn, job.id, "token")
    store.finish_job(env.conn, job.id, JobStatus.DONE, result={"dataset_id": made.id})
    return made.id


def _cases(env):
    cases = pd.DataFrame({"case_id": range(60), "kind": ["a", "b", "c"] * 20})
    steps = pd.DataFrame(
        {"case_id": [i % 60 for i in range(600)], "level": [i / 600 for i in range(600)]}
    )
    return cases, steps, _ingest(env, env.b, cases=cases, steps=steps)


def test_propose_first_join_takes_the_dataset_a_module_added_columns_to(env):
    cases, steps, by_name = _cases(env)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["config"]["other_dataset_id"] == by_name["steps"]
    # a column added with Calc, then another: the join takes the last, with both
    double = _made(env, "calc", by_name["steps"], steps.assign(d=steps.level * 2), "double")
    both = steps.assign(d=steps.level * 2, t=steps.level * 3)
    triple = _made(env, "calc", double, both, "triple")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["dataset_id"] == by_name["cases"]
    assert found["config"]["other_dataset_id"] == triple
    # a part of the rows (Slice rows, Split) does not take the place of the whole
    _made(env, "rslice", triple, both.iloc[:300], "first_half")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["config"]["other_dataset_id"] == triple
    # and the base with a column added is the base
    odd = _made(env, "calc", by_name["cases"], cases.assign(odd=cases.case_id % 2), "odd")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert (found["dataset_id"], found["config"]["other_dataset_id"]) == (odd, triple)


def test_the_dataset_a_module_added_columns_to_counts_past_a_deleted_step(env):
    _, steps, by_name = _cases(env)
    double = _made(env, "calc", by_name["steps"], steps.assign(d=steps.level), "double")
    triple = _made(env, "calc", double, steps.assign(d=steps.level, t=steps.level), "triple")
    projects.delete_dataset(env.conn, env.storage, double)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["config"]["other_dataset_id"] == triple


def test_the_datasets_a_module_replaced_take_no_place_in_the_search(env, monkeypatch):
    monkeypatch.setattr(builtin, "_LINK_DATASETS", 3)  # the first dataset, cases and one of steps
    _, steps, by_name = _cases(env)
    double = _made(env, "calc", by_name["steps"], steps.assign(d=steps.level), "double")
    triple = _made(env, "calc", double, steps.assign(d=steps.level, t=steps.level), "triple")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["config"]["other_dataset_id"] == triple


def test_a_prediction_with_the_same_rows_does_not_take_the_place_of_its_input(env):
    _, steps, by_name = _cases(env)
    _made(
        env, "kmeans_predict", by_name["steps"], steps.assign(c=0), "clusters", DatasetType.PREDICT
    )
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["config"]["other_dataset_id"] == by_name["steps"]


def test_a_join_then_a_column_added_goes_on_to_the_next_table(env):
    by_name = _shop(env)
    items = pd.DataFrame({"order_id": [100 + i % 120 for i in range(300)], "qty": range(300)})
    joined = items.assign(customer_id=lambda d: (d.order_id - 100) % 60 + 1)
    made = _joined(env, by_name["items"], by_name["orders"], joined, "items_orders")
    more = _made(env, "calc", made, joined.assign(half=joined.qty / 2), "items_orders_half")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "qty"})
    # the fuller joined dataset is the base, and the customers come next, not the orders again
    assert found["dataset_id"] == more
    assert found["config"]["other_dataset_id"] == by_name["customers"]


def test_a_fuller_dataset_that_links_nowhere_leaves_the_join_to_the_one_it_came_from(env):
    _, steps, by_name = _cases(env)
    # the key is gone from the copy (a dataset made with the same rows keeps every column; here
    # the copy holds its key under a name no link matches, as a rename would leave it)
    copy = steps.rename(columns={"case_id": "zz"}).assign(case_id=-1, d=1.0)
    _made(env, "calc", by_name["steps"], copy, "copy")
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "kind"})
    assert found["config"]["other_dataset_id"] == by_name["steps"]


def test_a_joined_dataset_the_search_does_not_read_still_keeps_its_base_from_a_rejoin(
    env, monkeypatch
):
    monkeypatch.setattr(builtin, "_LINK_DATASETS", 3)  # the joined dataset is the fourth
    by_name = _shop(env)
    items = pd.DataFrame({"order_id": [100 + i % 120 for i in range(300)], "qty": range(300)})
    _joined(env, by_name["items"], by_name["orders"], items.assign(n=1), "items_orders")
    with pytest.raises(ToolError, match="joined already"):
        call(env, "propose_first_join", {"project_id": env.b.id, "target": "qty"})


def test_propose_first_join_says_when_every_link_is_joined_already(env):
    left = pd.DataFrame({"k": range(1, 61), "a": range(60)})
    right = pd.DataFrame({"k": range(1, 61), "b": range(60)})
    by_name = _ingest(env, env.b, left=left, right=right)
    _joined(env, by_name["right"], by_name["left"], right.assign(a=range(60)), "right_left")
    with pytest.raises(ToolError, match="joined already") as refused:
        call(env, "propose_first_join", {"project_id": env.b.id, "target": "b"})
    assert refused.value.code == "joined"


def test_propose_first_join_says_what_it_cannot_do(env):
    repeating = pd.DataFrame({"k": [i % 40 for i in range(120)], "a": range(120)})
    other = pd.DataFrame({"k": [i % 40 for i in range(160)], "b": range(160)})
    _ingest(env, env.b, repeating=repeating, other=other)
    with pytest.raises(ToolError, match="find_table_links"):
        call(env, "propose_first_join", {"project_id": env.b.id, "target": "a"})  # both repeat
    with pytest.raises(ToolError, match="ask the user which column"):
        call(env, "propose_first_join", {"project_id": env.b.id})
    with pytest.raises(ToolError, match="no dataset of the project has a column named"):
        call(env, "propose_first_join", {"project_id": env.b.id, "target": "nope"})


def test_propose_join_warns_about_few_matches_and_a_result_over_the_limit(env, monkeypatch):
    by_name = _two_tables(env, env.a)
    outside = pd.DataFrame({"Id": range(1000, 1040), "z": range(40)})
    ingest.ingest_batches(env.storage, env.conn, env.a.id, "outside", DatasetType.TRAIN, [outside])
    other = {d.name: d for d in projects.list_datasets(env.conn, env.a.id)}["outside"]
    found = call(
        env,
        "propose_join",
        {"dataset_id": by_name["keys"].id, "other_dataset_id": other.id, "key": "Id"},
    )
    assert [w["code"] for w in found["warnings"]] == ["join_few_matches"]
    assert found["warnings"][0]["params"] == {"share": "0"}
    monkeypatch.setattr(builtin, "MAX_OUTPUT_CELLS", 100)
    args = {"dataset_id": by_name["keys"].id, "other_dataset_id": by_name["events"].id}
    found = call(env, "propose_join", {**args, "key": "Id", "other_key": "id", "summarize": True})
    (warning,) = [w for w in found["warnings"] if w["code"] == "join_too_large"]
    assert warning["params"] == {"cells": "0", "limit": "0"}


def test_propose_join_does_not_judge_the_matching_keys_of_a_sample(env, monkeypatch):
    by_name = _two_tables(env, env.a)
    outside = pd.DataFrame({"Id": range(1000, 1040), "z": range(40)})
    ingest.ingest_batches(env.storage, env.conn, env.a.id, "outside", DatasetType.TRAIN, [outside])
    other = {d.name: d for d in projects.list_datasets(env.conn, env.a.id)}["outside"]
    args = {"dataset_id": by_name["keys"].id, "other_dataset_id": other.id, "key": "Id"}
    assert [w["code"] for w in call(env, "propose_join", args)["warnings"]] == ["join_few_matches"]
    monkeypatch.setattr(builtin, "_LINK_FULL_ROWS", 10)
    monkeypatch.setattr(builtin, "_LINK_SAMPLE_ROWS", 25)  # two samples share few keys
    assert call(env, "propose_join", args)["warnings"] == []


def test_propose_join_refuses_what_a_join_cannot_do(env):
    by_name = _two_tables(env, env.a)
    keys, events = by_name["keys"].id, by_name["events"].id
    with pytest.raises(ToolError, match="different projects"):
        call(
            env, "propose_join", {"dataset_id": keys, "other_dataset_id": env.ds_b.id, "key": "Id"}
        )
    with pytest.raises(ToolError, match="itself"):
        call(env, "propose_join", {"dataset_id": keys, "other_dataset_id": keys, "key": "Id"})
    with pytest.raises(ToolError, match="column not found in the other dataset"):
        call(env, "propose_join", {"dataset_id": keys, "other_dataset_id": events, "key": "Id"})
    args = {"dataset_id": keys, "other_dataset_id": events, "key": "Id", "other_key": "id"}
    with pytest.raises(ToolError, match="column not found in the other dataset"):
        call(env, "propose_join", {**args, "columns": "nope"})
    with pytest.raises(ToolError, match=NOT_ALLOWED):
        call(env, "propose_join", args, user=env.users.outsider)
    # a conversation of project B cannot reach project A
    with pytest.raises(ToolError, match=NOT_ALLOWED):
        call(env, "propose_join", args, project_id=env.b.id)


def test_the_run_time_need_of_a_text_grows_with_the_classes_to_tell_apart():
    dataset = SimpleNamespace(n_rows=100_000, n_cols=2)
    text = ColumnProfile("t", "text", 0.0, 90_000, None, None, None, None, mean_length=2_000.0)
    profile = SimpleNamespace(columns=[text])
    base = runtime_need_secs(dataset, profile)
    for classes in (0, 1, 2):  # two classes, a regression, and the odd cases: as before
        assert runtime_need_secs(dataset, profile, classes) == base
    assert runtime_need_secs(dataset, profile, 4) == pytest.approx(2 * base)
    assert runtime_need_secs(dataset, profile, 20) == pytest.approx(10 * base)
    assert base == pytest.approx(100_000 * 2_000 * builtin.SECS_PER_TEXT_CHAR)
    # the cells of a table with no text do not depend on the classes up to ten of them
    plain = SimpleNamespace(columns=[ColumnProfile("x", "numeric", 0.0, 9, None, None, None, None)])
    assert runtime_need_secs(dataset, plain, 10) == runtime_need_secs(dataset)
    assert builtin.class_count(pd.Series(list("abcabcd")), "classification") == 4
    assert builtin.class_count(pd.Series([1.5, 2.5, 3.5]), "regression") == 2


def _list_rows(rows, numbers, width=0):
    rng = np.random.default_rng(0)
    if width:
        cells = [
            json.dumps(rng.random((numbers // width, width)).round(3).tolist()) for _ in range(rows)
        ]
    else:
        cells = [json.dumps(rng.random(numbers).round(3).tolist()) for _ in range(rows)]
    return pd.DataFrame({"values": cells, "y": rng.integers(0, 2, rows)})


def test_the_run_time_counts_the_numbers_of_list_columns():
    def proposed(frame, rows=None):
        profile = profile_dataset(frame)
        dataset = SimpleNamespace(n_rows=rows or len(frame), n_cols=frame.shape[1])
        return builtin._runtime_secs(dataset, profile)

    # images as lists: 1,300 rows of 2 x 5,000 numbers need their list statistics judged
    images = _list_rows(200, 5_000).assign(other=lambda d: d["values"])  # profiled on a sample
    (column, *_) = profile_dataset(images).columns
    assert (column.kind, column.list_numbers) == ("list", 5_000.0)
    assert proposed(images, rows=1_300) == 780  # the floor of 120 s would judge neither of them
    # short lists need no more than the table: embedding frames, a path's points
    assert proposed(_list_rows(1_000, 1_280, width=128)) == 120
    assert proposed(_list_rows(2_000, 10)) == 120
    paths = _list_rows(2_000, 100, width=2)
    assert proposed(paths, rows=100_000) == 600  # the table alone: 540 s
    plain = pd.DataFrame({"x": np.arange(5_000.0), "y": np.arange(5_000) % 2})
    assert proposed(plain) == 120 and profile_dataset(plain).columns[0].list_numbers is None


@pytest.mark.parametrize(
    ("classes", "factor"),
    [
        (0, 1),
        (1, 1),
        (2, 1),
        (3, 1),
        (10, 1),
        (11, 1.1),
        (20, 2),
        (50, 5),
        (100, 10),
        (355, 30),
        (1000, 30),
    ],
)
def test_the_run_time_need_of_a_table_grows_with_the_classes_past_ten(classes, factor):
    # a boosting round grows one tree per class: the cells count classes / 10 times, at most 30
    dataset = SimpleNamespace(n_rows=100_000, n_cols=61)
    base = 100_000 * 60 * builtin.SECS_PER_CELL * builtin.TRIALS_WANTED
    assert runtime_need_secs(dataset, None, classes) == pytest.approx(factor * base)
    plain = SimpleNamespace(columns=[ColumnProfile("x", "numeric", 0.0, 9, None, None, None, None)])
    assert runtime_need_secs(dataset, plain, classes) == pytest.approx(factor * base)


def test_the_proposed_run_time_and_its_warning_follow_the_classes_of_a_target():
    dataset = SimpleNamespace(n_rows=50_000, n_cols=61)  # 9 minutes at two classes
    assert builtin._runtime_secs(dataset, None, 2) == builtin._runtime_secs(dataset, None, 10)
    assert builtin._runtime_secs(dataset, None, 2) == 9 * 60
    assert builtin._runtime_secs(dataset, None, 20) == 18 * 60
    assert builtin._runtime_secs(dataset, None, 50) == 30 * 60  # 45 minutes, cut at the most
    assert builtin.runtime_need_secs(dataset, None, 355) > 1.5 * builtin.MAX_RUNTIME_SECS


def test_the_run_time_need_counts_the_text_of_the_data():
    dataset = SimpleNamespace(n_rows=100_000, n_cols=3)
    text = ColumnProfile("t", "text", 0.0, 90_000, None, None, None, None, mean_length=4_000.0)
    plain = ColumnProfile("x", "numeric", 0.0, 90_000, None, None, None, None)
    cells = builtin.SHORT_TABLE_SECS  # 100,000 rows of 60 columns (1,080 s), cut at the cap
    assert runtime_need_secs(dataset) == cells
    assert runtime_need_secs(dataset, SimpleNamespace(columns=[plain])) == cells
    profile = SimpleNamespace(columns=[text, plain])
    assert runtime_need_secs(dataset, profile) == pytest.approx(
        100_000 * 4_000 * builtin.SECS_PER_TEXT_CHAR
    )
    many = SimpleNamespace(columns=[text, text, text, text])  # only the first MAX_PROSE are read
    assert runtime_need_secs(dataset, many) == pytest.approx(
        3 * 100_000 * 4_000 * builtin.SECS_PER_TEXT_CHAR
    )
    half_empty = ColumnProfile(
        "t", "text", 0.5, 90_000, None, None, None, None, mean_length=4_000.0
    )
    assert runtime_need_secs(dataset, SimpleNamespace(columns=[half_empty])) == pytest.approx(
        100_000 * 2_000 * builtin.SECS_PER_TEXT_CHAR
    )
    assert builtin._runtime_secs(dataset, profile) == min(
        builtin.MAX_RUNTIME_SECS,
        60 * math.ceil(100_000 * 4_000 * builtin.SECS_PER_TEXT_CHAR / 60),
    )


def test_a_short_table_gets_the_time_of_sixty_columns_up_to_a_cap():
    per_column = builtin.SECS_PER_CELL * builtin.TRIALS_WANTED
    # 58,000 rows of 11 columns: 313 s at 30 columns, 626 s at 60, which the cap cuts to 600 s
    eleven_columns = SimpleNamespace(n_rows=58_000, n_cols=12)
    assert runtime_need_secs(eleven_columns) == builtin.SHORT_TABLE_SECS
    assert builtin._runtime_secs(eleven_columns) == 600
    # 42,000 rows of 17 columns: 227 s at 30 columns, 454 s at 60 (8 minutes)
    seventeen_columns = SimpleNamespace(n_rows=42_000, n_cols=18)
    assert runtime_need_secs(seventeen_columns) == pytest.approx(
        42_000 * builtin.SHORT_TABLE_COLUMNS * per_column
    )
    assert builtin._runtime_secs(seventeen_columns) == 480
    # a table of 136,000 rows keeps the time of 30 columns: the cap is below it
    large = SimpleNamespace(n_rows=136_000, n_cols=14)
    assert runtime_need_secs(large) == pytest.approx(
        136_000 * builtin.MIN_EFFECTIVE_COLUMNS * per_column
    )
    # a table of 30 columns or more counts its own columns
    wide = SimpleNamespace(n_rows=58_000, n_cols=31)
    assert runtime_need_secs(wide) == pytest.approx(58_000 * 30 * per_column)
    # a small table stays at the shortest run
    tiny = SimpleNamespace(n_rows=5_000, n_cols=12)
    assert builtin._runtime_secs(tiny) == builtin.MIN_RUNTIME_SECS
    # the classes past ten scale the table's time before the cap (2 times at 20 classes)
    many = SimpleNamespace(n_rows=20_000, n_cols=12)
    assert runtime_need_secs(many, None, 20) == pytest.approx(
        2 * 20_000 * builtin.SHORT_TABLE_COLUMNS * per_column
    )
    assert runtime_need_secs(many, None, 20) < builtin.SHORT_TABLE_SECS


def test_a_table_of_few_columns_needs_the_time_of_the_least_columns_a_trial_costs(monkeypatch):
    narrow = SimpleNamespace(n_rows=867_000, n_cols=4)
    wide = SimpleNamespace(n_rows=867_000, n_cols=200)
    per_column = 867_000 * builtin.SECS_PER_CELL * builtin.TRIALS_WANTED
    assert runtime_need_secs(narrow) == pytest.approx(per_column * builtin.MIN_EFFECTIVE_COLUMNS)
    assert runtime_need_secs(wide) == pytest.approx(per_column * 199)  # its own columns
    just = SimpleNamespace(n_rows=867_000, n_cols=builtin.MIN_EFFECTIVE_COLUMNS + 1)
    assert runtime_need_secs(just) == runtime_need_secs(narrow)  # where the two meet
    assert builtin._runtime_secs(narrow) == builtin.MAX_RUNTIME_SECS
    assert runtime_need_secs(narrow) > builtin.MAX_RUNTIME_SECS * builtin.RUNTIME_SHORT_FACTOR
    # a small table stays at the shortest run
    assert (
        builtin._runtime_secs(SimpleNamespace(n_rows=1_000, n_cols=4)) == builtin.MIN_RUNTIME_SECS
    )
    # a short text column does not take the floor away; a long one is taken over it; a table of
    # nothing but text has no columns the floor counts
    short = ColumnProfile("t", "text", 0.0, 9, None, None, None, None, mean_length=6.0)
    titles = SimpleNamespace(n_rows=867_000, n_cols=4)
    assert runtime_need_secs(titles, SimpleNamespace(columns=[short])) == pytest.approx(
        runtime_need_secs(narrow)
    )
    long = ColumnProfile("t", "text", 0.0, 9, None, None, None, None, mean_length=4_000.0)
    assert runtime_need_secs(titles, SimpleNamespace(columns=[long])) == pytest.approx(
        867_000 * 4_000 * builtin.SECS_PER_TEXT_CHAR
    )
    ident = ColumnProfile("i", "id", 0.0, 100_000, None, None, None, None)
    with_id = SimpleNamespace(n_rows=100_000, n_cols=3)  # an identifier, the text and the target
    assert runtime_need_secs(with_id, SimpleNamespace(columns=[ident, short])) == pytest.approx(
        100_000 * builtin.SECS_PER_CELL * builtin.TRIALS_WANTED * 2
    )
    plain = ColumnProfile("x", "numeric", 0.0, 9, None, None, None, None)
    assert runtime_need_secs(with_id, SimpleNamespace(columns=[ident, plain])) == pytest.approx(
        builtin.SHORT_TABLE_SECS
    )  # the floor counts its one input column
    # a table of nothing but a text and the target: the floor of columns is gone, whatever the
    # text itself asks for
    only_text = SimpleNamespace(n_rows=100_000, n_cols=2)
    titles = ColumnProfile("t", "text", 0.0, 9, None, None, None, None, mean_length=40.0)
    monkeypatch.setattr(builtin, "SECS_PER_TEXT_CHAR", 0.0)
    assert runtime_need_secs(only_text, SimpleNamespace(columns=[titles])) == pytest.approx(
        100_000 * builtin.SECS_PER_CELL * builtin.TRIALS_WANTED
    )


def test_the_text_of_a_table_that_the_cells_alone_would_not_cover_sets_the_run_time():
    # 104k wines: two text columns of 30.7M characters, 14 columns. The cells ask for 10 minutes
    # (30 trials), but a text model's first trial takes about 0.15 of the run: in 600 s it had no
    # model, and the run then used nothing of the 40 words of each row.
    dataset = SimpleNamespace(n_rows=103_865, n_cols=14)
    texts = [
        ColumnProfile("description", "text", 0.0, 9, None, None, None, None, mean_length=237.0),
        ColumnProfile("title", "text", 0.0, 9, None, None, None, None, mean_length=59.0),
    ]
    profile = SimpleNamespace(columns=texts)
    cells = runtime_need_secs(dataset)
    assert cells == builtin.SHORT_TABLE_SECS  # 561 s at 30 columns, 1,122 s at 60: the cap
    need = runtime_need_secs(dataset, profile, 2)
    assert need == pytest.approx(103_865 * 296 * builtin.SECS_PER_TEXT_CHAR) and need > 1.4 * cells
    assert builtin._runtime_secs(dataset, profile, 2) == 60 * math.ceil(need / 60) >= 840
    # a table of a few thousand short texts is as before: the shortest run
    small = SimpleNamespace(n_rows=7_613, n_cols=5)
    tweets = SimpleNamespace(
        columns=[ColumnProfile("text", "text", 0.0, 9, None, None, None, None, mean_length=100.0)]
    )
    assert builtin._runtime_secs(small, tweets, 2) == builtin.MIN_RUNTIME_SECS


def test_an_uploaded_module_cannot_declare_an_object_parameter():
    from fione.schema import check_schema

    with pytest.raises(ValueError, match="unsupported type"):
        check_schema({"properties": {"x": {"type": "object"}}})


def test_propose_first_join_reads_the_joined_dataset_past_the_datasets_it_reads(env, monkeypatch):
    by_name = _shop(env)
    items = pd.DataFrame({"order_id": [100 + i % 120 for i in range(300)], "qty": range(300)})
    joined = items.assign(customer_id=lambda d: (d.order_id - 100) % 60 + 1)
    _ingest(env, env.b, notes=pd.DataFrame({"note": ["a", "b"] * 20}))
    made = _joined(env, by_name["items"], by_name["orders"], joined, "items_orders")
    # the search reads one dataset fewer than the project has: the newest, the joined one, is
    # the dataset to go on from
    every = projects.list_datasets(env.conn, env.b.id)
    monkeypatch.setattr(builtin, "_LINK_DATASETS", len(every) - 2)
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "qty"})
    assert found["dataset_id"] == made
    assert found["config"]["other_dataset_id"] == by_name["customers"]


def test_propose_first_join_reads_the_training_data_before_newer_predictions(env):
    train, new, by_name = _scored(env)
    # with the test data and the training data, more hold the column than the search leaves room
    # for beside the two tables: batch predictions of the test data keep its column to predict
    for i in range(5):
        scored = new.assign(predict=1500.0 + i)
        ingest.ingest_batches(
            env.storage, env.conn, env.b.id, f"scored{i}", DatasetType.PREDICT, [scored]
        )
    found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "score"})
    assert found["dataset_id"] == by_name["train"]
    assert found["config"]["other_dataset_id"] in (by_name["customers"], by_name["visits"])


def test_propose_first_join_joins_every_table_of_a_project_past_the_datasets_it_reads(
    env, monkeypatch
):
    cases = pd.DataFrame({"case_id": range(60), "y": [0, 1, 2] * 20})
    sides = {
        f"side{i}": pd.DataFrame(
            {"case_id": [j % 60 for j in range(120)], f"v{i}": [j * (i + 1) for j in range(120)]}
        )
        for i in range(4)
    }
    by_name = _ingest(env, env.b, cases=cases, **sides)
    monkeypatch.setattr(builtin, "_LINK_DATASETS", 3)  # fewer than the tables to join
    base, frame, joined = by_name["cases"], cases, []
    for step in range(len(sides)):
        found = call(env, "propose_first_join", {"project_id": env.b.id, "target": "y"})
        assert found["dataset_id"] == base
        other = found["config"]["other_dataset_id"]
        joined.append(other)
        frame = frame.assign(**{f"rows{step}": 2})
        base = _joined(env, base, other, frame, f"joined{step}")
    assert sorted(joined) == sorted(by_name[n] for n in sides)
    with pytest.raises(ToolError, match="joined already"):
        call(env, "propose_first_join", {"project_id": env.b.id, "target": "y"})
