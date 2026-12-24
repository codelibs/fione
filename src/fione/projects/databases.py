"""Datasets from a query on a database of a connection: one the server's operator configured
(``FIONE_DATABASE_CONNECTIONS``) or one an administrator added.

A query runs in a read-only transaction with a time limit and is one statement. Its rows are read
a batch at a time into a Parquet file, which is then ingested as an uploaded one. What a user is
told of a failure names no host, user or password. Read-only does not stop every function or file
access of a privileged account: the database account of the connection is the real boundary.
"""

import datetime
import json
import logging
import re
import socket
import sqlite3
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from fione.auth.roles import User, can_access_project
from fione.config import DatabaseConnection, Settings
from fione.jobs import store
from fione.jobs.store import Job
from fione.projects import database_connections as registry
from fione.projects import service
from fione.projects.ingest import unique_names
from fione.projects.service import DatasetType
from fione.schema import clean_text

log = logging.getLogger(__name__)

JOB_KIND = "database_import"
MAX_QUERY_CHARS = 100_000
_MAX_NAME_CHARS = 100  # of a dataset, as an upload's
_CONNECT_SECS = 10
_SOCKET_MARGIN_SECS = 30  # beyond the query's own limit, for a server that stops answering
_CHECK_SECS = 10  # the query limit of a connection test
_FIRST_ROWS, _MAX_ROWS = 100, 1_000  # of one batch, which at most doubles from one to the next
_BATCH_BYTES = 8 * 2**20
_FETCH_BYTES = 256 * 2**20  # the most PostgreSQL may send for one batch
_STOP_SECS = 2  # past the query's limit, when the server has not ended it itself
_ERROR_CHARS = 500
# What a query starts with, after blanks, parentheses and comments. A comment that MySQL or
# MariaDB runs (/*! ... */) is not skipped.
_QUERY_START = re.compile(
    r"(?:\s|\(|--[^\n]*\n|#[^\n]*\n|/\*(?!!|M!)(?:[^*]|\*(?!/))*\*/)*"
    r"(?:select|with|values|table)\b",
    re.IGNORECASE,
)
# MySQL's and MariaDB's numbers for a query that is wrong or not allowed
_MYSQL_REFUSALS = frozenset({1044, 1054, 1064, 1142, 1143, 1146, 1305})


class ImportRefused(ValueError):
    """An import that is not queued; ``code`` names the reason for a page that translates it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class QueryError(Exception):
    """The query could not be run or its result not be stored; the message is for the user.

    ``code`` and ``values`` name the reason of a failure a connection test can have, for a
    page that translates it."""

    def __init__(self, message: str, code: str | None = None, **values):
        super().__init__(message)
        self.code, self.values = code, values


def names(conn: sqlite3.Connection, settings: Settings, project_id: str) -> list[str]:
    """The names of the connections the project may use."""
    allowed = {name: c.projects for name, c in settings.database_connections.items()}
    for stored in registry.list_stored(conn):
        allowed.setdefault(stored.name, stored.projects)  # a configured one wins
    return [name for name, only in allowed.items() if only is None or project_id in only]


def resolve(conn: sqlite3.Connection, settings: Settings, name: str) -> DatabaseConnection | None:
    """The connection ``name``, whoever may use it; ``registry.PasswordUnreadable`` if its
    stored password cannot be decrypted."""
    if configured := settings.database_connections.get(name):
        return configured
    stored = registry.by_name(conn, name)
    return stored.connection(settings) if stored else None


def find(
    conn: sqlite3.Connection, settings: Settings, name: str, project_id: str
) -> DatabaseConnection:
    if name in names(conn, settings, project_id):
        try:
            if connection := resolve(conn, settings, name):
                return connection
        except registry.PasswordUnreadable:
            raise ImportRefused(
                "password",
                "the stored password of this database connection cannot be read; ask an "
                "administrator to type it again",
            ) from None
    raise ImportRefused("connection", "unknown database connection")


def submit_import(
    conn: sqlite3.Connection,
    settings: Settings,
    user: User,
    project_id: str,
    connection: str,
    query: str,
    name: str,
    type: str,
) -> Job:
    """Queue the job that makes a dataset from ``query``; its payload names the connection and
    holds none of its settings."""
    service.require_project(conn, project_id)
    if not can_access_project(conn, user, project_id, "write"):
        raise PermissionError("write access to the project is required")
    find(conn, settings, connection, project_id)
    if type not in {t.value for t in DatasetType}:
        raise ImportRefused("type", "type must be train, test or predict")
    name = name.strip()
    if not 1 <= len(name) <= _MAX_NAME_CHARS:
        raise ImportRefused("name", f"name must be 1-{_MAX_NAME_CHARS} characters")
    query = query.strip()
    if len(query) > MAX_QUERY_CHARS:
        raise ImportRefused("long", f"the query is over {MAX_QUERY_CHARS} characters")
    if "\x00" in query or not _QUERY_START.match(query):
        raise ImportRefused("query", "the query must be one SELECT (or WITH, VALUES, TABLE)")
    payload = {"connection": connection, "query": query, "name": name, "type": type}
    return store.enqueue(conn, JOB_KIND, project_id, user.id, payload)


# --- running a query ------------------------------------------------------------------------


def _tls(connection: DatabaseConnection) -> ssl.SSLContext | None:
    if connection.tls == "off":
        return None
    context = ssl.create_default_context(cafile=connection.ca_file)
    if connection.tls == "require":
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _scrub(text: str, connection: DatabaseConnection, *, password: bool = True) -> str:
    """``text`` without the connection's host, user and password.

    A query's error is given ``password=False``: the server cannot know the password to quote
    it, and masking it would tell whoever writes the query which of their guesses it is."""
    text = re.sub(r"'[^']*'@'[^']*'", "this connection's user", text)  # MySQL adds the client's
    if password and (secret := connection.password.get_secret_value()):
        text = text.replace(secret, "***")
    for value in (connection.host, connection.user):
        text = re.sub(rf"(?<![\w.-]){re.escape(value)}(?![\w-])", "***", text)
    return clean_text(text, _ERROR_CHARS)


def _query_error(error: Exception, connection: DatabaseConnection) -> QueryError:
    """The database server's own message, or for any other failure only its kind."""
    args = error.args
    if args and isinstance(args[0], dict):  # pg8000: the fields of the server's error
        code, text = str(args[0].get("C", "")), str(args[0].get("M", ""))
        refused = code.startswith("42")
    elif (  # PyMySQL: (number, message); numbers from 2000 up to 2999 are the driver's own
        len(args) == 2
        and isinstance(args[0], int)
        and not isinstance(error, OSError)
        and not 2000 <= args[0] < 3000
    ):
        text, refused = str(args[1]), args[0] in _MYSQL_REFUSALS
    else:
        log.warning("database query failed: %s", _scrub(repr(error), connection))
        return QueryError(
            "the connection to the database failed, or the query took longer than "
            f"{connection.timeout_secs} seconds ({type(error).__name__})",
            "lost",
            secs=connection.timeout_secs,
            kind=type(error).__name__,
        )
    what = "refused the query" if refused else "could not run the query"
    detail = _scrub(text, connection, password=False)
    return QueryError(
        f"the database {what}: {detail}", "refused" if refused else "failed", detail=detail
    )


@contextmanager
def _errors(connection: DatabaseConnection) -> Iterator[None]:
    try:
        yield
    except QueryError:
        raise
    except Exception as e:  # the drivers raise many types
        raise _query_error(e, connection) from None


@contextmanager
def _connected(name: str, connection: DatabaseConnection, connect: Callable) -> Iterator:
    try:
        con = connect()
    except Exception as e:  # the message can hold the host and the user
        log.warning("could not connect to %r: %s", name, _scrub(repr(e), connection))
        raise QueryError(
            f"could not connect to the database of connection '{name}'; ask an administrator "
            "to check its settings (the log on the server has the reason)",
            "connect",
            name=name,
        ) from None
    try:
        yield con
    finally:
        with suppress(Exception):
            con.close()


_PG_TYPES = {
    16: pa.bool_(),
    20: pa.int64(),
    21: pa.int64(),
    23: pa.int64(),
    26: pa.int64(),
    700: pa.float64(),
    701: pa.float64(),
    1700: pa.float64(),  # numeric
    1082: pa.date32(),
    1083: pa.time64("us"),
    1114: pa.timestamp("us"),
    1184: pa.timestamp("us", tz="UTC"),
}


@contextmanager
def _postgresql(name: str, connection: DatabaseConnection, query: str) -> Iterator:
    """Yields ``fetch(n)``, which returns ``(columns as (name, type), the next rows)``."""
    import pg8000.native

    def connect():
        return pg8000.native.Connection(
            connection.user,
            host=connection.host,
            port=connection.port or 5432,
            database=connection.database,
            password=connection.password.get_secret_value(),
            ssl_context=_tls(connection) or False,
            timeout=_CONNECT_SECS,
            application_name="fione",
        )

    with _connected(name, connection, connect) as con:
        deadline = time.monotonic() + connection.timeout_secs

        def limit() -> None:  # before each statement: the time the query has left
            left = max(1, int((deadline - time.monotonic()) * 1000))
            con.run(f"SET LOCAL statement_timeout = {left}")

        with _errors(connection):
            # pg8000 has no public way to give a query more time than the connecting
            con._usock.settimeout(connection.timeout_secs + _SOCKET_MARGIN_SECS)
            con.run("BEGIN READ ONLY")
            con.run("SET LOCAL datestyle = 'ISO'")
            con.run("SET LOCAL TIME ZONE 'UTC'")
            limit()
            # execute_unnamed: the protocol that takes one statement only (run() takes many).
            # A cursor reads a part at a time; the driver otherwise holds a whole result.
            con.execute_unnamed(f"DECLARE fione_import NO SCROLL CURSOR FOR {query}")

        def fetch(n: int):
            nonlocal received
            received = 0
            with _errors(connection):
                limit()
                found = con.execute_unnamed(f"FETCH FORWARD {n} FROM fione_import")
            columns = [
                (c["name"], _PG_TYPES.get(c["type_oid"], pa.string())) for c in found.columns
            ]
            return columns, found.rows

        # A batch is received whole: count it as it comes, before it takes the memory.
        received, keep = 0, con.message_types[b"D"]

        def count(data, context) -> None:
            nonlocal received
            received += len(data)
            if received > _FETCH_BYTES:
                raise QueryError("the rows are too large to read; select fewer or shorter columns")
            keep(data, context)

        con.message_types[b"D"] = count

        yield fetch


@contextmanager
def _mysql(name: str, connection: DatabaseConnection, query: str) -> Iterator:
    """As ``_postgresql``, for MySQL and MariaDB."""
    import pymysql
    from pymysql.constants import FIELD_TYPE, FLAG
    from pymysql.cursors import SSCursor

    types = dict.fromkeys(
        (FIELD_TYPE.TINY, FIELD_TYPE.SHORT, FIELD_TYPE.INT24, FIELD_TYPE.LONG), pa.int64()
    )
    types |= dict.fromkeys((FIELD_TYPE.LONGLONG, FIELD_TYPE.YEAR, FIELD_TYPE.BIT), pa.int64())
    types |= dict.fromkeys(
        (FIELD_TYPE.FLOAT, FIELD_TYPE.DOUBLE, FIELD_TYPE.DECIMAL, FIELD_TYPE.NEWDECIMAL),
        pa.float64(),
    )
    types |= dict.fromkeys((FIELD_TYPE.DATE, FIELD_TYPE.NEWDATE), pa.date32())
    types |= dict.fromkeys((FIELD_TYPE.DATETIME, FIELD_TYPE.TIMESTAMP), pa.timestamp("us"))

    def connect():
        context = _tls(connection)
        limit = connection.timeout_secs + _SOCKET_MARGIN_SECS
        return pymysql.connect(
            host=connection.host,
            port=connection.port or 3306,
            user=connection.user,
            password=connection.password.get_secret_value().encode(),
            database=connection.database,
            charset="utf8mb4",
            connect_timeout=_CONNECT_SECS,
            read_timeout=limit,
            write_timeout=limit,
            local_infile=False,  # a server cannot ask for a file of this machine
            ssl=context,
            ssl_disabled=context is None,
        )

    with _connected(name, connection, connect) as con:
        deadline = time.monotonic() + connection.timeout_secs
        late = f"the query took longer than {connection.timeout_secs} seconds"
        expired = threading.Event()

        def stop() -> None:
            """A hint in the query can lift the server's own limit, and a slow result is never
            silent long enough for the socket's: end the query from here."""
            expired.set()
            with suppress(Exception):
                other = connect()
                try:
                    other.cursor().execute(f"KILL QUERY {con.thread_id()}")
                finally:
                    other.close()
            with suppress(Exception):
                con._sock.shutdown(socket.SHUT_RDWR)

        def too_late() -> QueryError:
            return QueryError(late, "late", secs=connection.timeout_secs)

        def in_time() -> None:
            if expired.is_set() or time.monotonic() > deadline:
                raise too_late()

        cursor = con.cursor(SSCursor)  # unbuffered: the rows are read as they arrive
        timer = threading.Timer(connection.timeout_secs + _STOP_SECS, stop)
        timer.daemon = True
        timer.start()
        try:
            with _errors(connection):
                # the session as well: a statement outside the transaction is read-only too
                cursor.execute("SET SESSION TRANSACTION READ ONLY")
                if "MariaDB" in con.get_server_info():
                    cursor.execute(f"SET SESSION max_statement_time = {connection.timeout_secs}")
                else:
                    ms = connection.timeout_secs * 1000
                    cursor.execute(f"SET SESSION max_execution_time = {ms}")
                cursor.execute("START TRANSACTION READ ONLY")
                cursor.execute(query)  # one statement: the driver does not ask for more
                if cursor.description is None:
                    raise QueryError("the query returned no columns")
                columns = []
                for column, field in zip(cursor.description, cursor._result.fields, strict=True):
                    dtype = types.get(column[1], pa.string())
                    if column[1] == FIELD_TYPE.LONGLONG and field.flags & FLAG.UNSIGNED:
                        dtype = pa.uint64()
                    columns.append((column[0], dtype))

            def fetch(n: int):
                rows, size = [], 0
                with _errors(connection):
                    while len(rows) < n and size < _BATCH_BYTES:
                        in_time()
                        if (row := cursor.fetchone()) is None:
                            break
                        rows.append(row)
                        size += sum(len(v) for v in row if isinstance(v, str | bytes))
                if expired.is_set():  # a killed query can end like a complete one
                    raise too_late()
                return columns, rows

            yield fetch
        except QueryError:
            if expired.is_set():
                raise too_late() from None
            raise
        finally:
            timer.cancel()
            # Closing the cursor would read every row that is left: leave the result behind.
            if cursor._result is not None:
                cursor._result.unbuffered_active = False
            cursor.connection = None


_DRIVERS = {"postgresql": _postgresql, "mysql": _mysql}


def check(name: str, connection: DatabaseConnection) -> None:
    """Connect as an import does and run a query that reads nothing; ``QueryError`` says why
    it failed."""
    limit = min(connection.timeout_secs, _CHECK_SECS)
    quick = connection.model_copy(update={"timeout_secs": limit})
    with _DRIVERS[quick.kind](name, quick, "SELECT 1") as fetch:
        fetch(1)


def _clock(value: datetime.timedelta) -> str:
    """A time or an interval as ``HH:MM:SS``, as the database writes it, not as Python does."""
    seconds, microseconds = divmod(abs(value) // datetime.timedelta(microseconds=1), 10**6)
    hours, rest = divmod(seconds, 3600)
    text = f"{'-' if value < datetime.timedelta() else ''}{hours:02}:{rest // 60:02}:{rest % 60:02}"
    return text + (f".{microseconds:06}" if microseconds else "")


def _text(value) -> str | None:
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode()
    if isinstance(value, datetime.timedelta):
        return _clock(value)
    if isinstance(value, bool | int | float | list | dict):  # arrays and JSON: as JSON text
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)
    return str(value)


def _array(name: str, dtype: pa.DataType, values: list) -> pa.Array:
    try:
        if pa.types.is_string(dtype):
            values = [_text(v) for v in values]
        elif pa.types.is_integer(dtype):  # MySQL sends BIT as bytes
            values = [int.from_bytes(v) if isinstance(v, bytes) else v for v in values]
        elif pa.types.is_floating(dtype):
            values = [None if v is None else float(v) for v in values]
        return pa.array(values, dtype)
    except UnicodeDecodeError:
        raise QueryError(
            f"column '{clean_text(name)}' contains bytes that are not UTF-8 text; leave it out "
            "or convert it in the query"
        ) from None
    except (TypeError, ValueError, OverflowError):  # infinity, 0000-00-00 and the like
        raise QueryError(
            f"column '{clean_text(name)}' has a value that cannot be read as {dtype}; "
            "cast it to text in the query"
        ) from None


def write_result(
    name: str,
    connection: DatabaseConnection,
    query: str,
    out: Path,
    *,
    max_bytes: int,
    should_stop: Callable[[], bool],
) -> bool:
    """Run ``query`` and write its result to ``out`` as Parquet; False if ``should_stop`` ended
    it first. ``QueryError`` past ``max_bytes`` of values, the limit of an upload."""
    with _DRIVERS[connection.kind](name, connection, query) as fetch:
        columns, rows = fetch(_FIRST_ROWS)
        labels = unique_names([column for column, _ in columns])
        schema = pa.schema([(n, dtype) for n, (_, dtype) in zip(labels, columns, strict=True)])
        size = 0
        with pq.ParquetWriter(out, schema) as writer:
            while rows:
                if should_stop():
                    return False
                arrays = [
                    _array(field.name, field.type, [row[i] for row in rows])
                    for i, field in enumerate(schema)
                ]
                batch = pa.RecordBatch.from_arrays(arrays, schema=schema)
                size += batch.nbytes
                if size > max_bytes:
                    raise QueryError(
                        f"the result is over {max_bytes} bytes; select fewer rows or columns"
                    )
                writer.write_batch(batch)
                # as many rows as make a batch of about _BATCH_BYTES
                fits = _BATCH_BYTES * len(rows) // max(1, batch.nbytes)
                n = max(1, min(_MAX_ROWS, 2 * len(rows), fits))
                _, rows = fetch(n)
    return True
