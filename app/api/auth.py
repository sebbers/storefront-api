"""/auth/*: register, login, logout, email verification, password reset, current user.

HTTP only: build the client context, call one service, set or clear the session cookie.
The cookie helpers here are shared with the OAuth and account routers.
"""

import ipaddress
from typing import Any

from fastapi import APIRouter, Request, Response, status

from app.auth.deps import OptionalUser, User
from app.auth.sessions import SESSION_COOKIE, SESSION_TTL
from app.clock import ClockDep
from app.config import get_settings
from app.deps import DB
from app.ratelimit import client_ip, rate_limit
from app.repositories.users import UserRecord
from app.schemas.auth import (
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    ResetPasswordRequest,
    StatusOut,
    UserOut,
    VerifyEmailOut,
    VerifyEmailRequest,
)
from app.schemas.common import ErrorResponse
from app.services import auth as service
from app.services.auth import ClientContext

CART_COOKIE = "sf_cart"
VISITOR_COOKIE = "sf_vid"

router = APIRouter(prefix="/auth", tags=["auth"])


def errors(*codes: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI entries for the error statuses a route can return (all share one shape)."""
    return {code: {"model": ErrorResponse} for code in codes}


# ---------- helpers shared with app/api/oauth.py and app/api/account/profile.py ----------


def request_ip(request: Request) -> str | None:
    """The client IP if it parses as one (it's stored as inet), else None."""
    raw = client_ip(request)
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def client_context(request: Request) -> ClientContext:
    return ClientContext(
        ip=request_ip(request),
        user_agent=request.headers.get("user-agent"),
        cart_token=request.cookies.get(CART_COOKIE),
        visitor_id=request.cookies.get(VISITOR_COOKIE),
    )


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_TTL.total_seconds()),
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_settings().session_cookie_secure,
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=get_settings().session_cookie_secure,
    )


def user_out(user: UserRecord) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        name=user.name,
        role=user.role,
        email_verified=user.email_verified,
        has_password=user.password_hash is not None,
        created_at=user.created_at,
    )


# ---------- routes ----------


@router.post(
    "/register",
    operation_id="registerUser",
    status_code=status.HTTP_201_CREATED,
    response_model=UserOut,
    responses=errors(409, 422, 429),
    dependencies=[rate_limit("register", 5, 60)],
)
def register(body: RegisterRequest, request: Request, response: Response, db: DB, clock: ClockDep) -> UserOut:
    """Create an account, send the verification email and sign the caller in. 409 `email_taken`
    if the email already has an account."""
    result = service.register(
        db,
        email=body.email,
        password=body.password,
        name=body.name,
        ctx=client_context(request),
        now=clock.now(),
    )
    set_session_cookie(response, result.session_token)
    return user_out(result.user)


@router.post(
    "/login",
    operation_id="loginUser",
    response_model=UserOut,
    responses=errors(401, 422, 429),
    dependencies=[rate_limit("login", 10, 60)],
)
def login(body: LoginRequest, request: Request, response: Response, db: DB, clock: ClockDep) -> UserOut:
    """Sign in with email and password. 401 `invalid_credentials` for an unknown email or a wrong
    password alike; 429 `account_locked` after too many failures for this email."""
    result = service.login(db, email=body.email, password=body.password, ctx=client_context(request), now=clock.now())
    set_session_cookie(response, result.session_token)
    return user_out(result.user)


@router.post("/logout", operation_id="logoutUser", status_code=status.HTTP_204_NO_CONTENT)
def logout(user: OptionalUser, db: DB, clock: ClockDep) -> Response:
    """Revoke this session and clear the cookie. Succeeds even when not signed in."""
    if user is not None and user.session_id:
        service.logout(db, session_id=user.session_id, now=clock.now())
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_session_cookie(response)
    return response


@router.post(
    "/verify-email",
    operation_id="verifyEmail",
    response_model=VerifyEmailOut,
    responses=errors(400, 409, 422),
)
def verify_email(body: VerifyEmailRequest, user: OptionalUser, db: DB, clock: ClockDep) -> VerifyEmailOut:
    """Use a link from a verification or email-change email. 400 `token_invalid` if the token is
    unknown, expired or already used. Applying an email change signs out every other session
    of that account (this one stays signed in if it belongs to the same account)."""
    result = service.verify_email(
        db,
        token=body.token,
        now=clock.now(),
        current_user_id=user.id if user else None,
        current_session_id=user.session_id if user else None,
    )
    return VerifyEmailOut(status=result.status, email=result.email)


@router.post(
    "/resend-verification",
    operation_id="resendVerification",
    response_model=StatusOut,
    responses=errors(401, 429),
    dependencies=[rate_limit("resend_verification", 3, 300)],
)
def resend_verification(user: User, db: DB, clock: ClockDep) -> StatusOut:
    """Send a fresh verification link to the signed-in user: `sent` or `already_verified`."""
    return StatusOut(status=service.resend_verification(db, user_id=user.id, now=clock.now()))


@router.post(
    "/forgot-password",
    operation_id="forgotPassword",
    response_model=StatusOut,
    responses=errors(422, 429),
    dependencies=[rate_limit("forgot_password", 5, 300)],
)
def forgot_password(body: ForgotPasswordRequest, db: DB, clock: ClockDep) -> StatusOut:
    """Email a reset link if the account exists. Always answers `sent`, so the response never
    reveals whether an email has an account."""
    service.forgot_password(db, email=body.email, now=clock.now())
    return StatusOut(status="sent")


@router.post(
    "/reset-password",
    operation_id="resetPassword",
    response_model=UserOut,
    responses=errors(400, 422),
)
def reset_password(
    body: ResetPasswordRequest, request: Request, response: Response, db: DB, clock: ClockDep
) -> UserOut:
    """Set a new password from a reset link. Signs out every other session and signs this
    browser in. 400 `token_invalid` if the link is unknown, expired or already used."""
    result = service.reset_password(
        db, token=body.token, password=body.password, ctx=client_context(request), now=clock.now()
    )
    set_session_cookie(response, result.session_token)
    return user_out(result.user)


@router.get("/me", operation_id="getMe", response_model=UserOut, responses=errors(401))
def me(user: User, db: DB) -> UserOut:
    """The signed-in user."""
    return user_out(service.get_user(db, user.id))
