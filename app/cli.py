"""Operational CLI: bootstrap administrators and inspect configuration."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys

from app.core.security import hash_password
from app.db.session import SessionFactory, dispose_engine
from app.db.uow import UnitOfWork
from app.models.enums import UserRole
from app.models.user import User
from app.schemas.auth import validate_password_strength
from app.services.maintenance import run_cleanup


async def create_admin(email: str, password: str, full_name: str) -> None:
    email = email.strip().lower()
    validate_password_strength(password)
    async with SessionFactory() as session:
        uow = UnitOfWork(session)
        user = await uow.users.get_by_email(email)
        if user is None:
            user = User(
                email=email,
                hashed_password=hash_password(password),
                full_name=full_name.strip(),
                role=UserRole.ADMIN,
                is_email_verified=True,
            )
            uow.users.add(user)
            message = "admin created"
        else:
            user.role = UserRole.ADMIN
            user.is_email_verified = True
            user.is_active = True
            message = "existing user promoted to admin"
        await uow.commit()
        print(f"{message}: {email}")


async def cleanup() -> dict[str, int]:
    summary = await run_cleanup()
    print(json.dumps(summary, sort_keys=True))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    admin = sub.add_parser("create-admin", help="Create or promote an administrator")
    admin.add_argument("--email", required=True)
    admin.add_argument("--full-name", default="Administrator")
    admin.add_argument("--password", help="Prompted securely when omitted")

    sub.add_parser("cleanup", help="Prune expired tokens, keys, carts and outbox rows")

    args = parser.parse_args(argv)

    async def _run() -> None:
        try:
            if args.command == "create-admin":
                password = args.password or getpass.getpass("Password: ")
                await create_admin(args.email, password, args.full_name)
            else:
                await cleanup()
        finally:
            await dispose_engine()

    try:
        asyncio.run(_run())
    except ValueError as exc:
        print(f"invalid input: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
