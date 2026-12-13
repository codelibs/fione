"""The OAuth endpoints a client calls itself (``fione.auth.oauth``): the metadata documents
(RFC 9728, RFC 8414), client registration (RFC 7591) and the token endpoint. They are outside
``/api``, take no session or API token, and answer 404 while OAuth or MCP is off. Errors have
the OAuth shape, ``{"error", "error_description"}``.
"""

import ipaddress
import json
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from fione.api.deps import Conn, client_ip
from fione.auth import oauth
from fione.auth.roles import Scope
from fione.switches import mcp_switches

PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
AUTHORIZE_PATH = "/oauth/authorize"
TOKEN_PATH = "/oauth/token"
REGISTER_PATH = "/oauth/register"
MAX_TOKEN_PARAMETERS = 16

router = APIRouter(include_in_schema=False)


def served_issuer(request: Request, conn) -> str:
    """The issuer, or 404 while there is nothing to authorize for."""
    settings = request.app.state.settings
    issuer = oauth.issuer(settings.public_url)
    if issuer is None or not mcp_switches(conn, settings).enabled:
        raise HTTPException(404)
    return issuer


def resource_metadata_url(issuer: str) -> str:
    """Where the metadata of the MCP server is (RFC 9728: its path after the well-known one)."""
    return f"{issuer}{PROTECTED_RESOURCE_PATH}/mcp"


@router.get(PROTECTED_RESOURCE_PATH)  # for clients that look at the root
@router.get(PROTECTED_RESOURCE_PATH + "/mcp")
def protected_resource_metadata(request: Request, conn: Conn) -> dict:
    issuer = served_issuer(request, conn)
    return {
        "resource": oauth.resource(issuer),
        "authorization_servers": [issuer],
        "scopes_supported": [s.value for s in Scope],
        "bearer_methods_supported": ["header"],
        "resource_name": "Fione",
    }


@router.get("/.well-known/oauth-authorization-server")
def authorization_server_metadata(request: Request, conn: Conn) -> dict:
    issuer = served_issuer(request, conn)
    return {
        "issuer": issuer,
        "authorization_endpoint": issuer + AUTHORIZE_PATH,
        "token_endpoint": issuer + TOKEN_PATH,
        "registration_endpoint": issuer + REGISTER_PATH,
        "scopes_supported": [s.value for s in Scope],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "authorization_response_iss_parameter_supported": True,
    }


async def _raw_body(request: Request) -> bytes:
    return await request.body()  # BodyLimit caps it while it is received


Body = Annotated[bytes, Depends(_raw_body)]


def _refused(code: str, description: str, status: int = 400, headers=None) -> JSONResponse:
    return JSONResponse({"error": code, "error_description": description}, status, headers)


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";")[0].strip().lower()


def _source(address: str) -> str:
    """What registrations are counted by: an IPv6 address by its /64, which one host holds."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 6 and not parsed.ipv4_mapped:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return address


@router.post(REGISTER_PATH)
def register(request: Request, conn: Conn, body: Body) -> JSONResponse:
    served_issuer(request, conn)
    # only JSON: another site's page cannot send it without a CORS preflight
    if _media_type(request) != "application/json":
        return _refused("invalid_client_metadata", "Content-Type must be application/json")
    # every registration counts (success is never called): this many per address and window
    retry = request.app.state.register_throttle.attempt((_source(client_ip(request)), ""))
    if retry is not None:
        message = "too many registrations; try again later"
        return _refused("temporarily_unavailable", message, 429, {"Retry-After": str(retry)})
    try:
        metadata = json.loads(body)
    except (ValueError, RecursionError):
        return _refused("invalid_client_metadata", "the body is not JSON")
    try:
        client = oauth.register_client(conn, metadata)
    except oauth.OAuthError as e:
        return _refused(e.code, e.description)
    registered = {
        "client_id": client.id,
        "client_id_issued_at": int(client.created_at),
        "client_name": client.name,
        "redirect_uris": list(client.redirect_uris),
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    return JSONResponse(registered, 201)


def _form(body: bytes) -> dict[str, str]:
    """The parameters of a form body; each at most once, but for ``resource`` (RFC 8707),
    whose values are joined by a space, so that two different ones match nothing."""
    try:
        pairs = parse_qsl(
            body.decode("ascii"), keep_blank_values=True, max_num_fields=MAX_TOKEN_PARAMETERS
        )
    except ValueError:
        raise oauth.OAuthError("invalid_request", "not a form body") from None
    values: dict[str, str] = {}
    for name, value in pairs:
        if name not in values:
            values[name] = value
        elif name != "resource":
            raise oauth.OAuthError("invalid_request", "a parameter is given twice")
        elif value != values[name]:
            values[name] += " " + value
    return values


def _required(form: dict[str, str], name: str) -> str:
    value = form.get(name)
    if not value:
        raise oauth.OAuthError("invalid_request", f"{name} is missing")
    return value


@router.post(TOKEN_PATH)
def token(request: Request, conn: Conn, body: Body) -> JSONResponse:
    issuer = served_issuer(request, conn)
    try:
        if _media_type(request) != "application/x-www-form-urlencoded":
            message = "Content-Type must be application/x-www-form-urlencoded"
            raise oauth.OAuthError("invalid_request", message)
        form = _form(body)
        grant_type = _required(form, "grant_type")
        if grant_type not in ("authorization_code", "refresh_token"):
            raise oauth.OAuthError("unsupported_grant_type", "unsupported grant_type")
        client_id = _required(form, "client_id")
        if oauth.get_client(conn, client_id) is None:
            raise oauth.OAuthError("invalid_client", "unknown client; register again")
        if "resource" in form and not oauth.is_resource(form["resource"], issuer):
            raise oauth.OAuthError("invalid_target", "this server only issues tokens for /mcp")
        if grant_type == "authorization_code":
            tokens = oauth.exchange_code(
                conn,
                code=_required(form, "code"),
                client_id=client_id,
                redirect_uri=form.get("redirect_uri"),
                code_verifier=_required(form, "code_verifier"),
            )
        else:
            tokens = oauth.refresh(
                conn,
                refresh_token=_required(form, "refresh_token"),
                client_id=client_id,
                scope=form.get("scope"),
            )
    except oauth.OAuthError as e:
        return _refused(e.code, e.description)
    return JSONResponse(tokens)
