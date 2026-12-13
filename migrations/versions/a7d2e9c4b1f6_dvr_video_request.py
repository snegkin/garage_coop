"""запросы видео из архива регистратора

Revision ID: a7d2e9c4b1f6
Revises: f6d1a4c8b3e5
Create Date: 2026-12-13 01:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a7d2e9c4b1f6'
down_revision: Union[str, Sequence[str], None] = 'f6d1a4c8b3e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "dvr_video_request",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", name="fk_dvr_video_request_user_id_user", ondelete="SET NULL")),
        sa.Column("person_id", sa.Integer(), sa.ForeignKey("person.id", name="fk_dvr_video_request_person_id_person", ondelete="SET NULL")),
        sa.Column("camera_id", sa.Integer(), sa.ForeignKey("dvr_camera.id", name="fk_dvr_video_request_camera_id_dvr_camera", ondelete="SET NULL")),
        sa.Column("camera_label", sa.String(100), nullable=False),
        sa.Column("begin", sa.DateTime(), nullable=False),
        sa.Column("end", sa.DateTime(), nullable=False),
        sa.Column("delivery", sa.String(10), nullable=False),
        sa.Column("is_free", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime()),
        sa.Column("finished_at", sa.DateTime()),
        sa.Column("expires_at", sa.DateTime()),
        sa.Column("file_name", sa.String(100)),
        sa.Column("disk_path", sa.String(255)),
        sa.Column("public_url", sa.String(255)),
        sa.Column("file_size", sa.Integer()),
        sa.Column("recorded_seconds", sa.Integer()),
        sa.Column("segments", sa.Text()),
        sa.Column("amount", sa.Numeric(14, 2)),
        sa.Column("charge_id", sa.Integer(), sa.ForeignKey("charge.id", name="fk_dvr_video_request_charge_id_charge", ondelete="SET NULL")),
        sa.Column("error", sa.Text()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dvr_video_request")),
    )
    op.create_index("ix_dvr_video_request_user_id", "dvr_video_request", ["user_id"])
    op.create_index("ix_dvr_video_request_person_id", "dvr_video_request", ["person_id"])
    op.create_index("ix_dvr_video_request_camera_id", "dvr_video_request", ["camera_id"])
    op.create_index("ix_dvr_video_request_status", "dvr_video_request", ["status"])


def downgrade() -> None:
    op.drop_table("dvr_video_request")
