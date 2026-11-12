"""work_tags 记下这条关联是谁贴的（origin）

Revision ID: 6187e93cb2e6
Revises: 52ddf55319c8
Create Date: 2026-10-21 23:20:44.603629

★ **带回填，而且回填成 `unknown` 不是 `manual`。**

这一列之前没人记过"谁贴的"，而 provenance 只记得下"某次 AI 点评跑过"
（`source="ai_enrichment"`）、记不到单条 work↔tag 关联——所以**已有的行分不出
是人贴的还是 AI 贴的**。一律写成 `manual` 就是替用户撒谎：他以后看卡片会以为
那几个标签是自己打的。写成 `unknown` 是实话，而且代价是零——页面上的标记只给
`origin == "ai"`，所以 unknown 和 manual 渲染得一模一样，"撤掉 AI 加的"也同样
不会碰它们（宁可少摘）。将来真想追认历史，这一列还留着余地；写成 manual 就把
路堵死了。

对比 `2fd7c987443c`（first_author_sort）那条**必须**回填——那边算得出正确答案，
不回填的话老数据会全挤在排序最前面。这边算不出来，所以回填的是"我不知道"。
"""
from alembic import op
import sqlalchemy as sa

revision = '6187e93cb2e6'
down_revision = '52ddf55319c8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'work_tags',
        sa.Column('origin', sa.String(length=16), server_default='manual', nullable=False),
    )
    # 这一刻表里的每一行都是"加这列之前就有的"，所以无条件 UPDATE 正好只打到
    # 旧行上。server_default 留着 'manual' 是给以后绕过 ORM 的插入兜底。
    op.execute("UPDATE work_tags SET origin = 'unknown'")


def downgrade() -> None:
    op.drop_column('work_tags', 'origin')
