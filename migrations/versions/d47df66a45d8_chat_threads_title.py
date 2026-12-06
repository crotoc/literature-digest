"""chat_threads.title（用户给会话改的名字）

新列，可空——没改过名的会话全是 NULL，不需要回填（列表上照旧用算出来的
标签）。

Revision ID: d47df66a45d8
Revises: 437c31aa0126
Create Date: 2026-11-17 00:00:00.000000
"""
import sqlalchemy as sa
from alembic import op

revision = 'd47df66a45d8'
down_revision = '437c31aa0126'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('chat_threads', sa.Column('title', sa.String(length=80), nullable=True))


def downgrade() -> None:
    op.drop_column('chat_threads', 'title')
