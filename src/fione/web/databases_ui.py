"""The administrators' page of database connections: list, add, edit, delete and test them
(403 for anyone else). Configured connections are listed and tested only. A password is taken
from the form and never shown again."""

from typing import Annotated, get_args

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException

from fione import history
from fione.api.deps import Auth, Conn
from fione.config import MAX_CONNECTION_NAME, DatabaseConnection
from fione.projects import database_connections as registry
from fione.projects import databases
from fione.projects import service as projects
from fione.web.access import admin_only, field, form_auth, parse_id, signed_in
from fione.web.views import UiError, render, to_consent

router = APIRouter(include_in_schema=False)

PAGE = "/admin/databases"
DONE = ("added", "saved", "deleted")
KINDS = get_args(DatabaseConnection.model_fields["kind"].annotation)
TLS_MODES = get_args(DatabaseConnection.model_fields["tls"].annotation)
_TEXT_FIELDS = ("name", "kind", "host", "port", "database", "user", "tls", "timeout_secs")
_MAX_FIELDS = 10_000  # one per project that may use the connection


async def _connection_form(request: Request) -> FormData:
    try:
        return await request.form(max_fields=_MAX_FIELDS, max_files=0)
    except StarletteHTTPException as e:
        if e.status_code != 400:
            raise
        raise UiError(400, "error.form") from None


ConnectionForm = Annotated[FormData, Depends(_connection_form)]


def _admin(request: Request, conn) -> Auth:
    return admin_only(signed_in(request, conn))


def _post_admin(request: Request, conn, form) -> Auth:
    return admin_only(form_auth(request, conn, form))


def _stored(conn, cid: str) -> registry.Stored:
    if (stored := registry.get_stored(conn, parse_id(cid))) is None:
        raise UiError(404, "error.not_found")
    return stored


def _blank() -> dict:
    values = dict.fromkeys(_TEXT_FIELDS, "") | {"kind": KINDS[0], "tls": "verify"}
    default = DatabaseConnection.model_fields["timeout_secs"].default
    return values | {"timeout_secs": str(default), "projects": []}


def _of(stored: registry.Stored) -> dict:
    """A stored connection as the form's values."""
    values = {k: "" if (v := stored.values.get(k)) is None else str(v) for k in _TEXT_FIELDS}
    return values | {"name": stored.name, "projects": stored.projects or []}


def _posted(form: FormData) -> dict:
    values = {k: field(form, k).strip() for k in _TEXT_FIELDS}
    chosen = [v for v in form.getlist("projects") if isinstance(v, str)]
    return values | {"projects": list(dict.fromkeys(chosen))}


def _checked(
    values: dict, password: str, known: set[str]
) -> tuple[DatabaseConnection | None, dict]:
    """The connection the form describes, or the message key of each wrong field. ``known``
    are the project ids it may name."""
    data = {k: values[k] for k in ("kind", "host", "database", "user", "tls")}
    data |= {"port": values["port"] or None, "projects": values["projects"] or None}
    if values["timeout_secs"]:
        data["timeout_secs"] = values["timeout_secs"]
    errors, connection = {}, None
    try:
        connection = DatabaseConnection(**data, password=password)
    except ValidationError as e:  # only the fields: the error holds the input
        for error in e.errors():
            name = str(error["loc"][0])
            errors[name] = f"connections.error.{name}"
    if not known.issuperset(values["projects"]):
        errors["projects"] = "connections.error.projects"
    return (None if errors else connection), errors


def _project_choices(conn, auth: Auth, chosen: list[str]) -> list[tuple[str, str | None]]:
    """(id, name) of every project, then of the chosen ones that are deleted (name None): they
    stay chosen, so that saving does not open the connection to every project."""
    found = [(p.id, p.name) for p in projects.list_projects(conn, auth.user)]
    ids = {pid for pid, _ in found}
    return found + [(pid, None) for pid in chosen if pid not in ids]


def _rows(request: Request, conn, auth: Auth) -> list[dict]:
    settings = request.app.state.settings
    names = {p.id: p.name for p in projects.list_projects(conn, auth.user)}
    rows = []
    for name, c in settings.database_connections.items():
        row = c.model_dump(include={"kind", "host", "port", "database", "user", "tls", "projects"})
        rows.append(row | {"name": name, "id": None, "shadowed": False, "unreadable": False})
    for stored in registry.list_stored(conn):
        shadowed = stored.name in settings.database_connections
        row = stored.values | {"name": stored.name, "id": stored.id, "shadowed": shadowed}
        rows.append(row | {"unreadable": not registry.readable(settings, stored)})
    for row in rows:
        if row["projects"] is not None:
            row["projects"] = [(pid, names.get(pid)) for pid in row["projects"]]
    return rows


def _list_view(
    request: Request,
    conn,
    auth: Auth,
    *,
    status: int = 200,
    values: dict | None = None,
    errors: dict | None = None,
    tested: dict | None = None,
) -> Response:
    values = values or _blank()
    done = request.query_params.get("done")
    return render(
        request,
        "admin_databases.html",
        auth,
        status=status,
        nav="databases",
        here=PAGE,
        rows=_rows(request, conn, auth),
        done=done if done in DONE and request.method == "GET" else None,
        tested=tested,
        values=values,
        errors=errors or {},
        choices=_project_choices(conn, auth, values["projects"] if errors else []),
        kinds=KINDS,
        tls_modes=TLS_MODES,
        max_name=MAX_CONNECTION_NAME,
    )


def _edit_view(
    request: Request,
    conn,
    auth: Auth,
    stored: registry.Stored,
    *,
    status: int = 200,
    values: dict | None = None,
    errors: dict | None = None,
) -> Response:
    settings = request.app.state.settings
    values = values or _of(stored)
    # the deleted projects of the saved connection stay listed even once unchecked
    listed = list(dict.fromkeys([*(stored.projects or []), *values["projects"]]))
    return render(
        request,
        "admin_database_edit.html",
        auth,
        status=status,
        nav="databases",
        here=f"{PAGE}/{stored.id}",
        connection=stored,
        unreadable=not registry.readable(settings, stored),
        values=values,
        errors=errors or {},
        choices=_project_choices(conn, auth, listed),
        kinds=KINDS,
        tls_modes=TLS_MODES,
    )


@router.get(PAGE)
def connections(request: Request, conn: Conn) -> Response:
    auth = _admin(request, conn)
    return to_consent(request, auth) or _list_view(request, conn, auth)


@router.post(PAGE)
def add_connection(request: Request, conn: Conn, form: ConnectionForm) -> Response:
    auth = _post_admin(request, conn, form)
    values = _posted(form)
    known = {p.id for p in projects.list_projects(conn, auth.user)}
    connection, errors = _checked(values, field(form, "password"), known)
    if not 1 <= len(values["name"]) <= MAX_CONNECTION_NAME:
        errors["name"] = "connections.error.name"
    if not errors:
        try:
            registry.add(conn, request.app.state.settings, values["name"], connection)
        except registry.NameTaken:
            errors["name"] = "connections.error.name_taken"
    if errors:
        return _list_view(request, conn, auth, status=422, values=values, errors=errors)
    history.note_target(request, connection=values["name"])
    return RedirectResponse(f"{PAGE}?done=added", 303)


@router.post(PAGE + "/test")
def test_connection(request: Request, conn: Conn, form: ConnectionForm) -> Response:
    """Connect to a saved or configured connection and run a query that reads nothing."""
    auth = _post_admin(request, conn, form)
    name = field(form, "name")
    tested = {"name": name, "key": None, "values": {}, "message": None}
    try:
        connection = databases.resolve(conn, request.app.state.settings, name)
        if connection is None:
            raise UiError(404, "error.not_found")
        databases.check(name, connection)
    except registry.PasswordUnreadable:
        tested["key"] = "connections.unreadable"
    except databases.QueryError as e:  # names no host, user or password
        if e.code:
            tested |= {"key": f"connections.test_error.{e.code}", "values": e.values}
        else:
            tested["message"] = str(e)
    return _list_view(request, conn, auth, tested=tested)


@router.get(PAGE + "/{cid}")
def edit_page(request: Request, conn: Conn, cid: str) -> Response:
    auth = _admin(request, conn)
    return to_consent(request, auth) or _edit_view(request, conn, auth, _stored(conn, cid))


@router.post(PAGE + "/{cid}")
def save_connection(request: Request, conn: Conn, cid: str, form: ConnectionForm) -> Response:
    auth = _post_admin(request, conn, form)
    stored = _stored(conn, cid)
    values = _posted(form) | {"name": stored.name}  # a name is not changed
    known = {p.id for p in projects.list_projects(conn, auth.user)} | set(stored.projects or [])
    connection, errors = _checked(values, field(form, "password"), known)
    if not errors:
        try:
            if not registry.update(conn, request.app.state.settings, stored.id, connection):
                raise UiError(404, "error.not_found")
        except registry.PasswordRequired:
            errors["password"] = "connections.error.password_again"
    if errors:
        return _edit_view(request, conn, auth, stored, status=422, values=values, errors=errors)
    history.note_target(request, connection=stored.name)
    return RedirectResponse(f"{PAGE}?done=saved", 303)


@router.post(PAGE + "/{cid}/delete")
def delete_connection(request: Request, conn: Conn, cid: str, form: ConnectionForm) -> Response:
    _post_admin(request, conn, form)
    stored = _stored(conn, cid)  # its name, before it goes
    if not registry.delete(conn, stored.id):
        raise UiError(404, "error.not_found")
    history.note_target(request, connection=stored.name)
    return RedirectResponse(f"{PAGE}?done=deleted", 303)
