"""pdf_chunks 建表及 FTS5 虚表

新表，空就是唯一正确的初值（和 c4ae0cef9489 同理）——这期之前没有任何
PDF 正文索引，不存在要回填的历史数据。

FTS5 虚表 `pdf_chunks_fts` 用「external content」写法：只存 `text` 一列、
`content='pdf_chunks', content_rowid='id'` 指回主表，不重复存一份正文字节。
和主表的同步靠三条触发器（insert/update/delete），不是应用层双写——触发器
对任何写路径都生效，哪怕以后出现绕过 service.py 的批量删除，索引也不会
和主表脱节。

★ 建表/触发器的 SQL 文本只住在 `domain/pdf_chunks/models.py`
（`FTS5_CREATE_STATEMENTS`/`FTS5_DROP_STATEMENTS`），这里原样 import 执行，
不抄第二份——那两个常量同时也挂在 `PdfChunk.__table__` 的
`after_create`/`before_drop` DDL 事件上，`create_all()`（测试/dev 新库）
和这条迁移（生产）才能建出同一个 schema，细节见 models.py 顶部说明。
FTS5 是 SQLite 专有语法，这条迁移不为其它方言跑这几条语句（这个模块的
前提就是 SQLite）。

Revision ID: c634ec969dfb
Revises: c4ae0cef9489
Create Date: 2026-11-13 00:00:00.000000
"""
import sqlalchemy as sa
from alembic import op

from domain.pdf_chunks.models import FTS5_CREATE_STATEMENTS, FTS5_DROP_STATEMENTS

revision = 'c634ec969dfb'
down_revision = 'c4ae0cef9489'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'pdf_chunks',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('work_id', sa.Integer(), nullable=False),
        sa.Column('page', sa.Integer(), nullable=False),
        sa.Column('char_start', sa.Integer(), nullable=False),
        sa.Column('char_end', sa.Integer(), nullable=False),
        sa.Column('hash', sa.String(length=64), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_pdf_chunks_work_id'), 'pdf_chunks', ['work_id'], unique=False)

    if op.get_bind().dialect.name == "sqlite":
        for stmt in FTS5_CREATE_STATEMENTS:
            op.execute(stmt)


def downgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        for stmt in FTS5_DROP_STATEMENTS:
            op.execute(stmt)
    op.drop_index(op.f('ix_pdf_chunks_work_id'), table_name='pdf_chunks')
    op.drop_table('pdf_chunks')
