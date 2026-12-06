"""The runs of ``train_and_predict``: each is a capability, made by an authenticated MCP client,
to send one training file and one file to predict into one project, once, and to read the result
of that run.

As with upload tokens, the raw token (128 bits) is shown once and only its SHA-256 is stored. It
takes the files for ``START_TTL_SECS``; after that it reads the result for the training time and
``READ_TTL_SECS`` more.
"""

import hashlib
import json
import secrets
import sqlite3
import time
from dataclasses import dataclass

START_TTL_SECS = 15 * 60
READ_TTL_SECS = 60 * 60
DEFAULT_RUNTIME_SECS = 120


@dataclass(frozen=True)
class Run:
    id: int
    user_id: int
    project_id: str
    spec: dict  # what train_and_predict was asked for
    report: dict  # what was decided when the files arrived
    sent: bool  # the files arrived (the training may not be queued yet)
    train_job_id: int | None
    predict_job_id: int | None


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(
    conn: sqlite3.Connection,
    user_id: int,
    project_id: str,
    spec: dict,
    *,
    now: float | None = None,
) -> str:
    """Store a run for the user and project; returns the raw token."""
    now = time.time() if now is None else now
    conn.execute("DELETE FROM run_tokens WHERE expires_at <= ?", (now,))
    token = secrets.token_urlsafe(16)
    conn.execute(
        "INSERT INTO run_tokens (token_sha256, user_id, project_id, spec, expires_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (_digest(token), user_id, project_id, json.dumps(spec), now + START_TTL_SECS),
    )
    return token


def find(conn: sqlite3.Connection, token: str, *, now: float | None = None) -> Run | None:
    """The unexpired run of ``token``, or None."""
    now = time.time() if now is None else now
    row = conn.execute(
        "SELECT * FROM run_tokens WHERE token_sha256 = ? AND expires_at > ?", (_digest(token), now)
    ).fetchone()
    if row is None:
        return None
    return Run(
        row["id"],
        row["user_id"],
        row["project_id"],
        json.loads(row["spec"]),
        json.loads(row["report"] or "{}"),
        bool(row["sent"]),
        row["train_job_id"],
        row["predict_job_id"],
    )


def claim_start(conn: sqlite3.Connection, run_id: int) -> bool:
    """True for the one request that may send the files."""
    cur = conn.execute("UPDATE run_tokens SET sent = 1 WHERE id = ? AND sent = 0", (run_id,))
    return cur.rowcount == 1


def release_start(conn: sqlite3.Connection, run_id: int) -> None:
    """Let the files be sent again, after a request that started no training."""
    conn.execute("UPDATE run_tokens SET sent = 0 WHERE id = ?", (run_id,))


def started(conn: sqlite3.Connection, run_id: int, job_id: int, report: dict) -> None:
    runtime = report.get("max_runtime_secs", DEFAULT_RUNTIME_SECS)
    conn.execute(
        "UPDATE run_tokens SET train_job_id = ?, report = ?, expires_at = ? WHERE id = ?",
        (job_id, json.dumps(report), time.time() + runtime + READ_TTL_SECS, run_id),
    )


def extend(conn: sqlite3.Connection, run_id: int) -> None:
    """Keep the token for ``READ_TTL_SECS`` more while a job of the run has not finished, so
    that a job waiting in the queue cannot outlive it."""
    conn.execute(
        "UPDATE run_tokens SET expires_at = MAX(expires_at, ?) WHERE id = ?",
        (time.time() + READ_TTL_SECS, run_id),
    )


def claim_predict(conn: sqlite3.Connection, run_id: int) -> bool:
    """True for the one request that may queue the batch prediction."""
    cur = conn.execute(
        "UPDATE run_tokens SET predicting = 1 WHERE id = ? AND predicting = 0", (run_id,)
    )
    return cur.rowcount == 1


def release_predict(conn: sqlite3.Connection, run_id: int) -> None:
    conn.execute("UPDATE run_tokens SET predicting = 0 WHERE id = ?", (run_id,))


def predicting(conn: sqlite3.Connection, run_id: int, job_id: int) -> None:
    conn.execute("UPDATE run_tokens SET predict_job_id = ? WHERE id = ?", (job_id, run_id))
