"""Auth dependencies. Admin checks happen here, never inside a handler."""

import hmac
from typing import Annotated

from fastapi import Depends, Request

from app.auth.sessions import SESSION_COOKIE, CurrentUser, load_user
from app.clock import ClockDep
from app.config import get_settings
from app.deps import DB
from app.errors import Forbidden, Unauthorized

MCP_ADMIN = CurrentUser(
    id=0, email="mcp@system", name="Admin MCP server", role="admin", email_verified=True, session_id=0
)


def optional_user(request: Request, db: DB, clock: ClockDep) -> CurrentUser | None:
    """Session cookie for people. A bearer token equal to ADMIN_MCP_TOKEN authenticates the admin
    MCP server as a system admin (audit rows record it with actor_id NULL)."""
    bearer = request.headers.get("authorization", "")
    mcp_token = get_settings().admin_mcp_token
    if mcp_token and bearer.startswith("Bearer ") and hmac.compare_digest(bearer[7:], mcp_token):
        return MCP_ADMIN
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    return load_user(db, token, now=clock.now())


def current_user(user: Annotated[CurrentUser | None, Depends(optional_user)]) -> CurrentUser:
    if user is None:
        raise Unauthorized()
    return user


def require_admin(user: Annotated[CurrentUser, Depends(current_user)]) -> CurrentUser:
    if not user.is_admin:
        raise Forbidden()
    return user


OptionalUser = Annotated[CurrentUser | None, Depends(optional_user)]
User = Annotated[CurrentUser, Depends(current_user)]
Admin = Annotated[CurrentUser, Depends(require_admin)]


def actor_id(user: CurrentUser) -> int | None:
    """The audit-log actor for a user: None for the system MCP admin."""
    return user.id or None
