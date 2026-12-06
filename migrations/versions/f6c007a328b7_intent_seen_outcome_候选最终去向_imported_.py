"""intent_seen.outcome（候选最终去向：imported/dismissed）

Revision ID: f6c007a328b7
Revises: 822b49849c1f
Create Date: 2026-11-27 14:54:05.870713
"""
import sqlalchemy as sa
from alembic import op

revision = 'f6c007a328b7'
down_revision = '822b49849c1f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('intent_seen', sa.Column('outcome', sa.String(length=16), nullable=True))


def downgrade() -> None:
    op.drop_column('intent_seen', 'outcome')
