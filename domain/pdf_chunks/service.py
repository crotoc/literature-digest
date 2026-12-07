"""domain/pdf_chunks 的业务逻辑：PDF 正文块的存表 + FTS5 关键词检索。

本模块**不认识 `caps.pdftext`**（和 `domain.attachments` 不认识 `caps.blobstore`
同一个理由，见 `domain/attachments/service.py` 顶部说明）：块数据由调用方
（`features/pdf_index`）以 `ChunkInput` 的形状传入，本模块不 import caps、
也不关心块是怎么抽出来的。

和 `domain.attachments` 一样，函数接收调用方传入的 `Session`，自己不建
session、不 commit、不 rollback（约定见 `domain/accounts/service.py`）。

检索走 FTS5 虚表 `pdf_chunks_fts`（迁移 `c634ec969dfb` 建的，external content
写法，三条触发器保它和 `pdf_chunks` 主表同步，见 `models.py` 顶部说明）。
FTS5 不是 SQLAlchemy 认识的表，`search()` 用原始 SQL 发——`pdf_chunks` 主表
本身的增删查全部走 ORM，只有触达虚表这一处用 `sa.text`。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from domain.pdf_chunks.models import PdfChunk


@dataclass(frozen=True)
class ChunkInput:
    """喂给 `index_work` 的一个块。字段形状照抄 `caps.pdftext.Chunk`（本模块
    不 import 那个类型，调用方负责把 cap 的块转成这个样子）。

    `section` 带默认值 `None`：这个字段是 2026-11-17 补的，不是从第一天就有——
    给个默认值让调用方不传也不炸（旧测试/旧调用点不该因为加了一个它们不关心
    的字段就全炸）。
    """

    page: int
    char_start: int
    char_end: int
    hash: str
    text: str
    section: str | None = None


@dataclass(frozen=True)
class PdfChunkDTO:
    id: int
    work_id: int
    page: int
    char_start: int
    char_end: int
    hash: str
    text: str
    section: str | None
    created_at: datetime


@dataclass(frozen=True)
class RetrievalHit:
    work_id: int
    page: int
    snippet: str
    score: float
    section: str | None


def _chunk_dto(row: PdfChunk) -> PdfChunkDTO:
    return PdfChunkDTO(
        id=row.id,
        work_id=row.work_id,
        page=row.page,
        char_start=row.char_start,
        char_end=row.char_end,
        hash=row.hash,
        text=row.text,
        section=row.section,
        created_at=row.created_at,
    )


def clear_index(db: Session, work_id: int) -> int:
    """删掉这篇文献已有的全部块（FTS5 索引靠触发器跟着删，不用本函数操心）。
    返回删了几条——没有块可删（没索引过/已经清过）也不算错，返回 0。
    """
    result = db.execute(delete(PdfChunk).where(PdfChunk.work_id == work_id))
    db.flush()
    return result.rowcount or 0


def index_work(db: Session, work_id: int, chunks: Sequence[ChunkInput]) -> list[PdfChunkDTO]:
    """给一篇文献建索引。**重索引幂等**：内部先 `clear_index` 再插入新块，
    调用方不用自己记得"先清后建"的顺序——不管这是第一次索引还是第 N 次
    重新索引（比如换了一个新版本的 PDF），结果都是"只留这一次传入的块"。

    `chunks` 可以是空序列（比如 `caps/pdftext` 判定这篇没有文本层），这时
    等价于单纯清空——诚实反映"这篇现在没有可检索的正文"，不是报错。
    """
    clear_index(db, work_id)
    rows = [
        PdfChunk(
            work_id=work_id,
            page=chunk.page,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            hash=chunk.hash,
            text=chunk.text,
            section=chunk.section,
        )
        for chunk in chunks
    ]
    db.add_all(rows)
    db.flush()
    return [_chunk_dto(row) for row in rows]


def list_chunks_for_work(db: Session, work_id: int) -> list[PdfChunkDTO]:
    """这篇文献现在索引着的全部块，按页/页内偏移排序——给调试和测试用，
    检索走 `search()`，不走这个函数。"""
    rows = db.scalars(
        select(PdfChunk).where(PdfChunk.work_id == work_id).order_by(PdfChunk.page, PdfChunk.char_start)
    )
    return [_chunk_dto(row) for row in rows]


def list_sections_for_work(db: Session, work_id: int) -> list[str]:
    """这篇文献识别出来的章节名字，按在文中第一次出现的先后顺序去重——不含
    `None`（标题没识别出来的块，见 `caps/pdftext` 的说明）。给"关键词检索零
    命中时退回去问 AI 这题该看哪个章节"这类编排用（`features/ai_chat`）：
    没有任何识别出来的章节时返回空列表，调用方据此判断"这条退路走不通"，
    不是报错。
    """
    rows = db.scalars(
        select(PdfChunk.section)
        .where(PdfChunk.work_id == work_id)
        .order_by(PdfChunk.page, PdfChunk.char_start)
    )
    seen: list[str] = []
    for section in rows:
        if section is not None and section not in seen:
            seen.append(section)
    return seen


def list_chunks_for_section(
    db: Session, work_id: int, section: str, *, limit: int | None = None
) -> list[PdfChunkDTO]:
    """这篇文献里标了这个章节的块，按页/页内偏移排序（文中原本的顺序）——不走
    FTS5，是精确相等的普通查询。给"已经确定要看哪个章节，要的是这一节的
    全部正文，不是按关键词挑一部分"这种场景用（`features/ai_chat` 的章节
    路由）；要按关键词检索且可选限定章节，用 `search(..., section=...)`。

    `limit` 默认不限——"要整节"这个语义本身就是"全部"，不该在这里悄悄
    截断（一个 Results 这样的长章节可以有几十个块，截断到个位数会丢掉
    后半节的内容，调用方却看不出少了）；真要限（比如只是想看看这节大概
    有什么），显式传一个数。
    """
    stmt = (
        select(PdfChunk)
        .where(PdfChunk.work_id == work_id, PdfChunk.section == section)
        .order_by(PdfChunk.page, PdfChunk.char_start)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = db.scalars(stmt)
    return [_chunk_dto(row) for row in rows]


def search(
    db: Session,
    query: str,
    *,
    limit: int | None = 20,
    work_id: int | None = None,
    section: str | None = None,
) -> list[RetrievalHit]:
    """关键词检索，`limit=None` 不限（全部命中都要，比如 `features/ai_chat`
    拿到 AI 自己选的关键词后不该再悄悄截断）。`query` 是 FTS5 的 MATCH 表达式（短语用双引号包起来，比如
    `'"gene expression"'`；本函数不替调用方转义/改写，语法是 SQLite FTS5 自己
    的）。`work_id` 给了就只在这一篇里面搜——`features/pdf_index.search_work`
    就是靠这个参数实现"只聊这一篇"的范围限定，不用自己在 Python 里过滤。

    `section` 给了就只在这一个章节里面搜（`caps.pdftext.Chunk.section` 原样
    传入存的那个 canonical 名字，比如 `"methods"`）。**这是精确相等，不是
    "没识别出章节也算命中"**：`section="methods"` 不会捞到 `section IS NULL`
    的块——调用方明确要求"只看方法部分"时，把"没把握属于哪个章节"的内容也
    混进来，比"少命中几个块"更糟（标题识别是启发式的，见 `caps/pdftext` 的
    `_canonical_section` 文档）。真要搜"不管识别出章节没有的全部块"，不传
    这个参数就是原来的行为。

    排序按相关度（最相关排最前）。FTS5 的 `bm25()` 原始值越小越相关，这里
    取负数当 `score` 返回，让"分数越高越相关"符合调用方的直觉；排序仍然用
    原始 `bm25()` 升序（和取负再降序是同一个顺序，但不用在 SQL 里再算一次）。

    `snippet()` 给的是**被截断、关键词两边各留一小段**的 FTS5 原生摘要，不是
    整段原文——调用方如果需要完整正文，自己按 `work_id`+`page` 去
    `list_chunks_for_work` 另查。
    """
    sql = """
        SELECT pdf_chunks.work_id AS work_id,
               pdf_chunks.page AS page,
               pdf_chunks.section AS section,
               snippet(pdf_chunks_fts, 0, '', '', '…', 12) AS snippet,
               -bm25(pdf_chunks_fts) AS score
        FROM pdf_chunks_fts
        JOIN pdf_chunks ON pdf_chunks.id = pdf_chunks_fts.rowid
        WHERE pdf_chunks_fts MATCH :query
    """
    params: dict[str, object] = {"query": query}
    if work_id is not None:
        sql += " AND pdf_chunks.work_id = :work_id"
        params["work_id"] = work_id
    if section is not None:
        sql += " AND pdf_chunks.section = :section"
        params["section"] = section
    sql += " ORDER BY bm25(pdf_chunks_fts)"
    if limit is not None:
        sql += " LIMIT :limit"
        params["limit"] = limit

    # 原生 SQL 没有「表」可供 Session 选库，显式指给文库库（分库布局下 pdf_chunks 与 FTS 虚表同在文库库）
    rows = db.execute(sa.text(sql), params, bind_arguments={"bind": db.get_bind(PdfChunk)}).all()
    return [
        RetrievalHit(
            work_id=row.work_id, page=row.page, snippet=row.snippet, score=row.score, section=row.section
        )
        for row in rows
    ]
