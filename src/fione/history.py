"""The operation history: every change a signed-in user makes through the REST API, the web UI or a
one-time URL, and every tool an MCP client calls.

The code that identifies a request's user leaves it on the request (``note_user``), and the MCP
endpoint the call it ran (``note_call``). ``Recorder`` writes one row once the request is
answered: a request without a user (refused sign-ins included) is not recorded, and neither are
reads outside MCP (so is a POST marked ``computes_only``), except one that changes something
(``note_change``). A row holds the route,
never the path: a one-time URL's path is its credential. Its ``detail`` holds the numeric ids of
the path and, for a change to who can do what, what it was about (``note_target``).
"""

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from fione import db
from fione.auth.roles import Scope as TokenScope
from fione.auth.roles import User
from fione.auth.service import ApiToken
from fione.schema import clean_text

log = logging.getLogger(__name__)

_USER, _CALL = "history_user", "history_call"
_PROJECT, _CHANGED = "history_project", "history_changed"
_TARGET = "history_target"
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_UNRECORDED = frozenset({"/ui/lang", "/ui/mode"})  # display preferences: nothing changes
_PROJECT_PARAMS = ("project_id", "pid")


def note_user(request: Request, user: User, project_id: str | None = None) -> None:
    """Who the request is from, and its project when the path does not name one."""
    setattr(request.state, _USER, user)
    setattr(request.state, _PROJECT, project_id)


def computes_only(endpoint: Callable) -> Callable:
    """Mark an endpoint whose POST only computes an answer: like a read, it is not recorded
    (below the route's decorator)."""
    endpoint.computes_only = True
    return endpoint


def note_change(request: Request) -> None:
    """The request changed something although its method only reads."""
    setattr(request.state, _CHANGED, True)


def note_target(request: Request, **fields: str | int | bool) -> None:
    """What the change was about (a user's or a connection's name, a role, a switch, ...), for
    the row's ``detail``. Call it once the change is made; never with a password, a token or a
    URL. Strings are cleaned and cut."""
    clean = {k: clean_text(v) if isinstance(v, str) else v for k, v in fields.items()}
    setattr(request.state, _TARGET, getattr(request.state, _TARGET, {}) | clean)


def note_token(request: Request, token: ApiToken, **fields: str) -> None:
    """``note_target`` for an API token that was created or revoked (never its secret)."""
    scopes = " ".join(s for s in TokenScope if s in token.scopes)
    note_target(request, token_id=token.id, token_name=token.name, scopes=scopes, **fields)


def note_call(
    request: Request, tool: str, project_id: object, arguments: dict, *, failed: bool
) -> None:
    """The MCP tool the request ran; ``arguments`` must already be safe to store."""
    call = {
        "action": clean_text(tool, 80),
        "project_id": clean_text(project_id, 40) if isinstance(project_id, str) else None,
        "detail": arguments,
        "outcome": "error" if failed else "ok",
    }
    setattr(request.state, _CALL, call)


def record(
    conn: sqlite3.Connection,
    user: User,
    via: str,
    action: str,
    *,
    retention_days: int,
    project_id: str | None = None,
    detail: dict | None = None,
    outcome: str = "ok",
) -> None:
    """Add one row and drop the rows older than ``retention_days``."""
    now = time.time()
    conn.execute("DELETE FROM operation_history WHERE ts < ?", (now - retention_days * 86400,))
    conn.execute(
        "INSERT INTO operation_history"
        " (ts, user_id, username, via, action, project_id, detail, outcome)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            now,
            user.id,
            user.username,
            via,
            action,
            project_id,
            json.dumps(detail or {}, ensure_ascii=False),
            outcome,
        ),
    )


def page(conn: sqlite3.Connection, *, limit: int, offset: int) -> tuple[int, list[dict]]:
    """The number of rows, and ``limit`` of them after the ``offset`` newest ones."""
    total = conn.execute("SELECT COUNT(*) FROM operation_history").fetchone()[0]
    found = conn.execute(
        "SELECT ts, username, via, action, project_id, detail, outcome"
        " FROM operation_history ORDER BY id DESC LIMIT ? OFFSET ?",
        (limit, offset),
    )
    return total, [{**dict(row), "detail": json.loads(row["detail"])} for row in found]


def _request_row(scope: Scope, status: int, api_prefix: str) -> dict:
    """What a REST or web request did: its route and the ids in its path."""
    route = getattr(scope.get("route"), "path", None) or "unmatched"
    if scope["path"].startswith(api_prefix + "/"):  # the API's routes are declared below it
        route = api_prefix + route
    params = scope.get("path_params") or {}
    project = next((params[name] for name in _PROJECT_PARAMS if name in params), None)
    ids = {
        name: str(value)
        for name, value in params.items()
        if name not in _PROJECT_PARAMS and str(value).isdigit()  # a token is never all digits
    }
    return {
        "action": f"{scope['method']} {route}",
        "project_id": None if project is None else clean_text(str(project), 40),
        "detail": ids,
        "outcome": str(status),
    }


class Recorder:
    """Writes the row of each request that changes something or calls a tool."""

    def __init__(self, app: ASGIApp, *, db_path: Path, retention_days: int, api_prefix: str):
        self.app = app
        self.api_prefix = api_prefix
        self.db_path = db_path
        self.retention_days = retention_days

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        status = 500  # unless the app answers

        async def watched(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, watched)
        finally:
            user, path = state.get(_USER), scope["path"]
            writes = scope["method"] in _UNSAFE
            writes = writes and not getattr(scope.get("endpoint"), "computes_only", False)
            changes = writes or state.get(_CHANGED)
            if user is not None and changes and path not in _UNRECORDED:
                call = state.get(_CALL)
                if call is not None:
                    await run_in_threadpool(self._write, user, "mcp", call)
                elif path != "/mcp":  # initialize, ping and tools/list change nothing
                    via = "api" if path.startswith(self.api_prefix + "/") else "web"
                    row = _request_row(scope, status, self.api_prefix)
                    row["project_id"] = row["project_id"] or state.get(_PROJECT)
                    row["detail"] = state.get(_TARGET, {}) | row["detail"]  # path ids win
                    await run_in_threadpool(self._write, user, via, row)

    def _write(self, user: User, via: str, row: dict) -> None:
        try:
            with closing(db.connect(self.db_path)) as conn:
                record(conn, user, via, retention_days=self.retention_days, **row)
        except Exception:  # the request is answered; losing its row must not fail it
            log.exception("could not write the operation history")
