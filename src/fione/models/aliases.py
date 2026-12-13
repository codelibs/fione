"""Names that point at a project's models ("production"), saying which model is current. A name
that moves keeps the model it left, to go back to.

Writing needs write access to the project; the callers check read access.
"""

import re
import sqlite3
import time
from dataclasses import dataclass

from fione import db
from fione.auth.roles import User, can_access_project
from fione.models.service import ModelNotFound, get_model

NAME_PATTERN = "[a-z0-9][a-z0-9_-]{0,31}"
NAME_RULE = "a model name of this kind is 1 to 32 of a-z, 0-9, - and _, not starting with - or _"


class AliasNotFound(KeyError):
    pass


class NoPreviousModel(ValueError):
    pass


@dataclass(frozen=True)
class Alias:
    name: str
    model_id: int
    previous_model_id: int | None
    updated_at: float


def _alias(row: sqlite3.Row) -> Alias:
    return Alias(row["name"], row["model_id"], row["previous_model_id"], row["updated_at"])


def _require_write(conn: sqlite3.Connection, user: User, project_id: str) -> None:
    if not can_access_project(conn, user, project_id, "write"):
        raise PermissionError("write access to the project is required")


def list_aliases(conn: sqlite3.Connection, project_id: str) -> list[Alias]:
    """The project's names, in alphabetical order."""
    rows = conn.execute(
        "SELECT * FROM model_aliases WHERE project_id = ? ORDER BY name", (project_id,)
    ).fetchall()
    return [_alias(r) for r in rows]


def get_alias(conn: sqlite3.Connection, project_id: str, name: str) -> Alias:
    row = conn.execute(
        "SELECT * FROM model_aliases WHERE project_id = ? AND name = ?", (project_id, name)
    ).fetchone()
    if row is None:
        raise AliasNotFound(name)
    return _alias(row)


def _write(
    conn: sqlite3.Connection,
    user: User,
    project_id: str,
    name: str,
    model_id: int,
    previous: int | None,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO model_aliases"
        " (project_id, name, model_id, previous_model_id, updated_by, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (project_id, name, model_id, previous, user.id, time.time()),
    )


def set_alias(
    conn: sqlite3.Connection, user: User, project_id: str, name: str, model_id: int
) -> Alias:
    """Point ``name`` at a model of the project (``ModelNotFound`` for any other model)."""
    _require_write(conn, user, project_id)
    if not re.fullmatch(NAME_PATTERN, name):
        raise ValueError(NAME_RULE)
    with db.immediate(conn):
        if get_model(conn, model_id).project_id != project_id:
            raise ModelNotFound(model_id)
        try:
            current = get_alias(conn, project_id, name)
        except AliasNotFound:
            _write(conn, user, project_id, name, model_id, None)
        else:
            if current.model_id != model_id:
                _write(conn, user, project_id, name, model_id, current.model_id)
    return get_alias(conn, project_id, name)


def revert_alias(conn: sqlite3.Connection, user: User, project_id: str, name: str) -> Alias:
    """Point ``name`` back at the model it left (``NoPreviousModel`` when there is none)."""
    _require_write(conn, user, project_id)
    with db.immediate(conn):
        current = get_alias(conn, project_id, name)
        if current.previous_model_id is None:
            raise NoPreviousModel("there is no previous model to go back to")
        _write(conn, user, project_id, name, current.previous_model_id, current.model_id)
    return get_alias(conn, project_id, name)


def pick_model(
    conn: sqlite3.Connection, project_id: str, model_id: int | None, name: str | None
) -> int:
    """The id of the model a request means: ``model_id``, or the one ``name`` points at
    (``ValueError`` unless exactly one of them is given, ``AliasNotFound`` for no such name)."""
    if (model_id is None) == (name is None):
        raise ValueError("give either model_id or model_alias")
    return model_id if model_id is not None else get_alias(conn, project_id, name).model_id


def delete_alias(conn: sqlite3.Connection, user: User, project_id: str, name: str) -> None:
    _require_write(conn, user, project_id)
    get_alias(conn, project_id, name)
    conn.execute("DELETE FROM model_aliases WHERE project_id = ? AND name = ?", (project_id, name))
