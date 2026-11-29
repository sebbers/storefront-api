"""Request and response shapes for auth (/auth/*) and the account profile (/account/*)."""

import re
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

PASSWORD_MIN = 10
# argon2 handles long inputs, but an unbounded password is a cheap CPU/memory DoS.
PASSWORD_MAX = 256

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s.]+$")


def _email(value: str) -> str:
    value = value.strip()
    if len(value) > 254 or not _EMAIL_RE.match(value):
        raise ValueError("Enter a valid email address")
    return value


# email-validator isn't a dependency, so a deliberately loose check: the verification email is
# the real test of an address.
Email = Annotated[str, AfterValidator(_email)]
Password = Annotated[str, Field(min_length=PASSWORD_MIN, max_length=PASSWORD_MAX)]
# For checking an existing password: never enforce the length policy (it may predate it).
ExistingPassword = Annotated[str, Field(min_length=1, max_length=PASSWORD_MAX)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
Token = Annotated[str, Field(min_length=1, max_length=200)]


# ---------- requests ----------


class RegisterRequest(BaseModel):
    email: Email
    password: Password
    name: Name = ""


class LoginRequest(BaseModel):
    email: Email
    password: ExistingPassword


class VerifyEmailRequest(BaseModel):
    token: Token


class ForgotPasswordRequest(BaseModel):
    email: Email


class ResetPasswordRequest(BaseModel):
    token: Token
    password: Password


class UpdateProfileRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ChangePasswordRequest(BaseModel):
    current_password: ExistingPassword
    new_password: Password


class ChangeEmailRequest(BaseModel):
    new_email: Email
    password: ExistingPassword


# ---------- responses ----------


class UserOut(BaseModel):
    id: int
    email: str
    name: str
    role: str
    email_verified: bool
    has_password: bool = Field(description="False for accounts created with GitHub that never set a password")
    created_at: datetime


class StatusOut(BaseModel):
    status: str = Field(description="A short machine-readable outcome, e.g. 'sent' or 'verified'")


class VerifyEmailOut(BaseModel):
    status: str = Field(description="'verified' (registration) or 'email_changed'")
    email: str


class EmailChangeOut(BaseModel):
    status: str = "verification_sent"
    new_email: str


class SessionOut(BaseModel):
    id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    ip: str | None
    user_agent: str | None
    current: bool = Field(description="True for the session making this request")
