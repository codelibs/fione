from contextlib import closing
from types import SimpleNamespace

from api_helpers import connect
from fione import i18n
from fione.engine.events import Event
from fione.jobs import store
from fione.jobs.store import JobStatus
from fione.web.report import _columns
from web_helpers import make_world


def t(key, **values):
    return i18n.t(key, "en", **values)


def update(world, **values):
    model_id = world.ids[world.p]["model"]
    with closing(connect(world.client)) as conn:
        for name, value in values.items():
            conn.execute(f"UPDATE models SET {name} = ? WHERE id = ?", (value, model_id))
        conn.commit()


def reported(make_client):
    world = make_world(make_client())
    world.login("vi")
    return world, world.path("/projects/{p}/models/{model}/report")


def test_the_report_is_one_file_about_the_model(make_client):
    world, url = reported(make_client)
    with closing(connect(world.client)) as conn:
        owner = conn.execute("SELECT id FROM users WHERE username = 'ed'").fetchone()[0]
        job = store.enqueue(conn, "automl", world.p, owner, {})
        store.claim_job(conn, job.id, "t")
        notice = {"message": "look at <b>this</b>", "kind": "columns_left_out"}
        store.append_event(conn, job.id, Event("notice", 0.0, notice))
        store.finish_job(conn, job.id, JobStatus.DONE, result={})
    update(world, job_id=job.id, dataset_id=world.ids[world.p]["train"])

    page = world.client.get(url)

    assert page.status_code == 200, page.text
    assert page.headers["content-disposition"].startswith("attachment; filename=")
    text = page.text
    assert "<style>" in text and "<script" not in text and "href=" not in text
    assert "look at &lt;b&gt;this&lt;/b&gt;" in text
    columns = text.split(t("report.columns") + "</h2>")[1].split("</table>")[0]
    assert "petal width (cm)" in columns
    assert t("report.use.input") in columns and t("report.use.target") in columns
    for heading in ("model.tab.metrics", "model.config", "report.warnings"):
        assert t(heading) in text
    summary = world.client.get(world.path("/projects/{p}/models/{model}/summary")).text
    assert f'href="{url}"' in summary


def test_the_report_of_a_model_whose_data_and_job_are_gone(make_client):
    world, url = reported(make_client)
    update(world, job_id=None, dataset_id=None)

    page = world.client.get(url)

    assert page.status_code == 200, page.text
    assert t("report.data_gone") in page.text and t("report.no_log") in page.text
    assert "petal width (cm)" in page.text


def test_every_column_training_left_out_by_itself_is_said_to_be_constant():
    config = {"ignored_columns": ["id"], "weight_column": "w"}
    record = SimpleNamespace(config=config, target="y")
    names = ["x", "y", "id", "w", *[f"flat{i}" for i in range(8)]]
    dataset = SimpleNamespace(schema=[(name, "int") for name in names])

    uses = {
        name: use.removeprefix("report.use.") for name, use, _ in _columns(record, dataset, ["x"])
    }

    assert uses == {"x": "input", "y": "target", "id": "excluded", "w": "role"} | {
        f"flat{i}": "constant" for i in range(8)
    }


def test_the_inputs_do_not_depend_on_a_stored_importance(make_client):
    world, url = reported(make_client)
    update(world, importance_json="{}", dataset_id=world.ids[world.p]["train"])

    text = world.client.get(url).text

    columns = text.split(t("report.columns") + "</h2>")[1].split("</table>")[0]
    assert t("report.use.input") in columns and t("report.use.constant") not in columns


def test_no_reason_is_made_up_where_the_inputs_are_unknown():
    record = SimpleNamespace(config={}, target="y")
    dataset = SimpleNamespace(schema=[("x", "int"), ("y", "int")])

    assert [use for _, use, _ in _columns(record, dataset, [])] == [
        "report.use.unknown",
        "report.use.target",
    ]
