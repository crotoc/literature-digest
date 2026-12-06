"""rooms 表（目的地群里替意图/聊天开的话题记在哪）

建 `rooms` 表。dev 的 uvicorn --reload 会 create_all，所以先判断表在不在。数据迁移在下一个版本。

Revision ID: b1c2d3e4f5a6
Revises: 9292a0a899f3
Create Date: 2026-12-04 20:30:00
"""
import sqlalchemy as sa
from alembic import op

revision = 'b1c2d3e4f5a6'
down_revision = '9292a0a899f3'
branch_labels = None
depends_on = None


def _has(table: str) -> bool:
    return table in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if not _has("rooms"):
        op.create_table(
            "rooms",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("account_id", sa.Integer(), nullable=False),
            sa.Column("owner_kind", sa.String(length=16), nullable=False),
            sa.Column("owner_id", sa.Integer(), nullable=False),
            sa.Column("destination_id", sa.Integer(), nullable=False),
            sa.Column("room_id", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("owner_kind", "owner_id", "destination_id"),
        )
        op.create_index("ix_rooms_account_id", "rooms", ["account_id"])
        op.create_index("ix_rooms_destination_id", "rooms", ["destination_id"])


def downgrade() -> None:
    op.drop_index("ix_rooms_destination_id", table_name="rooms")
    op.drop_index("ix_rooms_account_id", table_name="rooms")
    op.drop_table("rooms")
