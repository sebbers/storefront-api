"""Pure pieces of auth: redirect validation, PKCE, request schemas, email templates."""

import base64
import hashlib
import re

import pytest
from pydantic import ValidationError

from app.emails import load_template
from app.schemas.auth import ChangePasswordRequest, LoginRequest, RegisterRequest, UpdateProfileRequest
from app.services.oauth import pkce_challenge, safe_redirect_path


@pytest.mark.parametrize(
    "value",
    ["/", "/account", "/p/some-product?ref=home#top", "/account/orders/SF-10042", "/a/b/../c"],
)
def test_safe_redirect_accepts_relative_paths(value: str) -> None:
    assert safe_redirect_path(value) == value


@pytest.mark.parametrize("value", [None, ""])
def test_safe_redirect_defaults_to_root(value: str | None) -> None:
    assert safe_redirect_path(value) == "/"


@pytest.mark.parametrize(
    "value",
    [
        "https://evil.example.com",
        "http://evil.example.com/account",
        "//evil.example.com",
        "///evil.example.com",
        "/\\evil.example.com",
        "\\\\evil.example.com",
        "javascript:alert(1)",
        "account",
        "evil.example.com/account",
        "/account\r\nSet-Cookie: x=y",
        "/\tevil",
        "/" + "a" * 2001,
    ],
)
def test_open_redirect_blocked_by_validator(value: str) -> None:
    assert safe_redirect_path(value) is None


def test_pkce_challenge_is_s256_base64url_without_padding() -> None:
    verifier = "a-verifier-of-sufficient-length-0123456789-abcdefghijklmnop"
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    challenge = pkce_challenge(verifier)
    assert challenge == expected
    assert len(challenge) == 43
    assert re.fullmatch(r"[A-Za-z0-9_-]+", challenge)


def test_register_requires_password_of_at_least_10_chars() -> None:
    with pytest.raises(ValidationError):
        RegisterRequest(email="a@example.com", password="123456789")
    assert RegisterRequest(email="a@example.com", password="1234567890").password == "1234567890"


def test_register_rejects_overlong_password() -> None:
    with pytest.raises(ValidationError):
        RegisterRequest(email="a@example.com", password="x" * 257)


@pytest.mark.parametrize("email", ["no-at-sign", "a@b", "a@@b.com", "a b@c.com", "@example.com", "a@example."])
def test_invalid_emails_rejected(email: str) -> None:
    with pytest.raises(ValidationError):
        RegisterRequest(email=email, password="long enough password")


def test_email_is_trimmed_and_name_stripped() -> None:
    body = RegisterRequest(email="  Ann@Example.com ", password="long enough password", name="  Ann  ")
    assert body.email == "Ann@Example.com"
    assert body.name == "Ann"


def test_login_does_not_apply_length_policy_to_existing_passwords() -> None:
    assert LoginRequest(email="a@example.com", password="short").password == "short"
    with pytest.raises(ValidationError):
        LoginRequest(email="a@example.com", password="")


def test_change_password_policy_applies_to_new_password_only() -> None:
    ChangePasswordRequest(current_password="old", new_password="a new long password")
    with pytest.raises(ValidationError):
        ChangePasswordRequest(current_password="old long password", new_password="short")


def test_profile_name_cannot_be_blank() -> None:
    with pytest.raises(ValidationError):
        UpdateProfileRequest(name="   ")


@pytest.mark.parametrize(
    ("template", "context"),
    [
        ("verify_email", {"url": "https://app.test/verify-email/tok", "name": "Ann"}),
        ("reset_password", {"url": "https://app.test/reset-password/tok", "name": "Ann"}),
        ("change_email", {"url": "https://app.test/verify-email/tok", "name": "Ann", "new_email": "n@example.com"}),
        ("welcome", {"url": "https://app.test/account", "name": "Ann"}),
    ],
)
def test_email_templates_render_link_in_text_and_html(template: str, context: dict[str, str]) -> None:
    subject, text_body, html_body = load_template(template)(context)
    assert subject
    assert context["url"] in text_body
    assert f'href="{context["url"]}"' in html_body
    assert "Hi Ann" in text_body


def test_email_templates_escape_html() -> None:
    _, _, html_body = load_template("welcome")({"url": "https://app.test/account", "name": "<script>x</script>"})
    assert "<script>" not in html_body


def test_email_templates_greet_without_a_name() -> None:
    _, text_body, _ = load_template("verify_email")({"url": "https://app.test/v/t", "name": ""})
    assert "Hi there" in text_body


def test_change_email_notice_goes_to_old_address_without_a_token_link() -> None:
    subject, text, html = load_template("change_email")(
        {
            "notice": True,
            "name": "Bo",
            "old_email": "bo@example.com",
            "new_email": "bo.new@example.com",
            "url": "http://localhost:3000/account",
        }
    )
    assert subject == "Your Storefront email address was changed"
    assert "bo@example.com" in text and "bo.new@example.com" in text
    assert "http://localhost:3000/account" in text and "http://localhost:3000/account" in html
    assert "/verify-email/" not in text


def test_oauth_module_imports_without_httpx() -> None:
    """Route discovery imports app.services.oauth; it must not need httpx at import time (it's
    a dev-only dependency in pyproject.toml today)."""
    import subprocess
    import sys

    code = "import sys; sys.modules['httpx'] = None; import app.services.oauth; import app.api.oauth"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
