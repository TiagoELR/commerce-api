"""Seed verified users for the k6 load tests.

Creates (or refreshes) deterministic customer accounts and a dedicated load
administrator directly in the target database. Intended for local/staging
environments only; production is refused unless explicitly overridden.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.core.security import hash_password
from app.db.session import SessionFactory, dispose_engine
from app.db.uow import UnitOfWork
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.auth import validate_password_strength

DEFAULT_PASSWORD = "Load-Test-Password-123"  # noqa: S105
DEFAULT_ADMIN_EMAIL = "load-admin@load.example.com"
DEFAULT_USERS = 30


def user_email(index: int) -> str:
    """1-based deterministic e-mail matching ``load/lib.js``."""
    return f"load-user-{index:03d}@load.example.com"


def _target(database_url: str) -> str:
    parts = urlsplit(database_url)
    return f"{parts.hostname}:{parts.port or 5432}{parts.path}"


async def seed(users: int, password: str, admin_email: str) -> dict[str, object]:
    validate_password_strength(password)
    hashed_password = hash_password(password)
    emails = [user_email(i) for i in range(1, users + 1)]

    async with SessionFactory() as session:
        uow = UnitOfWork(session)
        for index, email in enumerate(emails, start=1):
            user = await uow.users.get_by_email(email)
            if user is None:
                user = User(
                    email=email,
                    hashed_password=hashed_password,
                    full_name=f"Load User {index:03d}",
                    role=UserRole.CUSTOMER,
                    is_active=True,
                    is_email_verified=True,
                )
                uow.users.add(user)
            else:
                user.hashed_password = hashed_password
                user.role = UserRole.CUSTOMER
                user.is_active = True
                user.is_email_verified = True
                user.full_name = f"Load User {index:03d}"

        admin = await uow.users.get_by_email(admin_email)
        if admin is None:
            uow.users.add(
                User(
                    email=admin_email,
                    hashed_password=hashed_password,
                    full_name="Load Administrator",
                    role=UserRole.ADMIN,
                    is_active=True,
                    is_email_verified=True,
                )
            )
        else:
            admin.hashed_password = hashed_password
            admin.role = UserRole.ADMIN
            admin.is_active = True
            admin.is_email_verified = True
            admin.full_name = "Load Administrator"

        await uow.commit()

    return {
        "users": len(emails),
        "first_user": emails[0] if emails else None,
        "last_user": emails[-1] if emails else None,
        "admin": admin_email,
    }


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Seed users for k6 load tests")
    parser.add_argument(
        "--users",
        type=int,
        default=int(os.environ.get("LOAD_USERS", DEFAULT_USERS)),
        help="Number of customer accounts to create/refresh",
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("LOAD_PASSWORD", DEFAULT_PASSWORD),
        help="Password shared by load accounts (must satisfy policy)",
    )
    parser.add_argument(
        "--admin-email",
        default=os.environ.get("LOAD_ADMIN_EMAIL", DEFAULT_ADMIN_EMAIL),
    )
    parser.add_argument(
        "--allow-production",
        action="store_true",
        help="Explicitly allow seeding known accounts in production (avoid)",
    )
    args = parser.parse_args(argv)
    if args.users < 1:
        parser.error("--users must be >= 1")
    if settings.environment == "production" and not args.allow_production:
        print("Refusing to seed load users with ENVIRONMENT=production", file=sys.stderr)
        return 2

    result = asyncio.run(_run(args.users, args.password, args.admin_email))
    result["database"] = _target(settings.database_url)
    print(json.dumps(result, sort_keys=True))
    return 0


async def _run(users: int, password: str, admin_email: str) -> dict[str, object]:
    try:
        return await seed(users, password, admin_email)
    finally:
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(main())
