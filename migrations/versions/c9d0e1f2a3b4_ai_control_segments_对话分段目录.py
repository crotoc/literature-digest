"""ai_control_segments：命令对话的分段与目录

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-07 18:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'c9d0e1f2a3b4'
down_revision = 'b8c9d0e1f2a3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if 'ai_control_segments' in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        'ai_control_segments',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('first_message_id', sa.Integer(), nullable=False),
        sa.Column('last_message_id', sa.Integer(), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=False),
        sa.Column('ended_at', sa.DateTime(), nullable=False),
        sa.Column('title', sa.String(length=200), nullable=False),
        sa.Column('summary', sa.Text(), nullable=False),
        sa.Column('tags', sa.Text(), nullable=False),
        sa.Column('work_ids', sa.Text(), nullable=False),
        sa.Column('described', sa.Boolean(), nullable=False),
        sa.Column('describe_attempts', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_ai_control_segments_account_id'), 'ai_control_segments', ['account_id'])


def downgrade() -> None:
    if 'ai_control_segments' in sa.inspect(op.get_bind()).get_table_names():
        op.drop_index(op.f('ix_ai_control_segments_account_id'), table_name='ai_control_segments')
        op.drop_table('ai_control_segments')
