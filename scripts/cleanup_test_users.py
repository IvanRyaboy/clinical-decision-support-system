"""Удаление тестовых пользователей identity. По умолчанию dry-run.

    docker compose run --rm gateway python scripts/cleanup_test_users.py           # показать
    docker compose run --rm gateway python scripts/cleanup_test_users.py --apply   # удалить

Тестовым считается email с префиксом smoke- или verify- (другие — через --prefix) И на тестовом
домене: verify-ivanov@hospital.by под удаление не попадёт. События audit не трогаются.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from sqlalchemy import delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from services.identity.app.models import AppUser, UserRole
from shared.db import SessionLocal, engine

DEFAULT_PREFIXES = ("smoke-", "verify-")
TEST_DOMAINS = ("example.com", "test.com")


def is_test_email(email: str, prefixes: Sequence[str] = DEFAULT_PREFIXES) -> bool:
    local, _, domain = email.lower().rpartition("@")
    return domain in TEST_DOMAINS and local.startswith(tuple(p.lower() for p in prefixes))


async def cleanup(session: AsyncSession, prefixes: Sequence[str], *, apply: bool) -> list[str]:
    """Email найденных тестовых пользователей; при apply они удаляются одной транзакцией."""
    rows = (await session.exec(select(AppUser.id, AppUser.email))).all()
    found = {user_id: email for user_id, email in rows if is_test_email(email, prefixes)}
    if apply and found:
        ids = list(found)
        # Сначала роли: user_role ссылается на app_user.
        await session.exec(delete(UserRole).where(col(UserRole.user_id).in_(ids)))
        await session.exec(delete(AppUser).where(col(AppUser.id).in_(ids)))
        await session.commit()
    return sorted(found.values())


def _prefix(value: str) -> str:
    # Пустой префикс совпал бы со всеми адресами тестовых доменов.
    if not value.strip():
        raise argparse.ArgumentTypeError("префикс не может быть пустым")
    return value.strip()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Очистка тестовых пользователей identity")
    parser.add_argument("--apply", action="store_true", help="удалить (без флага — только список)")
    parser.add_argument(
        "--prefix",
        action="append",
        default=[],
        type=_prefix,
        help="дополнительный префикс email, например pytest- (можно повторять)",
    )
    return parser.parse_args(argv)


async def run(args: argparse.Namespace) -> None:
    prefixes = [*DEFAULT_PREFIXES, *args.prefix]
    try:
        async with SessionLocal() as session:
            emails = await cleanup(session, prefixes, apply=args.apply)
    finally:
        await engine.dispose()
    print(f"found {len(emails)} test users (prefixes: {', '.join(prefixes)}):")
    for email in emails:
        print(f"  {email}")
    if args.apply:
        print(f"deleted {len(emails)} users")
    else:
        print("dry-run: ничего не удалено, для удаления добавьте --apply")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
