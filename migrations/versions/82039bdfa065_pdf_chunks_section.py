"""pdf_chunks.section（章节标签，启发式识别，见 caps/pdftext）

新列，可空——重索引之前的旧块全是 NULL（"没识别过"，不是"确实不属于任何
章节"），不需要回填：下次这篇重新索引（打开聊天页/跑批量索引）就会补上。

Revision ID: 82039bdfa065
Revises: d47df66a45d8
Create Date: 2026-11-17 00:00:00.000000
"""
import sqlalchemy as sa
from alembic import op

revision = '82039bdfa065'
down_revision = 'd47df66a45d8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('pdf_chunks', sa.Column('section', sa.String(length=32), nullable=True))
    op.create_index(op.f('ix_pdf_chunks_section'), 'pdf_chunks', ['section'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_pdf_chunks_section'), table_name='pdf_chunks')
    op.drop_column('pdf_chunks', 'section')
