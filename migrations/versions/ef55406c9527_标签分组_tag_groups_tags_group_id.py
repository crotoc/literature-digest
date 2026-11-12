"""标签分组：tag_groups + tags.group_id

Revision ID: ef55406c9527
Revises: 6187e93cb2e6
Create Date: 2026-10-21 23:55:21.163784

**不回填。** `tags.group_id` 空 = 未分组，而那正是正确的初值（谁也还没分过
桶）。对比 `2fd7c987443c`（first_author_sort）那条**必须**回填——那边算得出
正确答案，不回填老数据会全挤在排序最前面；也对比 `6187e93cb2e6`（origin）
那条回填成 `unknown`——那边算不出来，所以回填的是"我不知道"。**三种都不一样，
判据是"正确的初值是什么"。**

★ `tags.group_id` 必须走 `batch_alter_table`：SQLite 不支持
`ALTER TABLE ... ADD CONSTRAINT`，autogenerate 直接渲染出来的
`op.create_foreign_key(None, 'tags', ...)` 在 SQLite 上会失败（它还给
downgrade 渲染了一个 `drop_constraint(None, ...)`，自己也警告了"as rendered
will fail"）。batch 模式是整表重建，所以外键能跟着新的 CREATE TABLE 一起写
出来。batch 模式**要求外键有名字**（`ValueError: Constraint must have a name`），
所以这里起了 `fk_tags_group_id`——而 `create_all` 那条路是内联无名的。两边**名字
不同不要紧**：`scripts/check_schema_matches_migrations.py` 比的是
`(列, 被引用表)`，不比外键名（看它第 46 行）。

★ 还有一条：**alembic 在 SQLite 上的 DDL 不是事务性的。** 第一版这份 revision
在 batch 那一步炸了，结果 `tag_groups` 已经建出来、版本号没记、`group_id` 没加
——重跑会撞 "table already exists"。炸了之后要先看一眼留下了什么再重跑。
"""
from alembic import op
import sqlalchemy as sa

revision = 'ef55406c9527'
down_revision = '6187e93cb2e6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'tag_groups',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('library_id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('sort_order', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('library_id', 'name', name='uq_tag_group_library_name'),
    )
    op.create_index(op.f('ix_tag_groups_library_id'), 'tag_groups', ['library_id'], unique=False)
    with op.batch_alter_table('tags') as batch_op:
        batch_op.add_column(sa.Column('group_id', sa.Integer(), nullable=True))
        batch_op.create_index(op.f('ix_tags_group_id'), ['group_id'], unique=False)
        batch_op.create_foreign_key('fk_tags_group_id', 'tag_groups', ['group_id'], ['id'])


def downgrade() -> None:
    with op.batch_alter_table('tags') as batch_op:
        batch_op.drop_index(op.f('ix_tags_group_id'))
        batch_op.drop_column('group_id')
    op.drop_index(op.f('ix_tag_groups_library_id'), table_name='tag_groups')
    op.drop_table('tag_groups')
