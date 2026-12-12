"""The consent page: ``/oauth/authorize``, where the signed-in user lets an MCP client act for
them (``fione.auth.oauth``).

A faulty request is answered with an error page, never with a redirect: anyone can register a
client, and a link to this page must not send the visitor on without being asked.
"""

from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from fione.api.deps import Auth, Conn, cookie_auth
from fione.api.routes_oauth import AUTHORIZE_PATH, served_issuer
from fione.auth import oauth
from fione.auth.roles import Scope
from fione.web.access import SmallForm, field, form_auth
from fione.web.headers import CONTENT_SECURITY_POLICY
from fione.web.views import UiError, render, to_login

router = APIRouter(include_in_schema=False)

MAX_STATE_LENGTH = 1024


@dataclass(frozen=True)
class AuthRequest:
    client: oauth.Client
    redirect_uri: str
    state: str | None
    code_challenge: str
    scopes: frozenset[Scope]  # asked for


def _parse(request: Request, conn, issuer: str) -> AuthRequest:
    """The authorization request in the query string (the form on the page posts to the same
    one, so it is checked again)."""
    query = request.query_params

    def one(name: str) -> str | None:
        values = query.getlist(name)
        return values[0] if len(values) == 1 else None

    client = oauth.get_client(conn, one("client_id") or "")
    if client is None:
        raise UiError(400, "oauth.error.client")
    redirect_uri = one("redirect_uri")
    if redirect_uri is None or not oauth.redirect_allowed(client, redirect_uri):
        raise UiError(400, "oauth.error.redirect")
    state = one("state")
    if state is not None and not (
        len(state) <= MAX_STATE_LENGTH and state.isascii() and state.isprintable()
    ):
        state = None  # not sent back; refused below
    names = [name for name, _ in query.multi_items() if name != "resource"]
    if not (
        len(names) == len(set(names))  # no parameter twice, but resource (RFC 8707)
        and state == one("state")
        and one("response_type") == "code"
        and oauth.valid_challenge(one("code_challenge"), one("code_challenge_method"))
        and all(oauth.is_resource(r, issuer) for r in query.getlist("resource"))
    ):
        raise UiError(400, "oauth.error.request")
    scopes = oauth.requested_scopes(one("scope"))
    return AuthRequest(client, redirect_uri, state, one("code_challenge"), scopes)


def _back(issuer: str, redirect_uri: str, state: str | None, **params: str) -> RedirectResponse:
    """Send the browser back to the client with ``params``, the ``state`` and the issuer."""
    if state is not None:
        params["state"] = state
    params["iss"] = issuer  # RFC 9207
    separator = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(redirect_uri + separator + urlencode(params), 303)


def _policy(redirect_uri: str) -> str:
    """The pages' policy, which also lets the form's answer go to the client: browsers check
    ``form-action`` on the redirect too."""
    parts = urlsplit(redirect_uri)
    # a policy cannot name an IPv6 address
    target = "http:" if parts.netloc.startswith("[") else f"{parts.scheme}://{parts.netloc}"
    return CONTENT_SECURITY_POLICY.replace("form-action 'self'", f"form-action 'self' {target}")


def _page(request: Request, auth: Auth, asked: AuthRequest) -> Response:
    offered = asked.scopes & oauth.role_scopes(auth.user.role)
    response = render(
        request,
        "oauth_consent.html",
        auth,
        client_name=asked.client.name,
        redirect_uri=asked.redirect_uri,
        redirect_host=urlsplit(asked.redirect_uri).netloc,
        loopback=oauth.is_loopback(asked.redirect_uri),
        all_scopes=[s.value for s in Scope],
        offered=[s.value for s in Scope if s in offered],
        limited=not asked.scopes <= offered,
    )
    response.headers["Content-Security-Policy"] = _policy(asked.redirect_uri)
    return response


@router.get(AUTHORIZE_PATH)
def consent_page(request: Request, conn: Conn) -> Response:
    issuer = served_issuer(request, conn)
    asked = _parse(request, conn, issuer)
    auth = cookie_auth(request, conn)
    if auth is None:
        return to_login(request)
    return _page(request, auth, asked)


@router.post(AUTHORIZE_PATH)
def decide(request: Request, conn: Conn, form: SmallForm) -> Response:
    issuer = served_issuer(request, conn)
    auth = form_auth(request, conn, form)
    asked = _parse(request, conn, issuer)
    decision = field(form, "decision")
    if decision == "deny":
        return _back(issuer, asked.redirect_uri, asked.state, error="access_denied")
    if decision != "approve":
        raise UiError(400, "error.form")
    # what was asked for, less what the user took away; create_code caps it at the role
    scopes = [s for s in asked.scopes if s == Scope.READ or field(form, s.value)]
    try:
        code = oauth.create_code(
            conn,
            asked.client,
            auth.user,
            issuer_url=issuer,
            redirect_uri=asked.redirect_uri,
            code_challenge=asked.code_challenge,
            scopes=scopes,
        )
    except oauth.OAuthError:
        raise UiError(400, "oauth.error.client") from None
    return _back(issuer, asked.redirect_uri, asked.state, code=code)
