"""Fione as the OAuth authorization server of its own MCP endpoint (OAuth 2.1 with the pieces
the MCP authorization specification names): public clients that register themselves (RFC 7591),
the authorization code grant with PKCE S256, short-lived access tokens and rotating refresh
tokens. ``fione.api.routes_oauth`` serves the protocol, ``fione.web.oauth_ui`` the consent page.

A *grant* is one approval of a client by a user. Its code, access tokens and refresh tokens
live and end with it: the user revokes it, a new password deletes it (as it ends sessions),
deleting the user or the client cascades to it, and a code or refresh token used a second time
deletes it. Only sha256 hashes of codes and tokens are stored. An access token is bound to the
resource ``<issuer>/mcp`` and opens nothing else.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fione import db
from fione.auth import service as auth_service
from fione.auth.roles import ALL_SCOPES, Role, Scope, User
from fione.auth.tokens import hash_token

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")
CODE_TTL_SECS = 120
ACCESS_TTL_SECS = 3600
REFRESH_TTL_SECS = 30 * 24 * 3600  # from the last refresh
# Registration needs no sign-in, so the clients nobody has approved are bounded: they are
# dropped after a day, and the oldest beyond the limit when another one registers.
PENDING_CLIENT_TTL_SECS = 24 * 3600
MAX_PENDING_CLIENTS = 500
MAX_REDIRECT_URIS = 5
MAX_REDIRECT_URI_LENGTH = 512
MAX_CLIENT_NAME = 100

_REDIRECT_URI = re.compile(
    r"(?P<scheme>https?)://(?P<host>\[::1\]|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)"
    r"(?::(?P<port>[0-9]{1,5}))?(?P<rest>[/?][\x21-\x7e]*)?"
)
_PKCE_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # base64url of a sha256
_PKCE_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


class OAuthError(Exception):
    """A refused request: ``code`` is the OAuth ``error`` value."""

    def __init__(self, code: str, description: str):
        super().__init__(description)
        self.code = code
        self.description = description


@dataclass(frozen=True)
class Client:
    id: str
    name: str  # what the client says it is called: untrusted text, may be empty
    redirect_uris: tuple[str, ...]
    created_at: float


@dataclass(frozen=True)
class Grant:
    """A connected client, as its user sees it."""

    id: int
    client_name: str
    redirect_uri: str
    scopes: frozenset[Scope]
    created_at: str  # UTC, as CURRENT_TIMESTAMP
    last_used_at: str | None


def issuer(public_url: str | None) -> str | None:
    """Fione's OAuth issuer, or None where OAuth is off: without ``FIONE_PUBLIC_URL``, and
    for plain http anywhere but on this machine."""
    if not public_url:
        return None
    parts = urlsplit(public_url)
    if parts.scheme == "https" or parts.hostname in ("localhost", "127.0.0.1"):
        return public_url
    return None


def resource(issuer_url: str) -> str:
    """The canonical URI of the MCP server: the only resource a token can be issued for."""
    return f"{issuer_url}/mcp"


def is_resource(value: str, issuer_url: str) -> bool:
    """Whether ``value`` names the MCP server: scheme and host in any case, the default port
    or a trailing slash given or not; anything else differs."""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    if parts.query or parts.fragment or "@" in parts.netloc or parts.path.rstrip("/") != "/mcp":
        return False
    netloc = parts.netloc.lower()
    if port == {"http": 80, "https": 443}.get(parts.scheme):
        netloc = netloc.rsplit(":", 1)[0]
    return f"{parts.scheme}://{netloc}" == issuer_url


def parse_redirect_uri(uri: str) -> re.Match | None:
    """``uri`` matched as a redirect URI Fione accepts (https, or http on this machine,
    without credentials or a fragment), else None."""
    if len(uri) > MAX_REDIRECT_URI_LENGTH or "#" in uri or "\\" in uri:
        return None
    match = _REDIRECT_URI.fullmatch(uri)
    if match is None or (match["port"] and int(match["port"]) > 65535):
        return None
    if match["scheme"] == "http" and match["host"] not in LOOPBACK_HOSTS:
        return None
    return match


def is_loopback(uri: str) -> bool:
    match = parse_redirect_uri(uri)
    return match is not None and match["host"] in LOOPBACK_HOSTS


def redirect_allowed(client: Client, uri: str) -> bool:
    """Exactly a registered URI; for http on this machine the port may differ (RFC 8252)."""
    if uri in client.redirect_uris:
        return True
    given = parse_redirect_uri(uri)
    if given is None or given["scheme"] != "http":
        return False
    wanted = given["host"], given["rest"]
    for registered in client.redirect_uris:
        match = parse_redirect_uri(registered)
        if match and match["scheme"] == "http" and (match["host"], match["rest"]) == wanted:
            return True
    return False


def role_scopes(role: Role) -> frozenset[Scope]:
    """What a user of ``role`` can give a client."""
    return frozenset({Scope.READ}) if role == Role.VIEWER else ALL_SCOPES


def requested_scopes(scope: str | None) -> frozenset[Scope]:
    """The scopes a ``scope`` parameter asks for: the known ones and ``read``; all of them
    when it names none."""
    named = set((scope or "").split())
    known = {s for s in Scope if s in named}
    return frozenset(known | {Scope.READ}) if known else ALL_SCOPES


def _text(scopes: Iterable[Scope]) -> str:
    held = set(scopes)
    return " ".join(s for s in Scope if s in held)


def _scopes(text: str) -> frozenset[Scope]:
    return frozenset(Scope(s) for s in text.split())


# --- clients -----------------------------------------------------------------


def register_client(conn: sqlite3.Connection, metadata: object) -> Client:
    """Register a public client from its RFC 7591 metadata; what Fione does not offer (a
    client secret, other grant types) is not registered."""
    if not isinstance(metadata, dict):
        raise OAuthError("invalid_client_metadata", "the metadata must be a JSON object")
    uris = metadata.get("redirect_uris")
    if not isinstance(uris, list) or not 1 <= len(uris) <= MAX_REDIRECT_URIS:
        message = f"redirect_uris must list 1 to {MAX_REDIRECT_URIS} URIs"
        raise OAuthError("invalid_redirect_uri", message)
    if not all(isinstance(u, str) and parse_redirect_uri(u) for u in uris):
        message = "a redirect URI must be https, or http on localhost, 127.0.0.1 or [::1]"
        raise OAuthError("invalid_redirect_uri", message)
    for key, needed in (("grant_types", "authorization_code"), ("response_types", "code")):
        values = metadata.get(key)
        if values is not None and (not isinstance(values, list) or needed not in values):
            raise OAuthError("invalid_client_metadata", f"{key} must include {needed}")
    name = metadata.get("client_name", "")
    if not isinstance(name, str):
        raise OAuthError("invalid_client_metadata", "client_name must be a string")
    # no control, format (bidirectional overrides), surrogate or unassigned characters
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C"))
    client = Client(
        secrets.token_urlsafe(24), name.strip()[:MAX_CLIENT_NAME], tuple(uris), time.time()
    )
    with db.immediate(conn):
        conn.execute(
            "DELETE FROM oauth_clients WHERE approved = 0 AND (created_at < ? OR id NOT IN"
            " (SELECT id FROM oauth_clients WHERE approved = 0"
            " ORDER BY created_at DESC, rowid DESC LIMIT ?))",
            (client.created_at - PENDING_CLIENT_TTL_SECS, MAX_PENDING_CLIENTS - 1),
        )
        conn.execute(
            "INSERT INTO oauth_clients (id, name, redirect_uris, created_at) VALUES (?, ?, ?, ?)",
            (client.id, client.name, json.dumps(client.redirect_uris), client.created_at),
        )
    return client


def get_client(conn: sqlite3.Connection, client_id: str) -> Client | None:
    row = conn.execute(
        "SELECT id, name, redirect_uris, created_at FROM oauth_clients WHERE id = ?", (client_id,)
    ).fetchone()
    if row is None:
        return None
    uris = tuple(json.loads(row["redirect_uris"]))
    return Client(row["id"], row["name"], uris, row["created_at"])


# --- codes and tokens ---------------------------------------------------------


def _prune(conn: sqlite3.Connection, now: float) -> None:
    """Drop expired tokens, and the grants that have neither a live code nor a token."""
    conn.execute("DELETE FROM oauth_tokens WHERE expires_at <= ?", (now,))
    conn.execute(
        "DELETE FROM oauth_grants WHERE code_expires_at <= ? AND NOT EXISTS"
        " (SELECT 1 FROM oauth_tokens t WHERE t.grant_id = oauth_grants.id)",
        (now,),
    )


def check_challenge(challenge: str | None, method: str | None) -> None:
    """PKCE with S256 is required; an absent method means ``plain``, which is refused."""
    if method != "S256" or not challenge or not _PKCE_CHALLENGE.fullmatch(challenge):
        raise OAuthError("invalid_request", "PKCE with code_challenge_method S256 is required")


def create_code(
    conn: sqlite3.Connection,
    client: Client,
    user: User,
    *,
    issuer_url: str,
    redirect_uri: str,
    code_challenge: str,
    scopes: Iterable[Scope],
) -> str:
    """Record the user's approval of ``client`` and return its single-use authorization code."""
    code = "fione_oc_" + secrets.token_urlsafe(32)
    now = time.time()
    with db.immediate(conn):
        _prune(conn, now)
        approved = conn.execute("UPDATE oauth_clients SET approved = 1 WHERE id = ?", (client.id,))
        if approved.rowcount == 0:
            raise OAuthError("invalid_request", "unknown client")
        conn.execute(
            "INSERT INTO oauth_grants (client_id, user_id, resource, scopes, redirect_uri,"
            " code_sha256, code_challenge, code_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                client.id,
                user.id,
                resource(issuer_url),
                _text({Scope.READ, *scopes} & role_scopes(user.role)),
                redirect_uri,
                hash_token(code),
                code_challenge,
                now + CODE_TTL_SECS,
            ),
        )
    return code


def _verified(verifier: str, challenge: str) -> bool:
    if not _PKCE_VERIFIER.fullmatch(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return hmac.compare_digest(digest.rstrip(b"=").decode("ascii"), challenge)


def _issue(conn: sqlite3.Connection, grant: sqlite3.Row, user: User, now: float) -> dict:
    access = "fione_oa_" + secrets.token_urlsafe(32)
    refresh_token = "fione_or_" + secrets.token_urlsafe(32)
    for token, kind, ttl in (
        (access, "access", ACCESS_TTL_SECS),
        (refresh_token, "refresh", REFRESH_TTL_SECS),
    ):
        conn.execute(
            "INSERT INTO oauth_tokens (token_sha256, grant_id, kind, expires_at)"
            " VALUES (?, ?, ?, ?)",
            (hash_token(token), grant["id"], kind, now + ttl),
        )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_SECS,
        "refresh_token": refresh_token,
        "scope": _text(_scopes(grant["scopes"]) & role_scopes(user.role)),
    }


def _delete_grant(conn: sqlite3.Connection, grant_id: int) -> None:
    conn.execute("DELETE FROM oauth_grants WHERE id = ?", (grant_id,))


def exchange_code(
    conn: sqlite3.Connection,
    *,
    code: str,
    client_id: str,
    redirect_uri: str | None,
    code_verifier: str,
) -> dict:
    """Tokens for an authorization code. A code is spent by its first use, right or wrong;
    a second use revokes what the first one issued."""
    tokens = None
    now = time.time()
    with db.immediate(conn):
        grant = conn.execute(
            "SELECT * FROM oauth_grants WHERE code_sha256 = ?", (hash_token(code),)
        ).fetchone()
        if grant is not None:
            user = auth_service.get_user(conn, grant["user_id"])
            if (
                user is not None
                and not grant["code_used"]
                and grant["code_expires_at"] > now
                and grant["client_id"] == client_id
                and redirect_uri in (None, grant["redirect_uri"])
                and _verified(code_verifier, grant["code_challenge"])
            ):
                conn.execute("UPDATE oauth_grants SET code_used = 1 WHERE id = ?", (grant["id"],))
                tokens = _issue(conn, grant, user, now)
            else:
                _delete_grant(conn, grant["id"])
    if tokens is None:  # raised outside the transaction, so that the deletion stays
        raise OAuthError("invalid_grant", "the authorization code is not valid")
    return tokens


def refresh(
    conn: sqlite3.Connection, *, refresh_token: str, client_id: str, scope: str | None
) -> dict:
    """New tokens for a refresh token, which is spent; a spent one revokes the grant."""
    tokens = None
    now = time.time()
    with db.immediate(conn):
        row = conn.execute(
            "SELECT g.*, t.used, t.expires_at FROM oauth_tokens t"
            " JOIN oauth_grants g ON g.id = t.grant_id"
            " WHERE t.token_sha256 = ? AND t.kind = 'refresh'",
            (hash_token(refresh_token),),
        ).fetchone()
        if row is not None and row["used"]:
            _delete_grant(conn, row["id"])
        elif row is not None and row["expires_at"] > now and row["client_id"] == client_id:
            if scope is not None and not set(scope.split()) <= set(row["scopes"].split()):
                raise OAuthError("invalid_scope", "more than was granted")
            user = auth_service.get_user(conn, row["user_id"])
            if user is not None:
                _prune(conn, now)
                conn.execute(
                    "UPDATE oauth_tokens SET used = 1 WHERE token_sha256 = ?",
                    (hash_token(refresh_token),),
                )
                tokens = _issue(conn, row, user, now)
    if tokens is None:
        raise OAuthError("invalid_grant", "the refresh token is not valid")
    return tokens


def authenticate_access_token(
    conn: sqlite3.Connection, token: str, issuer_url: str
) -> tuple[User, frozenset[Scope]] | None:
    """The user and the scopes (what was granted and the user's role still allows) of an
    access token for this MCP server, else None; notes that the grant was used."""
    row = conn.execute(
        "SELECT g.id, g.user_id, g.scopes, g.last_used_at FROM oauth_tokens t"
        " JOIN oauth_grants g ON g.id = t.grant_id"
        " WHERE t.token_sha256 = ? AND t.kind = 'access' AND t.expires_at > ? AND g.resource = ?",
        (hash_token(token), time.time(), resource(issuer_url)),
    ).fetchone()
    user = None if row is None else auth_service.get_user(conn, row["user_id"])
    if user is None:
        return None
    stale = (datetime.now(UTC) - auth_service.LAST_USED_INTERVAL).strftime("%Y-%m-%d %H:%M:%S")
    if row["last_used_at"] is None or row["last_used_at"] <= stale:
        conn.execute(
            "UPDATE oauth_grants SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?", (row["id"],)
        )
    return user, _scopes(row["scopes"]) & role_scopes(user.role)


# --- what a user sees ---------------------------------------------------------


def list_grants(conn: sqlite3.Connection, user_id: int) -> list[Grant]:
    """The user's connected clients, newest first: the grants that still have a token that
    works."""
    rows = conn.execute(
        "SELECT g.id, c.name, g.redirect_uri, g.scopes, g.created_at, g.last_used_at"
        " FROM oauth_grants g JOIN oauth_clients c ON c.id = g.client_id"
        " WHERE g.user_id = ? AND EXISTS (SELECT 1 FROM oauth_tokens t"
        " WHERE t.grant_id = g.id AND t.used = 0 AND t.expires_at > ?)"
        " ORDER BY g.id DESC",
        (user_id, time.time()),
    )
    return [
        Grant(
            r["id"],
            r["name"],
            r["redirect_uri"],
            _scopes(r["scopes"]),
            r["created_at"],
            r["last_used_at"],
        )
        for r in rows
    ]


def revoke_grant(conn: sqlite3.Connection, user_id: int, grant_id: int) -> bool:
    """End one of the user's grants; False when the user has no such grant."""
    cur = conn.execute("DELETE FROM oauth_grants WHERE id = ? AND user_id = ?", (grant_id, user_id))
    return cur.rowcount > 0
