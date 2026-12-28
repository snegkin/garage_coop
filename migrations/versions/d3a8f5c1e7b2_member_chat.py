"""общий чат членов кооператива

Revision ID: d3a8f5c1e7b2
Revises: c7e2a9d4f1b6
Create Date: 2026-12-28 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'd3a8f5c1e7b2'
down_revision: Union[str, Sequence[str], None] = 'c7e2a9d4f1b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "member_chat_message",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("image_filename", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("edited_at", sa.DateTime(), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_id", sa.Integer(), nullable=True),
        sa.Column("pinned_at", sa.DateTime(), nullable=True),
        sa.Column("pinned_by_id", sa.Integer(), nullable=True),
        sa.Column("reply_to_id", sa.Integer(), nullable=True),
        sa.Column("reply_quote", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["author_id"], ["user.id"], name=op.f("fk_member_chat_message_author_id_user"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["deleted_by_id"], ["user.id"], name=op.f("fk_member_chat_message_deleted_by_id_user"), ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["pinned_by_id"], ["user.id"], name=op.f("fk_member_chat_message_pinned_by_id_user"), ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reply_to_id"], ["member_chat_message.id"], name=op.f("fk_member_chat_message_reply_to_id_member_chat_message"), ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_member_chat_message")),
    )
    for column in ("author_id", "created_at", "changed_at", "deleted_at"):
        op.create_index(op.f(f"ix_member_chat_message_{column}"), "member_chat_message", [column])
    op.create_table(
        "member_chat_reaction",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("message_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("emoji", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(["message_id"], ["member_chat_message.id"], name=op.f("fk_member_chat_reaction_message_id_member_chat_message"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], name=op.f("fk_member_chat_reaction_user_id_user"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_member_chat_reaction")),
        sa.UniqueConstraint("message_id", "user_id", "emoji", name="uq_member_chat_reaction"),
    )
    op.create_index(op.f("ix_member_chat_reaction_message_id"), "member_chat_reaction", ["message_id"])
    op.add_column("user", sa.Column("member_chat_read_at", sa.DateTime(), nullable=True))
    op.add_column("user", sa.Column("notify_member_chat", sa.Boolean(), server_default="0", nullable=False))
    op.add_column("user", sa.Column("member_chat_notified_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("user", "member_chat_notified_at")
    op.drop_column("user", "notify_member_chat")
    op.drop_column("user", "member_chat_read_at")
    op.drop_table("member_chat_reaction")
    op.drop_table("member_chat_message")
