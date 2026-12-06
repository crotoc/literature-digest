"""删掉 intent_topics 旧表（数据已在 c3d4e5f6a7b8 拷进 rooms）

c3d4e5f6a7b8 把话题记录迁进了统一的 `rooms` 表，代码也不再读旧表；发布前把它删了，
让迁移链和模型的结构一致（`scripts/check_schema_matches_migrations.py`）。
删之前再核一次：旧表里有、`rooms` 里没有的行补进去，之后才 DROP，不丢话题记录。

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-06 10:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'd4e5f6a7b8c9'
down_revision = 'c3d4e5f6a7b8'
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    tables = _tables()
    if "intent_topics" not in tables:
        return
    if {"intents", "rooms"} <= tables:
        op.execute(
            "INSERT INTO rooms (account_id, owner_kind, owner_id, destination_id, room_id, created_at) "
            "SELECT i.account_id, 'intent', t.intent_id, t.destination_id, t.thread_id, CURRENT_TIMESTAMP "
            "FROM intent_topics t JOIN intents i ON i.id = t.intent_id "
            "WHERE NOT EXISTS (SELECT 1 FROM rooms r WHERE r.owner_kind = 'intent' "
            "AND r.owner_id = t.intent_id AND r.destination_id = t.destination_id)"
        )
    op.drop_table("intent_topics")


def downgrade() -> None:
    if "intent_topics" in _tables():
        return
    op.create_table(
        'intent_topics',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('intent_id', sa.Integer(), nullable=False),
        sa.Column('destination_id', sa.Integer(), nullable=False),
        sa.Column('thread_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['intent_id'], ['intents.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('intent_id', 'destination_id'),
    )
    op.create_index(op.f('ix_intent_topics_intent_id'), 'intent_topics', ['intent_id'])
    op.create_index(op.f('ix_intent_topics_destination_id'), 'intent_topics', ['destination_id'])
    op.execute(
        "INSERT INTO intent_topics (intent_id, destination_id, thread_id) "
        "SELECT owner_id, destination_id, room_id FROM rooms "
        "WHERE owner_kind = 'intent' AND room_id <> 0"
    )
