import io
from contextlib import closing

import numpy as np
import pytest

from api_helpers import connect, make_unloadable
from fione import i18n
from fione.engine.artifact import save_model
from fione.engine.automl import AutoML
from fione.engine.config import TrainConfig
from fione.models import service as models
from fione.projects.ingest import ingest_csv
from fione.projects.service import DatasetType
from fione.web.whatif import _typed
from web_helpers import make_world


def t(key, **values):
    return i18n.t(key, "en", **values)


def trained_on(world, dataset_id):
    with closing(connect(world.client)) as conn:
        model_id = world.ids[world.p]["model"]
        conn.execute("UPDATE models SET dataset_id = ? WHERE id = ?", (dataset_id, model_id))
        conn.commit()


def added(world, frame, **config):
    """A model of ``frame``'s ``y`` in the world's first project; its path under
    ``/projects/{pid}/models/``."""
    model = AutoML(
        TrainConfig(target="y", max_models=1, nfolds=2, max_runtime_secs=30, **config)
    ).fit(frame)
    state = world.client.app.state
    prefix = f"projects/{world.p}/models/based/"
    save_model(model, state.storage, prefix, state.secret, image_tag="test")
    with closing(connect(world.client)) as conn:
        data = io.BytesIO(frame.to_csv(index=False).encode())
        result = ingest_csv(state.storage, conn, world.p, "based", DatasetType.TRAIN, data)
        record = models.add_model(
            conn,
            project_id=world.p,
            dataset_id=result.id,
            job_id=None,
            name="based",
            model=model,
            storage_prefix=prefix,
        )
    return f"/projects/{world.p}/models/{record.id}"


def opened(make_client, user="vi"):
    world = make_world(make_client())
    csrf = world.login(user)
    trained_on(world, world.ids[world.p]["train"])
    return world, csrf, world.path("/projects/{p}/models/{model}/what-if")


def fields(world, csrf, values=None, row="1"):
    sent = {
        "c.sepal length (cm)": "5.1",
        "c.sepal width (cm)": "3.5",
        "c.petal length (cm)": "1.4",
        "c.petal width (cm)": "0.2",
    }
    return {"csrf_token": csrf, "row": row} | sent | (values or {})


def test_the_form_starts_with_a_training_row_and_predicts_it(make_client):
    world, _, url = opened(make_client)
    page = world.client.get(url)
    assert page.status_code == 200
    assert 'name="c.petal width (cm)" value="0.2"' in page.text
    assert t("whatif.before", n=1) in page.text and "setosa" in page.text
    assert t("whatif.after") not in page.text

    other = world.client.get(url + "?row=101").text
    assert t("whatif.before", n=101) in other and "virginica" in other
    beyond = world.client.get(url + "?row=999999").text
    assert t("whatif.before", n=150) in beyond


def test_typed_values_are_predicted_beside_the_row(make_client):
    world, csrf, url = opened(make_client)
    changed = {"c.petal length (cm)": "6.0", "c.petal width (cm)": "2.4"}
    page = world.client.post(url, data=fields(world, csrf, changed))
    assert page.status_code == 200, page.text
    table = page.text.split('id="predictions"')[1].split("</section>")[0]
    before, after = table.split(t("whatif.after"))
    assert "setosa" in before and "<strong>setosa</strong>" not in after
    assert 'value="6.0"' in page.text

    gap = world.client.post(url, data=fields(world, csrf, {"c.petal width (cm)": ""}))
    assert gap.status_code == 200 and t("whatif.after") in gap.text


def test_text_in_a_number_field_is_named(make_client):
    world, csrf, url = opened(make_client)
    page = world.client.post(url, data=fields(world, csrf, {"c.petal width (cm)": "wide"}))
    assert page.status_code == 422
    assert t("whatif.not_numbers") in page.text and "petal width (cm)" in page.text
    assert t("whatif.after") not in page.text


def test_a_model_whose_training_data_is_gone_has_an_empty_form(make_client):
    world, csrf, url = opened(make_client, "ed")
    trained_on(world, None)
    page = world.client.get(url).text
    assert 'name="c.petal width (cm)" value=""' in page and 'id="predictions"' not in page
    predicted = world.client.post(url, data=fields(world, csrf))
    assert predicted.status_code == 200 and t("whatif.after") in predicted.text


def test_a_prediction_is_not_in_the_operation_history(make_client):
    world, csrf, url = opened(make_client)

    def recorded():
        with closing(connect(world.client)) as conn:
            return [r[0] for r in conn.execute("SELECT action FROM operation_history")]

    before = recorded()
    assert world.client.post(url, data=fields(world, csrf)).status_code == 200
    assert recorded() == before


def test_the_summary_links_to_the_page(make_client):
    world, _, url = opened(make_client)
    assert url in world.client.get(world.path("/projects/{p}/models/{model}/summary")).text


@pytest.mark.parametrize(
    ("text", "original", "numeric", "value"),
    [
        ("first linesecond", "first line\r\nsecond", False, "first line\r\nsecond"),
        ("false", np.True_, False, False),
        ("TRUE", np.False_, False, True),
        ("2.5", 1.0, True, 2.5),
        ("", "a", False, None),
    ],
)
def test_what_a_field_stands_for(text, original, numeric, value):
    assert _typed(text, original, numeric) == value


@pytest.mark.parametrize("text", ["inf", "nan", "1e400", "wide"])
def test_a_number_field_takes_finite_numbers_only(text):
    with pytest.raises(ValueError):
        _typed(text, 1.0, True)


def test_a_model_of_another_version_says_to_train_it_again(make_client):
    world, _, url = opened(make_client)
    state = world.client.app.state
    with closing(connect(world.client)) as conn:
        record = models.get_model(conn, int(url.split("/")[-2]))
    make_unloadable(state.storage, record.storage_prefix, state.secret)
    page = world.client.get(url)
    assert page.status_code == 422
    assert "another version of Fione" in page.text and "Train it again" in page.text
