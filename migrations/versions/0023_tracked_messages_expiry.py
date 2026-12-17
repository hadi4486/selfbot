"""ستونِ cached_at برای انقضای کشِ ردیاب

Revision ID: 0023_tracked_expiry
Revises: 0022_tracked_messages
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023_tracked_expiry"
down_revision: Union[str, None] = "0022_tracked_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tracked_messages",
        sa.Column("cached_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_tracked_messages_cached_at", "tracked_messages", ["cached_at"])


def downgrade() -> None:
    op.drop_index("ix_tracked_messages_cached_at", "tracked_messages")
    op.drop_column("tracked_messages", "cached_at")
