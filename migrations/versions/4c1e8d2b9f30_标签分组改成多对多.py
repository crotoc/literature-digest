"""标签分组改成多对多：建 tag_group_members，把 tags.group_id 搬进去再删掉它

Revision ID: 4c1e8d2b9f30
Revises: 7c1a93e4b5d2
Create Date: 2026-10-22

★ **这一条必须搬数据**，而且是三种回填里"算得出正确答案"的那一种：
每一条非空的 `tags.group_id` 就是一条成员关系，一对一地搬过去。不搬的话用户
分过的每一个组都变成空的，而且**看不出是漏了搬还是他本来没分过**——和
`2fd7c987443c`（first_author_sort）同一类，正好是 `6187e93cb2e6`（work_tags.origin
只能回填成 `unknown`，因为算不出来）的反面。

为什么不留着 `tags.group_id` 当"主组"：那就是同一件事两个住处，两边必然漂。

SQLite 的两个坑（同 `ef55406c9527`）：
  · 删列要 `batch_alter_table`（SQLite 没有 ALTER TABLE DROP COLUMN 的完整支持）；
  · batch 模式会把现有索引一起重建，所以**先把 `ix_tags_group_id` 删掉**再进
    batch——不然它会去重建一个指向已经不存在的列的索引。
"""

import sqlalchemy as sa
from alembic import op

revision = "4c1e8d2b9f30"
down_revision = "7c1a93e4b5d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tag_group_members",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tag_id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["group_id"], ["tag_groups.id"], name="fk_tgm_group_id"),
        sa.ForeignKeyConstraint(["tag_id"], ["tags.id"], name="fk_tgm_tag_id"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tag_id", "group_id", name="uq_tag_group_member"),
    )
    op.create_index("ix_tag_group_members_tag_id", "tag_group_members", ["tag_id"])
    op.create_index("ix_tag_group_members_group_id", "tag_group_members", ["group_id"])

    # ★ 搬数据
    op.get_bind().execute(
        sa.text(
            "INSERT INTO tag_group_members (tag_id, group_id, created_at) "
            "SELECT id, group_id, CURRENT_TIMESTAMP FROM tags WHERE group_id IS NOT NULL"
        )
    )

    op.drop_index("ix_tags_group_id", table_name="tags")
    with op.batch_alter_table("tags") as batch:
        batch.drop_column("group_id")


def downgrade() -> None:
    with op.batch_alter_table("tags") as batch:
        batch.add_column(sa.Column("group_id", sa.Integer(), nullable=True))
    op.create_index("ix_tags_group_id", "tags", ["group_id"])
    # 回退只能保留**一个**组（旧结构表达不了多重归属）：取组显示顺序里最前的
    # 那一个。多出来的归属会丢——这是降级必然的信息损失，不是 bug。
    op.get_bind().execute(
        sa.text(
            "UPDATE tags SET group_id = ("
            "  SELECT m.group_id FROM tag_group_members m"
            "  JOIN tag_groups g ON g.id = m.group_id"
            "  WHERE m.tag_id = tags.id ORDER BY g.sort_order, g.id LIMIT 1"
            ")"
        )
    )
    op.drop_index("ix_tag_group_members_group_id", table_name="tag_group_members")
    op.drop_index("ix_tag_group_members_tag_id", table_name="tag_group_members")
    op.drop_table("tag_group_members")
