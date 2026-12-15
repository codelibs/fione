"""User management (admin only) and API tokens (one's own; admins may manage anyone's)."""

from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request

from fione import history
from fione.api.deps import AdminUser, AuthDep, Conn, CurrentUser, token_scopes
from fione.api.errors import ApiError, not_found, service_errors
from fione.api.schemas import IdPath, TokenIn, UserIn, UserPatch, token_out, user_out
from fione.api.security import password_work
from fione.auth import service as auth_service
from fione.auth.roles import ALL_SCOPES, Role, Scope

router = APIRouter(tags=["users"])


@router.get("/users")
def list_users(admin: AdminUser, conn: Conn) -> list[dict]:
    return [user_out(u) for u in auth_service.list_users(conn)]


# A token that could create an account or reset a password could log in with every right.
@router.post("/users", status_code=201)
@token_scopes(*ALL_SCOPES)
def create_user(body: UserIn, admin: AdminUser, request: Request, conn: Conn) -> dict:
    with password_work(), service_errors():
        user = auth_service.create_user(conn, body.username, body.password, body.role)
    history.note_target(request, user=user.username, role=user.role.value)
    return user_out(user)


@router.patch("/users/{user_id}")
@token_scopes(*ALL_SCOPES)
def update_user(
    user_id: IdPath, body: UserPatch, admin: AdminUser, request: Request, conn: Conn
) -> dict:
    """Change the role and/or reset the password (which ends the user's sessions). On one's own
    account the admin role cannot be given up and no password can be set (409): that needs the
    current one, ``POST /api/v1/auth/password``."""
    if body.role is None and body.password is None:
        raise ApiError(422, "invalid", "nothing to change: give role and/or password")
    target = auth_service.get_user(conn, user_id)
    if target is None:
        raise not_found("user not found")
    if body.password is not None and user_id == admin.id:
        message = "change your own password with POST /api/v1/auth/password"
        raise ApiError(409, "conflict", message)
    if body.role is not None:
        auth_service.set_role(conn, user_id, body.role, actor_id=admin.id)
        history.note_target(request, user=target.username, role=body.role.value)
    if body.password is not None:
        with password_work(), service_errors():
            auth_service.set_password(conn, user_id, body.password)
        history.note_target(request, user=target.username, password_reset=True)
    user = auth_service.get_user(conn, user_id)
    if user is None:
        raise not_found("user not found")
    return user_out(user)


@router.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: IdPath, admin: AdminUser, conn: Conn) -> None:
    """Refused (409) for the last admin, oneself and owners of projects or jobs."""
    auth_service.delete_user(conn, user_id, actor_id=admin.id)


@router.post("/tokens", status_code=201)
def create_token(body: TokenIn, auth: AuthDep, request: Request, conn: Conn) -> dict:
    """A new API token for the caller; the plaintext ``token`` is shown only here. A caller
    that uses a token gets at most that token's scopes and expiry, which are the default."""
    scopes = auth.scopes if body.scopes is None else {Scope.READ, *body.scopes}
    if not scopes <= auth.scopes:
        message = "a token cannot create a token with scopes it does not have"
        raise ApiError(403, "insufficient_scope", message)
    expires_at = body.expires_at
    if auth.expires_at is not None:
        limit = datetime.fromisoformat(auth.expires_at).replace(tzinfo=UTC)
        if expires_at is None:
            expires_at = limit
        elif expires_at > limit:
            message = "a token cannot create a token that expires after it does"
            raise ApiError(403, "forbidden", message)
    with service_errors():
        record, token = auth_service.create_token(
            conn, auth.user.id, body.name, scopes=scopes, expires_at=expires_at
        )
    history.note_token(request, record)
    return {**token_out(record), "token": token}


@router.get("/tokens")
def list_tokens(
    user: CurrentUser, conn: Conn, user_id: int | None = Query(None, ge=1, le=2**63 - 1)
) -> list[dict]:
    """The caller's tokens (admins may pass ``user_id``); never the token or its hash."""
    owner = user.id if user_id is None else user_id
    if owner != user.id and user.role != Role.ADMIN:
        raise ApiError(403, "forbidden", "admin role required to list other users' tokens")
    return [token_out(t) for t in auth_service.list_tokens(conn, owner)]


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(token_id: IdPath, user: CurrentUser, request: Request, conn: Conn) -> None:
    record = auth_service.get_token(conn, token_id)
    if record is None or (record.user_id != user.id and user.role != Role.ADMIN):
        raise not_found("token not found")
    auth_service.revoke_token(conn, token_id)
    holder = None if record.user_id == user.id else auth_service.get_user(conn, record.user_id)
    history.note_token(request, record, **({"user": holder.username} if holder else {}))
