"""Datasets from a query on a configured database: the settings, what is queued, and the job
with a stand-in driver (test_database_import_live.py runs the same against real servers)."""

import datetime
import json
import logging
import os
import signal
import time
from decimal import Decimal

import pg8000.native
import pymysql
import pytest
from pg8000.exceptions import DatabaseError
from pydantic import ValidationError
from pymysql.constants import FIELD_TYPE, FLAG

from database_fakes import HOST, SECRET, USER, FakeMy, FakePg, connections
from fione import db
from fione.auth import service as auth
from fione.auth.roles import ProjectAccess, Role
from fione.config import Settings
from fione.jobs import builtin, database_import_handler, store, worker  # noqa: F401
from fione.jobs.runner import worker_env
from fione.jobs.store import JobStatus
from fione.projects import databases
from fione.projects import service as projects
from fione.projects.ingest import read_dataset
from fione.storage import open_storage


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data", database_connections=connections())


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "fione.db")
    db.migrate(c)
    yield c
    c.close()


@pytest.fixture
def owner(conn):
    return auth.create_user(conn, "ed", "password-123", Role.EDITOR)


@pytest.fixture
def project(conn, owner):
    return projects.create_project(conn, owner, "P").id


def submit(conn, settings, user, project, connection="sales", query="SELECT 1", **kw):
    name, type_ = kw.get("name", "d"), kw.get("type", "train")
    return databases.submit_import(conn, settings, user, project, connection, query, name, type_)


def run(conn, settings, job):
    """The job through the worker's own ``_run`` in this process."""
    before = signal.getsignal(signal.SIGTERM)
    try:
        assert store.claim_job(conn, job.id, "token")
        worker._run(conn, store.get_job(conn, job.id), settings)
    finally:
        signal.signal(signal.SIGTERM, before)
    return store.get_job(conn, job.id)


def stored(conn, settings, project):
    """The project's datasets and the objects in storage."""
    return (
        projects.list_datasets(conn, project),
        list(open_storage(settings).list(f"projects/{project}/")),
    )


# --- settings ---------------------------------------------------------------------------------


def test_connections_are_read_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("FIONE_DATABASE_CONNECTIONS", json.dumps(connections()))
    read = Settings(data_dir=tmp_path).database_connections
    assert list(read) == ["sales", "shop"]
    assert read["sales"].password.get_secret_value() == SECRET
    assert read["sales"].tls == "verify" and read["sales"].timeout_secs == 300
    assert SECRET not in repr(read) and SECRET not in str(read)
    monkeypatch.setenv("FIONE_DATABASE_CONNECTIONS", "")
    assert Settings(data_dir=tmp_path).database_connections == {}


@pytest.mark.parametrize(
    "value",
    [
        f'{{"a": {{"password": "{SECRET}"',  # not JSON
        json.dumps({"a": {"kind": "postgresql", "password": SECRET}}),  # no host
        json.dumps(connections(kind="oracle")),
        json.dumps(connections(passwrd=SECRET)),
    ],
)
def test_a_wrong_setting_never_shows_the_password(monkeypatch, tmp_path, value):
    monkeypatch.setenv("FIONE_DATABASE_CONNECTIONS", value)
    with pytest.raises(ValidationError) as e:
        Settings(data_dir=tmp_path)
    assert SECRET not in str(e.value)


def test_a_worker_reads_the_same_connections(settings, tmp_path, monkeypatch):
    for key in [k for k in os.environ if k.startswith("FIONE_")]:
        monkeypatch.delenv(key)
    for key, value in worker_env(settings, tmp_path / "fione.db").items():
        if key.startswith("FIONE_"):
            monkeypatch.setenv(key, value)
    assert Settings().database_connections == settings.database_connections


# --- what is queued ---------------------------------------------------------------------------


def test_the_payload_names_the_connection_and_holds_no_setting(conn, settings, owner, project):
    job = submit(conn, settings, owner, project, query="  SELECT * FROM t ", name=" sales ")
    assert job.kind == "database_import" and job.status == JobStatus.QUEUED
    assert job.payload == {
        "connection": "sales",
        "query": "SELECT * FROM t",
        "name": "sales",
        "type": "train",
    }


def test_a_connection_can_be_limited_to_projects(conn, owner, project, tmp_path):
    other = projects.create_project(conn, owner, "Q").id
    limited = Settings(data_dir=tmp_path, database_connections=connections(projects=[project]))
    assert databases.names(conn, limited, project) == ["sales", "shop"]
    assert databases.names(conn, limited, other) == []
    with pytest.raises(databases.ImportRefused, match="unknown database connection"):
        submit(conn, limited, owner, other)
    assert store.list_jobs(conn, other) == []


def test_only_someone_who_can_write_may_import(conn, settings, owner, project):
    reader = auth.create_user(conn, "vi", "password-123", Role.EDITOR)
    projects.share_project(conn, owner, project, "vi", ProjectAccess.VIEWER)
    with pytest.raises(PermissionError):
        submit(conn, settings, reader, project)


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"connection": "nope"}, "connection"),
        ({"name": "  "}, "name"),
        ({"name": "x" * 101}, "name"),
        ({"type": "other"}, "type"),
        ({"query": "x" * 100_001}, "long"),
        ({"query": ""}, "query"),
        ({"query": "DELETE FROM t"}, "query"),
        ({"query": "SET SESSION TRANSACTION READ WRITE"}, "query"),
        ({"query": "selection"}, "query"),
        ({"query": "/*! DROP TABLE t */ SELECT 1"}, "query"),
        ({"query": "/*M! DROP TABLE t */ SELECT 1"}, "query"),
        ({"query": "/* SELECT */ DROP TABLE t /* */"}, "query"),
        ({"query": "SELECT 1\x00"}, "query"),
    ],
)
def test_what_is_refused(conn, settings, owner, project, change, code):
    with pytest.raises(databases.ImportRefused) as e:
        submit(conn, settings, owner, project, **change)
    assert e.value.code == code and store.list_jobs(conn, project) == []


@pytest.mark.parametrize(
    "query",
    [
        "select 1",
        "WITH a AS (SELECT 1) SELECT * FROM a",
        "VALUES (1)",
        "TABLE t",
        "-- the sales\n# of May\n /* all\n of them */ ((SELECT 1))",
    ],
)
def test_what_starts_a_query(conn, settings, owner, project, query):
    assert submit(conn, settings, owner, project, query=query).status == JobStatus.QUEUED


# --- the job ----------------------------------------------------------------------------------


def test_a_postgresql_result_becomes_a_dataset(conn, settings, owner, project, monkeypatch):
    utc = datetime.UTC
    columns = [("i", 23), ("price", 1700), ("ok", 16), ("d", 1082), ("at", 1114), ("tz", 1184)]
    columns += [("code", 1043), ("raw", 17), ("j", 3802), ("i", 1186), ("", 25)]
    row = [1, Decimal("12.50"), True, datetime.date(2024, 1, 31)]
    row += [datetime.datetime(2024, 1, 31, 12, 34, 56), datetime.datetime(2024, 1, 1, tzinfo=utc)]
    row += ["00123", b"abc", {"k": 1}, datetime.timedelta(hours=-26), ""]
    fake = FakePg(columns, [row, [None] * len(row)] + [row] * 248)
    monkeypatch.setattr(pg8000.native, "Connection", fake)
    query = "SELECT * FROM t WHERE a LIKE 'x%';"

    job = run(conn, settings, submit(conn, settings, owner, project, query=query))

    assert (job.status, job.message) == (JobStatus.DONE, None)
    ((dataset,), _) = stored(conn, settings, project)
    assert job.result == {"dataset_id": dataset.id, "n_rows": 250}
    assert dataset.source == {"kind": "database", "connection": "sales"}
    assert dataset.schema == [
        ("i", "int64"),
        ("price", "double"),
        ("ok", "bool"),
        ("d", "date32[day]"),
        ("at", "timestamp[us]"),
        ("tz", "timestamp[us, tz=UTC]"),
        ("code", "string"),
        ("raw", "string"),
        ("j", "string"),
        ("i_2", "string"),
        ("column_11", "string"),
    ]
    frame = read_dataset(open_storage(settings), dataset)
    first = frame.iloc[0]
    assert (first["code"], first["raw"], first["j"]) == ("00123", "abc", '{"k":1}')
    assert first["i_2"] == "-26:00:00" and frame["column_11"].isna().all()
    assert frame.iloc[1].isna().all()
    # read-only, with a time limit, and the query through the protocol of one statement
    assert fake.sent[0] == "BEGIN READ ONLY"
    declare = next(s for s in fake.sent if s.startswith("DECLARE"))
    assert declare == f"DECLARE fione_import NO SCROLL CURSOR FOR {query}"
    before = fake.sent[fake.sent.index(declare) - 1]
    assert before.startswith("SET LOCAL statement_timeout = ")
    assert sum(s.startswith("FETCH") for s in fake.sent) > 1  # read a part at a time
    assert fake.arguments["ssl_context"].check_hostname and fake.closed


@pytest.mark.parametrize(
    ("version", "limit"),
    [
        ("8.4.0", "SET SESSION max_execution_time = 300000"),
        ("11.8.9-MariaDB", "SET SESSION max_statement_time = 300"),
    ],
)
def test_a_mysql_result_becomes_a_dataset(
    conn, settings, owner, project, monkeypatch, version, limit
):
    columns = [
        ("big", FIELD_TYPE.LONGLONG, FLAG.UNSIGNED),
        ("bit", FIELD_TYPE.BIT, 0),
        ("price", FIELD_TYPE.NEWDECIMAL, 0),
        ("took", FIELD_TYPE.TIME, 0),
        ("at", FIELD_TYPE.DATETIME, 0),
        ("s", FIELD_TYPE.VAR_STRING, 0),
    ]
    took = datetime.timedelta(days=1, seconds=3661, microseconds=500)
    row = (2**64 - 1, b"\x05", Decimal("3"), took, datetime.datetime(2024, 5, 1), "a")
    fake = FakeMy(columns, [row], version=version)
    monkeypatch.setattr(pymysql, "connect", fake)

    job = run(conn, settings, submit(conn, settings, owner, project, "shop"))

    assert (job.status, job.message) == (JobStatus.DONE, None)
    ((dataset,), _) = stored(conn, settings, project)
    assert [dtype for _, dtype in dataset.schema] == [
        "uint64",
        "int64",
        "double",
        "string",
        "timestamp[us]",
        "string",
    ]
    first = read_dataset(open_storage(settings), dataset).iloc[0]
    assert (first["big"], first["bit"], first["took"]) == (2**64 - 1, 5, "25:01:01.000500")
    assert fake.sent == [
        "SET SESSION TRANSACTION READ ONLY",
        limit,
        "START TRANSACTION READ ONLY",
        "SELECT 1",
    ]
    assert fake.arguments["local_infile"] is False and not fake.arguments["ssl_disabled"]
    assert "client_flag" not in fake.arguments  # no multiple statements
    assert fake.closed and fake.connection is None and not fake._result.unbuffered_active


def test_a_connect_failure_names_no_host_user_or_password(
    conn, settings, owner, project, monkeypatch, caplog
):
    error = RuntimeError(f"no route to {HOST} for {USER} with {SECRET}")
    monkeypatch.setattr(pg8000.native, "Connection", FakePg(fail_connect=error))
    with caplog.at_level(logging.WARNING):
        job = run(conn, settings, submit(conn, settings, owner, project))
    assert job.status == JobStatus.FAILED
    assert job.message.startswith("could not connect to the database of connection 'sales'")
    events = json.dumps([e.data for _, e in store.events_since(conn, job.id)])
    for secret in (HOST, USER, SECRET):
        assert secret not in job.message and secret not in events and secret not in caplog.text
    assert "no route to" in caplog.text  # the operator learns why
    assert stored(conn, settings, project) == ([], [])


@pytest.mark.parametrize(
    ("kind", "error", "message"),
    [
        (
            "sales",
            DatabaseError({"C": "42501", "M": f"permission denied for user {USER} on {HOST}."}),
            "the database refused the query: permission denied for user *** on ***.",
        ),
        (
            "sales",
            DatabaseError({"C": "22012", "M": "division by zero"}),
            "the database could not run the query: division by zero",
        ),
        (
            "shop",
            pymysql.err.OperationalError(
                1142, f"SELECT command denied to user '{USER}'@'10.1.2.3' for table 't'"
            ),
            "the database refused the query: SELECT command denied to user this connection's "
            "user for table 't'",
        ),
        (
            "shop",
            pymysql.err.OperationalError(2013, f"Lost connection to {HOST}"),
            "the connection to the database failed, or the query took longer than 300 seconds "
            "(OperationalError)",
        ),
        (
            "sales",
            OSError(32, f"Broken pipe to {HOST}"),
            "the connection to the database failed, or the query took longer than 300 seconds "
            "(BrokenPipeError)",
        ),
    ],
)
def test_the_servers_message_is_shown_without_the_connection(
    conn, settings, owner, project, monkeypatch, kind, error, message
):
    monkeypatch.setattr(pg8000.native, "Connection", FakePg(fail_query=error))
    monkeypatch.setattr(pymysql, "connect", FakeMy(fail_query=error))
    job = run(conn, settings, submit(conn, settings, owner, project, kind))
    assert (job.status, job.message) == (JobStatus.FAILED, message)


@pytest.mark.parametrize(
    ("oid", "rows", "message"),
    [
        (25, [], "the query returned no rows"),
        (25, [["x" * 100]] * 50, "the result is over 1000 bytes"),
        (17, [[b"\xff\x00"]], "column 'c' contains bytes that are not UTF-8 text"),
        (1082, [["infinity"]], "column 'c' has a value that cannot be read as date32[day]"),
    ],
)
def test_a_result_that_cannot_be_stored(
    conn, settings, owner, project, monkeypatch, oid, rows, message
):
    monkeypatch.setattr(pg8000.native, "Connection", FakePg([("c", oid)], rows))
    small = settings.model_copy(update={"max_upload_bytes": 1000})
    job = run(conn, small, submit(conn, small, owner, project))
    assert job.status == JobStatus.FAILED and job.message.startswith(message)
    assert stored(conn, small, project) == ([], [])


@pytest.mark.parametrize("cancel_at", ["FETCH", "close"])
def test_a_cancelled_import_leaves_nothing(conn, settings, owner, project, monkeypatch, cancel_at):
    fake = FakePg([("i", 23)], [[i] for i in range(500)])
    monkeypatch.setattr(pg8000.native, "Connection", fake)
    job = submit(conn, settings, owner, project)

    def cancel_on(step, original):
        def wrapped(*args):
            if step == "close" or args[0].startswith(step):
                store.request_cancel(conn, job.id)
            return original(*args)

        return wrapped

    name = "close" if cancel_at == "close" else "execute_unnamed"
    monkeypatch.setattr(fake, name, cancel_on(cancel_at, getattr(fake, name)))
    assert run(conn, settings, job).status == JobStatus.CANCELLED
    assert stored(conn, settings, project) == ([], [])


def test_a_cancel_after_the_dataset_is_stored_removes_it(
    conn, settings, owner, project, monkeypatch
):
    monkeypatch.setattr(pg8000.native, "Connection", FakePg([("i", 23)], [[1]]))
    job = submit(conn, settings, owner, project)
    ingest = database_import_handler.ingest_csv

    def ingest_then_cancel(*args, **kwargs):
        dataset = ingest(*args, **kwargs)
        store.request_cancel(conn, job.id)
        return dataset

    monkeypatch.setattr(database_import_handler, "ingest_csv", ingest_then_cancel)
    assert run(conn, settings, job).status == JobStatus.CANCELLED
    assert stored(conn, settings, project) == ([], [])


def test_a_connection_removed_after_the_submit(conn, settings, owner, project):
    job = submit(conn, settings, owner, project)
    job = run(conn, settings.model_copy(update={"database_connections": {}}), job)
    assert (job.status, job.message) == (JobStatus.FAILED, "unknown database connection")


def test_the_query_cannot_test_guesses_of_the_password(conn, settings, owner, project, monkeypatch):
    error = DatabaseError({"C": "22P02", "M": f"invalid input: {SECRET}"})  # typed in the query
    monkeypatch.setattr(pg8000.native, "Connection", FakePg(fail_query=error))
    job = run(conn, settings, submit(conn, settings, owner, project))
    # masked only if it were the password, the answer would say that it is
    assert job.message.endswith(f"invalid input: {SECRET}")


def test_a_batch_at_most_doubles(conn, settings, owner, project, monkeypatch):
    fake = FakePg([("i", 23)], [[i] for i in range(5000)])
    monkeypatch.setattr(pg8000.native, "Connection", fake)
    assert run(conn, settings, submit(conn, settings, owner, project)).status == JobStatus.DONE
    sizes = [int(s.split()[2]) for s in fake.sent if s.startswith("FETCH")]
    assert sizes[:6] == [100, 200, 400, 800, 1000, 1000]


def test_rows_too_large_are_refused_as_they_arrive(conn, settings, owner, project, monkeypatch):
    monkeypatch.setattr(databases, "_FETCH_BYTES", 1000)
    monkeypatch.setattr(pg8000.native, "Connection", FakePg([("c", 25)], [["x" * 100]] * 50))
    job = run(conn, settings, submit(conn, settings, owner, project))
    assert job.status == JobStatus.FAILED and job.message.startswith("the rows are too large")
    assert stored(conn, settings, project) == ([], [])


def test_a_batch_of_mysql_rows_stops_at_its_size(conn, settings, owner, project, monkeypatch):
    monkeypatch.setattr(databases, "_BATCH_BYTES", 1000)
    fake = FakeMy([("s", FIELD_TYPE.VAR_STRING, 0)], [("x" * 400,)] * 10)
    monkeypatch.setattr(pymysql, "connect", fake)
    batches, write = [], databases.pq.ParquetWriter.write_batch

    def counted(writer, batch):
        batches.append(batch.num_rows)
        write(writer, batch)

    monkeypatch.setattr(databases.pq.ParquetWriter, "write_batch", counted)
    job = run(conn, settings, submit(conn, settings, owner, project, "shop"))
    assert job.status == JobStatus.DONE and job.result["n_rows"] == 10
    assert max(batches) == 3  # three rows of 400 bytes pass the 1000


def test_a_mysql_query_past_its_time_is_ended_from_here(
    conn, settings, owner, project, monkeypatch
):
    monkeypatch.setattr(databases, "_STOP_SECS", 0)
    fake = FakeMy([("i", FIELD_TYPE.LONG, 0)], [(1,)])
    fetch = fake.fetchone

    def slow():  # a row that comes after the limit, which a hint lifted on the server
        waited = time.monotonic() + 30
        while not fake.shut and time.monotonic() < waited:
            time.sleep(0.05)
        return fetch()

    fake.fetchone = slow
    monkeypatch.setattr(pymysql, "connect", fake)
    quick = Settings(data_dir=settings.data_dir, database_connections=connections(timeout_secs=1))
    job = run(conn, quick, submit(conn, quick, owner, project, "shop"))
    assert job.message == "the query took longer than 1 seconds"
    assert "KILL QUERY 7" in fake.sent and fake.shut
    assert stored(conn, quick, project) == ([], [])
