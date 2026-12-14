"""The account page: who one is, one's password, one's API tokens and the MCP clients one
has connected (``fione.auth.oauth``), with the API's rules.

The password change goes through the API's own path (``change_own_password``: the login
throttle, the same policy) and re-issues the session cookie, since every session is bound to
the password. A new token's secret is shown once: the creating post redirects to the account
page, which takes the secret from a short-lived server-side handoff keyed by the user and
the session (never the URL, a cookie or the log), so a reload or a second tab shows nothing.
"""

import math
import threading
import time
from collections import OrderedDict
from datetime import UTC, date, datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from fione import history
from fione.api.deps import Auth, Conn, request_host
from fione.api.errors import ApiError
from fione.api.routes_auth import change_own_password, start_session
from fione.api.schemas import MAX_PASSWORD_LENGTH
from fione.auth import oauth
from fione.auth import service as auth_service
from fione.auth.passwords import MIN_PASSWORD_LENGTH
from fione.auth.roles import Role, Scope
from fione.switches import mcp_switches
from fione.web.access import SmallForm, field, form_auth, parse_id, signed_in
from fione.web.views import UiError, render

router = APIRouter(include_in_schema=False)

TOKENS_PER_PAGE = 20
MAX_TOKEN_NAME = 100  # as the API's token name
HANDOFF_SECS = 120  # how long a new token's secret waits for its one page view
HANDOFF_SIZE = 1024
HANDOFF_PER_USER = 8  # one user's sessions cannot push out other users' secrets
DONE = ("password", "revoked", "disconnected")  # ?done=: the confirmation shown after a change


class SecretHandoff:
    """Secrets, each for ``ttl`` seconds, taken (and so removed) by the one page view that
    shows it. Keys are ``(user id, session)``: at most ``per_user`` per user (their oldest is
    dropped first), and ``size`` in all. In memory, per process: the app runs as one worker."""

    def __init__(
        self, size: int = HANDOFF_SIZE, ttl: float = HANDOFF_SECS, per_user: int = HANDOFF_PER_USER
    ):
        self._size, self._ttl, self._per_user = size, ttl, per_user
        self._items: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def put(self, key: tuple, value) -> None:
        with self._lock:
            now = time.monotonic()
            for old in [k for k, (expires, _) in self._items.items() if expires <= now]:
                del self._items[old]
            self._items[key] = (now + self._ttl, value)
            self._items.move_to_end(key)
            mine = [k for k in self._items if k[0] == key[0]]
            for old in mine[: max(0, len(mine) - self._per_user)]:
                del self._items[old]
            while len(self._items) > self._size:
                self._items.popitem(last=False)

    def take(self, key):
        with self._lock:
            expires, value = self._items.pop(key, (0.0, None))
        return value if expires > time.monotonic() else None


def _handoff(request: Request) -> SecretHandoff:
    return request.app.state.ui_token_handoff


def _key(auth: Auth) -> tuple[int, str]:
    return auth.user.id, auth.session.csrf


def _page_number(value: str | None, pages: int) -> int:
    if value is None or not value.isascii() or not value.isdigit() or len(value) > 12:
        return 1
    return min(pages, max(1, int(value)))


def _view(
    request: Request,
    conn,
    auth: Auth,
    *,
    status: int = 200,
    errors: dict | None = None,
    created: dict | None = None,
    token_name: str = "",
    token_form: dict | None = None,
    retry: str | None = None,
) -> Response:
    total = auth_service.count_tokens(conn, auth.user.id)
    pages = max(1, math.ceil(total / TOKENS_PER_PAGE))
    number = _page_number(request.query_params.get("page"), pages)
    tokens = auth_service.page_tokens(
        conn, auth.user.id, limit=TOKENS_PER_PAGE, offset=(number - 1) * TOKENS_PER_PAGE
    )
    done = request.query_params.get("done")
    grants = oauth.list_grants(conn, auth.user.id)
    clients = [{"grant": g, "host": urlsplit(g.redirect_uri).netloc} for g in grants]
    settings = request.app.state.settings
    issuer = oauth.issuer(settings.public_url)
    if issuer and not mcp_switches(conn, settings).enabled:
        issuer = None
    response = render(
        request,
        "account.html",
        auth,
        status=status,
        nav="account",
        roles=[r.value for r in Role],
        tokens=tokens,
        total=total,
        clients=clients,
        # the address MCP clients connect to, where they can sign in without a token
        mcp_url=oauth.resource(issuer) if issuer else None,
        page_number=number,
        pages=pages,
        created=created,
        errors=errors or {},
        token_name=token_name,
        # what the form last asked for, else every scope and no expiry
        token_form=token_form or {"scopes": [s.value for s in Scope], "expires_on": ""},
        all_scopes=[s.value for s in Scope],
        today=datetime.now(UTC).date().isoformat(),
        done=done if done in DONE and status == 200 else None,
        min_password=MIN_PASSWORD_LENGTH,
        max_password=MAX_PASSWORD_LENGTH,
        max_token_name=MAX_TOKEN_NAME,
        api_base=f"{request.url.scheme}://{request_host(request) or 'localhost'}",
        here="/account",
    )
    if retry:
        response.headers["Retry-After"] = retry
    return response


@router.get("/account")
def account(request: Request, conn: Conn) -> Response:
    auth = signed_in(request, conn)
    created = _handoff(request).take(_key(auth))
    return _view(request, conn, auth, created=created)


def _password_errors(current: str, new: str, confirm: str) -> dict:
    """The API's limits (checked before the throttle counts an attempt) and the repeat."""
    errors = {}
    if not current or len(current) > MAX_PASSWORD_LENGTH:
        errors["current"] = "account.error.current_wrong" if current else "account.error.current"
    if not MIN_PASSWORD_LENGTH <= len(new) <= MAX_PASSWORD_LENGTH:
        errors["new"] = "account.error.new_length"
    elif new != confirm:
        errors["confirm"] = "account.error.confirm"
    return errors


@router.post("/account/password")
def change_password(request: Request, conn: Conn, form: SmallForm) -> Response:
    auth = form_auth(request, conn, form)
    current = field(form, "current_password")
    new = field(form, "new_password")
    errors = _password_errors(current, new, field(form, "confirm_password"))
    if errors:
        return _view(request, conn, auth, status=422, errors=errors)
    try:
        change_own_password(request, conn, auth.user, current, new)
    except ApiError as e:
        key = {429: "error.throttled", 403: "account.error.current_wrong"}.get(
            e.status, "account.error.new_length"
        )
        retry = (e.headers or {}).get("Retry-After")
        name = "form" if e.status == 429 else ("current" if e.status == 403 else "new")
        return _view(request, conn, auth, status=e.status, errors={name: key}, retry=retry)
    response = RedirectResponse("/account?done=password", 303)
    start_session(request, response, conn, auth.user)  # the old session ended with it
    return response


def _expiry(value: str) -> datetime | None:
    """The end of the day ``value`` (UTC), None when empty; ``ValueError`` for a past day."""
    if not value:
        return None
    end = datetime.combine(date.fromisoformat(value), datetime.max.time(), tzinfo=UTC)
    if end < datetime.now(UTC):
        raise ValueError("the day has passed")
    return end


@router.post("/account/tokens")
def create_token(request: Request, conn: Conn, form: SmallForm) -> Response:
    auth = form_auth(request, conn, form)
    name = field(form, "name").strip()
    scopes = [s for s in Scope if s == Scope.READ or field(form, s.value)]
    expires_on = field(form, "expires_on").strip()
    errors = {}
    if not 1 <= len(name) <= MAX_TOKEN_NAME:
        errors["token"] = "account.error.token_name"
    try:
        expires_at = _expiry(expires_on)
    except ValueError:
        errors["expires_on"] = "account.error.token_expiry"
    if errors:
        asked = {"scopes": [s.value for s in scopes], "expires_on": expires_on[:10]}
        return _view(
            request,
            conn,
            auth,
            status=422,
            errors=errors,
            token_name=name[:200],
            token_form=asked,
        )
    record, secret = auth_service.create_token(
        conn, auth.user.id, name, scopes=scopes, expires_at=expires_at
    )
    history.note_token(request, record)
    _handoff(request).put(_key(auth), {"id": record.id, "name": record.name, "secret": secret})
    return RedirectResponse("/account", 303)


@router.post("/account/tokens/{tid}/revoke")
def revoke_token(request: Request, conn: Conn, tid: str, form: SmallForm) -> Response:
    """One's own tokens only: any other id is not found, also for administrators (the API
    lets them revoke anyone's; this page is about one's own)."""
    auth = form_auth(request, conn, form)
    record = auth_service.get_token(conn, parse_id(tid))
    if record is None or record.user_id != auth.user.id:
        raise UiError(404, "error.not_found")
    auth_service.revoke_token(conn, record.id)
    history.note_token(request, record)
    return RedirectResponse("/account?done=revoked", 303)


@router.post("/account/clients/{gid}/revoke")
def revoke_client(request: Request, conn: Conn, gid: str, form: SmallForm) -> Response:
    """Disconnect one of one's own clients: its tokens stop working at once."""
    auth = form_auth(request, conn, form)
    if not oauth.revoke_grant(conn, auth.user.id, parse_id(gid)):
        raise UiError(404, "error.not_found")
    return RedirectResponse("/account?done=disconnected", 303)
