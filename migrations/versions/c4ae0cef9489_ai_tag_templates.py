"""AI 打标签模板（domain/ai_tag_templates）

和 `e437e2fe43cb_ai_review_templates_and_sections` 同一个理由：**不回填**。
全新的表，空就是唯一正确的初值——谁也还没建过标签模板。只有一张表，没有
`ai_review_sections` 那样的第二张表（打标签的产出是标签关联，不是要展示的
正文，不需要单独存一行，见 `domain/ai_tag_templates/README.md`）。

Revision ID: c4ae0cef9489
Revises: a7d4e1b93c08
Create Date: 2026-11-10 00:00:00.000000
"""
import sqlalchemy as sa
from alembic import op


revision = 'c4ae0cef9489'
down_revision = 'a7d4e1b93c08'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('ai_tag_templates',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('account_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('description', sa.Text(), server_default='', nullable=False),
    sa.Column('instruction_from_description', sa.Text(), server_default='', nullable=False),
    sa.Column('instruction', sa.Text(), nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default='1', nullable=False),
    sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('account_id', 'name', name='uq_ai_tag_template_name')
    )
    op.create_index(op.f('ix_ai_tag_templates_account_id'), 'ai_tag_templates', ['account_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_ai_tag_templates_account_id'), table_name='ai_tag_templates')
    op.drop_table('ai_tag_templates')
