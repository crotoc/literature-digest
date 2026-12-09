"""附件记下它在网盘上的位置（相对网盘设置里的根文件夹）。

Revision ID: b2d5f8a3c1e4
Revises: a1c4e7f2b9d3
"""

import sqlalchemy as sa

from infra import schema

revision = "b2d5f8a3c1e4"
down_revision = "a1c4e7f2b9d3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if schema.here("attachments"):
        with schema.batch("attachments") as batch_op:
            batch_op.add_column(sa.Column("remote_path", sa.String(1024), nullable=True))


def downgrade() -> None:
    if schema.here("attachments"):
        with schema.batch("attachments") as batch_op:
            batch_op.drop_column("remote_path")
