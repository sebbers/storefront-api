"""Sign in with GitHub: authorization code flow with state and PKCE (S256).

start:    make a random state and PKCE verifier, store hash(state) + verifier + redirect_to in
          oauth_states (10 minutes), and return GitHub's authorize URL. The API layer also puts
          the raw state in a short-lived cookie: the callback must come back to the same
          browser that started the flow (this blocks login CSRF, where an attacker sends a
          victim a callback URL carrying the attacker's own code and state).
callback: check the state against the cookie, claim the stored state (single use), commit,
          THEN call GitHub (no transaction open across network calls), and finally link or
          create the account in one transaction.

Account resolution, in order:
  1. an oauth_identities row for this GitHub account -> that user;
  2. a user whose email equals GitHub's *verified primary* email -> link to them. If that
     local account was never verified, its password is cleared and its sessions revoked: an
     attacker could have registered the victim's address in advance (pre-account takeover),
     and GitHub has just proved who really owns it;
  3. otherwise a new user with no password (password_hash NULL) and a verified email.
"""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

from sqlalchemy.orm import Session

from app.auth.sessions import revoke_all_for_user
from app.auth.tokens import hash_token
from app.config import get_settings
from app.errors import AppError
from app.events import emit
from app.repositories import users as repo
from app.services.auth import ClientContext, send_welcome, start_session

PROVIDER = "github"
STATE_TTL = timedelta(minutes=10)
AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
API_URL = "https://api.github.com"
SCOPES = "read:user user:email"
CALLBACK_PATH = "/api/v1/auth/oauth/github/callback"


class OAuthError(AppError):
    """Anything that ends the flow. The API turns it into a redirect to the login page."""

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(code, message, status=status)


# ---------- pure helpers ----------


def safe_redirect_path(value: str | None) -> str | None:
    """Only same-site relative paths ("/account", "/p/x?y=1") may be redirect targets. Rejects
    absolute URLs, scheme-relative "//evil.com", backslash tricks ("/\\evil.com", which some
    browsers treat as "//"), and control characters. None when unsafe; "/" for empty input."""
    if value is None or value == "":
        return "/"
    if len(value) > 2000 or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return None
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return None
    return value


def pkce_challenge(verifier: str) -> str:
    """RFC 7636 S256: base64url(sha256(verifier)) without padding."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def callback_url() -> str:
    return get_settings().api_url.rstrip("/") + CALLBACK_PATH


# ---------- GitHub client (replaceable in tests) ----------


@dataclass(frozen=True)
class GitHubUser:
    id: str
    login: str
    name: str | None


class GitHubClient(Protocol):
    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str) -> str:
        """Trade the authorization code for an access token."""
        ...

    def get_user(self, access_token: str) -> GitHubUser: ...

    def get_verified_primary_email(self, access_token: str) -> str | None: ...


class HttpGitHubClient:
    def __init__(self, client_id: str, client_secret: str, *, timeout: float = 10.0):
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout

    def _api(self, path: str, access_token: str) -> Any:
        import httpx  # lazily: route discovery imports this module, httpx is only needed here

        try:
            res = httpx.get(
                f"{API_URL}{path}",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=self.timeout,
            )
            res.raise_for_status()
            return res.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OAuthError("oauth_failed", "Couldn't reach GitHub, try again", status=502) from exc

    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str) -> str:
        import httpx

        try:
            res = httpx.post(
                TOKEN_URL,
                headers={"Accept": "application/json"},
                data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
                timeout=self.timeout,
            )
            res.raise_for_status()
            body = res.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OAuthError("oauth_failed", "Couldn't reach GitHub, try again", status=502) from exc
        token = body.get("access_token") if isinstance(body, dict) else None
        if not token:
            # GitHub answers 200 with {"error": "bad_verification_code"} for a bad or reused code.
            raise OAuthError("oauth_failed", "GitHub didn't accept the sign-in, try again")
        return str(token)

    def get_user(self, access_token: str) -> GitHubUser:
        data = self._api("/user", access_token)
        return GitHubUser(id=str(data["id"]), login=str(data.get("login") or ""), name=data.get("name"))

    def get_verified_primary_email(self, access_token: str) -> str | None:
        for entry in self._api("/user/emails", access_token):
            if entry.get("primary") and entry.get("verified"):
                return str(entry["email"])
        return None


def default_client() -> GitHubClient:
    settings = get_settings()
    return HttpGitHubClient(settings.github_client_id, settings.github_client_secret)


# ---------- use cases ----------


@dataclass(frozen=True)
class StartResult:
    authorize_url: str
    state: str  # raw; the API puts it in the browser-binding cookie


def start(session: Session, *, redirect_to: str | None, now: datetime) -> StartResult:
    settings = get_settings()
    if not settings.github_client_id or not settings.github_client_secret:
        raise AppError("oauth_not_configured", "Sign in with GitHub isn't set up", status=503)
    target = safe_redirect_path(redirect_to)
    if target is None:
        raise AppError("invalid_redirect", "redirect_to must be a relative path", field="redirect_to")

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)  # 86 chars, inside RFC 7636's 43..128
    repo.delete_expired_oauth_states(session, now=now)
    repo.insert_oauth_state(
        session,
        state_hash=hash_token(state),
        provider=PROVIDER,
        code_verifier=verifier,
        redirect_to=target,
        expires_at=now + STATE_TTL,
        now=now,
    )
    session.commit()
    query = urlencode(
        {
            "client_id": settings.github_client_id,
            "redirect_uri": callback_url(),
            "scope": SCOPES,
            "state": state,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
            "allow_signup": "true",
        }
    )
    return StartResult(f"{AUTHORIZE_URL}?{query}", state)


@dataclass(frozen=True)
class CallbackResult:
    user_id: int
    session_token: str
    redirect_to: str
    created: bool  # a new account was made
    linked: bool  # GitHub was linked to an existing account by email


def _state_invalid() -> OAuthError:
    return OAuthError("oauth_state_invalid", "This sign-in link has expired, start again")


def callback(
    session: Session,
    *,
    code: str | None,
    state: str | None,
    cookie_state: str | None,
    client: GitHubClient,
    ctx: ClientContext,
    now: datetime,
) -> CallbackResult:
    if not state or not cookie_state or not hmac.compare_digest(state, cookie_state):
        raise _state_invalid()
    stored = repo.consume_oauth_state(session, state_hash=hash_token(state), provider=PROVIDER, now=now)
    session.commit()  # the state is spent even if GitHub fails below
    if stored is None:
        raise _state_invalid()
    redirect_to = safe_redirect_path(stored.redirect_to) or "/"  # checked at start; checked again
    if not code:
        raise OAuthError("oauth_failed", "GitHub didn't return a sign-in code")

    access_token = client.exchange_code(code=code, code_verifier=stored.code_verifier, redirect_uri=callback_url())
    gh_user = client.get_user(access_token)
    email = client.get_verified_primary_email(access_token)

    try:
        user_id, created, linked = _resolve_user(session, gh_user, email, now=now)
    except OAuthError:
        session.rollback()  # undo a half-made link or account
        raise
    token = start_session(session, user_id, ctx, now=now)
    session.commit()
    return CallbackResult(user_id, token, redirect_to, created, linked)


def _resolve_user(session: Session, gh: GitHubUser, email: str | None, *, now: datetime) -> tuple[int, bool, bool]:
    """Returns (user_id, created, linked_by_email)."""
    existing_id = repo.get_oauth_identity_user(session, PROVIDER, gh.id)
    if existing_id is not None:
        repo.update_oauth_identity_email(session, PROVIDER, gh.id, email)
        return existing_id, False, False

    if email is None:
        raise OAuthError("oauth_email_unverified", "Your GitHub account needs a verified primary email to sign in here")

    user = repo.get_by_email(session, email)
    if user is not None:
        if repo.user_has_identity(session, user.id, PROVIDER):
            raise OAuthError(
                "oauth_account_conflict",
                "This email's account is already linked to a different GitHub account",
                status=409,
            )
        if not repo.insert_oauth_identity(
            session, user_id=user.id, provider=PROVIDER, provider_user_id=gh.id, email=email, now=now
        ):
            raise OAuthError("oauth_account_conflict", "This GitHub account is already linked", status=409)
        if not user.email_verified:
            # Pre-account-takeover defence: whoever set this unverified account's password may
            # not own the address. GitHub just proved who does.
            repo.set_password_hash(session, user.id, None, now=now)
            revoke_all_for_user(session, user.id, now=now)
            # ...and every link they may have requested, e.g. a change_email to their own inbox.
            repo.invalidate_all_auth_tokens(session, user.id, now=now)
            repo.mark_email_verified(session, user.id, now=now)
        return user.id, False, True

    new_id = repo.create_user(
        session, email=email, password_hash=None, name=gh.name or gh.login, now=now, email_verified_at=now
    )
    if new_id is None:  # a concurrent sign-up took the email between our SELECT and INSERT
        raise OAuthError("oauth_failed", "Sign-in collided with another request, try again", status=409)
    if not repo.insert_oauth_identity(
        session, user_id=new_id, provider=PROVIDER, provider_user_id=gh.id, email=email, now=now
    ):
        raise OAuthError("oauth_failed", "Sign-in collided with another request, try again", status=409)
    new_user = repo.get_by_id(session, new_id)
    assert new_user is not None
    send_welcome(session, new_user)
    emit(session, "user.registered", user_id=new_id)
    return new_id, True, False
