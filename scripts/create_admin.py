"""Create an admin, or promote an existing user to admin.

    uv run python -m scripts.create_admin --email me@example.com --password '...'
    uv run python -m scripts.create_admin --email existing@example.com            # promote
    uv run python -m scripts.create_admin --email existing@example.com --password '...' --reset-password

Passwords are hashed with argon2id (app.auth.passwords). Without --password on a new user,
the password is read from the terminal. --reset-password also signs the user out everywhere:
every live session is revoked, so someone already logged in with the old password is cut off.
The change is written to the audit log with no actor (a system action).
"""

import argparse
import getpass
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

from app import audit
from app.auth.passwords import hash_password
from app.auth.sessions import revoke_all_for_user
from app.db import transaction

MIN_PASSWORD_LENGTH = 10


@dataclass(frozen=True)
class AdminResult:
    user_id: int
    created: bool
    promoted: bool
    password_changed: bool
    sessions_revoked: int = 0


def create_or_promote(
    session: Session,
    *,
    email: str,
    password: str | None,
    name: str = "",
    reset_password: bool = False,
) -> AdminResult:
    """Idempotent: running it again for an admin changes nothing (unless resetting the password)."""
    email = email.strip()
    if "@" not in email or email.startswith("@") or email.endswith("@"):
        raise ValueError(f"not an email address: {email!r}")
    if password is not None and len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"passwords are at least {MIN_PASSWORD_LENGTH} characters")
    if reset_password and password is None:
        raise ValueError("--reset-password needs --password")

    existing = session.execute(
        text("SELECT id, role FROM users WHERE email = :email FOR UPDATE"), {"email": email}
    ).one_or_none()

    if existing is None:
        if password is None:
            raise ValueError("a new admin needs a password")
        user_id = int(
            session.execute(
                text(
                    "INSERT INTO users (email, password_hash, name, role, email_verified_at)"
                    " VALUES (:email, :ph, :name, 'admin', now()) RETURNING id"
                ),
                {"email": email, "ph": hash_password(password), "name": name},
            ).scalar_one()
        )
        audit.record(
            session, action="user.admin_created", entity_type="user", entity_id=user_id, after={"role": "admin"}
        )
        return AdminResult(user_id, created=True, promoted=False, password_changed=False)

    user_id = int(existing.id)
    promoted = existing.role != "admin"
    if promoted:
        session.execute(text("UPDATE users SET role = 'admin', updated_at = now() WHERE id = :id"), {"id": user_id})
        audit.record(
            session,
            action="user.promoted_to_admin",
            entity_type="user",
            entity_id=user_id,
            before={"role": existing.role},
            after={"role": "admin"},
        )
    changed = False
    revoked = 0
    if reset_password and password is not None:
        session.execute(
            text("UPDATE users SET password_hash = :ph, updated_at = now() WHERE id = :id"),
            {"id": user_id, "ph": hash_password(password)},
        )
        # A reset is often done because the account may be compromised: end every session.
        revoked = revoke_all_for_user(session, user_id, now=datetime.now(UTC))
        audit.record(
            session,
            action="user.password_reset_by_script",
            entity_type="user",
            entity_id=user_id,
            after={"sessions_revoked": revoked},
        )
        changed = True
    return AdminResult(user_id, created=False, promoted=promoted, password_changed=changed, sessions_revoked=revoked)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", help="omit to be prompted (new users) or to keep the current one")
    parser.add_argument("--name", default="")
    parser.add_argument("--reset-password", action="store_true", help="also replace an existing user's password")
    args = parser.parse_args(argv)

    password = args.password
    try:
        with transaction() as session:
            exists = session.execute(text("SELECT 1 FROM users WHERE email = :e"), {"e": args.email.strip()}).first()
            if password is None and (not exists or args.reset_password):
                password = getpass.getpass("Password: ")
            result = create_or_promote(
                session, email=args.email, password=password, name=args.name, reset_password=args.reset_password
            )
    except ValueError as exc:  # raised before anything is written; the transaction rolls back
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if result.created:
        print(f"Created admin {args.email} (id {result.user_id})")
    elif result.promoted:
        print(f"Promoted {args.email} (id {result.user_id}) to admin")
    else:
        print(f"{args.email} (id {result.user_id}) is already an admin")
    if result.password_changed:
        print(f"Password updated; signed out of {result.sessions_revoked} session(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
