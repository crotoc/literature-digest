"""intent_topics 拷进 rooms；去掉 chat_threads 上多余的 room 两列

旧表 `intent_topics` 保留不删（回滚用），代码不再读。`chat_threads.room_destination_id/room_id`
是上一版的临时设计（话题记在会话上），已改成统一记在 `rooms`，这两列从来没有写过数据，直接删。

Revision ID: c3d4e5f6a7b8
Revises: b1c2d3e4f5a6
Create Date: 2026-12-04 21:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'c3d4e5f6a7b8'
down_revision = 'b1c2d3e4f5a6'
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if {"intent_topics", "intents", "rooms"} <= tables:
        op.execute(
            "INSERT INTO rooms (account_id, owner_kind, owner_id, destination_id, room_id, created_at) "
            "SELECT i.account_id, 'intent', t.intent_id, t.destination_id, t.thread_id, CURRENT_TIMESTAMP "
            "FROM intent_topics t JOIN intents i ON i.id = t.intent_id "
            "WHERE NOT EXISTS (SELECT 1 FROM rooms r WHERE r.owner_kind = 'intent' "
            "AND r.owner_id = t.intent_id AND r.destination_id = t.destination_id)"
        )
    if "chat_threads" in tables:
        inspector = sa.inspect(op.get_bind())
        cols = {c["name"] for c in inspector.get_columns("chat_threads")}
        indexes = {i["name"] for i in inspector.get_indexes("chat_threads")}
        with op.batch_alter_table("chat_threads") as batch:
            if "ix_chat_threads_room_destination_id" in indexes:
                batch.drop_index("ix_chat_threads_room_destination_id")
            for name in ("room_id", "room_destination_id"):
                if name in cols:
                    batch.drop_column(name)


def downgrade() -> None:
    with op.batch_alter_table("chat_threads") as batch:
        batch.add_column(sa.Column("room_destination_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("room_id", sa.Integer(), nullable=True))
        batch.create_index("ix_chat_threads_room_destination_id", ["room_destination_id"])
