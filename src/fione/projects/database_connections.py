"""The database connections administrators add on their page, kept in SQLite beside those of
``FIONE_DATABASE_CONNECTIONS``. A password is stored encrypted with a key derived from the
server secret for this purpose alone, bound to the connection's name, destination and TLS mode,
and is decrypted only to connect."""

import json
import os
import sqlite3
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from fione import db
from fione.config import DatabaseConnection, Settings, load_secret

_KEY_PURPOSE = b"fione: passwords of database connections"
_NONCE_BYTES = 12
_TLS_STRENGTH = {"off": 0, "require": 1, "verify": 2}
# A change of one of these sends the password to another server, or as another account.
_DESTINATION = ("kind", "host", "port", "user")


class NameTaken(ValueError):
    """A connection of this name exists, added or configured."""


class PasswordRequired(ValueError):
    """The change would send the stored password elsewhere, or less protected."""


class PasswordUnreadable(ValueError):
    """The stored password cannot be decrypted: the server secret has been replaced, or the row
    was changed in the database."""


@dataclass(frozen=True)
class Stored:
    id: int
    name: str
    values: dict  # every field of a DatabaseConnection but the password
    password: bytes  # encrypted

    @property
    def projects(self) -> list[str] | None:
        return self.values["projects"]

    def connection(self, settings: Settings) -> DatabaseConnection:
        return DatabaseConnection(**self.values, password=_decrypt(settings, self))


def _cipher(settings: Settings) -> AESGCM:  # AES-256
    kdf = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_KEY_PURPOSE)
    return AESGCM(kdf.derive(load_secret(settings)))


def _bound_to(name: str, values: dict) -> bytes:
    """What a password is encrypted for: a row changed to send it elsewhere cannot be read."""
    return json.dumps([name, *(values[field] for field in (*_DESTINATION, "tls"))]).encode()


def _encrypt(settings: Settings, password: str, name: str, values: dict) -> bytes:
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + _cipher(settings).encrypt(nonce, password.encode(), _bound_to(name, values))


def _decrypt(settings: Settings, stored: Stored) -> str:
    nonce, sealed = stored.password[:_NONCE_BYTES], stored.password[_NONCE_BYTES:]
    bound_to = _bound_to(stored.name, stored.values)
    try:
        return _cipher(settings).decrypt(nonce, sealed, bound_to).decode()
    except InvalidTag:
        raise PasswordUnreadable("the stored password cannot be decrypted") from None


def readable(settings: Settings, stored: Stored) -> bool:
    try:
        _decrypt(settings, stored)
    except PasswordUnreadable:
        return False
    return True


def _stored(row: sqlite3.Row) -> Stored:
    return Stored(row["id"], row["name"], json.loads(row["settings_json"]), row["password"])


def _values(connection: DatabaseConnection) -> dict:
    # ca_file is an option of the configuration only
    return connection.model_dump(exclude={"password", "ca_file"})


def list_stored(conn: sqlite3.Connection) -> list[Stored]:
    rows = conn.execute("SELECT * FROM database_connections ORDER BY name").fetchall()
    return [_stored(row) for row in rows]


def get_stored(conn: sqlite3.Connection, cid: int) -> Stored | None:
    row = conn.execute("SELECT * FROM database_connections WHERE id = ?", (cid,)).fetchone()
    return _stored(row) if row else None


def by_name(conn: sqlite3.Connection, name: str) -> Stored | None:
    row = conn.execute("SELECT * FROM database_connections WHERE name = ?", (name,)).fetchone()
    return _stored(row) if row else None


def add(
    conn: sqlite3.Connection, settings: Settings, name: str, connection: DatabaseConnection
) -> None:
    if name in settings.database_connections:
        raise NameTaken(name)
    values = _values(connection)
    password = _encrypt(settings, connection.password.get_secret_value(), name, values)
    try:
        conn.execute(
            "INSERT INTO database_connections (name, settings_json, password) VALUES (?, ?, ?)",
            (name, json.dumps(values), password),
        )
    except sqlite3.IntegrityError:
        raise NameTaken(name) from None


def update(
    conn: sqlite3.Connection, settings: Settings, cid: int, connection: DatabaseConnection
) -> bool:
    """Save a connection's settings; an empty password keeps the stored one. False if there is
    no connection ``cid``; ``PasswordRequired`` if keeping it would redirect it."""
    password = connection.password.get_secret_value()
    values = _values(connection)
    with db.immediate(conn):  # what is checked is what is written over
        if (old := get_stored(conn, cid)) is None:
            return False
        if not password:
            try:
                password = _decrypt(settings, old)
            except PasswordUnreadable:
                password = None  # there may be one
            if password != "" and _redirects(old.values, connection):
                raise PasswordRequired(old.name)
        token = old.password
        if password is not None:
            token = _encrypt(settings, password, old.name, values)
        conn.execute(
            "UPDATE database_connections SET settings_json = ?, password = ? WHERE id = ?",
            (json.dumps(values), token, cid),
        )
    return True


def _redirects(old: dict, new: DatabaseConnection) -> bool:
    if any(old[field] != getattr(new, field) for field in _DESTINATION):
        return True
    return _TLS_STRENGTH[new.tls] < _TLS_STRENGTH[old["tls"]]


def delete(conn: sqlite3.Connection, cid: int) -> bool:
    return conn.execute("DELETE FROM database_connections WHERE id = ?", (cid,)).rowcount > 0
