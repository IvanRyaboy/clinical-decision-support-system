"""Создание пользователя из CLI — когда /auth/register закрыт (ALLOW_REGISTRATION=false).

    docker compose run --rm identity python services/identity/scripts/create_user.py \\
        --email doctor@clinic.by --password "..." --name "Иванов И.И."
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from services.identity.app.auth import hash_password, normalize_email
from services.identity.app.models import AppUser
from shared.db import SessionLocal, engine

MIN_PASSWORD_LENGTH = 8


class UserExistsError(Exception):
    pass


async def create_user(
    session: AsyncSession, email: str, password: str, full_name: str | None = None
) -> AppUser:
    # Тот же вид, что у /auth/login: иначе «Doctor@clinic.by» потом не сможет войти.
    email = normalize_email(email)
    if (await session.exec(select(AppUser).where(AppUser.email == email))).first():
        raise UserExistsError(email)
    user = AppUser(email=email, hashed_password=hash_password(password), full_name=full_name)
    session.add(user)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise UserExistsError(email) from None
    return user


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create a CDSS user (prod / bootstrap).")
    parser.add_argument("--email", required=True, help="User email")
    parser.add_argument(
        "--password", required=True, help=f"Password (min {MIN_PASSWORD_LENGTH} chars)"
    )
    parser.add_argument("--name", dest="full_name", default=None, help="Full name")
    args = parser.parse_args(argv)
    if "@" not in args.email:
        parser.error("--email must contain @")
    if len(args.password) < MIN_PASSWORD_LENGTH:
        parser.error(f"password must be >= {MIN_PASSWORD_LENGTH} characters")
    return args


async def run(args: argparse.Namespace) -> int:
    try:
        async with SessionLocal() as session:
            user = await create_user(session, args.email, args.password, args.full_name)
    except UserExistsError as exc:
        print(f"ERROR: user with email {exc} already exists", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(f"Created user: {user.email} (id={user.id})")
    return 0


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(asyncio.run(run(parse_args())))


if __name__ == "__main__":
    main()
