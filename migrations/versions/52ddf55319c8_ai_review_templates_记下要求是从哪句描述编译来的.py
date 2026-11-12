"""ai_review_templates 记下要求是从哪句描述编译来的

一列：`instruction_from_description` = 这段要求当初是从哪一句描述编译出来的。

**不回填，空就是正确的初值**：库里已有的那些要求，我们不知道是 AI 写的还是手
写的——空 = "不声称是 AI 写的"，正是这些行的真相。（对比 `first_author_sort`
那条：那一列不回填会让已有文献全挤在排序最前面，所以**必须**回填。）

为什么不是一个 `instruction_from_ai` 布尔：布尔只答得了"是不是 AI 写的"，而用户
真正会撞上的是**描述改了、要求还是旧的**。存下当时那句描述，三种状态都能如实说
出来（见 `domain/ai_reviews/models.py` 上那段注释）。

Revision ID: 52ddf55319c8
Revises: 0b235e298c68
Create Date: 2026-10-21 14:12:02.271682
"""
from alembic import op
import sqlalchemy as sa


revision = '52ddf55319c8'
down_revision = '0b235e298c68'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ai_review_templates",
        sa.Column(
            "instruction_from_description", sa.Text(), server_default="", nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("ai_review_templates", "instruction_from_description")
