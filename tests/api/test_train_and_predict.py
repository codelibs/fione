"""``train_and_predict``: one MCP call gives a shell command that sends a training file and a
file to predict to a one-time URL, and gets the predictions back as a file."""

import contextlib
import dataclasses
import http.server
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import zipfile
from contextlib import closing
from urllib.parse import urlsplit

import numpy as np
import pandas as pd
import pytest
import uvicorn
from test_mcp import bearer, call, post, rpc
from test_mcp_actions import tool_list, writes  # noqa: F401  (writes is a fixture)

from api_helpers import connect
from fione.api.routes_runs import _without_advice
from fione.api.security import redact_upload_token
from fione.engine.events import Event
from fione.jobs import automl_handler, builtin, store, worker  # noqa: F401  (registers handlers)
from fione.projects import run_tokens
from fione.projects import service as projects
from fione.switches import set_switch
from fione.tools.builtin import SHIFT_ADVICE, _shift_warning
from fione.tools.workflow import _run_command

SPEC = {"target": "label", "max_runtime_secs": 120}


@pytest.fixture(autouse=True)
def _few_models(monkeypatch):
    """These tests are about what a run says, not about its search: two models end a training
    early, so that the time budget can be long enough for a slow machine to finish the first
    one. A run's settings have no ``max_models`` to ask for that."""
    engine = automl_handler.AutoML

    def capped(config, **kwargs):
        return engine(dataclasses.replace(config, max_models=2), **kwargs)

    monkeypatch.setattr(automl_handler, "AutoML", capped)


def frames(rows=120):
    rng = np.random.default_rng(0)
    a, b = rng.normal(size=rows), rng.normal(size=rows)
    label = np.where(a + 0.3 * rng.normal(size=rows) > 0, "yes", "no")
    train = pd.DataFrame({"a": a, "b": b, "after": rng.normal(size=rows), "label": label})
    test = pd.DataFrame(
        {"row_id": np.arange(1, 61), "a": a[:60], "b": b[:60], "after": np.full(60, np.nan)}
    )
    return train, test


def as_csv(frame) -> bytes:
    return frame.to_csv(index=False).encode()


def new_run(client, user, spec=SPEC, project_id=None, **kwargs):
    with closing(connect(client)) as conn:
        project_id = project_id or projects.create_project(conn, user, "Run").id
        return run_tokens.create(conn, user.id, project_id, spec, **kwargs), project_id


def send(client, token, train=None, test=None):
    default_train, default_test = frames()
    return client.post(
        f"/api/v1/runs/{token}",
        files={
            "train": ("train.csv", io.BytesIO(train or as_csv(default_train)), "text/csv"),
            "predict": ("test.csv", io.BytesIO(test or as_csv(default_test)), "text/csv"),
        },
    )


def jobs(conn):
    rows = conn.execute("SELECT id FROM jobs ORDER BY id").fetchall()
    return [store.get_job(conn, row[0]) for row in rows]


def work(client):
    """Run every queued job, as the worker process would."""
    with closing(connect(client)) as conn:
        while queued := [j for j in jobs(conn) if j.status == store.JobStatus.QUEUED]:
            assert store.claim_job(conn, queued[0].id, "t")
            worker._run(conn, store.get_job(conn, queued[0].id), client.app.state.settings)


def kinds(client):
    with closing(connect(client)) as conn:
        return sorted(j.kind for j in jobs(conn))


def test_the_tool_returns_one_command_for_a_new_project(writes):  # noqa: F811
    client, user = writes
    args = {"target": "label", "train_file": "my train.csv", "output_file": "out.csv"}
    out = call(client, bearer(client, user), "train_and_predict", args)
    assert out["isError"] is False, out
    result = out["structuredContent"]
    command = result["command"]
    assert "\n" not in command
    assert shlex.quote("train=@my train.csv") in command
    assert shlex.quote("predict=@test.csv") in command and "out.csv" in command
    url = next(w for w in shlex.split(command) if "/api/v1/runs/" in w).removeprefix("U=")
    token = urlsplit(url.rstrip(";")).path.rsplit("/", 1)[1]
    with closing(connect(client)) as conn:
        assert run_tokens.find(conn, token).project_id == result["project_id"]
        stored = conn.execute("SELECT token_sha256 FROM run_tokens").fetchone()[0]
    assert token != stored
    assert result["time_limit_secs"] > run_tokens.DEFAULT_RUNTIME_SECS


def test_the_training_time_says_what_a_longer_one_costs(writes):  # noqa: F811
    client, user = writes
    tools = tool_list(client, bearer(client, user))
    time_limit = tools["train_and_predict"]["inputSchema"]["properties"]["max_runtime_secs"]
    assert "5 minutes" in time_limit["description"] and time_limit["default"] == 120


def test_the_tool_says_to_send_the_files_as_they_are_and_run_once(writes):  # noqa: F811
    client, user = writes
    tools = tool_list(client, bearer(client, user))
    said = tools["train_and_predict"]["description"]
    assert "as they are" in said and "One run is enough" in said


@pytest.mark.parametrize("name", ['a"b.csv', "a;b.csv", "a,b.csv", "a\nb.csv", "", "-x.csv"])
def test_a_file_name_the_command_cannot_hold_is_refused(writes, name):  # noqa: F811
    client, user = writes
    args = {"target": "label", "train_file": name}
    assert call(client, bearer(client, user), "train_and_predict", args)["isError"] is True


def test_the_instructions_lead_with_it(writes):  # noqa: F811
    client, user = writes
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    }
    r = post(client, rpc("initialize", params), bearer(client, user))
    said = r.json()["result"]["instructions"]
    assert said.index("train_and_predict") < said.index("create_project")
    assert "as they are" in said


def test_the_instructions_give_the_steps_as_commands(writes):  # noqa: F811
    client, user = writes
    params = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"},
    }
    r = post(client, rpc("initialize", params), bearer(client, user))
    said = r.json()["result"]["instructions"]
    assert "Before opening any file, call train_and_predict" in said
    assert "In the same shell call, go on to create the files the request asks for" in said
    assert "only when the output has the line `validation on the training data:`" in said
    assert "do not look at the output in a separate call first" in said


def test_a_run_trains_predicts_and_gives_the_file(writes):  # noqa: F811
    client, user = writes
    token, project_id = new_run(client, user)
    url = f"/api/v1/runs/{token}"
    assert client.get(url).status_code == 409  # nothing sent yet
    r = send(client, token)
    assert r.status_code == 202, r.text
    assert send(client, token).status_code == 409  # sent once
    assert client.get(f"{url}/predictions.csv").status_code == 202
    work(client)  # the training
    assert client.get(f"{url}/predictions.csv").status_code == 202
    assert client.get(f"{url}/predictions.csv").status_code == 202  # queued once
    assert kinds(client).count("batch_predict") == 1
    with closing(connect(client)) as conn:
        history = conn.execute(
            "SELECT action, project_id, outcome FROM operation_history ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in history] == [  # polls that queue nothing leave no line
        ("POST /api/v1/runs/{token}", project_id, "202"),
        ("POST /api/v1/runs/{token}", project_id, "409"),
        ("GET /api/v1/runs/{token}/predictions.csv", project_id, "202"),
    ]
    work(client)
    r = client.get(f"{url}/predictions.csv")
    assert r.status_code == 200, r.text
    got = pd.read_csv(io.BytesIO(r.content))
    assert sorted(got.columns) == ["p_no", "p_yes", "predict", "row_id"]
    assert got["row_id"].tolist() == list(range(1, 61))
    summary = client.get(url)
    assert summary.status_code == 200
    said = summary.text
    assert "auc" in said and "60 rows" in said
    assert "after (empty in the test data)" in said
    assert "columns used (2): a, b" in said
    assert "validation on the training data:" in said  # the line the instructions point to


def test_the_predictions_file_has_predict_then_the_classes_then_the_ids(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    send(client, token)
    work(client)
    client.get(f"/api/v1/runs/{token}/predictions.csv")
    work(client)
    got = pd.read_csv(io.BytesIO(client.get(f"/api/v1/runs/{token}/predictions.csv").content))
    assert list(got.columns) == ["predict", "p_no", "p_yes", "row_id"]
    said = tool_list(client, bearer(client, user))["train_and_predict"]["description"]
    assert "`predict`, then `p_<class>`" in said and "then the id columns" in said
    assert "the ids, `predict`" not in said  # the ids come last, as in the file


def test_a_file_that_cannot_be_read_can_be_sent_again(writes):  # noqa: F811
    client, user = writes
    token, project_id = new_run(client, user)
    r = send(client, token, test=b"\x00\x01\x02")
    assert r.status_code == 422, r.text
    with closing(connect(client)) as conn:
        assert projects.list_datasets(conn, project_id) == []
    assert send(client, token).status_code == 202


def test_a_target_the_data_lacks_queues_nothing(writes):  # noqa: F811
    client, user = writes
    token, project_id = new_run(client, user, {**SPEC, "target": "nope"})
    assert send(client, token).status_code == 422
    assert kinds(client) == []
    with closing(connect(client)) as conn:
        assert projects.list_datasets(conn, project_id) == []


def test_a_failed_training_is_said_without_its_values(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    assert send(client, token).status_code == 202
    with closing(connect(client)) as conn:
        (job,) = jobs(conn)
        assert store.claim_job(conn, job.id, "t")
        assert store.finish_job(conn, job.id, store.JobStatus.FAILED, message="value 'secret'")
    for path in ("", "/predictions.csv"):
        r = client.get(f"/api/v1/runs/{token}{path}")
        assert r.status_code == 422 and "failed" in r.text and "secret" not in r.text


def test_every_token_it_will_not_use_is_not_found(writes):  # noqa: F811
    client, user = writes
    expired, _ = new_run(client, user, now=0)
    for token in ("nope", expired):
        assert send(client, token).status_code == 404
        assert client.get(f"/api/v1/runs/{token}").status_code == 404
    token, project_id = new_run(client, user)
    with closing(connect(client)) as conn:
        set_switch(conn, "mcp_write", False, user.id)
    assert send(client, token).status_code == 404
    with closing(connect(client)) as conn:
        set_switch(conn, "mcp_write", True, user.id)
        conn.execute("UPDATE users SET role = 'viewer' WHERE id = ?", (user.id,))
    assert send(client, token).status_code == 404


def test_the_token_stays_out_of_the_access_log():
    assert redact_upload_token("/api/v1/runs/abc/predictions.csv") == (
        "/api/v1/runs/<token>/predictions.csv"
    )


def test_files_past_the_small_body_limit_are_taken(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    train, _ = frames(40_000)
    assert len(as_csv(train)) > 1 << 20
    assert send(client, token, train=as_csv(train)).status_code == 202


@contextlib.contextmanager
def served(app):
    """``app`` on a real port, for a command run in a shell."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not server.started:
            assert time.monotonic() < deadline and thread.is_alive()
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(30)


@pytest.mark.skipif(shutil.which("curl") is None or os.name != "posix", reason="needs sh and curl")
@pytest.mark.parametrize("target, worked", [("label", True), ("nope", False)])
def test_the_command_runs_in_a_shell(writes, tmp_path, target, worked):  # noqa: F811
    client, user = writes
    train, test = frames()
    (tmp_path / "my train.csv").write_bytes(as_csv(train))
    (tmp_path / "test.csv").write_bytes(as_csv(test))
    token, _ = new_run(client, user, {**SPEC, "target": target})
    with served(client.app) as base:
        url = f"{base}/api/v1/runs/{token}"
        command = _run_command(url, "my train.csv", "test.csv", "predictions.csv")
        ran = subprocess.Popen(
            ["sh", "-c", command], cwd=tmp_path, stdout=subprocess.PIPE, text=True
        )
        deadline = time.monotonic() + 300
        while ran.poll() is None and time.monotonic() < deadline:
            work(client)
            time.sleep(0.5)
        assert ran.poll() is not None, "the command did not finish"
        said = ran.communicate()[0]
    assert (ran.returncode == 0) is worked, said
    assert (tmp_path / "predictions.csv").exists() is worked
    assert not (tmp_path / "predictions.csv.part").exists()
    if worked:
        assert len(pd.read_csv(tmp_path / "predictions.csv")) == 60 and "done" in said
    else:
        assert "column not found" in said


class Truncating(http.server.BaseHTTPRequestHandler):
    """A server whose predictions download is cut off after three bytes."""

    def do_POST(self):
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if self.path.endswith("/predictions.csv"):
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"abc")
            self.wfile.flush()
            self.close_connection = True
        else:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


@pytest.mark.skipif(shutil.which("curl") is None or os.name != "posix", reason="needs sh and curl")
def test_a_download_that_is_cut_off_is_not_saved_as_the_output(tmp_path):
    (tmp_path / "train.csv").write_text("a\n1\n")
    (tmp_path / "test.csv").write_text("a\n1\n")
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Truncating) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}/api/v1/runs/t"
        command = _run_command(url, "train.csv", "test.csv", "predictions.csv")
        ran = subprocess.run(["sh", "-c", command], cwd=tmp_path, capture_output=True, text=True)
        server.shutdown()
    assert ran.returncode != 0, ran.stdout
    assert list(tmp_path.glob("predictions*")) == []


def test_a_second_run_in_a_project_leaves_out_what_its_own_file_lacks(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    train["x"] = np.arange(len(train), dtype=float)
    first, project_id = new_run(client, user)
    assert (
        send(client, first, as_csv(train), as_csv(test.assign(x=np.arange(60.0)))).status_code
        == 202
    )
    work(client)
    second, _ = new_run(client, user, project_id=project_id)
    assert send(client, second, as_csv(train), as_csv(test)).status_code == 202
    work(client)
    client.get(f"/api/v1/runs/{second}/predictions.csv")  # queues the prediction
    work(client)
    r = client.get(f"/api/v1/runs/{second}/predictions.csv")
    assert r.status_code == 200, r.text
    said = client.get(f"/api/v1/runs/{second}").text
    assert "x (not in the file to predict)" in said and "columns used (2): a, b" in said


def test_a_run_that_waits_in_the_queue_keeps_its_token(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    assert send(client, token).status_code == 202
    with closing(connect(client)) as conn:
        conn.execute("UPDATE run_tokens SET expires_at = ?", (time.time() + 5,))
    assert client.get(f"/api/v1/runs/{token}").status_code == 202
    with closing(connect(client)) as conn:
        (expires,) = conn.execute("SELECT expires_at FROM run_tokens").fetchone()
    assert expires > time.time() + run_tokens.READ_TTL_SECS - 60


def test_files_that_are_still_being_received_are_running(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    with closing(connect(client)) as conn:
        assert run_tokens.claim_start(conn, run_tokens.find(conn, token).id)
    url = f"/api/v1/runs/{token}"
    assert client.get(url).status_code == 202
    assert client.get(f"{url}/predictions.csv").status_code == 202
    assert send(client, token).status_code == 409


def test_the_summary_shows_only_the_notices_it_knows(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    assert send(client, token).status_code == 202
    work(client)
    client.get(f"/api/v1/runs/{token}/predictions.csv")
    with closing(connect(client)) as conn:
        (job,) = [j for j in jobs(conn) if j.kind == "batch_predict"]
        for kind, message in (("columns_emptier", "known notice"), ("other", "class 'secret'")):
            event = Event("notice", data={"message": message, "kind": kind})
            store.append_event(conn, job.id, event)
    work(client)
    said = client.get(f"/api/v1/runs/{token}").text
    assert "known notice" in said and "secret" not in said


def test_a_finished_run_says_that_no_other_run_is_needed(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    assert send(client, token).status_code == 202
    work(client)
    client.get(f"/api/v1/runs/{token}/predictions.csv")
    work(client)
    assert "this run is complete" in client.get(f"/api/v1/runs/{token}").text


def run_to_summary(client, user, spec, train, test) -> str:
    token, _ = new_run(client, user, spec)
    response = send(client, token, as_csv(train), as_csv(test))
    assert response.status_code == 202, response.text
    work(client)
    client.get(f"/api/v1/runs/{token}/predictions.csv")  # queues the prediction
    work(client)
    done = client.get(f"/api/v1/runs/{token}/predictions.csv")
    with closing(connect(client)) as conn:
        assert done.status_code == 200, [(j.kind, j.message) for j in jobs(conn)]
    return client.get(f"/api/v1/runs/{token}").text


def test_a_time_column_that_cannot_order_the_rows_is_set_aside_with_a_note(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    kinds_ = np.where(np.arange(len(train)) % 2 == 0, "x", "y")
    said = run_to_summary(
        client,
        user,
        SPEC | {"time_column": "kind"},
        train.assign(kind=kinds_),
        test.assign(kind="x"),
    )
    assert "note: time_column 'kind' was not used" in said
    assert "must hold numbers or dates" in said


def test_columns_that_do_not_exist_are_noted_and_the_run_goes_on(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    spec = SPEC | {"ignored_columns": ["nope"], "id_columns": ["row_id", "nope2"]}
    said = run_to_summary(client, user, spec, train, test)
    assert "note: ignored_columns 'nope'" in said and "note: id_columns 'nope2'" in said
    assert "predictions: 60 rows, columns predict" in said and "row_id" in said


def test_ids_that_are_all_missing_leave_the_ids_fione_finds(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    said = run_to_summary(client, user, SPEC | {"id_columns": ["nope"]}, train, test)
    assert "note: id_columns 'nope'" in said and "row_id" in said.split("predictions:")[1]


def test_a_time_ordered_run_says_how_it_was_validated(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    train["t"] = np.arange(len(train), dtype=float)
    test["t"] = 1000.0 + np.arange(len(test), dtype=float)
    said = run_to_summary(client, user, SPEC | {"time_column": "t"}, train, test)
    assert "validation: later rows after earlier ones (time column 't')" in said


def test_a_shift_between_the_files_is_told_without_asking_to_leave_columns_out(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    said = run_to_summary(client, user, SPEC, train, test.assign(a=test["a"] + 20.0))
    assert "can be told from the training rows" in said
    assert "leave out one that differs" not in said


def test_the_advice_is_taken_out_of_every_form_of_the_shift_warning():
    for found in ((0.9, ["a"], []), (0.9, ["a"], ["b"]), (0.9, ["a"], list("bcdefgh"))):
        message = _shift_warning(found)["message"]
        assert SHIFT_ADVICE in message
        said = _without_advice(message)
        assert "leave out one that differs" not in said and ".." not in said
        assert "may not hold on them." in said
        assert said.endswith(("them.", "compared"))


def test_a_wrong_target_with_a_time_column_gives_the_real_error_and_no_note(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    token, _ = new_run(client, user, {**SPEC, "target": "nope", "time_column": "after"})
    r = send(client, token, as_csv(train), as_csv(test))
    assert r.status_code == 422 and "time_column" not in r.text.replace("time column", "")


def test_the_target_in_ignored_columns_is_said_not_called_missing(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    said = run_to_summary(client, user, SPEC | {"ignored_columns": ["label"]}, train, test)
    assert "ignored_columns names the target" in said and "not in the training file" not in said


def test_an_empty_list_of_ids_is_taken_as_it_is(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    said = run_to_summary(client, user, SPEC | {"id_columns": []}, train, test)
    assert "note:" not in said and "this run is complete" in said
    columns = said.split("columns ")[-1].split("\n")[0].split(", ")
    assert columns == ["predict", "p_no", "p_yes", *test.columns]  # no ids: the whole file


def test_a_report_stored_before_the_notes_still_reads(writes):  # noqa: F811
    client, user = writes
    token, _ = new_run(client, user)
    assert send(client, token).status_code == 202
    work(client)
    client.get(f"/api/v1/runs/{token}/predictions.csv")
    work(client)
    with closing(connect(client)) as conn:
        (stored,) = conn.execute("SELECT report FROM run_tokens").fetchone()
        report = {k: v for k, v in json.loads(stored).items() if k not in ("notes", "time_column")}
        conn.execute("UPDATE run_tokens SET report = ?", (json.dumps(report),))
        conn.commit()
    said = client.get(f"/api/v1/runs/{token}").text
    assert "this run is complete" in said and "note:" not in said


def test_a_target_of_several_values_goes_as_it_is_and_the_summary_gives_the_auc_of_each(writes):  # noqa: F811
    client, user = writes
    train, test = frames(300)
    rng = np.random.default_rng(1)
    z = train.a + 0.5 * rng.normal(size=len(train))
    train["label"] = np.where(z > 0.8, "<30", np.where(z > -0.3, ">30", "NO"))
    said = run_to_summary(client, user, SPEC | {"sort_metric": "auc"}, train, test)
    assert "predictions: 60 rows, columns predict, p_<30, p_>30, p_NO" in said
    line = next(x for x in said.splitlines() if x.startswith("auc of each class"))
    assert "'<30' " in line and "'>30' " in line and "'NO' " in line
    assert "auc[" not in said.splitlines()[2]  # the line of the scores keeps to the overall ones
    assert "p_<30" in line  # it says which column each AUC is of
    auc = {k: float(v) for k, v in re.findall(r"'([^']+)' \(p_[^)]*\) ([0-9.]+)", line)}
    assert auc.keys() == {"<30", ">30", "NO"}
    assert auc[">30"] < min(auc["<30"], auc["NO"])  # the middle class of the data is the hardest


def test_a_target_of_two_values_has_no_auc_of_each_class_line(writes):  # noqa: F811
    client, user = writes
    said = run_to_summary(client, user, SPEC, *frames())
    assert "auc of each class" not in said


def test_the_tool_says_a_target_of_several_values_is_not_to_be_recoded(writes):  # noqa: F811
    client, user = writes
    said = tool_list(client, bearer(client, user))["train_and_predict"]["description"]
    assert "several values" in said and "p_<class>" in said and "positive_class" in said


def several_values(rows=300):
    train, test = frames(rows)
    rng = np.random.default_rng(1)
    z = train.a + 0.5 * rng.normal(size=len(train))
    return train.assign(label=np.where(z > 0.8, "<30", np.where(z > -0.3, ">30", "NO"))), test


def test_the_positive_class_of_several_values_is_the_first_thing_the_summary_says(writes):  # noqa: F811
    client, user = writes
    said = run_to_summary(client, user, SPEC | {"positive_class": "<30"}, *several_values())
    line = next(x for x in said.splitlines() if x.startswith("positive class '<30'"))
    assert "column p_<30" in line and re.search(r"AUC 0\.\d{4}", line)
    each = next(x for x in said.splitlines() if x.startswith("auc of each class"))
    assert re.search(r"'<30' \(p_<30\) (0\.\d{4})", each).group(1) in line


def test_the_positive_class_of_two_values_has_the_auc_of_the_scores(writes):  # noqa: F811
    client, user = writes
    said = run_to_summary(client, user, SPEC | {"positive_class": "no"}, *frames())
    line = next(x for x in said.splitlines() if x.startswith("positive class 'no'"))
    auc = re.search(r"auc (0\.\d{4})", said).group(1)
    assert f"AUC {auc}" in line and "column p_no" in line


def test_a_positive_class_that_is_no_value_of_the_target_is_noted(writes):  # noqa: F811
    client, user = writes
    said = run_to_summary(client, user, SPEC | {"positive_class": "maybe"}, *several_values())
    assert "note: positive_class 'maybe' is not a value of the target" in said
    assert "p_<30" in said.split("note: positive_class")[1].split("\n")[0]


def test_the_tool_takes_the_positive_class_instead_of_a_recoded_target(writes):  # noqa: F811
    client, user = writes
    tool = tool_list(client, bearer(client, user))["train_and_predict"]
    assert "positive_class" in tool["inputSchema"]["properties"]
    assert "positive_class" in tool["description"]


def test_a_positive_class_of_a_number_target_says_it_does_not_apply(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    said = run_to_summary(
        client,
        user,
        {"target": "a", "max_runtime_secs": 10, "positive_class": "yes"},
        train.drop(columns="label"),
        test.drop(columns="a", errors="ignore"),
    )
    assert "note: positive_class 'yes' does not apply: the target is a number" in said


def test_an_empty_positive_class_is_the_same_as_none(writes):  # noqa: F811
    client, user = writes
    said = run_to_summary(client, user, SPEC, *several_values())
    empty = run_to_summary(client, user, SPEC | {"positive_class": ""}, *several_values())
    assert "positive" not in empty and "positive" not in said


def test_the_class_labels_stay_out_of_what_an_mcp_client_reads_of_the_model(writes):  # noqa: F811
    client, user = writes
    train, test = several_values()
    train["label"] = train["label"].map({"<30": "Alice Smith", ">30": "Bob Jones", "NO": "Carol"})
    said = run_to_summary(client, user, SPEC, train, test)
    project_id, model_id = re.search(r"project (\S+), model (\d+)", said).groups()
    headers = bearer(client, user)
    leaderboard = call(client, headers, "get_leaderboard", {"model_id": int(model_id)})
    jobs_ = call(client, headers, "list_jobs", {"project_id": project_id})
    seen = json.dumps([leaderboard, jobs_])
    assert "auc_class[" in seen or "metrics" in seen
    for label in ("Alice", "Bob", "Carol"):
        assert label not in seen


def zips():
    """Documents in two folders to train on, and three unsorted ones with an image to predict."""
    train, predict = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(train, "w") as archive:
        for i in range(30):
            for folder, word in (("invoices", "amount"), ("minutes", "agenda")):
                archive.writestr(f"{folder}/{i}.txt", f"the {word} of note {i} is to be read")
    with zipfile.ZipFile(predict, "w") as archive:
        for i in range(3):
            archive.writestr(f"{i}.txt", f"an amount of {i} to be read")
        archive.writestr("a.png", b"x")
    return train.getvalue(), predict.getvalue()


def test_zips_of_documents_train_without_the_path_and_count_what_was_not_read(writes):  # noqa: F811
    client, user = writes
    token, project_id = new_run(client, user, spec={"target": "folder"})
    r = send(client, token, *zips())
    assert r.status_code == 202, r.text
    assert r.text == "received; training; the file 'predict': documents not read: 1\n"
    with closing(connect(client)) as conn:
        (job,) = jobs(conn)
    assert job.payload["config"]["ignored_columns"] == ["path"]


def test_names_given_as_the_header_writes_them_are_obeyed(writes):  # noqa: F811
    client, user = writes
    train, test = frames()
    named = "sales\namount"
    train = train.rename(columns={"after": named})
    test = test.assign(**{named: test["a"]}).rename(columns={"row_id": "row\nid"})
    spec = SPEC | {"ignored_columns": [named], "id_columns": ["row\nid"]}
    said = run_to_summary(client, user, spec, train, test)
    assert "note:" not in said
    with closing(connect(client)) as conn:
        assert "sales amount" in jobs(conn)[0].payload["config"]["ignored_columns"]
