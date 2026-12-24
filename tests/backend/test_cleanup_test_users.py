"""scripts/cleanup_test_users.py: кого он считает тестовым и когда удаляет (без БД)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from scripts.cleanup_test_users import cleanup, is_test_email, parse_args

TEST_USERS = ["smoke-1a2b@example.com", "Verify-ff00@TEST.com", "smoke-phase8@test.com"]
OTHER_USERS = [
    "doctor@example.com",
    "pytest-abc@test.com",
    "verify-ivanov@hospital.by",
    "smoke-x@example.com.by",
    "dr.smoke-x@test.com",
]


@pytest.mark.parametrize("email", TEST_USERS)
def test_test_email_matches(email: str) -> None:
    assert is_test_email(email)


@pytest.mark.parametrize("email", OTHER_USERS)
def test_other_email_is_kept(email: str) -> None:
    assert not is_test_email(email)


def test_extra_prefix_is_opt_in() -> None:
    args = parse_args(["--prefix", "pytest-"])
    assert args.apply is False
    assert is_test_email("pytest-abc@test.com", args.prefix)


@pytest.mark.parametrize("prefix", ["", "   "])
def test_empty_prefix_is_rejected(prefix: str) -> None:
    with pytest.raises(SystemExit):
        parse_args(["--prefix", prefix])


class _Result:
    def __init__(self, rows: list[tuple[Any, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, str]]:
        return self._rows


class _Session:
    def __init__(self, emails: list[str]) -> None:
        self.rows = [(uuid4(), email) for email in emails]
        self.statements: list[Any] = []
        self.commits = 0

    async def exec(self, statement: Any) -> _Result:
        self.statements.append(statement)
        return _Result(self.rows)

    async def commit(self) -> None:
        self.commits += 1


async def test_dry_run_only_reads() -> None:
    session = _Session([*TEST_USERS, *OTHER_USERS])
    found = await cleanup(session, ("smoke-", "verify-"), apply=False)
    assert found == sorted(TEST_USERS)
    assert len(session.statements) == 1
    assert session.commits == 0


async def test_apply_deletes_roles_then_only_found_users() -> None:
    session = _Session([*TEST_USERS, *OTHER_USERS])
    await cleanup(session, ("smoke-", "verify-"), apply=True)
    _, roles, users = session.statements
    assert (roles.table.name, users.table.name) == ("user_role", "app_user")
    (deleted_ids,) = users.compile().params.values()
    assert set(deleted_ids) == {uid for uid, email in session.rows if email in TEST_USERS}
    assert session.commits == 1


async def test_apply_without_matches_changes_nothing() -> None:
    session = _Session(OTHER_USERS)
    assert await cleanup(session, ("smoke-",), apply=True) == []
    assert len(session.statements) == 1
    assert session.commits == 0
