"""features/importing 的业务逻辑：把一段 RIS/BibTeX/CSL-JSON 文本导入到某个文库。

组合 `caps/bibformats`（解析）+ `domain/works`（标识符命中合并 / title_year_key
疑似重复 / 建新条目）+ `domain/libraries`（访问校验）+ `domain/jobs`（长流程批量，
每条记录一个子 job，失败隔离——见计划「两处已定」第 2 条的子 job 粒度规则）。

本模块不开表。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from caps.bibformats import BibFormatsError, Record, first_author_sort_key, keywords_of, parse
from domain.jobs import JobDTO, create_job, transition, update_counts
from domain.libraries import resolve_scope
from domain.tags import (
    add_tag_to_work,
    canonical_tag_key,
    canonical_tag_key_aliases,
    create_tag,
    list_tags,
)
from domain.works import (
    add_identifier,
    compute_title_year_key,
    create_work,
    find_by_identifier,
    find_candidates_by_title_year_key,
    record_duplicate_candidate,
    update_work,
)
from infra.errors import AppError

JOB_KIND = "import"
JOB_KIND_ITEM = "import_item"

# importing 是同步瞬时的单条操作（解析+落库都在一次函数调用里完成，没有
# "等待外部资源"的中间态），所以子 job 的转移表只有 queued 直接到终态两条
# 边，不需要一个单独的 running 态——这和 E5 fulltext 的多步状态机不是一回事。
_PARENT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
_CHILD_TRANSITIONS = {"queued": {"succeeded", "failed"}}

# 按识别力由强到弱的顺序尝试标识符命中合并；url 故意不在这个列表里——同一篇
# 文章常有多个不同的 url（出版商页/机构代理/预印本镜像），拿 url 做身份判定
# 风险太高，见 README「为什么不用 url 做合并依据」。
#: 哪些标识符能回答「这是不是同一篇」，也就是**哪些值能进 `work_identifiers`**。
#: 只有 doi 和 pmid。
#:
#: ★ 2026-10-28 把 `issn`/`isbn` 从这里删掉了。这是个真 bug，而且比看上去深
#: 一层：`work_identifiers` 上有 `UniqueConstraint(library_id, scheme,
#: value_norm)`——**这张表的含义就是"这个值在这个库里唯一指向一条 work"**。
#: ISSN 标识的是期刊、ISBN 标识的是一本书，同刊的两篇文章、同书的两个章节
#: 共用同一个值，所以它们永远满足不了这个前提。
#:
#: 原来把 issn 放进这个列表，恰恰是在**掩盖**那个约束冲突：第二篇先在匹配
#: 那一步命中第一篇、走了合并分支，于是根本不会去插那行重复的 issn。代价是
#: 两篇不同的文章并成了一条，而且没有任何一步会报错。
#:
#: 实证（lib 33，12 个真实 PMID）：三篇 Ageing Research Reviews 的文章并成
#: 一条 work，那条 work 身上挂着三个 DOI、三个 PMID，标题是第一篇的。
#:
#: bibtex 解析器一直在读 `issn`（`parsers/bibtex.py`），所以这个 bug 对 .bib
#: 导入早就是活的；PubMed 侧此前走 esummary（从不设 issn）才没踩到，这一轮
#: 换 efetch（带 ISSN）把它踩了出来。
#:
#: 代价：ISSN/ISBN 从此不落库。这不是真的丢数据——`works` 表本来就没有 issn
#: 列，所以此前它只是（不一致地）躺在 work_identifiers 里：同一个期刊只有
#: **第一篇**留下了那行，后面的都被合并吞掉了。真要存期刊 ISSN，该给
#: `works` 加一列（那是"这本期刊是哪本"的答案，不是"这是哪一篇"），另一轮。
IDENTIFIER_SCHEMES_FOR_MATCHING = ("doi", "pmid")

# 合并时只填充 existing 里还没有值的字段——「标识符命中自动合并（不覆盖已有
# 字段）」是计划里明确定的规则，这个元组就是"已有字段"检查会过一遍的字段集合。
_MERGE_FIELDS = (
    "title",
    "authors",
    "year",
    "month",
    "day",
    "container_title",
    "volume",
    "issue",
    "pages",
    "publisher",
    "abstract",
    "language",
    "note",
)

OUTCOME_STATUSES = frozenset({"created", "merged", "flagged_duplicate", "failed"})


class ImportParseFailed(AppError):
    """整段输入文本解析失败——这不是某一条记录的问题，是格式名或整份文本本身
    不对，所以在建任何 job 之前就报错：建了 job 却不知道总共有多少条、没法
    报进度，不如直接拒绝。"""

    status_code = 422
    code = "import_parse_failed"


@dataclass(frozen=True)
class ImportItemOutcome:
    work_id: int | None
    status: str
    reason: str | None = None
    duplicate_candidate_ids: tuple[int, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ImportResult:
    job: JobDTO
    outcomes: tuple[ImportItemOutcome, ...]
    #: 这一批解析出来的记录，和 `outcomes` **按下标一一对应**（
    #: 下面 `import_records` 里每读一条 record 就 append 恰好一个 outcome，所以
    #: 这个对应关系是构造出来的，不是碰巧成立的）。
    #:
    #: zip 导入（bib + 附件）靠它拿每条记录的 `extra[「file」]`——Zotero 把附件
    #: 在包里的相对路径写在那个字段里——再把对应的字节挂到 `outcomes[i].work_id`
    #: 上。不让调用方拿着同一段文本再 parse 一遍：那是白跑一次解析，而且
    #: 「第 i 条记录对应第 i 个结果」这件事**写在返回值里**比靠两边心照不宣
    #: 可靠得多。
    #:
    #: 故意不给默认值：全仓库只有一处构造 `ImportResult`，给了默认值反而让
    #: 以后新增的构造点能悄悄漏掉它，拿到一个空 tuple 当真话用。
    records: tuple[Record, ...]


def _is_empty(value) -> bool:
    return value is None or value == ()


def _fill_missing_fields(db, *, existing, record: Record):
    """只把 `existing` 里还是空的字段，从 `record` 对应字段补上；`existing`
    已经有值的字段一律不碰——这就是"合并不覆盖已有字段"。"""
    updates = {}
    for name in _MERGE_FIELDS:
        current = getattr(existing, name)
        incoming = getattr(record, name)
        if _is_empty(current) and not _is_empty(incoming):
            updates[name] = incoming
    if not updates:
        return existing
    return update_work(db, existing.id, **updates)


def _attach_identifiers(db, *, library_id: int, work_id: int, record: Record) -> None:
    """把 `record` 身上带的每一种标识符都挂到 `work_id` 上——包括触发合并的
    那一种（`add_identifier` 对同一条记录是幂等的，重复挂不会报错）。这样一次
    导入就能把一条记录身上所有已知的标识符都沉淀到画布上的同一个 work，方便
    以后别的格式/来源用任何一种标识符都能命中它。"""
    for scheme in IDENTIFIER_SCHEMES_FOR_MATCHING:
        value = getattr(record, scheme)
        if value:
            add_identifier(db, library_id=library_id, work_id=work_id, scheme=scheme, value=value)


def _import_one(db, *, library_id: int, record: Record) -> ImportItemOutcome:
    for scheme in IDENTIFIER_SCHEMES_FOR_MATCHING:
        value = getattr(record, scheme)
        if not value:
            continue
        existing = find_by_identifier(db, library_id=library_id, scheme=scheme, value=value)
        if existing is not None:
            merged = _fill_missing_fields(db, existing=existing, record=record)
            # 标识符命中合并时也要把 record 身上其它标识符补全到这同一条
            # work 上——可能出现"这条记录的 pmid 和已有 work 冲突"（两条已有
            # work 各占了一个不同的标识符），这种真实冲突交给外层当作这一条
            # 失败处理，不在这里吞掉。
            _attach_identifiers(db, library_id=library_id, work_id=merged.id, record=record)
            return ImportItemOutcome(work_id=merged.id, status="merged")

    work = create_work(
        db,
        library_id=library_id,
        item_type=record.item_type,
        title=record.title,
        authors=record.authors,
        year=record.year,
        month=record.month,
        day=record.day,
        container_title=record.container_title,
        container_title_full=record.container_title_full,
        volume=record.volume,
        issue=record.issue,
        pages=record.pages,
        publisher=record.publisher,
        abstract=record.abstract,
        language=record.language,
        note=record.note,
        accessed_date=record.accessed_date,
    )
    _attach_identifiers(db, library_id=library_id, work_id=work.id, record=record)

    if work.title_year_key is not None:
        candidates = find_candidates_by_title_year_key(
            db, library_id=library_id, title_year_key=work.title_year_key, exclude_work_id=work.id
        )
        if candidates:
            dup_ids = tuple(
                record_duplicate_candidate(
                    db,
                    library_id=library_id,
                    work_id=work.id,
                    candidate_work_id=candidate.id,
                    reason="title_year_key_match",
                ).id
                for candidate in candidates
            )
            return ImportItemOutcome(
                work_id=work.id, status="flagged_duplicate", duplicate_candidate_ids=dup_ids
            )

    return ImportItemOutcome(work_id=work.id, status="created")


def _tag_index(db, *, library_id: int) -> dict[str, object]:
    """库里现有的标签，按「算不算同一个写法」的键索引（`canonical_tag_key_aliases`，
    含单复数变体）。

    ★ `include_disabled=True` 是**故意**的，而且它承重：用户说过"别用
    CRISPR"，那导入就不该换个写法（`crispr`）把它新建回来。不看停用的那些，
    对齐这一步就看不见 `CRISPR`，于是正好新建一个**启用的**重复写法——
    停用那条设置就这么被绕过去了。
    和 `features/ai_enrichment._align_tags` 同一条规矩，判据也是同一个
    函数（2026-10-26 搬到 `domain/tags` 就是为了这个，2026-12-03 两边一起
    从只认大小写/连字符扩到也认单复数）。

    **一批只读一次**：N 条记录各读一遍标签池是 N 次全表扫，而这一批里新建的
    标签由 `_apply_keywords` 顺手写回这个 dict，所以后面的记录看得见。

    每个已有标签按它的全部 alias 存进去（`setdefault`：两个标签的 alias
    真撞上时谁先处理谁占，不影响各自的精确键），而不是只存它自己那一个键——
    查表时仍然只用候选名字自己的 `canonical_tag_key`，就能两个方向都对齐上。
    """
    index: dict[str, object] = {}
    for tag in list_tags(db, library_id=library_id, include_disabled=True):
        for alias in canonical_tag_key_aliases(tag.name):
            index.setdefault(alias, tag)
    return index


def _apply_keywords(db, *, library_id: int, work_id: int, record: Record, index: dict) -> tuple[int, int]:
    """把这条记录的关键词（Zotero 的 `keywords=` / RIS 的 `KW`）变成标签打上。

    返回 `(打上几个, 跳过几个)`。「打上」数的是**声明**——`add_tag_to_work`
    是幂等的，所以一个这篇文献本来就有的标签也算一次。要数"新增了几个"就得
    每篇先读一遍已有标签，一批几十条就是几十次查询，不值。

    `origin` 用默认的 `"manual"`：这些关键词是人在 Zotero 里自己敲的，不是
    AI 产出的建议。记成 `"ai"` 会让"撤掉 AI 加的标签"那个批量操作把用户自己
    的关键词顺手删掉，而那是不可撤销的。

    ★ 失败一律**不往上抛**：文献本身已经进库了，为了一个打不上的标签把它记成
    `failed` 是在撒谎，而用户看到的是"这条导入失败"然后去重导一遍。
    """
    applied = skipped = 0
    for raw_name in keywords_of(record):
        key = canonical_tag_key(raw_name)
        name = raw_name
        existing = index.get(key)
        if existing is not None:
            # 对齐到库里已经在用的那个写法：`CRISPR` 已经在用，Zotero 里写的
            # 是 `crispr` 就还打 `CRISPR`，不新建一个只差大小写的。
            #
            # ★ 这里**不**自己判"这个标签停用了吗"。停用的打不上这句话由
            # `domain/tags.add_tag_to_work` 说（它抛 `TagDisabled`），下面那个
            # except 接住就记一次 skipped，结果和自己先判一遍一模一样——
            # 2026-10-26 加了个显式分支，变异测试发现它删掉后 16 条测试全绿，
            # 就是说它一行都不承重，只是把同一个判据抄了第二遍。
            # （`features/ai_enrichment` 那边**要**自己先判：它得避免连"提议"
            # 都不提，而且要在调用之前就把名字整个丢掉。这里没这个需求。）
            name = existing.name
        try:
            tag = create_tag(db, library_id=library_id, name=name)
            add_tag_to_work(db, library_id=library_id, work_id=work_id, tag_id=tag.id)
        except (AppError, ValueError):
            skipped += 1
            continue
        for alias in canonical_tag_key_aliases(tag.name):
            index.setdefault(alias, tag)
        applied += 1
    return applied, skipped


# ── 大批量导入（app/shell/library_import）用的：只算不写的预览 + 一次一条 ──────────

def _find_trashed(db, *, library_id: int, record: Record):
    """命中的是回收站里的那篇。标识符在库里唯一，再建一篇会撞约束。"""
    for scheme in IDENTIFIER_SCHEMES_FOR_MATCHING:
        if value := getattr(record, scheme):
            found = find_by_identifier(
                db, library_id=library_id, scheme=scheme, value=value, include_deleted=True)
            if found is not None and found.deleted_at is not None:
                return found
    return None


def _title_year_key(record: Record) -> str | None:
    return compute_title_year_key(record.title, record.year) if record.title and record.title.strip() else None


def _same_publication(existing, record: Record) -> bool:
    """没有 DOI/PMID 的记录，是不是库里已有的这一篇。

    只在重复导入同一份文件（或中断后重跑）时该成立，所以要求很严：标题年份、第一作者都一样，
    刊名卷期页只要两边都有就必须相等——「Editorial 2020」这种同名文章不能并到一起。
    """
    if first_author_sort_key(existing.authors) != first_author_sort_key(record.authors):
        return False
    if existing.item_type != record.item_type:
        return False
    pairs = ((getattr(existing, f), getattr(record, f)) for f in ("container_title", "volume", "issue", "pages"))
    return all(_is_empty(a) or _is_empty(b) or a == b for a, b in pairs)


def _find_same(db, *, library_id: int, record: Record):
    key = _title_year_key(record)
    if key is None or record.doi or record.pmid:
        return None
    for candidate in find_candidates_by_title_year_key(db, library_id=library_id, title_year_key=key):
        if _same_publication(candidate, record):
            return candidate
    return None


def preview_records(db, *, library_id: int, records: Sequence[Record]) -> list[str]:
    """每条记录导进来会怎样：`created` / `merged` / `flagged_duplicate` / `trashed`。一行都不写。

    同一份文件里前面的记录也算数（第二条同 DOI 的会并进第一条）。
    """
    seen_ids: set[tuple[str, str]] = set()
    seen_keys: dict[str, list[Record]] = {}
    out = []
    for record in records:
        ids = {(s, str(v).strip().casefold()) for s in IDENTIFIER_SCHEMES_FOR_MATCHING if (v := getattr(record, s))}
        key = _title_year_key(record)
        if ids & seen_ids or any(
            find_by_identifier(db, library_id=library_id, scheme=s, value=v) is not None for s, v in ids
        ):
            status = "merged"
        elif _find_trashed(db, library_id=library_id, record=record) is not None:
            status = "trashed"
        elif _find_same(db, library_id=library_id, record=record) is not None or (
            not ids and any(_same_publication(r, record) for r in seen_keys.get(key or "", ()))
        ):
            status = "merged"
        elif key is not None and (
            key in seen_keys or find_candidates_by_title_year_key(db, library_id=library_id, title_year_key=key)
        ):
            status = "flagged_duplicate"
        else:
            status = "created"
        seen_ids |= ids
        if key is not None:
            seen_keys.setdefault(key, []).append(record)
        out.append(status)
    return out


class RecordImporter:
    """一次导一条，**不 commit、不建 job**：提交和进度归调用方（一篇一提交，不长时间占写锁）。

    和 `import_parsed_records` 用同一套合并、查重、打标签的规则，只多两件事：没有标识符但明显是
    同一篇的也合并（重跑不会多出一份），命中回收站里的不再建。
    """

    def __init__(self, db, *, library_id: int, apply_keywords: bool = True) -> None:
        self._db, self._library_id = db, library_id
        self._apply_keywords = apply_keywords
        self._tags = _tag_index(db, library_id=library_id) if apply_keywords else {}

    def reset_tags(self) -> None:
        """回滚之后调：索引里可能记着刚被回滚掉的标签。"""
        if self._apply_keywords:
            self._tags = _tag_index(self._db, library_id=self._library_id)

    def run(self, record: Record) -> ImportItemOutcome:
        db, library_id = self._db, self._library_id
        if _find_trashed(db, library_id=library_id, record=record) is not None:
            return ImportItemOutcome(work_id=None, status="trashed", reason="这篇在回收站里，先恢复它再导入")
        same = _find_same(db, library_id=library_id, record=record)
        if same is not None:
            merged = _fill_missing_fields(db, existing=same, record=record)
            outcome = ImportItemOutcome(work_id=merged.id, status="merged")
        else:
            outcome = _import_one(db, library_id=library_id, record=record)
        if self._apply_keywords and outcome.work_id is not None:
            _apply_keywords(db, library_id=library_id, work_id=outcome.work_id, record=record, index=self._tags)
        return outcome


def import_records(
    db,
    *,
    account_id: int,
    library_id: int,
    format: str,
    raw_text: str,
    apply_keywords: bool = True,
) -> ImportResult:
    """解析 `raw_text`，把每条记录分别导入 `library_id`。

    每条记录一个子 job（计划里「长流程批量」的粒度规则——导入和全文下载/AI
    评估同类，每项都值得单独看、单独重试），父 job 用 `counts_json` 汇总
    created/merged/flagged_duplicate/failed 四类计数。单条记录处理失败不影响
    其它记录（失败隔离），父 job 最终状态是 `failed` 当且仅当至少一条子项
    失败。

    `apply_keywords` 开着（默认）时，每条记录的关键词会变成这个库里的标签打到
    对应文献上（见 `_apply_keywords`）。**打标签失败从不影响这条记录的成败**，
    只进 counts 的 `tags_skipped`——文献本身已经进库了。
    """
    try:
        records = parse(format, raw_text)
    except BibFormatsError as exc:
        raise ImportParseFailed(f"解析 {format!r} 文本失败：{exc}") from exc

    return import_parsed_records(
        db,
        account_id=account_id,
        library_id=library_id,
        records=records,
        apply_keywords=apply_keywords,
    )


def import_parsed_records(
    db,
    *,
    account_id: int,
    library_id: int,
    records: Sequence[Record],
    apply_keywords: bool = True,
) -> ImportResult:
    """导入**已经解析好**的记录——`import_records` 去掉"解析那一步"之后剩下的
    全部。整批 job、失败隔离、counts、关键词打标签都在这里，`import_records`
    现在只是"先 parse 再调它"的五行壳子，所以这些判断仍然只有一个住处。

    抽出来的理由是出现了第二种**输入**：`app/api` 那条「给我一堆标题或 PMID，
    你去 PubMed 把元数据查回来」的路手里拿到的已经是 `Record`，没有原始文本
    可以 parse。让它先把 Record 序列化成 BibTeX 再调 `import_records`，等于为了
    迁就一个参数名绕一圈，而且那一圈里每一次序列化/再解析都是新的失真机会。
    """
    resolve_scope(db, account_id=account_id, library_id=library_id)
    records = list(records)

    # `tags_*` 两个键**永远在**（关掉时就是 0），不随 `apply_keywords` 变形状：
    # 消费方（结果页、jobs 页）读一个固定形状比读一个"有时候有这个键"的 dict
    # 省心得多，而 0 和"没这个键"对用户是同一句话。
    counts = {
        "total": len(records),
        "created": 0,
        "merged": 0,
        "flagged_duplicate": 0,
        "failed": 0,
        "tags_applied": 0,
        "tags_skipped": 0,
    }
    tag_index = _tag_index(db, library_id=library_id) if apply_keywords else {}
    parent = create_job(db, account_id=account_id, kind=JOB_KIND, library_id=library_id, counts=counts)
    transition(db, parent.id, "running", allowed=_PARENT_TRANSITIONS)

    outcomes = []
    for record in records:
        child = create_job(
            db, account_id=account_id, kind=JOB_KIND_ITEM, library_id=library_id, parent_job_id=parent.id
        )
        try:
            outcome = _import_one(db, library_id=library_id, record=record)
        except Exception as exc:  # noqa: BLE001 — 失败隔离：任何一条记录出错都不能打断整批导入
            outcome = ImportItemOutcome(work_id=None, status="failed", reason=str(exc))
            transition(db, child.id, "failed", reason=str(exc), allowed=_CHILD_TRANSITIONS)
        else:
            transition(db, child.id, "succeeded", allowed=_CHILD_TRANSITIONS)
            # 子 job 先落成 succeeded 再打标签：这条记录的成败已经定了，
            # 标签打不上不该把它翻回 failed（见 `_apply_keywords`）。
            if apply_keywords and outcome.work_id is not None:
                applied, skipped = _apply_keywords(
                    db, library_id=library_id, work_id=outcome.work_id, record=record, index=tag_index
                )
                counts["tags_applied"] += applied
                counts["tags_skipped"] += skipped
        counts[outcome.status] += 1
        outcomes.append(outcome)
        update_counts(db, parent.id, counts)

    final_status = "succeeded" if counts["failed"] == 0 else "failed"
    final_reason = None if counts["failed"] == 0 else f"{counts['failed']} 条导入失败，详见各子 job"
    parent = transition(db, parent.id, final_status, reason=final_reason, allowed=_PARENT_TRANSITIONS)

    return ImportResult(job=parent, outcomes=tuple(outcomes), records=tuple(records))
