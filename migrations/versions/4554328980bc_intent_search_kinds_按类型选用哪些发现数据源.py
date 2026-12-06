"""intent search_kinds 按类型选用哪些发现数据源

Revision ID: 4554328980bc
Revises: b6a73aed2643
Create Date: 2026-11-29 21:37:25.652967
"""
import sqlalchemy as sa
from alembic import op

revision = '4554328980bc'
down_revision = 'b6a73aed2643'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'intents',
        sa.Column('search_kinds', sa.String(length=64), nullable=False, server_default='literature'),
    )


def downgrade() -> None:
    op.drop_column('intents', 'search_kinds')
