"""Sign in with GitHub. Both routes are top-level browser navigations, so they answer with
302 redirects, never JSON (except a bad redirect_to at start, which is a frontend bug)."""

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse

from app.api.auth import client_context, errors, set_session_cookie
from app.clock import ClockDep
from app.config import get_settings
from app.deps import DB
from app.services import oauth as service
from app.services.oauth import GitHubClient, OAuthError

STATE_COOKIE = "sf_oauth_state"
STATE_COOKIE_PATH = "/api/v1/auth/oauth/github"

router = APIRouter(prefix="/auth/oauth", tags=["auth"])


def get_github_client() -> GitHubClient:
    """Dependency so tests can swap in a fake (no network in tests)."""
    return service.default_client()


GitHub = Annotated[GitHubClient, Depends(get_github_client)]


def _app_url(path: str) -> str:
    return get_settings().app_url.rstrip("/") + path


def _clear_state_cookie(response: RedirectResponse) -> None:
    response.delete_cookie(
        STATE_COOKIE, path=STATE_COOKIE_PATH, httponly=True, samesite="lax", secure=get_settings().session_cookie_secure
    )


@router.get(
    "/github/start",
    operation_id="startGithubOauth",
    response_class=RedirectResponse,
    status_code=302,
    responses={302: {"description": "Redirect to GitHub's authorize page"}, **errors(400, 503)},
)
def start(
    db: DB,
    clock: ClockDep,
    redirect_to: Annotated[str | None, Query(description="Relative path to return to after sign-in")] = None,
) -> RedirectResponse:
    """Begin "Sign in with GitHub". 400 `invalid_redirect` unless redirect_to is a relative path."""
    result = service.start(db, redirect_to=redirect_to, now=clock.now())
    response = RedirectResponse(result.authorize_url, status_code=302)
    response.set_cookie(
        STATE_COOKIE,
        result.state,
        max_age=int(service.STATE_TTL.total_seconds()),
        path=STATE_COOKIE_PATH,
        httponly=True,
        samesite="lax",  # sent on GitHub's top-level redirect back to us
        secure=get_settings().session_cookie_secure,
    )
    return response


@router.get(
    "/github/callback",
    operation_id="githubOauthCallback",
    response_class=RedirectResponse,
    status_code=302,
    responses={
        302: {
            "description": "Signed in: redirect to redirect_to on the app. On failure: redirect to"
            " /login?error=<code> (oauth_state_invalid, oauth_failed, oauth_email_unverified,"
            " oauth_account_conflict, oauth_denied)"
        }
    },
)
def callback(
    request: Request,
    db: DB,
    clock: ClockDep,
    github: GitHub,
    code: str | None = None,
    state: str | None = None,
    error: Annotated[str | None, Query(description="Set by GitHub when the user cancels")] = None,
) -> RedirectResponse:
    """GitHub redirects here after the user approves (or cancels)."""
    try:
        if error:
            raise OAuthError("oauth_denied", "GitHub sign-in was cancelled")
        result = service.callback(
            db,
            code=code,
            state=state,
            cookie_state=request.cookies.get(STATE_COOKIE),
            client=github,
            ctx=client_context(request),
            now=clock.now(),
        )
    except OAuthError as exc:
        failed = RedirectResponse(_app_url("/login?" + urlencode({"error": exc.code})), status_code=302)
        _clear_state_cookie(failed)
        return failed

    response = RedirectResponse(_app_url(result.redirect_to), status_code=302)
    set_session_cookie(response, result.session_token)
    _clear_state_cookie(response)
    return response
