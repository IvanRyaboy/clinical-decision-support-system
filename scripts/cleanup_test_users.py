"""Удаление тестовых пользователей identity. По умолчанию dry-run.

    docker compose run --rm identity python scripts/cleanup_test_users.py                  # показать
    docker compose run --rm identity python scripts/cleanup_test_users.py --apply          # удалить
    docker compose run --rm identity python scripts/cleanup_test_users.py --prefix pytest-

Тестовым считается email с тестовым префиксом И на тестовом домене: verify-ivanov@hospital.by под
удаление не попадёт. --prefix и --domain (можно повторять) заменяют значения по умолчанию.
События audit не трогаются.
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


def is_test_email(
    email: str,
    prefixes: Sequence[str] = DEFAULT_PREFIXES,
    domains: Sequence[str] = TEST_DOMAINS,
) -> bool:
    local, _, domain = email.lower().rpartition("@")
    # Домен сравнивается целиком: example.com.by и sub.test.com не тестовые.
    return domain in {d.lower() for d in domains} and local.startswith(
        tuple(p.lower() for p in prefixes)
    )


async def cleanup(
    session: AsyncSession,
    prefixes: Sequence[str],
    *,
    apply: bool,
    domains: Sequence[str] = TEST_DOMAINS,
) -> list[str]:
    """Email найденных тестовых пользователей; при apply они удаляются одной транзакцией."""
    rows = (await session.exec(select(AppUser.id, AppUser.email))).all()
    found = {user_id: email for user_id, email in rows if is_test_email(email, prefixes, domains)}
    if apply and found:
        ids = list(found)
        # Сначала роли: user_role ссылается на app_user.
        await session.exec(delete(UserRole).where(col(UserRole.user_id).in_(ids)))
        await session.exec(delete(AppUser).where(col(AppUser.id).in_(ids)))
        await session.commit()
    return sorted(found.values())


def _non_empty(value: str) -> str:
    # Пустой префикс совпал бы со всеми адресами тестовых доменов.
    if not value.strip():
        raise argparse.ArgumentTypeError("значение не может быть пустым")
    return value.strip()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Очистка тестовых пользователей identity")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="удалить")
    mode.add_argument("--dry-run", action="store_true", help="только список (по умолчанию)")
    parser.add_argument(
        "--prefix",
        action="append",
        type=_non_empty,
        help=f"префикс email, можно повторять (по умолчанию: {', '.join(DEFAULT_PREFIXES)})",
    )
    parser.add_argument(
        "--domain",
        action="append",
        type=_non_empty,
        help=f"домен email, можно повторять (по умолчанию: {', '.join(TEST_DOMAINS)})",
    )
    args = parser.parse_args(argv)
    # default= у action="append" дописывал бы значения к списку, а не заменял его.
    args.prefix = args.prefix or list(DEFAULT_PREFIXES)
    args.domain = args.domain or list(TEST_DOMAINS)
    return args


async def run(args: argparse.Namespace) -> None:
    try:
        async with SessionLocal() as session:
            emails = await cleanup(session, args.prefix, apply=args.apply, domains=args.domain)
    finally:
        await engine.dispose()
    print(
        f"found {len(emails)} test users "
        f"(prefixes: {', '.join(args.prefix)}; domains: {', '.join(args.domain)}):"
    )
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
