"""删掉 reports/report_items/deliveries（孤儿代码，从未接线）

`domain/reports` 全库零调用方（只有它自己的 contract/`__init__` 和已删除的
`app/pages/reports/page.py` 引用过），`/reports` 页面打开永远是空的——当年
`v2-stage-04` 设计的"候选→报告→AI 筛选→投递"那套四段漏斗从没有任何生产
调用方接上过。这是 `intent-pipeline-rebuild` 分支清理的一部分，新链路改用
`features/importing` + `features/ai_enrichment` + `domain/folders`/`tags` +
`features/chat_delivery` 拼，不需要这三张表。

子表（`report_items`、`deliveries`）有真 FK 指向 `reports.id`，删表顺序
必须先删子表再删父表；downgrade 原样倒过来重建（和 baseline 建表时的列定义
逐一对齐）。

Revision ID: 822b49849c1f
Revises: 82039bdfa065
Create Date: 2026-11-27 14:52:34.601724
"""
import sqlalchemy as sa
from alembic import op

revision = '822b49849c1f'
down_revision = '82039bdfa065'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index(op.f('ix_report_items_report_id'), table_name='report_items')
    op.drop_table('report_items')
    op.drop_index(op.f('ix_deliveries_report_id'), table_name='deliveries')
    op.drop_index(op.f('ix_deliveries_connection_id'), table_name='deliveries')
    op.drop_table('deliveries')
    op.drop_index(op.f('ix_reports_intent_id'), table_name='reports')
    op.drop_index(op.f('ix_reports_discovery_run_id'), table_name='reports')
    op.drop_index(op.f('ix_reports_account_id'), table_name='reports')
    op.drop_table('reports')


def downgrade() -> None:
    op.create_table('reports',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('intent_id', sa.Integer(), nullable=False),
        sa.Column('discovery_run_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('title_screen_status', sa.String(length=16), nullable=False),
        sa.Column('analysis_status', sa.String(length=16), nullable=False),
        sa.Column('candidate_count', sa.Integer(), nullable=False),
        sa.Column('title_kept_count', sa.Integer(), nullable=False),
        sa.Column('abstract_candidate_count', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('discovery_run_id', name='uq_report_discovery_run'),
    )
    op.create_index(op.f('ix_reports_account_id'), 'reports', ['account_id'], unique=False)
    op.create_index(op.f('ix_reports_discovery_run_id'), 'reports', ['discovery_run_id'], unique=False)
    op.create_index(op.f('ix_reports_intent_id'), 'reports', ['intent_id'], unique=False)

    op.create_table('deliveries',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('report_id', sa.Integer(), nullable=False),
        sa.Column('connection_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('message_ids_json', sa.JSON(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('report_id', 'connection_id', name='uq_delivery_report_connection'),
    )
    op.create_index(op.f('ix_deliveries_connection_id'), 'deliveries', ['connection_id'], unique=False)
    op.create_index(op.f('ix_deliveries_report_id'), 'deliveries', ['report_id'], unique=False)

    op.create_table('report_items',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('report_id', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False),
        sa.Column('source_id', sa.String(length=128), nullable=False),
        sa.Column('title', sa.Text(), nullable=True),
        sa.Column('url', sa.Text(), nullable=True),
        sa.Column('payload_json', sa.JSON(), nullable=True),
        sa.Column('title_screen_status', sa.String(length=16), nullable=False),
        sa.Column('title_screen_reason', sa.Text(), nullable=True),
        sa.Column('title_relevance_score', sa.Float(), nullable=True),
        sa.Column('analysis_status', sa.String(length=16), nullable=False),
        sa.Column('analysis_reason', sa.Text(), nullable=True),
        sa.Column('relevance_score', sa.Float(), nullable=True),
        sa.Column('novelty_score', sa.Float(), nullable=True),
        sa.Column('evidence_strength_score', sa.Float(), nullable=True),
        sa.Column('human_relevance_score', sa.Float(), nullable=True),
        sa.Column('recommend', sa.Boolean(), nullable=True),
        sa.Column('priority', sa.String(length=16), nullable=True),
        sa.Column('tags_json', sa.JSON(), nullable=True),
        sa.Column('raw_json', sa.JSON(), nullable=True),
        sa.Column('model', sa.String(length=160), nullable=True),
        sa.Column('prompt_id', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['report_id'], ['reports.id'], ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('report_id', 'source', 'source_id', name='uq_report_item_source'),
    )
    op.create_index(op.f('ix_report_items_report_id'), 'report_items', ['report_id'], unique=False)
