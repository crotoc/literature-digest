"""命名模板分成正文 PDF 和其他附件两条。已有模板原来对所有附件生效，所以两条先填成一样。

Revision ID: a1c4e7f2b9d3
Revises: d0e1f2a3b4c5
"""

import sqlalchemy as sa
from alembic import op

from infra import schema

revision = "a1c4e7f2b9d3"
down_revision = "d0e1f2a3b4c5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if schema.here("naming_templates"):
        with schema.batch("naming_templates") as batch_op:
            batch_op.add_column(sa.Column("other_pattern", sa.Text(), nullable=False, server_default=""))
        op.execute("UPDATE naming_templates SET other_pattern = pattern")


def downgrade() -> None:
    if schema.here("naming_templates"):
        with schema.batch("naming_templates") as batch_op:
            batch_op.drop_column("other_pattern")
