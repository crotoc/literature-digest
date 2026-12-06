"""domain/works 的业务逻辑：文献条目的 CRUD + 软删回收站、标识符管理、
去重指纹与疑似重复候选、文献间关系、来源溯源。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 domain/accounts/service.py 的同一段说明。

查询默认排除软删项（`deleted_at IS NOT NULL`）——这是「两处已定」里定下的
安全方向：默认看不到已删的，想看回收站必须显式传 `include_deleted=True`。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import String, and_, exists, func, or_, select
from sqlalchemy.orm import Session

from caps.bibformats import ITEM_TYPES, Person, authors_search_text, first_author_sort_key
from caps.searchquery import SearchQuery, Term
from domain.works.fingerprint import compute_title_year_key
from domain.works.models import (
    DuplicateCandidate,
    Work,
    WorkIdentifier,
    WorkProvenance,
    WorkRelation,
    _utcnow,
)
from infra.errors import AppError, NotFound

CANDIDATE_STATUSES = frozenset({"pending", "confirmed", "dismissed"})
_UNSET = object()


def _normalize_identifier_value(scheme: str, value: str) -> str:
    """同一个标识符的不同写法要落到同一个 `value_norm` 才能互相命中。

    只做最常见的归一化：去首尾空白、转小写；DOI 额外剥掉 `https://doi.org/`
    或 `doi:` 前缀；ISBN/ISSN 额外去掉中间的 `-`/空格。没有做更彻底的校验
    （比如真的验证 DOI 的字符集、ISBN 的校验位）——见 README 裁剪范围。
    """
    normalized = value.strip().lower()
    if scheme == "doi":
        for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix):]
                break
    elif scheme in ("isbn", "issn"):
        normalized = normalized.replace("-", "").replace(" ", "")
    return normalized


# ── 异常 ─────────────────────────────────────────────────────────────────


class WorkNotFound(NotFound):
    code = "work_not_found"


class IdentifierConflict(AppError):
    """这个标识符已经挂在**另一条、未被软删**的记录上。

    携带 `existing_work_id`，方便调用方（`features/importing`）决定要不要
    直接合并进那条已有记录，而不是重复创建。
    """

    status_code = 409
    code = "identifier_conflict"

    def __init__(self, message: str, *, existing_work_id: int) -> None:
        super().__init__(message)
        self.existing_work_id = existing_work_id


class IdentifierBelongsToDeletedWork(AppError):
    """这个标识符挂在一条**已被软删**的记录上。

    语义是"恢复它"而不是"冲突"（见「两处已定」）——但恢复不恢复是调用方的
    决定，本模块只负责把这个事实亮出来，携带 `deleted_work_id`。
    """

    status_code = 409
    code = "identifier_belongs_to_deleted_work"

    def __init__(self, message: str, *, deleted_work_id: int) -> None:
        super().__init__(message)
        self.deleted_work_id = deleted_work_id


class IdentifierNotFound(NotFound):
    code = "identifier_not_found"


class RelationNotFound(NotFound):
    code = "relation_not_found"


class DuplicateCandidateNotFound(NotFound):
    code = "duplicate_candidate_not_found"


# ── DTO ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WorkDTO:
    id: int
    library_id: int
    item_type: str
    title: str | None
    authors: tuple[Person, ...]
    year: int | None
    month: int | None
    day: int | None
    container_title: str | None
    container_title_full: str | None
    volume: str | None
    issue: str | None
    pages: str | None
    publisher: str | None
    abstract: str | None
    language: str | None
    note: str | None
    accessed_date: str | None
    starred: bool
    title_year_key: str | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


@dataclass(frozen=True)
class IdentifierDTO:
    id: int
    work_id: int
    library_id: int
    scheme: str
    value: str
    value_norm: str
    created_at: datetime


@dataclass(frozen=True)
class RelationDTO:
    id: int
    library_id: int
    from_work_id: int
    to_work_id: int
    relation_type: str
    created_at: datetime


@dataclass(frozen=True)
class ProvenanceDTO:
    id: int
    work_id: int
    source: str
    source_id: str | None
    payload: dict | None
    fetched_at: datetime


@dataclass(frozen=True)
class DuplicateCandidateDTO:
    id: int
    library_id: int
    work_id: int
    candidate_work_id: int
    reason: str
    status: str
    created_at: datetime
    resolved_at: datetime | None


def _person_to_dict(person: Person) -> dict:
    return {"family": person.family, "given": person.given, "literal": person.literal}


def _person_from_dict(raw: dict) -> Person:
    return Person(family=raw.get("family"), given=raw.get("given"), literal=raw.get("literal"))


def _work_dto(row: Work) -> WorkDTO:
    return WorkDTO(
        id=row.id,
        library_id=row.library_id,
        item_type=row.item_type,
        title=row.title,
        authors=tuple(_person_from_dict(a) for a in row.authors_json),
        year=row.year,
        month=row.month,
        day=row.day,
        container_title=row.container_title,
        container_title_full=row.container_title_full,
        volume=row.volume,
        issue=row.issue,
        pages=row.pages,
        publisher=row.publisher,
        abstract=row.abstract,
        language=row.language,
        note=row.note,
        accessed_date=row.accessed_date,
        starred=bool(row.starred),
        title_year_key=row.title_year_key,
        created_at=row.created_at,
        updated_at=row.updated_at,
        deleted_at=row.deleted_at,
    )


def _identifier_dto(row: WorkIdentifier) -> IdentifierDTO:
    return IdentifierDTO(
        id=row.id,
        work_id=row.work_id,
        library_id=row.library_id,
        scheme=row.scheme,
        value=row.value,
        value_norm=row.value_norm,
        created_at=row.created_at,
    )


def _relation_dto(row: WorkRelation) -> RelationDTO:
    return RelationDTO(
        id=row.id,
        library_id=row.library_id,
        from_work_id=row.from_work_id,
        to_work_id=row.to_work_id,
        relation_type=row.relation_type,
        created_at=row.created_at,
    )


def _provenance_dto(row: WorkProvenance) -> ProvenanceDTO:
    return ProvenanceDTO(
        id=row.id,
        work_id=row.work_id,
        source=row.source,
        source_id=row.source_id,
        payload=row.payload_json,
        fetched_at=row.fetched_at,
    )


def _duplicate_candidate_dto(row: DuplicateCandidate) -> DuplicateCandidateDTO:
    return DuplicateCandidateDTO(
        id=row.id,
        library_id=row.library_id,
        work_id=row.work_id,
        candidate_work_id=row.candidate_work_id,
        reason=row.reason,
        status=row.status,
        created_at=row.created_at,
        resolved_at=row.resolved_at,
    )


def _compute_title_year_key_or_none(title: str | None, year: int | None) -> str | None:
    try:
        return compute_title_year_key(title, year)
    except ValueError:
        return None


# ── 文献条目 ───────────────────────────────────────────────────────────────


def create_work(
    db: Session,
    *,
    library_id: int,
    item_type: str = "journal_article",
    title: str | None = None,
    authors: Sequence[Person] = (),
    year: int | None = None,
    month: int | None = None,
    day: int | None = None,
    container_title: str | None = None,
    container_title_full: str | None = None,
    volume: str | None = None,
    issue: str | None = None,
    pages: str | None = None,
    publisher: str | None = None,
    abstract: str | None = None,
    language: str | None = None,
    note: str | None = None,
    accessed_date: str | None = None,
) -> WorkDTO:
    if item_type not in ITEM_TYPES:
        raise ValueError(f"item_type 必须是 {sorted(ITEM_TYPES)} 之一，收到 {item_type!r}")

    row = Work(
        library_id=library_id,
        item_type=item_type,
        title=title,
        authors_json=[_person_to_dict(a) for a in authors],
        first_author_sort=first_author_sort_key(list(authors)),
        authors_text=authors_search_text(list(authors)),
        year=year,
        month=month,
        day=day,
        container_title=container_title,
        container_title_full=container_title_full,
        volume=volume,
        issue=issue,
        pages=pages,
        publisher=publisher,
        abstract=abstract,
        language=language,
        note=note,
        accessed_date=accessed_date,
        title_year_key=_compute_title_year_key_or_none(title, year),
    )
    db.add(row)
    db.flush()
    return _work_dto(row)


def _get_work_row(db: Session, work_id: int, *, include_deleted: bool) -> Work | None:
    row = db.get(Work, work_id)
    if row is None:
        return None
    if row.deleted_at is not None and not include_deleted:
        return None
    return row


def get_work(db: Session, work_id: int, *, include_deleted: bool = False) -> WorkDTO:
    row = _get_work_row(db, work_id, include_deleted=include_deleted)
    if row is None:
        raise WorkNotFound(f"文献不存在：{work_id}")
    return _work_dto(row)


def update_work(
    db: Session,
    work_id: int,
    *,
    item_type: str = _UNSET,
    title: str | None = _UNSET,
    authors: Sequence[Person] = _UNSET,
    year: int | None = _UNSET,
    month: int | None = _UNSET,
    day: int | None = _UNSET,
    container_title: str | None = _UNSET,
    container_title_full: str | None = _UNSET,
    volume: str | None = _UNSET,
    issue: str | None = _UNSET,
    pages: str | None = _UNSET,
    publisher: str | None = _UNSET,
    abstract: str | None = _UNSET,
    language: str | None = _UNSET,
    note: str | None = _UNSET,
    accessed_date: str | None = _UNSET,
) -> WorkDTO:
    """只更新显式传入的字段（用 `_UNSET` 哨兵区分"没传"和"传了 None"，和
    `caps/bibformats` 修过的那个 `or`-fallback bug 是同一类问题的提前预防）。

    `title` 或 `year` 变了就重算 `title_year_key`；**不会**自动重跑疑似
    重复检查——那是一次库范围的扫描，默认在每次编辑时都触发代价太大、也
    太容易在用户还没保存完就弹出一堆候选，v1 把"要不要重新扫描"交给调用方
    显式调 `find_candidates_by_title_year_key`（见 README）。
    """
    row = _get_work_row(db, work_id, include_deleted=False)
    if row is None:
        raise WorkNotFound(f"文献不存在：{work_id}")

    if item_type is not _UNSET:
        if item_type not in ITEM_TYPES:
            raise ValueError(f"item_type 必须是 {sorted(ITEM_TYPES)} 之一，收到 {item_type!r}")
        row.item_type = item_type
    if title is not _UNSET:
        row.title = title
    if authors is not _UNSET:
        row.authors_json = [_person_to_dict(a) for a in authors]
        # 派生列跟着一起更新——漏了它排序就会按旧作者排，而且不会报错。
        row.first_author_sort = first_author_sort_key(list(authors))
        row.authors_text = authors_search_text(list(authors))
    if year is not _UNSET:
        row.year = year
    if month is not _UNSET:
        row.month = month
    if day is not _UNSET:
        row.day = day
    if container_title is not _UNSET:
        row.container_title = container_title
    if container_title_full is not _UNSET:
        row.container_title_full = container_title_full
    if volume is not _UNSET:
        row.volume = volume
    if issue is not _UNSET:
        row.issue = issue
    if pages is not _UNSET:
        row.pages = pages
    if publisher is not _UNSET:
        row.publisher = publisher
    if abstract is not _UNSET:
        row.abstract = abstract
    if language is not _UNSET:
        row.language = language
    if note is not _UNSET:
        row.note = note
    if accessed_date is not _UNSET:
        row.accessed_date = accessed_date

    if title is not _UNSET or year is not _UNSET:
        row.title_year_key = _compute_title_year_key_or_none(row.title, row.year)

    db.flush()
    return _work_dto(row)


_SORT_COLUMNS = {
    "created_at": Work.created_at,
    "updated_at": Work.updated_at,
    "year": Work.year,
    "title": Work.title,
    "container_title": Work.container_title,
    # 「按作者排序」= 按第一作者的姓（用户 2026-10-19 定的规则）。排的是派生列
    # first_author_sort，不是 authors_json——见 models.py 上那段注释。
    "author": Work.first_author_sort,
}


# ── 搜索：把 caps/searchquery 解析出来的条件翻译成 SQL ────────────────────────

#: 字段名 → 这个字段落在哪几列上。**这张表是"字段名到列"的唯一映射**：
#: `caps/searchquery` 只认名字（它不该知道有哪些列），页面只认名字，翻译在这里。
#: `journal` 落两列是因为短名和全称是两列（§29.1），用户搜哪个都该命中。
_SEARCH_FIELD_COLUMNS = {
    "title": ("title",),
    "author": ("authors_text",),
    "journal": ("container_title", "container_title_full"),
    "abstract": ("abstract",),
}

#: 不带字段限定的词在哪几列里找（它们之间是 OR）。
#: 含 `note` 是因为那是**记录自带的备注**（RIS 的 N1 之类），属于这条书目记录
#: 的文本；用户自己写的笔记在 `domain/notes` 的另一张表上，这一层看不见——
#: 那个要跨 domain 做 OR，是单独一轮的事（见 features/library_browse 的说明）。
_UNQUALIFIED_COLUMNS = (
    "title", "authors_text", "container_title", "container_title_full",
    "abstract", "publisher", "note",
)


def _escape_like(text: str) -> str:
    """用户打的 `%` 和 `_` 是字面量，不是通配符。

    不转义的话搜一个 `%` 会匹配全库，而用户只是想找标题里带百分号的那篇。
    """
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _term_condition(term: Term):
    """一条搜索条件 → 一个 SQL 条件。

    `phrase`（`"..."`）和普通词在这一层**都是包含匹配**，区别只发生在解析那一步：
    短语不被空格拆开，所以 `"spatial omics"` 要求两个词连在一起，而
    `spatial omics` 是两条各自独立的条件。

    每一列都套 `coalesce(col, "")`：空列上 `NOT (col LIKE ...)` 的结果是 NULL，
    会把那一行从**排除**条件里悄悄漏掉（SQL 三值逻辑）——用户写 `-review` 时
    一篇没有标题的文献不该因为"标题是 NULL"就被滤掉。
    """
    if term.field == "year":
        text = term.text.strip()
        if text.isdigit():
            return Work.year == int(text)
        # 不是数字就按文本匹配（`year:202` 这种打到一半的前缀）。
        return func.cast(func.coalesce(Work.year, 0), String).like(f"%{_escape_like(text)}%")

    # **严格查表，不给未知字段兜底。** 兜底过一次：`caps.searchquery.FIELDS` 里
    # 有个 `note`，这里没有对应映射，于是 `note:xxx` 静默退化成"全字段搜"——
    # 用户以为在搜笔记，拿到的是一堆标题命中。现在 FIELDS 和这张表必须对齐，
    # 对不齐就炸（`test_every_searchable_field_has_a_column_mapping` 钉着）。
    names = _UNQUALIFIED_COLUMNS if term.field is None else _SEARCH_FIELD_COLUMNS[term.field]
    pattern = f"%{_escape_like(term.text)}%"
    conditions = [
        func.coalesce(getattr(Work, name), "").ilike(pattern, escape="\\") for name in names
    ]
    if term.field is None:
        # PMID/DOI 不是 Work 上的列，存在 work_identifiers 这张附属表里
        # （domain/works/models.py 的 WorkIdentifier）。不带字段限定的搜索框
        # 粘一个 PMID 进去是常见操作，用户不会去打 `pmid:`——漏了这条件之前
        # 会直接 0 条结果，看起来像"搜索坏了"。
        conditions.append(
            exists(
                select(WorkIdentifier.id).where(
                    WorkIdentifier.work_id == Work.id,
                    or_(
                        WorkIdentifier.value.ilike(pattern, escape="\\"),
                        WorkIdentifier.value_norm.ilike(pattern, escape="\\"),
                    ),
                )
            )
        )
    return or_(*conditions)


def _apply_search(stmt, search: SearchQuery | None):
    """把整条查询挂到 stmt 上。条件之间是 AND，排除项取反。

    **没有 OR、没有括号**——那是 `caps/searchquery` 那一层的产品决定，这里只是
    忠实翻译（见它的模块注释）。
    """
    if search is None or search.is_empty:
        return stmt
    for term in search.terms:
        condition = _term_condition(term)
        stmt = stmt.where(~condition if term.negated else condition)
    return stmt


def _filtered_works_stmt(
    *,
    library_id: int,
    include_deleted: bool,
    deleted_only: bool = False,
    work_ids: Sequence[int] | None,
    search: SearchQuery | None = None,
    item_type: str | None = None,
):
    stmt = select(Work).where(Work.library_id == library_id)
    if deleted_only:
        # 回收站视图：只看已删的，和 include_deleted（"也看已删的"）是两件不同
        # 的事,互不兼容时 deleted_only 优先——传了它说明调用方明确要回收站,
        # 不该再被 include_deleted 的默认值悄悄影响。
        stmt = stmt.where(Work.deleted_at.is_not(None))
    elif not include_deleted:
        stmt = stmt.where(Work.deleted_at.is_(None))
    if work_ids is not None:
        stmt = stmt.where(Work.id.in_(work_ids))
    # 空查询当"不过滤"——前端一个空搜索框不该变成"标题为空"这种荒谬条件。
    stmt = _apply_search(stmt, search)
    if item_type:
        # 精确相等，不是包含匹配——`item_type` 是个枚举列（`caps.bibformats.ITEM_TYPES`），
        # 用 ILIKE 会让 "article" 把 "journal-article" 也捞进来。空字符串/None 当
        # "不过滤"，和 `title_query` 一致（页面上"全部类型"就是不带这个参数）。
        stmt = stmt.where(Work.item_type == item_type)
    return stmt


def list_works(
    db: Session,
    *,
    library_id: int,
    include_deleted: bool = False,
    deleted_only: bool = False,
    work_ids: Sequence[int] | None = None,
    search: SearchQuery | None = None,
    item_type: str | None = None,
    sort_by: str = "updated_at",
    sort_dir: str = "desc",
    limit: int | None = None,
    offset: int | None = None,
) -> list[WorkDTO]:
    """默认按 `updated_at desc` 排序（见页面梳理⑨「排序控制」）。`sort_by`/
    `sort_dir` 是本模块能安全执行的最小参数化——真正面向用户的排序键白名单
    （年份/标题/第一作者……这几个名字要不要就叫这样）是 `features/library_browse`
    的职责，不在本模块；本模块只保证"不认识的 `sort_by` 直接拒绝"，不负责
    替上层设计产品词汇。

    `deleted_only`——回收站视图用：只要已删的，和 `include_deleted`（"也看
    已删的"，即不筛掉）是两件不同的事；两者都传时 `deleted_only` 优先。
    之所以不是把 `include_deleted` 改成三态枚举，是因为那会改掉一个已有
    两个调用点的函数签名；加一个新的、默认 `False` 的参数不影响任何既有
    调用。

    `work_ids`——传了就在 `library_id`/`include_deleted` 之外再加一条
    `Work.id IN (...)` 过滤：这是 `features/library_browse` 把"按标签/文件夹
    筛选"编译成一个单次查询用的口子（先从 `domain.tags`/`domain.folders` 拿到
    一组裸 `work_id`，再传进来），不是本模块认识标签或文件夹。传空列表
    `[]`（不是 `None`）会查出一个空结果——这是"筛选条件交出一个空候选集"
    的正常情形，不是错误。

    `search`——`caps.searchquery.parse_query()` 解析出来的结构化查询（自由词 /
    精确短语 / 排除项 / 字段限定）。`None` 或空查询当不过滤。字段名到列的映射
    在 `_SEARCH_FIELD_COLUMNS` / `_UNQUALIFIED_COLUMNS`，**那是本模块的职责**：
    `caps/searchquery` 只认名字，不认识有哪些列。

    它取代了原来的 `title_query`（只匹配标题的那个参数）——两个参数做几乎同一
    件事必然漂。

    `item_type`——按条目类型精确筛（`article` / `book` / …）。和 `title_query`
    一样是本模块自己认识的真实列过滤。文献库页面的分面面板里 TYPE 那一组点下去
    就走这里（见 `features/library_browse.list_library_page` 的 `item_type`）。


    Raises:
        ValueError: `sort_by` 不在已知列里，或 `sort_dir` 不是 asc/desc。
    """
    column = _SORT_COLUMNS.get(sort_by)
    if column is None:
        raise ValueError(f"不认识的 sort_by：{sort_by!r}")
    if sort_dir not in ("asc", "desc"):
        raise ValueError(f"sort_dir 必须是 asc 或 desc：{sort_dir!r}")

    stmt = _filtered_works_stmt(
        library_id=library_id,
        include_deleted=include_deleted,
        deleted_only=deleted_only,
        work_ids=work_ids,
        search=search,
        item_type=item_type,
    )
    # 次序永远带上 id：主排序列几乎都不唯一（同一年、同一期刊、同一个姓的
    # 一堆文献），只按它排的话两次查询的相对顺序由数据库自己决定，**分页会
    # 漏记录也会重复记录**（同一条可能既在第 1 页又在第 2 页）。这是加作者
    # 排序之前就有的毛病，只是姓氏比年份更容易撞，顺手一起钉住。
    primary = column.desc() if sort_dir == "desc" else column.asc()
    stmt = stmt.order_by(primary, Work.id.asc())
    if offset is not None:
        stmt = stmt.offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    return [_work_dto(row) for row in db.scalars(stmt)]


def list_work_ids(
    db: Session,
    *,
    library_id: int,
    include_deleted: bool = False,
    deleted_only: bool = False,
    work_ids: Sequence[int] | None = None,
    search: SearchQuery | None = None,
    item_type: str | None = None,
) -> list[int]:
    """只返回裸 `id`，不组装 `WorkDTO`——同 `domain.folders.list_work_ids_in_folder`
    / `domain.tags.list_work_ids_for_tag` 的命名和用意：`features/library_browse`
    的 `resolve_selection()`（"全选所有筛选结果"展开成显式 id 列表,见「两处
    已定」第 2 条）只要 id,不需要为此把整条文献记录都搬进内存。不排序——
    调用方只拿它去做集合运算（交集/传给别的函数当过滤条件),顺序没有意义。
    """
    stmt = _filtered_works_stmt(
        library_id=library_id,
        include_deleted=include_deleted,
        deleted_only=deleted_only,
        work_ids=work_ids,
        search=search,
        item_type=item_type,
    )
    return list(db.scalars(stmt.with_only_columns(Work.id)))


def count_works(
    db: Session,
    *,
    library_id: int,
    include_deleted: bool = False,
    deleted_only: bool = False,
    work_ids: Sequence[int] | None = None,
    search: SearchQuery | None = None,
    item_type: str | None = None,
) -> int:
    """配 `list_works` 同一套过滤条件的计数,给分页算总页数/"筛选总数"用,
    不需要先把一整页数据取出来再 `len()`。"""
    stmt = _filtered_works_stmt(
        library_id=library_id,
        include_deleted=include_deleted,
        deleted_only=deleted_only,
        work_ids=work_ids,
        search=search,
        item_type=item_type,
    )
    return db.scalar(select(func.count()).select_from(stmt.subquery())) or 0


def count_works_by_item_type(
    db: Session,
    *,
    library_id: int,
    include_deleted: bool = False,
    deleted_only: bool = False,
    work_ids: Sequence[int] | None = None,
    search: SearchQuery | None = None,
) -> dict[str, int]:
    """配 `list_works` 同一套过滤条件，按 `item_type` 分组计数——库页面筛选
    分面的 TYPE 大类用，不用先把整批 `WorkDTO` 搬进内存再数一遍。"""
    stmt = _filtered_works_stmt(
        library_id=library_id,
        include_deleted=include_deleted,
        deleted_only=deleted_only,
        work_ids=work_ids,
        search=search,
    )
    grouped = stmt.with_only_columns(Work.item_type, func.count()).group_by(Work.item_type)
    return dict(db.execute(grouped).all())


def duplicate_work(db: Session, work_id: int) -> WorkDTO:
    """复制一条文献的**本体字段**，返回新建的那条。

    复制的是 `works` 这一张表上的标量字段（类型/标题/作者/年月日/期刊短名与
    全称/卷期页/出版商/摘要/语言/备注/访问日期）。三件刻意不做的事：

    1. **不复制标识符**（DOI/PMID/…）。`work_identifiers` 上有
       `UNIQUE(library_id, scheme, value_norm)`——同一个库里同一个 DOI 只能
       属于一条记录，复制过去必然撞约束。而且这是对的：两条记录共享一个 DOI
       本身就是矛盾的，副本要么是另一版（该有自己的 DOI）要么是待合并的重复项
       （该在查重页里被合掉）。
    2. **不改标题**（不加"（副本）"后缀）。Paperpile 的 Make a copy 做出来就是
       一条一模一样的记录，于是它立刻出现在查重页里——那正是用户要的："我想在
       这条基础上改点什么，改完它们俩的关系由我决定"。替他改标题是替他做决定。
    3. **不碰标签/文件夹/笔记/附件**——那些是别的 domain 的表，本模块不认识。
       要不要一起复制是编排决定，由调用方（app 层）组合。

    `starred` 也不复制：收藏是"我关注这一条"，不是这条记录的属性。
    """
    row = db.get(Work, work_id)
    if row is None:
        raise WorkNotFound(f"文献不存在：{work_id}")
    return create_work(
        db,
        library_id=row.library_id,
        item_type=row.item_type,
        title=row.title,
        authors=tuple(_person_from_dict(a) for a in row.authors_json),
        year=row.year,
        month=row.month,
        day=row.day,
        container_title=row.container_title,
        container_title_full=row.container_title_full,
        volume=row.volume,
        issue=row.issue,
        pages=row.pages,
        publisher=row.publisher,
        abstract=row.abstract,
        language=row.language,
        note=row.note,
        accessed_date=row.accessed_date,
    )


#: 「元数据不完整」的标准（用户 2026-10-19 定的）：**这条记录引用不出来**。
#:
#: 四项任一成立就算不完整：没有作者 / 没有年份 / 没有标题 / 期刊论文没有期刊名。
#: 这四项是 APA、Vancouver、BibTeX 都绕不过去的，缺了就真的拼不出一条引用，
#: 而且「自动更新元数据」（Crossref/PubMed）正好能把它们补上——所以这个分面
#: 筛出来的每一条都是**可操作**的。
#:
#: ★ 刻意**不**算进来的，以及为什么（都拿库里的真实数据量过）：
#:
#: - **摘要**：book / thesis 这些类型本来就没有摘要，而且大部分导入路径都不带
#:   摘要。实测把它算进去会标出 100% 的文献——一个标出全部的分面没有任何信息量。
#: - **卷号 / 期号 / 页码**：在线优先出版和预印本本来就没有，同样实测 100%。
#: - **DOI / PMID**：书籍、预印本、会议论文常常本来就没有 DOI，标成"不完整"是
#:   冤枉它。"有没有标识符"回答的是另一个问题（"哪些没法自动更新"），不是
#:   "哪些元数据缺了"。
#:
#: 改这个标准的时候记住它有两个消费者：这个函数（筛选 + 计数）和模板里那行
#: 说明文字（告诉用户"不完整"指什么）。两处要一起改，不然用户看到的解释和
#: 实际筛出来的东西对不上。
#: 「这条记录填了多少元数据」数的是哪些字段。**只数 works 行自己的字段**，
#: 刻意不数标识符、附件、标签、文件夹、笔记——合并的时候那些都会被搬到留下
#: 的那一篇上（`features/dedupe_review.merge_works`），所以它们不管选谁都不会
#: 丢；把它们算进来，这个分数就在回答一个与这个决定无关的问题。
#:
#: 也刻意不数 `starred`：那是**用户意图**，不是元数据，没有"以谁为准"可言。
#: 不数 `title_year_key`（派生的）、不数 `item_type`（永远有值）。
METADATA_FIELDS = (
    "title", "authors", "year", "month", "day",
    "container_title", "container_title_full",
    "volume", "issue", "pages", "publisher",
    "abstract", "language", "note", "accessed_date",
)


def metadata_field_count(work: WorkDTO) -> int:
    """这条记录在 `METADATA_FIELDS` 里填了几个（空串/空元组/None 都算没填）。

    ★ 和 `list_work_ids_incomplete` 是**两个问题**，不要合并：那一个答的是
    「这条够不够用」（一个阈值判断，给侧栏那个二元分面用），一个布尔值没法
    在两条都"完整"的记录之间排序；这一个答的是「两条之间谁填得多」，而一个
    计数也答不了「这条能不能用」（15 个琐碎字段都填了但没有标题，照样不完整）。

    第一个消费方是 `exe?cmd=merge&keep=fullest`：合并会把另一篇彻底删掉，而
    **选错 keep 真正会丢的就只有 works 行自己这些字段**（别的都搬过去了），
    所以"留字段最全的那篇"是这个决定唯一有理由的默认。
    """
    filled = 0
    for name in METADATA_FIELDS:
        value = getattr(work, name)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, tuple) and not value:
            continue
        filled += 1
    return filled


INCOMPLETE_REASON = "缺作者、年份、标题，或者期刊论文缺期刊名"


def list_work_ids_incomplete(db: Session, *, library_id: int) -> set[int]:
    """这个库里元数据不完整的 work_id——标准见 `INCOMPLETE_REASON` 上面那段。

    形状和 `list_work_ids_starred` / `domain.attachments.list_work_ids_with_pdf`
    一致（整库范围、返回 set、不带别的筛选条件），这样
    `features/library_browse` 的二元分面机制能原样用它。包含已软删的：回收站
    视图下同样要能筛。

    判定全部在 SQL 里做，没有把行拉回 Python——这个分面每次渲染列表页都要算
    两个计数（不完整/完整）。`authors_json` 用的是"是不是空列表"而不是
    `json_array_length`：后者 SQLite 有、别的后端未必，而空列表在三种写入路径
    （create_work / update_work / 导入）里都是同一个 `[]`。
    """
    blank_title = func.coalesce(func.trim(Work.title), "") == ""
    no_authors = func.coalesce(Work.authors_json, "[]").in_(("[]", "", "null"))
    no_year = Work.year.is_(None)
    journal_without_name = and_(
        Work.item_type == "journal_article",
        func.coalesce(func.trim(Work.container_title), "") == "",
    )
    stmt = select(Work.id).where(
        Work.library_id == library_id,
        or_(no_authors, no_year, blank_title, journal_without_name),
    )
    return set(db.scalars(stmt))


def list_work_ids_starred(db: Session, *, library_id: int) -> set[int]:
    """这个库里被收藏的 work_id。

    形状刻意和 `domain.attachments.list_work_ids_with_pdf` /
    `domain.notes.list_work_ids_with_notes` 一致（整库范围、返回 set、不带别的
    筛选条件），这样 `features/library_browse` 的二元分面机制能原样用它——
    收藏在产品上是侧栏的一个入口，在实现上就是**第五个二元分面**，不需要再
    往 `list_works`/`count_works` 上加一个参数、也不需要给 `ListState` 加第十个
    字段。包含已软删的：回收站视图下"收藏"同样要能筛。
    """
    stmt = select(Work.id).where(Work.library_id == library_id, Work.starred.is_(True))
    return set(db.scalars(stmt))


def set_work_starred(db: Session, work_id: int, *, starred: bool) -> WorkDTO:
    """收藏/取消收藏。幂等——重复设成同一个值不报错，也不动 `updated_at`
    之外的任何东西。

    刻意**不是** toggle：toggle 的语义依赖"现在是什么状态"，而页面上那颗星是
    从一屏可能已经过期的 HTML 上点的，两次快速点击或者两个标签页同时点，
    toggle 的结果取决于到达顺序。显式传目标值则是幂等的，重复点一下不会把
    刚收藏的又取消掉。
    """
    row = db.get(Work, work_id)
    if row is None:
        raise WorkNotFound(f"文献不存在：{work_id}")
    row.starred = starred
    db.flush()
    return _work_dto(row)


def soft_delete_work(db: Session, work_id: int) -> None:
    """移入回收站。幂等——已经软删过的再调一次不报错。不动任何关联表
    （tags/folders/notes/attachments 不是本模块的知识，恢复时要原样回来）。
    """
    row = db.get(Work, work_id)
    if row is None:
        raise WorkNotFound(f"文献不存在：{work_id}")
    if row.deleted_at is None:
        row.deleted_at = _utcnow()
        db.flush()


def restore_work(db: Session, work_id: int) -> WorkDTO:
    """从回收站恢复。不需要重新处理标识符唯一性——一条记录被软删期间，它的
    `work_identifiers` 行并不会被删除或释放（`add_identifier` 命中已删记录
    的标识符时会报 `IdentifierBelongsToDeletedWork` 而不是让别的记录抢占），
    所以恢复时这些标识符仍然唯一地属于它，不存在撞车。见 README。
    """
    row = db.get(Work, work_id)
    if row is None:
        raise WorkNotFound(f"文献不存在：{work_id}")
    row.deleted_at = None
    db.flush()
    return _work_dto(row)


def purge_work(db: Session, work_id: int) -> None:
    """彻底删除。只清本模块自己的四张附属表（identifiers/relations 双向/
    provenance/duplicate_candidates 双向）+ works 行本身。**不**级联
    tags/folders/notes/attachments——那些是别的 domain 的表，本模块没有
    权限也没有知识去动它们；跨 domain 的级联顺序由
    `features/organizing`（"两处已定"里"彻底删除"那条）编排，它会依次调
    各个 domain 自己的 purge 函数。
    """
    for row in db.scalars(select(WorkIdentifier).where(WorkIdentifier.work_id == work_id)):
        db.delete(row)
    for row in db.scalars(
        select(WorkRelation).where(
            (WorkRelation.from_work_id == work_id) | (WorkRelation.to_work_id == work_id)
        )
    ):
        db.delete(row)
    for row in db.scalars(select(WorkProvenance).where(WorkProvenance.work_id == work_id)):
        db.delete(row)
    for row in db.scalars(
        select(DuplicateCandidate).where(
            (DuplicateCandidate.work_id == work_id) | (DuplicateCandidate.candidate_work_id == work_id)
        )
    ):
        db.delete(row)

    work_row = db.get(Work, work_id)
    if work_row is not None:
        db.delete(work_row)
    db.flush()


# ── 标识符 ─────────────────────────────────────────────────────────────────


def add_identifier(db: Session, *, library_id: int, work_id: int, scheme: str, value: str) -> IdentifierDTO:
    """挂一个标识符（doi/pmid/isbn/issn/url 等，scheme 不在本模块做白名单
    校验——新标识符类型不需要改这里，见 README）。

    同一个 `(library_id, scheme, value_norm)` 已经被**另一条**记录占用时：
    那条记录没被软删 → `IdentifierConflict`；被软删了 → 报
    `IdentifierBelongsToDeletedWork`。已经挂在**同一条**记录上则直接
    幂等返回已有行，不重复插入、不报错。
    """
    value_norm = _normalize_identifier_value(scheme, value)
    existing = db.scalar(
        select(WorkIdentifier).where(
            WorkIdentifier.library_id == library_id,
            WorkIdentifier.scheme == scheme,
            WorkIdentifier.value_norm == value_norm,
        )
    )
    if existing is not None:
        if existing.work_id == work_id:
            return _identifier_dto(existing)
        other_work = db.get(Work, existing.work_id)
        if other_work is not None and other_work.deleted_at is not None:
            raise IdentifierBelongsToDeletedWork(
                f"标识符 {scheme}:{value} 属于已被软删的文献 {existing.work_id}",
                deleted_work_id=existing.work_id,
            )
        raise IdentifierConflict(
            f"标识符 {scheme}:{value} 已经属于文献 {existing.work_id}",
            existing_work_id=existing.work_id,
        )

    row = WorkIdentifier(
        library_id=library_id, work_id=work_id, scheme=scheme, value=value, value_norm=value_norm
    )
    db.add(row)
    db.flush()
    return _identifier_dto(row)


def find_by_identifier(
    db: Session, *, library_id: int, scheme: str, value: str, include_deleted: bool = False
) -> WorkDTO | None:
    value_norm = _normalize_identifier_value(scheme, value)
    identifier = db.scalar(
        select(WorkIdentifier).where(
            WorkIdentifier.library_id == library_id,
            WorkIdentifier.scheme == scheme,
            WorkIdentifier.value_norm == value_norm,
        )
    )
    if identifier is None:
        return None
    row = _get_work_row(db, identifier.work_id, include_deleted=include_deleted)
    return _work_dto(row) if row is not None else None


def list_identifiers(db: Session, work_id: int) -> list[IdentifierDTO]:
    rows = db.scalars(
        select(WorkIdentifier).where(WorkIdentifier.work_id == work_id).order_by(WorkIdentifier.created_at)
    )
    return [_identifier_dto(row) for row in rows]


def remove_identifier(db: Session, identifier_id: int) -> None:
    row = db.get(WorkIdentifier, identifier_id)
    if row is None:
        raise IdentifierNotFound(f"标识符不存在：{identifier_id}")
    db.delete(row)
    db.flush()


# ── 去重指纹 ───────────────────────────────────────────────────────────────


def find_candidates_by_title_year_key(
    db: Session,
    *,
    library_id: int,
    title_year_key: str,
    exclude_work_id: int | None = None,
    include_deleted: bool = False,
) -> list[WorkDTO]:
    """同一个库里 `title_year_key` 相同的其它记录——疑似重复的候选池。

    这是**粗筛**，不是判定：命中只说明"标题+年份规范化后一样"，调用方
    （`features/importing` / `dedupe_review`）decides 要不要落一条
    `duplicate_candidate` 给人工确认，本函数不自动创建候选、不自动合并。
    """
    stmt = select(Work).where(Work.library_id == library_id, Work.title_year_key == title_year_key)
    if exclude_work_id is not None:
        stmt = stmt.where(Work.id != exclude_work_id)
    if not include_deleted:
        stmt = stmt.where(Work.deleted_at.is_(None))
    return [_work_dto(row) for row in db.scalars(stmt)]


def record_duplicate_candidate(
    db: Session, *, library_id: int, work_id: int, candidate_work_id: int, reason: str
) -> DuplicateCandidateDTO:
    """落一条疑似重复候选，等人工在 `dedupe_review` 里确认或驳回。

    同一对 `(work_id, candidate_work_id)` 已经记过（不管什么状态）就幂等
    返回那一行，不重复插入——否则每次重新导入同一批文献都会堆出新的一行。
    """
    existing = db.scalar(
        select(DuplicateCandidate).where(
            DuplicateCandidate.work_id == work_id,
            DuplicateCandidate.candidate_work_id == candidate_work_id,
        )
    )
    if existing is not None:
        return _duplicate_candidate_dto(existing)

    row = DuplicateCandidate(
        library_id=library_id, work_id=work_id, candidate_work_id=candidate_work_id, reason=reason
    )
    db.add(row)
    db.flush()
    return _duplicate_candidate_dto(row)


def list_duplicate_candidates(
    db: Session, *, library_id: int, status: str | None = None
) -> list[DuplicateCandidateDTO]:
    stmt = select(DuplicateCandidate).where(DuplicateCandidate.library_id == library_id)
    if status is not None:
        stmt = stmt.where(DuplicateCandidate.status == status)
    stmt = stmt.order_by(DuplicateCandidate.created_at)
    return [_duplicate_candidate_dto(row) for row in db.scalars(stmt)]


def resolve_duplicate_candidate(db: Session, candidate_id: int, *, status: str) -> DuplicateCandidateDTO:
    if status not in ("confirmed", "dismissed"):
        raise ValueError(f'status 必须是 "confirmed" 或 "dismissed"，收到 {status!r}')
    row = db.get(DuplicateCandidate, candidate_id)
    if row is None:
        raise DuplicateCandidateNotFound(f"候选不存在：{candidate_id}")

    row.status = status
    row.resolved_at = _utcnow()
    db.flush()
    return _duplicate_candidate_dto(row)


# ── 文献间关系 ─────────────────────────────────────────────────────────────


def add_relation(
    db: Session, *, library_id: int, from_work_id: int, to_work_id: int, relation_type: str
) -> RelationDTO:
    """两条文献之间的一条有向边。`relation_type` 的词表本模块不做限定（比如
    "preprint_of" / "confirmed_not_duplicate"）——具体用什么词是调用方
    （`dedupe_review` 等）的业务知识，v1 不在这里预先穷举。
    """
    if from_work_id == to_work_id:
        raise ValueError("from_work_id 和 to_work_id 不能是同一条记录")

    existing = db.scalar(
        select(WorkRelation).where(
            WorkRelation.from_work_id == from_work_id,
            WorkRelation.to_work_id == to_work_id,
            WorkRelation.relation_type == relation_type,
        )
    )
    if existing is not None:
        return _relation_dto(existing)

    row = WorkRelation(
        library_id=library_id, from_work_id=from_work_id, to_work_id=to_work_id, relation_type=relation_type
    )
    db.add(row)
    db.flush()
    return _relation_dto(row)


def list_relations(db: Session, work_id: int) -> list[RelationDTO]:
    """一条记录参与的所有关系，不管它是边的起点还是终点。"""
    rows = db.scalars(
        select(WorkRelation)
        .where((WorkRelation.from_work_id == work_id) | (WorkRelation.to_work_id == work_id))
        .order_by(WorkRelation.created_at)
    )
    return [_relation_dto(row) for row in rows]


def remove_relation(db: Session, relation_id: int) -> None:
    row = db.get(WorkRelation, relation_id)
    if row is None:
        raise RelationNotFound(f"关系不存在：{relation_id}")
    db.delete(row)
    db.flush()


# ── 来源溯源 ───────────────────────────────────────────────────────────────


def record_provenance(
    db: Session, *, work_id: int, source: str, source_id: str | None = None, payload: dict | None = None
) -> ProvenanceDTO:
    """记一条"这条数据是从哪来的"日志行。只追加，不更新、不去重——同一个
    来源多次回抓（比如 `metadata_lookup` 定期刷新）就是多条独立的历史记录，
    这正是溯源表存在的意义（想知道"上次是什么时候、从哪抓的"）。
    """
    row = WorkProvenance(work_id=work_id, source=source, source_id=source_id, payload_json=payload)
    db.add(row)
    db.flush()
    return _provenance_dto(row)


def list_provenance(db: Session, work_id: int) -> list[ProvenanceDTO]:
    rows = db.scalars(
        select(WorkProvenance)
        .where(WorkProvenance.work_id == work_id)
        .order_by(WorkProvenance.fetched_at.desc())
    )
    return [_provenance_dto(row) for row in rows]
