"""The same against real servers: set FIONE_TEST_DATABASE_CONNECTIONS to a JSON object as
FIONE_DATABASE_CONNECTIONS holds, naming a PostgreSQL, MySQL or MariaDB to read from."""

import json
import os

import pyarrow.parquet as pq
import pytest

from fione.config import DatabaseConnection
from fione.projects import databases

CONNECTIONS = json.loads(os.environ.get("FIONE_TEST_DATABASE_CONNECTIONS") or "{}")
pytestmark = pytest.mark.skipif(not CONNECTIONS, reason="FIONE_TEST_DATABASE_CONNECTIONS unset")


@pytest.fixture(params=list(CONNECTIONS) or [None])
def connection(request):
    return DatabaseConnection(**CONNECTIONS[request.param])


def query(connection, tmp_path, sql, max_bytes=2**20):
    out = tmp_path / "q.parquet"
    databases.write_result(
        "live", connection, sql, out, max_bytes=max_bytes, should_stop=lambda: False
    )
    return pq.read_table(out)


def test_types(connection, tmp_path):
    table = query(
        connection,
        tmp_path,
        "SELECT 1 AS i, CAST('2024-01-31' AS DATE) AS d, CAST('1.50' AS DECIMAL(10,2)) AS price,"
        " 'é%:x' AS s, NULL AS n;",
    )
    assert table.to_pylist()[0] == {
        "i": 1,
        "d": __import__("datetime").date(2024, 1, 31),
        "price": 1.5,
        "s": "é%:x",
        "n": None,
    }


@pytest.mark.parametrize("sql", ["SELECT 1; SELECT 2", "SELECT 1; COMMIT"])
def test_one_statement_only(connection, tmp_path, sql):
    with pytest.raises(databases.QueryError, match="refused the query"):
        query(connection, tmp_path, sql)


def test_the_time_limit(connection, tmp_path):
    sleep = "pg_sleep(10)" if connection.kind == "postgresql" else "sleep(10)"
    short = connection.model_copy(update={"timeout_secs": 1})
    with pytest.raises(databases.QueryError, match="timeout|longer than|interrupted"):
        query(short, tmp_path, f"SELECT {sleep}")


def test_the_size_limit(connection, tmp_path):
    ten = " UNION ALL ".join(["SELECT 1 AS n"] * 10)
    sql = f"SELECT a.n FROM ({ten}) a, ({ten}) b, ({ten}) c, ({ten}) d"
    with pytest.raises(databases.QueryError, match="over 1000 bytes"):
        query(connection, tmp_path, sql, max_bytes=1000)
    assert query(connection, tmp_path, sql).num_rows == 10_000
