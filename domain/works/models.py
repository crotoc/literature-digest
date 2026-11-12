"""domain/works 的 ORM 模型：文献条目本身 + 四张附属表
（identifiers / relations / provenance / duplicate_candidates）。

只有本模块的 service.py 能 import 这里的东西——外部统一走 contract.py 拿到
的 DTO。跨 domain 的引用（`library_id`）刻意不建数据库外键，约定和理由见
`domain/libraries/README.md`「`LibraryMember.account_id` 刻意不是数据库外键」
一节；同一 domain 内部的引用（`work_id` → `works.id`）仍然是真 FK。
"""

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class Work(Base):
    __tablename__ = "works"

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK

    item_type: Mapped[str] = mapped_column(String(32))
    title: Mapped[str | None] = mapped_column(Text)
    authors_json: Mapped[list] = mapped_column(JSON, default=list)
    # 第一作者的姓，**派生列**：值由 `caps.bibformats.first_author_sort_key`
    # 从 authors_json 算出来，只在 create_work/update_work 里写（全仓只有这两处
    # 碰 authors_json）。
    #
    # 为什么要存一列而不是查的时候算：`authors_json` 是 JSON，没有可直接
    # `ORDER BY` 的东西；而排序必须发生在 SQL 里（分页要 LIMIT/OFFSET，拉回
    # Python 再排就得先把整个库捞出来）。`json_extract` 那条路只有 SQLite 有，
    # 换后端就得重写。
    #
    # **带 index**：它只用来排序，而排序是每次渲染列表页都要做的事。
    first_author_sort: Mapped[str] = mapped_column(
        String(200), default="", server_default="", index=True
    )
    #: 全部作者的可读串（`caps.bibformats.authors_search_text` 算的），只给搜索
    #: 用。authors_json 是 JSON：`cast(json AS varchar)` 在 Postgres 上报错，
    #: `json_extract` 是 SQLite 专有，两条路都没法稳定地 LIKE。和上面那条
    #: `first_author_sort`（第一作者的姓，折叠过，给 ORDER BY）是两件事，
    #: 不能合并——折叠过的串搜不出用户在卡片上看到的名字。
    #: **不建索引**：前后都是 `%` 的 LIKE 用不上 B-tree 索引，建了只是白写。
    authors_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    year: Mapped[int | None] = mapped_column()
    month: Mapped[int | None] = mapped_column()
    day: Mapped[int | None] = mapped_column()
    container_title: Mapped[str | None] = mapped_column(Text)
    # 期刊全称。Paperpile 的编辑弹层把期刊名拆成"短名"和"全称"两个字段：
    # 引用样式里 Vancouver 要缩写（`Nat Neurosci`）、APA 要全称
    # （`Nature Neuroscience`），而同一条记录两种都得能出。短名放在
    # `container_title`（已有的那一列，所有解析器都往它写），全称单独一列。
    # 只有全称没有短名时，引用那边退回用全称——不猜缩写（猜错了比没有更糟）。
    container_title_full: Mapped[str | None] = mapped_column(Text)
    volume: Mapped[str | None] = mapped_column(String(64))
    issue: Mapped[str | None] = mapped_column(String(64))
    pages: Mapped[str | None] = mapped_column(String(64))
    publisher: Mapped[str | None] = mapped_column(Text)
    abstract: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(32))
    note: Mapped[str | None] = mapped_column(Text)
    # 访问日期（"我是哪天看到这个网页的"）。网页/报告这类没有出版日期的条目，
    # 引用样式要求写 accessed；存成**字符串**而不是 Date：
    # 1. 三种格式的解析器给过来的就是字符串（CSL-JSON 的 `date-parts`、RIS 的
    #    `Y2`、BibTeX 的 `urldate`），形态不统一，而且常常只有年月；
    # 2. 用户手填也可能只写 "2026-10" 或 "2026"；
    # 3. 这一列**不参与任何计算或排序**，只是原样显示和写进引用——转成 Date
    #    就得在"解析不出来"时丢掉用户填的东西。
    accessed_date: Mapped[str | None] = mapped_column(String(32))

    # 收藏。**带 index**：侧栏的 ★Starred 每次渲染都要数一遍，而且它是
    # 高选择性的（收藏的通常是少数），全表扫没必要。
    starred: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", index=True)

    title_year_key: Mapped[str | None] = mapped_column(String(300), index=True)

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(index=True)


class WorkIdentifier(Base):
    __tablename__ = "work_identifiers"
    __table_args__ = (UniqueConstraint("library_id", "scheme", "value_norm", name="uq_work_identifier"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    work_id: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    scheme: Mapped[str] = mapped_column(String(16))
    value: Mapped[str] = mapped_column(String(512))
    value_norm: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class WorkRelation(Base):
    __tablename__ = "work_relations"
    __table_args__ = (
        UniqueConstraint("from_work_id", "to_work_id", "relation_type", name="uq_work_relation"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    from_work_id: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    to_work_id: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    relation_type: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class WorkProvenance(Base):
    __tablename__ = "work_provenance"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    source: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[str | None] = mapped_column(String(128))
    payload_json: Mapped[dict | None] = mapped_column(JSON)
    fetched_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class DuplicateCandidate(Base):
    __tablename__ = "duplicate_candidates"
    __table_args__ = (
        UniqueConstraint("work_id", "candidate_work_id", name="uq_duplicate_candidate_pair"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    work_id: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    candidate_work_id: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    reason: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column()
