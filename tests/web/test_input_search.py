from test_whatif import opened, t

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


def test_the_searchs_own_checks_are_shown(make_client):
    _, _, post = searched(make_client)
    page = post(**SETOSA | LENGTH | {"min.2": "7"})
    assert page.status_code == 422
    assert t("input_search.failed") in page.text and "no value from min to max" in page.text
    assert 'value="7"' in page.text and 'id="results"' not in page.text
    nothing = post(**SETOSA)
    assert nothing.status_code == 422 and "vary at least one column" in nothing.text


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
