"""ai_control：会话记 Telegram 话题，消息记来源与镜像状态（桌面和 Telegram 同一份对话）

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-06 18:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'f6a7b8c9d0e1'
down_revision = 'e5f6a7b8c9d0'
branch_labels = None
depends_on = None

ROOM_COLS = [
    sa.Column('telegram_state', sa.String(length=8), nullable=False, server_default='off'),
    sa.Column('telegram_thread_id', sa.Integer(), nullable=True),
    sa.Column('telegram_destination_id', sa.Integer(), nullable=True),
    sa.Column('chat_thread_id', sa.Integer(), nullable=True),
]
MESSAGE_COLS = [
    sa.Column('origin', sa.String(length=8), nullable=False, server_default='agent'),
    # 升级前的旧消息当成已镜像，免得一上线把历史全刷进 Telegram
    sa.Column('tg_sent', sa.Boolean(), nullable=False, server_default=sa.true()),
    sa.Column('tg_message_id', sa.Integer(), nullable=True),
    sa.Column('tg_attempts', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('tg_buttons_cleared', sa.Boolean(), nullable=False, server_default=sa.true()),
]


def _cols(table: str) -> set[str]:
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, columns in (('ai_control_rooms', ROOM_COLS), ('ai_control_messages', MESSAGE_COLS)):
        have = _cols(table)
        with op.batch_alter_table(table) as batch:
            for column in columns:
                if column.name not in have:
                    batch.add_column(column)


def downgrade() -> None:
    for table, columns in (('ai_control_rooms', ROOM_COLS), ('ai_control_messages', MESSAGE_COLS)):
        have = _cols(table)
        with op.batch_alter_table(table) as batch:
            for column in columns:
                if column.name in have:
                    batch.drop_column(column.name)
