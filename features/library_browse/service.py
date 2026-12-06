"""文献库列表的只读模型：筛选编译 / 分页 / 排序 / 卡片附属信息展开 /
`resolve_selection()`。组合 `domain/{works,folders,tags,attachments,notes}`，
不开表。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 `domain/accounts/service.py` 的同一段说明（本模块本身
全是只读查询，这条约定对它主要意味着"不自己开 session"）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from caps.searchquery import parse_query
from domain.attachments import AttachmentDTO, list_attachments_for_work, list_work_ids_with_pdf
from domain.folders import (
    FolderDTO,
    get_folder,
    list_folders_for_work,
    list_work_ids_in_folder,
    list_work_ids_with_any_folder,
)
from domain.notes import WorkNoteDTO, list_notes_for_works, list_work_ids_with_notes
from domain.tags import (
    TagDTO,
    get_tag,
    get_tag_group,
    list_tags_for_work,
    list_work_ids_for_group,
    list_work_ids_for_tag,
    list_work_ids_with_ai_tags,
    list_work_ids_with_any_tag,
    list_work_tags,
)
from domain.works import (
    IdentifierDTO,
    WorkDTO,
    count_works,
    count_works_by_item_type,
    list_identifiers,
    list_work_ids,
    list_work_ids_incomplete,
    list_work_ids_starred,
    list_works,
)

SORT_KEYS = frozenset({"created_at", "updated_at", "year", "title", "container_title", "author"})
DEFAULT_SORT_BY = "updated_at"
DEFAULT_SORT_DIR = "desc"
DEFAULT_PAGE_SIZE = 50

VIEWS = frozenset({"all", "trash"})
DEFAULT_VIEW = "all"

SELECTION_MODES = frozenset({"explicit", "all_filtered"})

# ── 二元分面 ─────────────────────────────────────────────────────────────────
#
# 名字就是 `FacetCounts` 上那几个字段名，所以"面板上显示的那一行"和"点下去的
# 筛选条件"是同一个词，不需要在页面层再维护一张映射表。
#
# 值 = `(拿集合的函数, 要不要取反)`。四个 `list_work_ids_with_*` 都是**整库**
# 范围的集合（没有筛选条件），所以这里都要和当前候选集合求交；取反的那几个
# （`no_pdf` 之类）是"候选集合减去它"，**不是**整库减去它——否则会把别的库/
# 别的筛选条件外的文献也算进来。
_BINARY_FACETS = {
    "has_pdf": (list_work_ids_with_pdf, False),
    "no_pdf": (list_work_ids_with_pdf, True),
    "in_folder": (list_work_ids_with_any_folder, False),
    "not_in_folder": (list_work_ids_with_any_folder, True),
    "has_label": (list_work_ids_with_any_tag, False),
    "no_label": (list_work_ids_with_any_tag, True),
    "has_notes": (list_work_ids_with_notes, False),
    "no_notes": (list_work_ids_with_notes, True),
    # 收藏在侧栏上是一个入口（★Starred），在实现上就是第五组二元分面——
    # 这样 ListState / hidden_state() / resolve_selection / count_facets 一行
    # 都不用改，连"在收藏里再按类型筛"也白拿。
    "starred": (list_work_ids_starred, False),
    "not_starred": (list_work_ids_starred, True),
    # 「元数据不完整」= 引用不出来（缺作者/年份/标题，或期刊论文缺期刊名）。
    # 标准本身在 domain/works 那个 getter 上面，这里只是把它接成第六组分面。
    "incomplete": (list_work_ids_incomplete, False),
    "complete": (list_work_ids_incomplete, True),
    # 「AI 贴过标签 / 没有」是第七组。和前六组一样是白拿的：ListState /
    # hidden_state() / resolve_selection / count_facets 一行都不用改，连
    # "在 AI 标过的里面再按类型筛""全选所有 AI 标过的"都跟着来。
    "ai_tagged": (list_work_ids_with_ai_tags, False),
    "not_ai_tagged": (list_work_ids_with_ai_tags, True),
}
FACETS = frozenset(_BINARY_FACETS)


# ── DTO ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LibraryCard:
    """一张卡片要展示的全部东西：文献本体 + 四个附属面板的数据。"""

    work: WorkDTO
    tags: tuple[TagDTO, ...]
    ai_tag_ids: frozenset[int]
    """`tags` 里哪几个是 AI 贴的（按 tag id）。

    **不是 `TagDTO` 上的字段**：同一个标签可以是人贴在 A 上、AI 贴在 B 上，
    "谁贴的"是这条关联的属性。所以这里是一张随卡片走的小表，模板按
    `tag.id in card.ai_tag_ids` 判断要不要给那个 pill 加标记。
    """
    folders: tuple[FolderDTO, ...]
    attachments: tuple[AttachmentDTO, ...]
    note: WorkNoteDTO | None
    identifiers: tuple[IdentifierDTO, ...]


@dataclass(frozen=True)
class LibraryPage:
    items: tuple[LibraryCard, ...]
    total: int
    """满足筛选条件的总数（不是 `len(items)`）——分页控件算总页数要用这个，
    不是这一页实际拿到几条。"""


# ── 筛选编译 ───────────────────────────────────────────────────────────────


def _validate_view(view: str) -> None:
    if view not in VIEWS:
        raise ValueError(f"不认识的 view：{view!r}")


def _validate_facet(facet: str | None) -> None:
    if facet is not None and facet not in FACETS:
        raise ValueError(f"不认识的 facet：{facet!r}")


def _apply_facet(
    db: Session, *, library_id: int, facet: str | None, work_ids: list[int] | None,
    deleted_only: bool, query: str | None,
) -> list[int] | None:
    """把一个二元分面收窄成 `work_id` 列表，和已有的标签/文件夹候选求交。

    取反的分面（`no_pdf` / `no_label` / …）必须拿**当前候选集合**去减，不是拿
    整库去减。所以 `work_ids is None`（"没有任何标签/文件夹筛选"）时要先把候选
    集合物化出来——这是唯一一处为了取反而多查一次的地方，量级是"这个库这个
    视图下的 id 列表"，和分面面板本来就要算的那一批同一个量级。

    返回 `None` 表示"不额外限制"（和 `_compile_filter_work_ids` 同一套约定，
    别把它和空列表混起来：空列表是"筛选出空集合"）。
    """
    if facet is None:
        return work_ids
    getter, negate = _BINARY_FACETS[facet]
    matching = getter(db, library_id=library_id)
    if not negate:
        return sorted(matching if work_ids is None else matching & set(work_ids))
    candidates = (
        set(work_ids)
        if work_ids is not None
        else set(
            list_work_ids(
                db, library_id=library_id, deleted_only=deleted_only, search=parse_query(query or "")
            )
        )
    )
    return sorted(candidates - matching)


def _restrict_to_one_work(work_ids: list[int] | None, only_work_id: int | None) -> list[int] | None:
    """「只看这一篇」——和别的筛选条件是 AND，不是覆盖。

    `None` 表示"不额外限制"，空列表表示"筛选出空集合"，这条约定和
    `_compile_filter_work_ids` / `_apply_facet` 完全一致（混起来的后果是
    "没有任何筛选"被当成"筛出空结果"）。

    和别的条件 AND 而不是覆盖它们：单篇链接本身不带其它筛选条件，所以日常
    不会撞上；真撞上（比如在"未收藏"分面下点开一篇已收藏的）得到 0 篇是
    诚实的答案，而悄悄把用户已选的分面丢掉不是。
    """
    if only_work_id is None:
        return work_ids
    if work_ids is None:
        return [only_work_id]
    return [only_work_id] if only_work_id in set(work_ids) else []


def _validate_sort(sort_by: str, sort_dir: str) -> None:
    if sort_by not in SORT_KEYS:
        raise ValueError(f"不认识的 sort_by：{sort_by!r}")
    if sort_dir not in ("asc", "desc"):
        raise ValueError(f"sort_dir 必须是 asc 或 desc：{sort_dir!r}")


def _compile_filter_work_ids(
    db: Session,
    *,
    library_id: int,
    tag_ids: Sequence[int],
    folder_id: int | None,
    group_id: int | None = None,
) -> list[int] | None:
    """把"按标签 AND 筛选 + 按文件夹筛选 + 按标签分组筛选"编译成一组候选
    `work_id`。

    标签之间是 AND（必须同时打了全部给定标签），和文件夹筛选之间也是
    AND（既在这个文件夹里、又打了这些标签）——用集合交集实现，候选集合都
    很小（一个标签/文件夹下的文献数,不是全库规模）,交集本身的开销可忽略。

    ★ **`group_id` 是一个条件，但它内部是 OR。** 点侧栏上那个叫「物种」的组
    等于"这个组里**任意**一个标签标过的文献"（并集在
    `domain.tags.list_work_ids_for_group` 里做），而这一个条件再和别的条件
    AND。所以"物种 + 已收藏"是"关于任何物种、而且我收藏了的"——两层运算
    各自在对的那一层。

    **为什么它长得像 `folder_id` 而不像 `facet`。** 用户选这一步时说的是
    "挂在已有的二元分面机制上"，但那条路走不通：`FACETS` 是一张**固定的
    名字表**（`starred`/`no_pdf` 这种，不带参数），而按组筛选要带一个组
    id。带参数的筛选条件在本模块里本来就有现成的形状——`folder_id`，所以
    它挂在这儿。

    一个筛选条件都没给时返回 `None`（不是空列表）——`None` 传给
    `domain.works.list_works`/`list_work_ids` 的 `work_ids` 参数语义是"不额外
    限制",空列表的语义是"限制成空集合",两者必须分清楚,否则"没有任何筛选"
    会被误当成"筛选出空结果"。

    Raises:
        ValueError: 给定的 `tag_id`/`folder_id`/`group_id` 不属于 `library_id` 这个库——
            和 `domain.tags.add_tag_to_work`/`domain.folders.add_work_to_folder`
            遇到同样情况时的报法一致，不额外发明新的异常类型。
    """
    candidate_sets: list[set[int]] = []
    for tag_id in tag_ids:
        tag = get_tag(db, tag_id)
        if tag.library_id != library_id:
            raise ValueError(f"tag_id 不属于这个库：{tag_id}")
        candidate_sets.append(set(list_work_ids_for_tag(db, tag_id)))

    if folder_id is not None:
        folder = get_folder(db, folder_id)
        if folder.library_id != library_id:
            raise ValueError(f"folder_id 不属于这个库：{folder_id}")
        candidate_sets.append(set(list_work_ids_in_folder(db, folder_id)))

    if group_id is not None:
        group = get_tag_group(db, group_id)
        if group.library_id != library_id:
            raise ValueError(f"group_id 不属于这个库：{group_id}")
        # 停用的组在侧栏上压根不显示，所以点不到它——走到这里的只能是一条老
        # URL 或者过期的表单。照实说（页面层会变成 400），别筛出一堆用户看不
        # 出是按什么筛的结果。
        if not group.enabled:
            raise ValueError(f"这个分组已停用：{group.name}")
        # 空组（建了但一个标签都没指派）在这里是**空集合**，于是整个筛选结果
        # 是 0 篇。这是对的：用户点的那一组确实什么都没标过，比"当没筛"诚实。
        candidate_sets.append(set(list_work_ids_for_group(db, group_id)))

    if not candidate_sets:
        return None

    result = candidate_sets[0]
    for s in candidate_sets[1:]:
        result &= s
    return sorted(result)


# ── 列表 + 分页 + 排序 + 卡片展开 ───────────────────────────────────────────


def list_library_page(
    db: Session,
    *,
    library_id: int,
    view: str = DEFAULT_VIEW,
    tag_ids: Sequence[int] = (),
    folder_id: int | None = None,
    group_id: int | None = None,
    query: str | None = None,
    facet: str | None = None,
    item_type: str | None = None,
    only_work_id: int | None = None,
    sort_by: str = DEFAULT_SORT_BY,
    sort_dir: str = DEFAULT_SORT_DIR,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> LibraryPage:
    """给文献库页面的一屏卡片列表：按条件筛选 → 排序 → 分页 → 给这一页每张
    卡片把标签/文件夹/附件/笔记一次性展开好,调用方不需要再逐条调
    `domain.tags.list_tags_for_work` 之类的函数。

    `view="trash"` 对应回收站视图（只看已删的，不是"也看已删的"）。

    `query` 是搜索框里那一行原始文本，在这里交给 `caps.searchquery.parse_query`
    解析成结构化查询（自由词 / `"精确短语"` / `-排除` / `title:` 这类字段限定），
    再交给 `domain.works` 的 `search` 参数拼 SQL——本模块不拼 SQL，也不定义语法。
    和 `tag_ids`/`folder_id`/`group_id` 之间是 AND。

    **刻意的裁剪：搜不到用户自己写的笔记。** 那些在 `domain/notes` 的另一张表上，
    而"自由词命中标题 **或** 笔记"是一个跨 domain 的 OR——本模块现有的机制是
    把各种条件编译成候选 id 集合再取**交集**（AND），表达不了这个 OR。真要做
    得让 `domain/works` 接一组"额外命中的 work_id"，是单独一轮的事。记录自带的
    备注（RIS 的 N1 那种，存在 `works.note` 列上）是搜得到的。

    `tags`/`folders`/`attachments` 三项是逐条 N+1 查询（`domain.notes` 有
    `list_notes_for_works` 批量版本，另外三个 domain 目前没有）——v1 一页
    卡片数量在几十这个量级，这个代价可接受；真要优化见本模块 README 的
    刻意裁剪范围。

    `only_work_id` 是「只看这一篇」（单篇固定链接那条路），**也只是一个筛选
    条件**，和上面全部条件 AND。这是照真实 Paperpile 核对来的形态：它的单篇
    链接打开的是被筛成一篇的库页，不是另一个详情页模板，所以卡片上那一整套
    交互不用重新实现一遍。

    `group_id` 是「按标签分组筛选」（点侧栏上那个组的小标题）：**组内 OR、
    和别的条件 AND**，见 `_compile_filter_work_ids`。

    `facet`（二元分面，`FACETS` 里那八个）和 `item_type`（条目类型）是筛选分面
    面板点下去的两条路，和 `tag_ids`/`folder_id`/`group_id`/`query` 都是 AND 关系。
    **一次只认一个二元分面**：面板里的计数永远是"不含任何分面选择"的那一批
    （见 `count_facets`），所以每一行的意思就是"点我会得到 N 篇"——允许多选的话
    那些数字就全都不对了，而让它们各自跟着别的已选分面重算是另一轮的事。

    Raises:
        ValueError: `view`/`sort_by`/`sort_dir`/`facet` 不合法，或
            `tag_ids`/`folder_id`/`group_id` 不属于这个库（见
            `_compile_filter_work_ids`）。
    """
    _validate_view(view)
    _validate_sort(sort_by, sort_dir)
    _validate_facet(facet)
    deleted_only = view == "trash"

    work_ids = _compile_filter_work_ids(
        db, library_id=library_id, tag_ids=tag_ids, folder_id=folder_id, group_id=group_id
    )
    work_ids = _apply_facet(
        db, library_id=library_id, facet=facet, work_ids=work_ids, deleted_only=deleted_only, query=query
    )
    work_ids = _restrict_to_one_work(work_ids, only_work_id)

    total = count_works(
        db,
        library_id=library_id,
        deleted_only=deleted_only,
        work_ids=work_ids,
        search=parse_query(query or ""),
        item_type=item_type,
    )
    works = list_works(
        db,
        library_id=library_id,
        deleted_only=deleted_only,
        work_ids=work_ids,
        search=parse_query(query or ""),
        item_type=item_type,
        sort_by=sort_by,
        sort_dir=sort_dir,
        limit=limit,
        offset=offset,
    )

    page_work_ids = [w.id for w in works]
    notes_by_work = list_notes_for_works(db, page_work_ids)
    cards = tuple(
        LibraryCard(
            work=work,
            tags=tuple(list_tags_for_work(db, work.id)),
            ai_tag_ids=frozenset(
                link.tag_id for link in list_work_tags(db, work.id) if link.origin == "ai"
            ),
            folders=tuple(list_folders_for_work(db, work.id)),
            attachments=tuple(list_attachments_for_work(db, work.id)),
            note=notes_by_work.get(work.id),
            identifiers=tuple(list_identifiers(db, work.id)),
        )
        for work in works
    )
    return LibraryPage(items=cards, total=total)


# ── 全选所有筛选结果 ─────────────────────────────────────────────────────────


def resolve_selection(
    db: Session,
    *,
    library_id: int,
    mode: str,
    work_ids: Sequence[int] = (),
    view: str = DEFAULT_VIEW,
    tag_ids: Sequence[int] = (),
    folder_id: int | None = None,
    group_id: int | None = None,
    query: str | None = None,
    facet: str | None = None,
    item_type: str | None = None,
    only_work_id: int | None = None,
) -> list[int]:
    """把"选择作用域"展开成一份显式 `work_id` 列表——这是「两处已定」第 2
    条的落地：前端只提交 `mode` + 筛选条件（`mode="all_filtered"` 时）或者一组
    手动勾选的 id（`mode="explicit"` 时），id 本身不需要在分页之间被传来传
    去；本模块用**一次查询**把 `all_filtered` 展开成全量 id,调用方
    （`organizing`/`exporting` 等批量操作 feature）从此只认 id 列表,不需要
    认识筛选条件。

    `mode="explicit"`：原样校验给定的 `work_ids` 确实属于 `library_id`（不属于
    的静默丢弃，不报错——这是一条防御性的库边界检查：前端正常情况下不会
    带来别的库的 id，但调用方不应该信任客户端传来的 id 没被篡改过）。

    `mode="all_filtered"`：按 `view`/`tag_ids`/`folder_id`/`query` 编译筛选条
    件后，一次查询返回全部命中的 id（不分页——这正是本函数存在的意义：分页
    是给人看的,批量操作要的是全集)。

    `group_id`/`facet`/`item_type`/`only_work_id` 和 `list_library_page` 同一套
    含义，**必须一起传**：
    "全选所有筛选结果"的那个 N 是页面上显示的 total，而 total 现在是带分面的。
    漏传的话用户看到"全选所有筛选结果（3）"却对 50 篇执行了批量操作。

    Raises:
        ValueError: `mode` 不合法；或 `mode="all_filtered"` 时 `view`/
            `tag_ids`/`folder_id`/`group_id`/`facet` 不合法（同
            `list_library_page`）。
    """
    if mode not in SELECTION_MODES:
        raise ValueError(f"不认识的 mode：{mode!r}")

    if mode == "explicit":
        if not work_ids:
            return []
        return list_work_ids(db, library_id=library_id, include_deleted=True, work_ids=list(work_ids))

    _validate_view(view)
    _validate_facet(facet)
    deleted_only = view == "trash"
    filter_ids = _compile_filter_work_ids(
        db, library_id=library_id, tag_ids=tag_ids, folder_id=folder_id, group_id=group_id
    )
    filter_ids = _apply_facet(
        db, library_id=library_id, facet=facet, work_ids=filter_ids, deleted_only=deleted_only, query=query
    )
    filter_ids = _restrict_to_one_work(filter_ids, only_work_id)
    return list_work_ids(
        db,
        library_id=library_id,
        deleted_only=deleted_only,
        work_ids=filter_ids,
        search=parse_query(query or ""),
        item_type=item_type,
    )


# ── 筛选分面计数 ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FacetCounts:
    """排序+计数行点开的分面筛选面板要展示的全部计数，相对当前已经生效的
    `view`/`tag_ids`/`folder_id`/`query` 筛选结果（不是整个库）算的。"""

    total: int
    has_pdf: int
    no_pdf: int
    in_folder: int
    not_in_folder: int
    has_label: int
    no_label: int
    has_notes: int
    no_notes: int
    starred: int
    not_starred: int
    incomplete: int
    complete: int
    ai_tagged: int
    not_ai_tagged: int
    by_item_type: dict[str, int]


def count_facets(
    db: Session,
    *,
    library_id: int,
    view: str = DEFAULT_VIEW,
    tag_ids: Sequence[int] = (),
    folder_id: int | None = None,
    group_id: int | None = None,
    query: str | None = None,
) -> FacetCounts:
    """Has/No PDF、Is/Not in folder、Has/No label、Has/No notes、收藏/未收藏五组二元分面
    + TYPE 大类计数,都是相对同一批候选 `work_id`（当前 `view`/`tag_ids`/
    `folder_id`/`group_id`/`query` 筛选出来的那一批）算的交集大小,不是整库计数。

    ★ **这里刻意不接 `facet`/`item_type`。** 面板上的计数永远是"不含任何分面
    选择"的那一批，于是每一行的意思恒定是"点我会得到 N 篇"。接上的话，选中
    `No PDF` 之后 `No PDF` 自己那一行会变成"全部"，别的行跟着塌成一堆零——
    数字还在，但没人看得懂它们在说什么。页面层负责把当前选中的那一行高亮。

    `list_work_ids_with_{pdf,any_folder,any_tag,notes}` 各自返回的是**整库**
    范围的集合（没有筛选条件）,这里用集合交集把它们收窄到当前候选集合——
    候选集合在 v1 的量级（几十到几千条）上,交集本身的开销可忽略。

    Raises:
        ValueError: 同 `list_library_page`。
    """
    _validate_view(view)
    deleted_only = view == "trash"
    filter_ids = _compile_filter_work_ids(
        db, library_id=library_id, tag_ids=tag_ids, folder_id=folder_id, group_id=group_id
    )
    candidate_ids = set(
        list_work_ids(
            db,
            library_id=library_id,
            deleted_only=deleted_only,
            work_ids=filter_ids,
            search=parse_query(query or ""),
        )
    )
    total = len(candidate_ids)

    pdf_ids = list_work_ids_with_pdf(db, library_id=library_id) & candidate_ids
    folder_ids = list_work_ids_with_any_folder(db, library_id=library_id) & candidate_ids
    label_ids = list_work_ids_with_any_tag(db, library_id=library_id) & candidate_ids
    notes_ids = list_work_ids_with_notes(db, library_id=library_id) & candidate_ids
    starred_ids = list_work_ids_starred(db, library_id=library_id) & candidate_ids
    incomplete_ids = (
        list_work_ids_incomplete(db, library_id=library_id) & candidate_ids
    )
    ai_tagged_ids = list_work_ids_with_ai_tags(db, library_id=library_id) & candidate_ids

    by_item_type = count_works_by_item_type(
        db, library_id=library_id, deleted_only=deleted_only, work_ids=filter_ids,
        search=parse_query(query or ""),
    )

    return FacetCounts(
        total=total,
        has_pdf=len(pdf_ids),
        no_pdf=total - len(pdf_ids),
        in_folder=len(folder_ids),
        not_in_folder=total - len(folder_ids),
        has_label=len(label_ids),
        no_label=total - len(label_ids),
        has_notes=len(notes_ids),
        no_notes=total - len(notes_ids),
        starred=len(starred_ids),
        not_starred=total - len(starred_ids),
        incomplete=len(incomplete_ids),
        complete=total - len(incomplete_ids),
        ai_tagged=len(ai_tagged_ids),
        not_ai_tagged=total - len(ai_tagged_ids),
        by_item_type=dict(by_item_type),
    )
