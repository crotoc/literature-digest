"""ai_control_messages.ref_id：命令机器人的对话记忆（kind=note）与压缩摘要（kind=summary）覆盖位置

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-07 15:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'b8c9d0e1f2a3'
down_revision = 'a7b8c9d0e1f2'
branch_labels = None
depends_on = None


def _cols() -> set[str]:
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns('ai_control_messages')}


def upgrade() -> None:
    if 'ref_id' not in _cols():
        with op.batch_alter_table('ai_control_messages') as batch:
            batch.add_column(sa.Column('ref_id', sa.Integer(), nullable=True))


def downgrade() -> None:
    if 'ref_id' in _cols():
        with op.batch_alter_table('ai_control_messages') as batch:
            batch.drop_column('ref_id')
