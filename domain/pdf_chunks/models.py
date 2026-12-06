"""domain/pdf_chunks 的 ORM 模型：一篇文献 PDF 正文切出来的块。

块本身由 `caps/pdftext` 抽（页码 1 起、字符区间是页内偏移、hash 已经把
页|起|止|文本全部纳入，按位置唯一），本模块只管存表 + 检索，不重算任何坐标。

关键词检索走 SQLite FTS5 虚表 `pdf_chunks_fts`，没有对应的 ORM 模型——FTS5
虚表不是常规表，SQLAlchemy 的 `Table`/`Column` 描述不了它，检索查询在
service.py 里用原始 SQL 发。虚表和本表的同步方式是**触发器**（AFTER
INSERT/UPDATE/DELETE），不是应用层双写：触发器对任何写路径（包括未来可能
出现的批量 `DELETE FROM pdf_chunks WHERE work_id=...`）都保证同步，应用层
双写只能保证"经过本模块函数的写入"同步，少一个前提就会和检索结果脱节。

**建虚表/触发器的 SQL 只写在这一处**（`_FTS5_CREATE_STATEMENTS`），迁移
`c634ec969dfb` 原样 import 这个常量去 `op.execute`，不在两处各写一份——
`scripts/check_schema_matches_migrations.py` 要求 `create_all()`（测试/
dev 新库走这条路）和 `alembic upgrade head`（生产走这条路）建出同一个
schema，如果虚表/触发器的 SQL 在迁移里单独抄一份，两处早晚会打起来。
挂在 `PdfChunk.__table__` 的 `after_create`/`before_drop` DDL 事件让
`create_all()`/`drop_all()` 也会建/删这些对象——这是 SQLAlchemy 给"表之外
还要绑别的 DDL"场景准备的标准钩子（文档例子就是 trigger）。

FTS5 是 SQLite 专有语法，这个模块的存在前提就是"SQLite 优先"（用户
2026-11-08 在 pdf-text-index 定方案时选定，PLAN「明确不做」里排除了
embedding）。`execute_if(dialect="sqlite")` 只是防着"万一在别的方言上
`create_all()`"时把整个 dev 库启动炸掉——不是认真支持多方言，真换后端这个
模块本来就要重新设计。
"""

from datetime import UTC, datetime

from sqlalchemy import DDL, String, Text, event
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class PdfChunk(Base):
    __tablename__ = "pdf_chunks"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用（domain.works），刻意不建 FK

    page: Mapped[int] = mapped_column()  # 1 起，和 caps/pdftext.Chunk.page 一致
    char_start: Mapped[int] = mapped_column()  # 页内字符偏移，和 caps/pdftext.Chunk 一致
    char_end: Mapped[int] = mapped_column()
    hash: Mapped[str] = mapped_column(String(64))  # sha256(页|起|止|文本)，caps/pdftext 算好传入
    text: Mapped[str] = mapped_column(Text())
    #: `caps.pdftext.Chunk.section` 原样传入——`abstract`/`methods`/`results`/… 或
    #: `None`（标题识别这个启发式没把握，不是"确实不属于任何章节"）。**带 index**：
    #: `search()` 按它过滤是预期用法，不是偶尔用一次的字段。
    section: Mapped[str | None] = mapped_column(String(32), index=True)

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


#: external content 写法：虚表只存 `text` 一列的分词索引，正文字节不重复存
#: 一份（`content='pdf_chunks', content_rowid='id'` 指回主表）。
FTS5_TABLE_SQL = (
    "CREATE VIRTUAL TABLE pdf_chunks_fts USING fts5(text, content='pdf_chunks', content_rowid='id')"
)
_TRIGGER_AFTER_INSERT_SQL = """
CREATE TRIGGER pdf_chunks_ai AFTER INSERT ON pdf_chunks BEGIN
    INSERT INTO pdf_chunks_fts(rowid, text) VALUES (new.id, new.text);
END
"""
_TRIGGER_AFTER_DELETE_SQL = """
CREATE TRIGGER pdf_chunks_ad AFTER DELETE ON pdf_chunks BEGIN
    INSERT INTO pdf_chunks_fts(pdf_chunks_fts, rowid, text) VALUES('delete', old.id, old.text);
END
"""
_TRIGGER_AFTER_UPDATE_SQL = """
CREATE TRIGGER pdf_chunks_au AFTER UPDATE ON pdf_chunks BEGIN
    INSERT INTO pdf_chunks_fts(pdf_chunks_fts, rowid, text) VALUES('delete', old.id, old.text);
    INSERT INTO pdf_chunks_fts(rowid, text) VALUES (new.id, new.text);
END
"""

#: 建的顺序：虚表必须先于引用它的触发器。
FTS5_CREATE_STATEMENTS = (
    FTS5_TABLE_SQL,
    _TRIGGER_AFTER_INSERT_SQL,
    _TRIGGER_AFTER_DELETE_SQL,
    _TRIGGER_AFTER_UPDATE_SQL,
)
#: 删的顺序和建反过来：触发器必须先于它们引用的虚表被删掉。
FTS5_DROP_STATEMENTS = (
    "DROP TRIGGER IF EXISTS pdf_chunks_au",
    "DROP TRIGGER IF EXISTS pdf_chunks_ad",
    "DROP TRIGGER IF EXISTS pdf_chunks_ai",
    "DROP TABLE IF EXISTS pdf_chunks_fts",
)

for _stmt in FTS5_CREATE_STATEMENTS:
    event.listen(PdfChunk.__table__, "after_create", DDL(_stmt).execute_if(dialect="sqlite"))
for _stmt in FTS5_DROP_STATEMENTS:
    event.listen(PdfChunk.__table__, "before_drop", DDL(_stmt).execute_if(dialect="sqlite"))
