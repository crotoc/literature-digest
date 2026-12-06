"""chat_threads / chat_messages（AI 聊文献会话+消息）

新表，空就是唯一正确的初值（和 c4ae0cef9489 同理）——这期之前没有任何聊天
记录，不存在要回填的历史数据。

Revision ID: 437c31aa0126
Revises: c634ec969dfb
Create Date: 2026-11-16 00:00:00.000000
"""
import sqlalchemy as sa
from alembic import op

revision = '437c31aa0126'
down_revision = 'c634ec969dfb'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'chat_threads',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_id', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_chat_threads_work_id'), 'chat_threads', ['work_id'], unique=False)
    op.create_index(op.f('ix_chat_threads_account_id'), 'chat_threads', ['account_id'], unique=False)

    op.create_table(
        'chat_messages',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('thread_id', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(length=16), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('citations', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['thread_id'], ['chat_threads.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_chat_messages_thread_id'), 'chat_messages', ['thread_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_chat_messages_thread_id'), table_name='chat_messages')
    op.drop_table('chat_messages')
    op.drop_index(op.f('ix_chat_threads_account_id'), table_name='chat_threads')
    op.drop_index(op.f('ix_chat_threads_work_id'), table_name='chat_threads')
    op.drop_table('chat_threads')
