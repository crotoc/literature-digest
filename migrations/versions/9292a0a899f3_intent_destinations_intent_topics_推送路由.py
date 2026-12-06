"""intent_destinations intent_topics 推送路由

每个意图可以选推送到哪几个目的地（没选 = 跟随默认），话题按 (意图×目的地) 懒创建并缓存。
旧的 `intents.telegram_thread_id` 复制进 `intent_topics`（对该账号当前生效的那条
Telegram 目的地），旧列保留不删（回滚用），代码不再读。

Revision ID: 9292a0a899f3
Revises: 4554328980bc
Create Date: 2026-12-04 16:26:46.259027
"""
import sqlalchemy as sa
from alembic import op

revision = '9292a0a899f3'
down_revision = '4554328980bc'
branch_labels = None
depends_on = None


def _has(table: str) -> bool:
    return table in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    # 开发库的 uvicorn --reload 可能已经用 create_all 建出了这两张表：存在就不重复建
    if not _has('intent_destinations'):
        op.create_table(
            'intent_destinations',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('intent_id', sa.Integer(), nullable=False),
            sa.Column('destination_id', sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(['intent_id'], ['intents.id']),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('intent_id', 'destination_id'),
        )
        op.create_index(op.f('ix_intent_destinations_intent_id'), 'intent_destinations', ['intent_id'])
        op.create_index(op.f('ix_intent_destinations_destination_id'), 'intent_destinations', ['destination_id'])
    if not _has('intent_topics'):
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

    # 旧专属话题 → 对该账号「生效的」Telegram 目的地（启用着的里：默认优先，否则 id 最小）
    bind = op.get_bind()
    intents = bind.execute(sa.text(
        "SELECT id, account_id, telegram_thread_id FROM intents WHERE telegram_thread_id IS NOT NULL")).fetchall()
    for intent_id, account_id, thread_id in intents:
        row = bind.execute(sa.text(
            "SELECT id FROM connections WHERE account_id = :a AND kind = 'telegram_destination' "
            "AND enabled = 1 ORDER BY is_default DESC, id ASC LIMIT 1"), {"a": account_id}).fetchone()
        if row is None:
            continue
        exists = bind.execute(sa.text(
            "SELECT 1 FROM intent_topics WHERE intent_id = :i AND destination_id = :d"),
            {"i": intent_id, "d": row[0]}).fetchone()
        if not exists:
            bind.execute(sa.text(
                "INSERT INTO intent_topics (intent_id, destination_id, thread_id) VALUES (:i, :d, :t)"),
                {"i": intent_id, "d": row[0], "t": thread_id})


def downgrade() -> None:
    op.drop_table('intent_topics')
    op.drop_table('intent_destinations')
