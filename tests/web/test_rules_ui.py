import re

import numpy as np
from test_whatif import based, opened, t, trained_on

from fione.engine import explain
from fione.engine.surrogate import MAX_CATEGORIES
from fione.web import surrogate_ui


def test_the_rules_of_a_model_are_shown(make_client):
    world, _, _ = opened(make_client)
    url = world.path("/projects/{p}/models/{model}/rules")
    page = world.client.get(url)
    assert page.status_code == 200, page.text
    section = page.text.split('id="rules"')[1].split("</section>")[0]
    assert "petal" in section and "setosa" in section
    assert url in world.client.get(world.path("/projects/{p}/models/{model}/summary")).text


def test_no_rules_without_the_training_data(make_client):
    world, _, _ = opened(make_client)
    trained_on(world, None)
    page = world.client.get(world.path("/projects/{p}/models/{model}/rules"))
    assert page.status_code == 422 and t("rules.no_data") in page.text


def test_rules_of_a_model_with_a_constant_base_column(make_client):
    world, _, _ = opened(make_client)
    page = world.client.get(based(world) + "/rules")
    assert page.status_code == 200, page.text
    assert 'id="rules"' in page.text


def test_rules_of_long_texts_are_made_from_fewer_rows(make_client, monkeypatch):
    world, _, _ = opened(make_client)
    asked = []

    def picking(frame, *, least=1):
        asked.append((list(frame.columns), least))
        return np.arange(0, len(frame), 2)

    url = world.path("/projects/{p}/models/{model}/rules")

    def fitted_rows():
        page = world.client.get(url)
        assert page.status_code == 200, page.text
        section = page.text.split('id="rules"')[1].split("</section>")[0]
        return sum(int(n) for n in re.findall(r">(\d+) rows", section))

    before = fitted_rows()
    monkeypatch.setattr(surrogate_ui, "text_sample", picking)
    assert fitted_rows() < before
    [(columns, least)] = asked
    assert least == surrogate_ui.LEAST_ROWS > MAX_CATEGORIES and "petal length (cm)" in columns


def test_rules_of_texts_too_long_for_a_request_are_refused(make_client, monkeypatch):
    world, _, _ = opened(make_client)

    def too_long(frame, **kwargs):
        raise explain.TextTooLong

    monkeypatch.setattr(explain, "text_rows", too_long)
    page = world.client.get(world.path("/projects/{p}/models/{model}/rules"))
    assert page.status_code == 422 and t("rules.long_text") in page.text
