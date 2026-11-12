"""jobs 加 worker 要的三列（payload_json / worker_id / leased_until）

第一个后台 worker 要的三列。它们合起来回答三个**不同**的问题，所以是三列不是
一列（逐列的理由写在 `domain/jobs/models.py` 那段注释里）。

★ **回填靠的是 `server_default='{}'`，没有 `_backfill()` 函数**，而这不是偷懒：

`payload_json` 是 NOT NULL（`Mapped[dict]` 不带 `| None`），而这张表已经有几百
行，所以 server_default 本来就是**必需**的，不给的话这条 ALTER 直接失败。而
它顺带就把回填做完了——因为这一列对老数据的正确答案是一个**常量**：

| 回填的四种形状 | 例子 | 怎么做 |
|---|---|---|
| 算得出来，而且要算 | `first_author_sort`（`2fd7c987443c`） | 写一个 `_backfill()` |
| **算得出来，而且答案是常量** | **本条的 `payload_json`** | **server_default 就够了** |
| 算不出来 | `work_tags.origin`（`6187e93cb2e6`）→ `unknown` | 老实写"我不知道" |
| 空就是对的初值 | `tags.group_id`（`ef55406c9527`） | 不回填 |

老 job 全都是**在请求里同步跑完**的（§10.2），参数就在当时那个调用方的局部变量
里，从来没有第二个人需要读——所以"这个工单的参数是什么"对它们的答案就是"没有
参数"= `{}`，不是"不知道"。

`worker_id` / `leased_until` 可空，空的含义是"没有哪个 worker 在跑它"，对老数据
也正是实话。**`leased_until` 刻意不建索引**：扫它的那条查询是
`status='running' AND leased_until < now`，`status` 本来就有索引、而同时在跑的
任务个数是 0~1。为一个永远只筛出个把行的条件建索引是纯负债。

Revision ID: 371261a06aaf
Revises: 6a1f0b7c4e52
Create Date: 2026-10-24 11:44:07.740854
"""
from alembic import op
import sqlalchemy as sa


revision = '371261a06aaf'
down_revision = '6a1f0b7c4e52'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # server_default 是 autogenerate 没给、必须手加的：这张表已经有行，而这一列
    # NOT NULL。它同时就是这一列的回填（理由见模块 docstring）。
    op.add_column(
        'jobs',
        sa.Column('payload_json', sa.JSON(), server_default='{}', nullable=False),
    )
    op.add_column('jobs', sa.Column('worker_id', sa.String(length=64), nullable=True))
    op.add_column('jobs', sa.Column('leased_until', sa.DateTime(), nullable=True))


def downgrade() -> None:
    # 降级有损：丢掉的是「这个工单的参数」和「谁在跑它」。队列里还没跑的 job
    # 降级之后会变成空工单，所以真要降级，先把 queued 的那些处理完。
    op.drop_column('jobs', 'leased_until')
    op.drop_column('jobs', 'worker_id')
    op.drop_column('jobs', 'payload_json')
