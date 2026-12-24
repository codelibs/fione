import html
import re
from contextlib import closing

import numpy as np
import pandas as pd
import pytest
from test_whatif import added, connect, opened, t

from fione import i18n

SETOSA = {"goal": "maximize", "class_name": "setosa"}
LENGTH = {"use.2": "range", "min.2": "1", "max.2": "6"}


def searched(make_client, user="vi"):
    world, csrf, _ = opened(make_client, user)
    url = world.path("/projects/{p}/models/{model}/input-search")

    def post(**fields):
        held = {f"use.{i}": "hold" for i in range(4)}
        return world.client.post(url, data={"csrf_token": csrf} | held | fields)

    return world, url, post


def results(page) -> str:
    return page.text.split('id="results"')[1].split("</section>")[0]


def test_the_form_has_the_columns_and_the_training_range(make_client):
    world, url, _ = searched(make_client)
    page = world.client.get(url)
    assert page.status_code == 200
    assert 'name="min.2" inputmode="decimal" value="1.0"' in page.text
    assert '<option value="setosa"' in page.text and 'id="results"' not in page.text
    assert '<option value="versicolor" selected' not in page.text  # only two classes have a preset
    model = world.path("/projects/{p}/models/{model}")
    assert f'href="{model}/input-search"' in world.client.get(model).text


def test_a_search_shows_the_best_inputs_and_the_held_values(make_client):
    _, _, post = searched(make_client)
    page = post(**SETOSA | LENGTH)
    assert page.status_code == 200, page.text
    found = results(page)
    assert t("input_search.col.probability", name="setosa") in found and "%</strong>" in found
    assert found.count(t("input_search.typical")) == 3
    assert t("input_search.tried", n="").split(":")[0] in found  # the time limit may cut it short
    assert 'value="6"' in page.text and 'value="range" selected' in page.text


def test_fixed_values_choices_and_a_starting_row(make_client):
    _, _, post = searched(make_client)
    page = post(
        goal="closest",
        value="0.5",
        class_name="virginica",
        row="101",
        **{"use.2": "choices", "choices.2": "1.5\r\n5\r\n\r\n99", "use.3": "fixed"},
        **{"fixed.3": "7.25"},
    )
    assert page.status_code == 200, page.text
    found = results(page)
    assert "7.25" in found and "6.3" in found  # row 101 of iris: sepal length
    assert t("input_search.typical") not in found
    warned = "petal length (cm)"
    assert t("input_search.warning.outside_training", column=warned) in found


@pytest.mark.parametrize(
    ("fields", "key", "column"),
    [
        ({}, "nothing_varied", False),
        (LENGTH | {"min.2": ""}, "no_range", True),
        (LENGTH | {"min.2": "7"}, "min_over_max", True),
        ({"use.2": "choices", "choices.2": " \r\n"}, "no_choice", True),
        (LENGTH | {"goal": "closest"}, "no_value", False),
        (LENGTH | {"goal": "closest", "value": "2"}, "not_probability", False),
    ],
)
def test_a_common_mistake_is_said_without_waiting_for_a_search(make_client, fields, key, column):
    world, _, post = searched(make_client)
    lock = world.client.app.state.live_models._searching
    assert lock.acquire(blocking=False)
    try:
        page = post(**SETOSA | fields)
    finally:
        lock.release()
    assert page.status_code == 422
    said = t(f"input_search.{key}") + (" petal length (cm)" if column else "")
    assert html.escape(said) in page.text and 'name="min.2"' in page.text


def test_the_searchs_other_checks_are_shown(make_client):
    _, _, post = searched(make_client)
    page = post(**SETOSA | LENGTH | {"min.2": "1.2", "max.2": "1.8", "int.2": "1"})
    assert page.status_code == 422
    assert t("input_search.failed") in page.text and "no value from min to max" in page.text
    assert 'value="1.8"' in page.text and 'id="results"' not in page.text


def test_the_goal_decides_which_input_is_best(make_client):
    _, _, post = searched(make_client)
    choices = {"use.2": "choices", "choices.2": "1.4\n5.5"}
    best = {}
    for goal in ("maximize", "minimize"):
        page = post(**SETOSA | choices | {"goal": goal})
        row = results(page).split("<tbody>")[1].split("</tr>")[0]
        best[goal] = re.findall(r'<td class="cell-value">(.*?)</td>', row)
    assert best == {"maximize": ["1.4"], "minimize": ["5.5"]}  # short petals: setosa


def test_a_text_column_offers_its_values_and_a_number_is_predicted(make_client):
    world, csrf, _ = opened(make_client)
    x = np.random.default_rng(0).normal(size=120)
    colour = np.where(np.arange(120) % 2, "red", "blue")
    frame = pd.DataFrame({"colour": colour, "y": 10 * (colour == "red") + x})
    url = added(world, frame) + "/input-search"
    assert "blue\nred</textarea>" in world.client.get(url).text

    data = {"csrf_token": csrf, "goal": "maximize", "use.0": "choices", "choices.0": "blue\nred"}
    page = world.client.post(url, data=data)
    assert page.status_code == 200, page.text
    found = results(page)
    assert t("input_search.col.prediction") in found and "%</strong>" not in found
    first, second = found.split("<tbody>")[1].split("</tr>")[:2]
    assert ">red<" in first and ">blue<" in second


def test_whole_number_columns_and_the_positive_class_are_preset(make_client):
    world, csrf, _ = opened(make_client)
    months = np.arange(120) % 48 + 1
    score = np.linspace(0, 1, 120).round() * 1.0  # whole values, but not an integer column
    frame = pd.DataFrame(
        {"months": months, "score": score, "y": np.where(months > 24, "yes", "no")}
    )
    url = added(world, frame) + "/input-search"
    page = world.client.get(url).text
    assert 'name="min.0" inputmode="decimal" value="1"' in page
    assert 'name="max.0" inputmode="decimal" value="48"' in page
    assert re.search(r'name="int\.0" value="1" checked', page)
    assert 'name="min.1" inputmode="decimal" value="0.0"' in page
    assert not re.search(r'name="int\.1" value="1" checked', page)
    assert '<option value="yes" selected' in page

    data = {"csrf_token": csrf, "goal": "maximize", "class_name": "no"}
    data |= {"use.0": "range", "min.0": "1", "max.0": "48", "use.1": "hold"}
    page = world.client.post(url, data=data)
    assert page.status_code == 200, page.text
    assert '<option value="no" selected' in page.text  # the choice posted stays
    assert not re.search(r'name="int\.0" value="1" checked', page.text)  # so does the unticked box

    with closing(connect(world.client)) as conn, conn:
        conn.execute("UPDATE models SET dataset_id = NULL WHERE name = 'based'")
    page = world.client.get(url)  # without the training data, no column is known to be whole
    assert page.status_code == 200
    assert 'name="max.0" inputmode="decimal" value="48.0"' in page.text


def test_bad_numbers_and_rows_are_named(make_client):
    _, _, post = searched(make_client)
    page = post(**SETOSA | LENGTH | {"max.2": "inf"})
    assert page.status_code == 422
    assert t("input_search.not_numbers") + " petal length (cm)" in page.text
    for row in ("0", "151", "x"):
        page = post(**SETOSA | LENGTH, row=row)
        assert page.status_code == 422 and t("input_search.no_row") in page.text


def test_one_search_at_a_time(make_client):
    world, _, post = searched(make_client)
    lock = world.client.app.state.live_models._searching
    assert lock.acquire(blocking=False)
    try:
        page = post(**SETOSA | LENGTH)
    finally:
        lock.release()
    assert page.status_code == 422 and t("input_search.busy") in page.text


def test_the_page_needs_the_csrf_token(make_client):
    world, url, _ = searched(make_client)
    assert world.client.post(url, data={"csrf_token": "no"} | SETOSA | LENGTH).status_code == 403


def test_every_string_of_the_page_is_in_both_languages():
    en, ja = (
        {k for k in i18n.catalog(lang) if k.startswith("input_search.")} for lang in ("en", "ja")
    )
    assert en == ja and en


def test_a_search_is_not_in_the_operation_history(make_client):
    world, _, post = searched(make_client)

    def recorded():
        with closing(connect(world.client)) as conn:
            return [r[0] for r in conn.execute("SELECT action FROM operation_history")]

    before = recorded()
    assert post(**SETOSA | LENGTH).status_code == 200
    assert recorded() == before
