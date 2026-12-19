"""initial schema: inquiries and inquiry_files

Revision ID: 0001_initial_schema
Revises:
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inquiries",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("idempotency_key", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("company", sa.String(200), nullable=False),
        sa.Column("contact_name", sa.String(200), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("project_name", sa.String(200), nullable=False),
        sa.Column("submitted_data", postgresql.JSONB(), nullable=False),
        sa.Column("owner_notified", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("confirmation_sent", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("notification_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_notification_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_inquiries_idempotency_key"),
    )
    op.create_index("ix_inquiries_created_at", "inquiries", ["created_at"])

    op.create_table(
        "inquiry_files",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("inquiry_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("object_key", sa.String(200), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(120), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["inquiry_id"], ["inquiries.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("object_key", name="uq_inquiry_files_object_key"),
    )
    op.create_index("ix_inquiry_files_inquiry_id", "inquiry_files", ["inquiry_id"])


def downgrade() -> None:
    op.drop_index("ix_inquiry_files_inquiry_id", table_name="inquiry_files")
    op.drop_table("inquiry_files")
    op.drop_index("ix_inquiries_created_at", table_name="inquiries")
    op.drop_table("inquiries")