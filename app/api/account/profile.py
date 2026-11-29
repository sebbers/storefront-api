"""/account/profile, /account/password, /account/email and /account/sessions."""

from fastapi import APIRouter, Response, status

from app.api.auth import clear_session_cookie, errors, user_out
from app.auth.deps import User
from app.clock import ClockDep
from app.deps import DB
from app.ratelimit import rate_limit
from app.schemas.auth import (
    ChangeEmailRequest,
    ChangePasswordRequest,
    EmailChangeOut,
    SessionOut,
    UpdateProfileRequest,
    UserOut,
)
from app.services import auth as service

router = APIRouter(prefix="/account", tags=["account"])


@router.patch("/profile", operation_id="updateProfile", response_model=UserOut, responses=errors(401, 422))
def update_profile(body: UpdateProfileRequest, user: User, db: DB, clock: ClockDep) -> UserOut:
    """Change the display name."""
    return user_out(service.update_profile(db, user_id=user.id, name=body.name, now=clock.now()))


@router.patch(
    "/password",
    operation_id="changePassword",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=errors(400, 401, 422, 429),
    dependencies=[rate_limit("change_password", 10, 300)],
)
def change_password(body: ChangePasswordRequest, user: User, db: DB, clock: ClockDep) -> Response:
    """Change the password (needs the current one: 400 `invalid_password`). Signs out every
    other session; this one stays signed in."""
    service.change_password(
        db,
        user_id=user.id,
        current_session_id=user.session_id,
        current_password=body.current_password,
        new_password=body.new_password,
        now=clock.now(),
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/email",
    operation_id="requestEmailChange",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=EmailChangeOut,
    responses=errors(400, 401, 409, 422, 429),
    dependencies=[rate_limit("change_email", 5, 300)],
)
def request_email_change(body: ChangeEmailRequest, user: User, db: DB, clock: ClockDep) -> EmailChangeOut:
    """Send a confirmation link to the new address. The email changes only when that link is
    used (POST /auth/verify-email)."""
    service.request_email_change(db, user_id=user.id, new_email=body.new_email, password=body.password, now=clock.now())
    return EmailChangeOut(new_email=body.new_email)


@router.get("/sessions", operation_id="listSessions", response_model=list[SessionOut], responses=errors(401))
def list_sessions(user: User, db: DB, clock: ClockDep) -> list[SessionOut]:
    """Active sessions, most recently used first. Bounded by how many devices a person signs in
    from, so not paginated."""
    return [
        SessionOut(
            id=s.id,
            created_at=s.created_at,
            last_seen_at=s.last_seen_at,
            expires_at=s.expires_at,
            ip=s.ip,
            user_agent=s.user_agent,
            current=s.id == user.session_id,
        )
        for s in service.list_sessions(db, user_id=user.id, now=clock.now())
    ]


@router.delete(
    "/sessions/{session_id}",
    operation_id="revokeSession",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=errors(401, 404),
)
def revoke_session(session_id: int, user: User, db: DB, clock: ClockDep) -> Response:
    """Sign out one of your sessions. 404 `session_not_found` if it isn't yours or is already
    gone. Revoking the current session also clears its cookie."""
    service.revoke_session(db, user_id=user.id, session_id=session_id, now=clock.now())
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    if session_id == user.session_id:
        clear_session_cookie(response)
    return response
