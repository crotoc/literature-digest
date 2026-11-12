"""tags / tag_groups 各加一个 enabled：这个标签（这个分桶）还在不在用

Revision ID: 7c1a93e4b5d2
Revises: ef55406c9527
Create Date: 2026-10-22

**标签**停用 = 界面上彻底不可见（标签▾ 下拉、侧栏、卡片上的 pill 全隐藏），但
`work_tags` 上那些关联一条都不动——启用回来就全回来了。
**分组**停用 = 侧栏上不再按它分堆，组里的标签落回「未分组」，`tags.group_id`
一条都不动。

两列回答的都是"我还用它吗"，而不是"它存不存在"（后者是删除，不可逆——所以删
要勾确认而停用不用，§10.4）。两件事放在同一条 revision 里，因为它们是同一个
决定的两半（用户 2026-10-22："标签组也要停用按钮"）。

**server_default = 1 不是"图方便省掉回填"，它就是正确答案**：库里已有的标签
当然都在用。对比这个项目里另外两种回填决定（判据是"算不算得出正确答案"）：

| 迁移 | 怎么做 | 为什么 |
|---|---|---|
| `2fd7c987443c`（`first_author_sort`） | **必须**回填 | 算得出来；不回填的话已有文献全挤在排序最前面 |
| `6187e93cb2e6`（`work_tags.origin`） | 回填成 `unknown` | **算不出来**（provenance 记不到单条关联），写 `manual` 就是替用户撒谎 |
| 这一条 | `server_default=1` | 算得出来，而且答案就是"都在用" |

**不用 `batch_alter_table`**（对比 `ef55406c9527`）：那边要加的是一个**外键**，
而 SQLite 没有 `ALTER TABLE ADD CONSTRAINT`，只能靠 alembic 建新表再搬数据；
这里只是加一个带默认值的列，SQLite 的 `ALTER TABLE ADD COLUMN` 直接支持。

**不建索引**：`WHERE enabled = …` 只在标签池这个量级上跑（一个库几个到几十个
标签），而且选择性很差（绝大多数是 True）。索引只会多一份写入成本。

⚠️ alembic 在 SQLite 上的 DDL **不是事务性的**：这条跑失败会留下半截状态，
重跑之前先看一眼 `PRAGMA table_info(tags)`。
"""

import sqlalchemy as sa
from alembic import op

revision = "7c1a93e4b5d2"
down_revision = "ef55406c9527"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("tags", "tag_groups"):
        op.add_column(
            table,
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        )


def downgrade() -> None:
    for table in ("tags", "tag_groups"):
        op.drop_column(table, "enabled")
