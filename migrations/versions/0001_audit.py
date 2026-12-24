"""audit_event

Revision ID: 0001
Revises:
Create Date: 2026-12-21

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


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
