"""ai_control_rooms / ai_control_messages：桌面「AI 控制」页和命令机器人之间的收发箱

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-06 14:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'e5f6a7b8c9d0'
down_revision = 'd4e5f6a7b8c9'
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if 'ai_control_rooms' not in tables:
        op.create_table(
            'ai_control_rooms',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('account_id', sa.Integer(), nullable=False),
            sa.Column('title', sa.String(length=200), nullable=False),
            sa.Column('status', sa.String(length=8), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_ai_control_rooms_account_id'), 'ai_control_rooms', ['account_id'])
    if 'ai_control_messages' not in tables:
        op.create_table(
            'ai_control_messages',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('account_id', sa.Integer(), nullable=False),
            sa.Column('room_id', sa.Integer(), nullable=True),
            sa.Column('direction', sa.String(length=3), nullable=False),
            sa.Column('kind', sa.String(length=8), nullable=False),
            sa.Column('body', sa.Text(), nullable=False),
            sa.Column('buttons', sa.Text(), nullable=True),
            sa.Column('buttons_used', sa.Boolean(), nullable=False),
            sa.Column('handled', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(['room_id'], ['ai_control_rooms.id']),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(op.f('ix_ai_control_messages_account_id'), 'ai_control_messages', ['account_id'])
        op.create_index(op.f('ix_ai_control_messages_room_id'), 'ai_control_messages', ['room_id'])


def downgrade() -> None:
    tables = _tables()
    if 'ai_control_messages' in tables:
        op.drop_table('ai_control_messages')
    if 'ai_control_rooms' in tables:
        op.drop_table('ai_control_rooms')
