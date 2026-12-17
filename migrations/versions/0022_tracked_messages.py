"""کشِ پیام‌های ردیاب: جدول tracked_messages

Revision ID: 0022_tracked_messages
Revises: 0021_message_index
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022_tracked_messages"
down_revision: Union[str, None] = "0021_message_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tracked_messages",
        sa.Column("chat_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("msg_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("is_channel", sa.Boolean(), nullable=False),
        sa.Column("is_private", sa.Boolean(), nullable=False),
        sa.Column("chat_title", sa.Text(), nullable=True),
        sa.Column("sender_name", sa.Text(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("media_kind", sa.Text(), nullable=True),
        sa.Column("media_id", sa.BigInteger(), nullable=True),
        sa.Column("media", sa.LargeBinary(), nullable=True),
        sa.Column("no_caption", sa.Boolean(), nullable=False),
        sa.Column("archive_chat_id", sa.BigInteger(), nullable=True),
        sa.Column("archive_msg_id", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_tracked_messages_msg_id", "tracked_messages", ["msg_id"])


def downgrade() -> None:
    op.drop_table("tracked_messages")
