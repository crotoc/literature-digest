"""intent telegram_thread_id 每个意图专属推送话题

Revision ID: b6a73aed2643
Revises: f6c007a328b7
Create Date: 2026-11-29 13:09:21.523763
"""
import sqlalchemy as sa
from alembic import op

revision = 'b6a73aed2643'
down_revision = 'f6c007a328b7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('intents', sa.Column('telegram_thread_id', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('intents', 'telegram_thread_id')
