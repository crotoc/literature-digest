"""ai_control_segments：(account_id, first_message_id) 唯一，防并发重复切段

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-07 21:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'd0e1f2a3b4c5'
down_revision = 'c9d0e1f2a3b4'
branch_labels = None
depends_on = None

NAME = 'uq_ai_control_segment_start'


def _has() -> bool:
    return any(c['name'] == NAME for c in sa.inspect(op.get_bind()).get_unique_constraints('ai_control_segments'))


def upgrade() -> None:
    if _has():
        return
    # 已经重复落过的只留最早那条
    op.execute('DELETE FROM ai_control_segments WHERE id NOT IN '
               '(SELECT MIN(id) FROM ai_control_segments GROUP BY account_id, first_message_id)')
    with op.batch_alter_table('ai_control_segments') as batch:
        batch.create_unique_constraint(NAME, ['account_id', 'first_message_id'])


def downgrade() -> None:
    if _has():
        with op.batch_alter_table('ai_control_segments') as batch:
            batch.drop_constraint(NAME, type_='unique')
