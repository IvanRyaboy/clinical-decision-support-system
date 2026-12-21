"""audit_event

Revision ID: 0001
Revises:
Create Date: 2026-12-21

"""
from typing import Sequence, Union

from alembic import op

revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit_event (
            id SERIAL PRIMARY KEY,
            timestamp TIMESTAMP WITH TIME ZONE NOT NULL,
            actor_id VARCHAR NOT NULL,
            service VARCHAR NOT NULL,
            action VARCHAR NOT NULL,
            payload JSON,
            prev_hash VARCHAR NOT NULL DEFAULT 'genesis',
            hash VARCHAR NOT NULL DEFAULT ''
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE audit_event")
