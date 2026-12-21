"""app_user, role, user_role

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21

"""
from typing import Sequence, Union

from alembic import op

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE app_user (
            id UUID PRIMARY KEY,
            email VARCHAR NOT NULL,
            hashed_password VARCHAR NOT NULL,
            full_name VARCHAR,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE
        )
        """
    )
    op.execute("CREATE UNIQUE INDEX ix_app_user_email ON app_user (email)")
    op.execute(
        """
        CREATE TABLE role (
            id SERIAL PRIMARY KEY,
            name VARCHAR NOT NULL UNIQUE
        )
        """
    )
    op.execute(
        """
        CREATE TABLE user_role (
            user_id UUID NOT NULL REFERENCES app_user (id),
            role_id INTEGER NOT NULL REFERENCES role (id),
            PRIMARY KEY (user_id, role_id)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE user_role")
    op.execute("DROP TABLE role")
    op.execute("DROP TABLE app_user")
