"""列表页模板上下文：把一屏需要的东西全查出来、拼成一个 dict。

`library_view`（整页渲染）和 `routes_tags` 里 AI 提案的原地重渲染都用它——
提案是无状态的、不能走"POST 后重定向"，只能原地再渲染一次同一个模板。
"""

from __future__ import annotations

from fastapi import HTTPException

from app.pages.library.routes_export import export_dialog_context
from app.pages.library.routes_import import import_panel_context
from app.shell.liburl import library_path
from app.shell.tagcolors import TAG_COLOR_LABELS, TAG_COLOR_PALETTE, tag_color_class
from caps.bibformats import ITEM_TYPES
from caps.searchquery import FIELDS as SEARCH_FIELDS
from caps.searchquery import parse_query
from domain.accounts import AccountDTO
from domain.ai_reviews import list_selected_templates, sections_for_works
from domain.ai_tag_templates import list_selected_templates as list_selected_tag_templates
from domain.folders import FolderNotFound, list_folders, list_work_ids_in_folder
from domain.libraries import list_libraries_for_account
from domain.shares import list_shares
from domain.tags import (
    TagGroupNotFound,
    TagNotFound,
    count_works_by_tag,
    list_group_member_ids,
    list_tag_groups,
    list_tags,
    list_work_ids_for_group,
)
from domain.works import INCOMPLETE_REASON, count_works, list_work_ids_starred
from features.fulltext import history_for_work, latest_states_for_works
from features.library_browse import DEFAULT_PAGE_SIZE, count_facets, list_library_page
from features.mail_delivery import is_configured as _mail_is_configured
from features.pdf_reading import VIEWABLE_CONTENT_TYPES

#: 库的 URL 前缀搬去 `app/shell/liburl` 了（2026-10-30）：待处理栈也要拼它，
#: 而那是第三个调用方。这里只留一个本地别名——和下面 `_tag_color_class` 同一个
#: 写法、同一个理由（跨 page import 禁止，所以共用的东西住 `app/shell`）。
_library_url = library_path


def _tag_color_class(name: str, color: str = "") -> str:
    """调色板和"自定义优先、否则按名字 hash"这条规则都在
    `app/shell/tagcolors`——**设置页的颜色选择器要用同一份**，而跨 page
    import 是架构硬约束禁止的。这里只留一个本地别名。
    """
    return tag_color_class(name, color)


#: 侧栏一次画多少个标签 / 顶层文件夹。全画出来时 669 个标签占了整页 6 MB 里的 4 MB。
SIDEBAR_STEP = 50


def sidebar_data(session, library_id: int) -> dict:
    """左侧栏要的数据（整页和「搜索 / 再显示」片段共用）。"""
    # 给每张卡片"加入文件夹"下拉、以及侧栏"按文件夹筛选"共用——库内文件夹
    # 数量级和标签池一样小，一次查询够用，不需要为此单开 features 函数。
    folders = list_folders(session, library_id=library_id)
    # 侧栏"按标签 AND 筛选"用；同一份 all_tags 也给上面"打标签"下拉、标签
    # 合并选框、AI 提案展示（按 id 查名字）复用——省掉额外查询。
    all_tags = list_tags(session, library_id=library_id)
    # 侧栏把标签按分组分堆用。和 folders/all_tags 同一个权衡（库内这几张列表
    # 量级都小，不值得为此单开一个 features 函数）。**一个库一个分组都没有时
    # 这是空列表**，模板那边就按老样子平铺——没分组的人看到的侧栏和改之前
    # 一模一样。
    tag_groups = list_tag_groups(session, library_id=library_id)

    # 左侧栏：All/Trash 总数 + 每个文件夹/标签各自的计数——都是逐项 N+1
    # 查询，和上面 folders/all_tags 同一个权衡：库内这两张列表量级都小，
    # 不值得为"批量算计数"单开一个 features 函数。
    all_count = count_works(session, library_id=library_id)
    # 侧栏 ★已收藏 的计数。和分面面板里 `starred` 那一行**不是**同一个数：这里
    # 是整库（没有任何筛选条件）的收藏数，面板里那个是"在当前筛选结果里有几篇
    # 是收藏的"。侧栏是导航（点进去看全部收藏），面板是在当前这批里再收窄。
    starred_count = len(list_work_ids_starred(session, library_id=library_id))
    trash_count = count_works(session, library_id=library_id, deleted_only=True)
    folder_counts = {
        folder.id: count_works(
            session,
            library_id=library_id,
            work_ids=list_work_ids_in_folder(session, folder.id),
        )
        for folder in folders
    }
    # 侧栏每个文件夹行上那个 `···` 要的两样东西。**纯内存计算，一条查询都不加**
    # （`folders` 已经在手上了）：
    #   blocked      —— 「移动到…」里不能出现的目标：自己和自己的全部子孙。
    #                   `move_folder` 自己会抛 `FolderCycle`，但一个点了必然
    #                   失败的选项不该摆进菜单里。
    #   descendants  —— 子孙文件夹数，给删除那块面板写清代价用（§10.4：不可
    #                   撤销的要拦，而且要把代价说出来）。
    children_by_parent: dict[int | None, list[int]] = {}
    for folder in folders:
        children_by_parent.setdefault(folder.parent_folder_id, []).append(folder.id)

    def _subtree_ids(root_id: int) -> set[int]:
        found: set[int] = set()
        stack = [root_id]
        while stack:
            current = stack.pop()
            if current in found:
                continue
            found.add(current)
            stack.extend(children_by_parent.get(current, ()))
        return found

    folder_meta = {}
    for folder in folders:
        subtree = _subtree_ids(folder.id)
        folder_meta[folder.id] = {"blocked": subtree, "descendants": len(subtree) - 1}
    tag_counts = count_works_by_tag(session, library_id=library_id)
    # 侧栏那个组标题后面的计数 = **点它会得到几篇**（组内取并集，所以不等于
    # 组里各标签计数之和——一篇文献被同组的两个标签标过只算一次）。
    # 分组数量比标签还少，和 folder_counts/tag_counts 同一个 N+1 权衡。
    tag_group_counts = {group.id: len(list_work_ids_for_group(session, group.id)) for group in tag_groups}
    tag_colors = {tag.id: _tag_color_class(tag.name, tag.color) for tag in all_tags}
    # 侧栏那一行 `···` 里的颜色下拉。设置页的「标签库」也有一份一模一样的列表，
    # 两边都是**从 `app/shell/tagcolors` 现算**的——那个模块就是为了这件事才放在
    # app/shell 的（跨 page 模块 import 是禁止的，各抄一份调色板必然漂，§29.2④）。
    tag_palette = [(name, TAG_COLOR_LABELS.get(name, name)) for name in TAG_COLOR_PALETTE]
    # 侧栏按分组分堆。**成员关系是多对多的**（2026-10-22 起），所以一个标签会在
    # 它所属的每个组下各出现一次——分区那条性质没了，这是那次改动的代价，写在
    # `domain/tags/README.md` 的「标签 vs 分组」那一节里。
    #
    # 按 `all_tags` 的顺序筛（= 标签自己的 `sort_order`，组内不单独排序），顺带
    # 把停用的标签挡在外面：`list_group_member_ids` 刻意把停用的也算进去，那是给
    # 设置页"把它取消勾选"用的，侧栏不该看见。
    member_ids = list_group_member_ids(session, library_id=library_id)
    tags_by_group: dict[int, list] = {}
    for group in tag_groups:
        members = set(member_ids.get(group.id, ()))
        tags_by_group[group.id] = [tag for tag in all_tags if tag.id in members]
    # 「未分组」= **不属于任何一个已知组**，不是"零条成员关系"。万一有一条指向
    # 已经删掉的组，那个标签要照样被列出来，而不是从两边都消失。
    grouped_ids = {tag_id for group in tag_groups for tag_id in member_ids.get(group.id, ())}
    ungrouped_tags = [tag for tag in all_tags if tag.id not in grouped_ids]
    return {
        "folders": folders,
        "all_tags": all_tags,
        "tag_groups": tag_groups,
        "all_count": all_count,
        "starred_count": starred_count,
        "trash_count": trash_count,
        "folder_counts": folder_counts,
        "folder_meta": folder_meta,
        "tag_counts": tag_counts,
        "tag_group_counts": tag_group_counts,
        "tag_colors": tag_colors,
        "tag_palette": tag_palette,
        "tags_by_group": tags_by_group,
        "ungrouped_tags": ungrouped_tags,
    }


def sidebar_view(
    side: dict, *, q: str = "", tags_shown: int = SIDEBAR_STEP, folders_shown: int = SIDEBAR_STEP,
    tag_ids: list[int] | None = None, folder_id: int | None = None,
) -> dict:
    """决定侧栏这一次画哪些行。有搜索词时标签、文件夹都按名字平铺匹配结果；当前选中的永远画出来。"""
    q = q.strip().casefold()
    selected = set(tag_ids or ())
    folders = sorted(side["folders"], key=lambda f: f.name)

    if q:
        matched = [f for f in folders if q in f.name.casefold()]
    else:
        matched = [f for f in folders if f.parent_folder_id is None]
    shown_folders = matched[:folders_shown]
    if folder_id and not q:                      # 选中的文件夹在后面：把它所在的顶层带上
        by_id = {f.id: f for f in folders}
        top = by_id.get(folder_id)
        while top is not None and top.parent_folder_id in by_id:
            top = by_id[top.parent_folder_id]
        if top is not None and top not in shown_folders:
            shown_folders = [*shown_folders, top]

    # 标签行：(分组标题或 None, 标签列表)
    if q:
        sections = [(None, [t for t in side["all_tags"] if q in t.name.casefold()])]
    elif not side["tag_groups"]:
        sections = [(None, side["all_tags"])]
    else:
        sections = [(g, side["tags_by_group"].get(g.id, [])) for g in side["tag_groups"]]
        loose = side["ungrouped_tags"]
        plain = "未分组" if len(loose) != len(side["all_tags"]) else None
        sections.append((plain, loose))
    shown_sections, room, hidden, visible = [], tags_shown, 0, set()
    for group, members in sections:
        take = members[:max(room, 0)]
        room -= len(take)
        hidden += len(members) - len(take)
        visible.update(t.id for t in take)
        if take:
            shown_sections.append((group, take))
    missing = [t for t in side["all_tags"] if t.id in selected and t.id not in visible]
    if missing and not q:
        shown_sections.insert(0, (None, missing))
    return {
        "sidebar_q": q, "sidebar_folders": shown_folders,
        "sidebar_folders_hidden": max(len(matched) - folders_shown, 0),
        "sidebar_tag_sections": shown_sections, "sidebar_tags_hidden": hidden,
    }


def _build_library_context(
    *,
    slug_and_id: str,
    library_id: int,
    view: str,
    sort_by: str,
    sort_dir: str,
    page: int,
    tag_ids: list[int],
    folder_id: int | None,
    group_id: int | None = None,
    query: str | None = None,
    facet: str | None = None,
    item_type: str | None = None,
    only_work_id: int | None = None,
    error: str | None = None,
    notice: str | None = None,
    account: AccountDTO = None,
    session=None,
    #: 只渲染卡片（`library/_cards.html`）的调用方传 True —— 下拉追加那条片段路由。
    #: ★ **这不是第二条渲染路径**：卡片要的东西一个不少（`folders` / AI 小节 /
    #: 取件状态 / `tag_colors` 都照算），跳掉的只有**卡片模板压根不引用**的那些
    #: （分面计数）。"不渲染的东西就别算"不是优化技巧，是不做白工。
    #: 实测（300 篇的库，2026-11-02）：分面计数占一次片段请求的 15%（省 35 ms）。
    #: ★ 同一次实测的另一个数字更值得记住：**只回卡片的片段和整页一样慢**
    #: （199 ms vs 204 ms）。大头在卡片自己（每条 N+1 查标签/文件夹/附件 +
    #: 505 行模板 × 50 条），那部分不可压。所以下拉追加买到的是体验，不是服务端成本。
    cards_only: bool = False,
) -> dict:
    """列表页正文的上下文组装，从 `library_view` 拆出来是因为 AI 标签提案
    （`propose_tag_groups_route`/`propose_tag_duplicates_route`）也需要
    重新渲染这整页——提案本身不落库，POST 后不能走"303 重定向回列表页"
    这套惯例（重定向会丢这次算出来的提案），只能原地把结果塞进上下文
    重新渲染，和这条 GET 路由渲染的是同一个模板、同一套上下文字段。
    """
    page_size = DEFAULT_PAGE_SIZE
    try:
        library_page = list_library_page(
            session,
            library_id=library_id,
            view=view,
            sort_by=sort_by,
            sort_dir=sort_dir,
            tag_ids=tag_ids,
            folder_id=folder_id,
            group_id=group_id,
            query=query,
            facet=facet,
            item_type=item_type,
            only_work_id=only_work_id,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        # **刻意不传 facet/item_type**：面板上的每个数字恒定是"点我会得到 N 篇"
        # （见 `count_facets` 的 docstring）。当前选中的那一行由模板高亮。
        #
        # `cards_only` 时整个跳过：分面面板不在卡片模板里，追加一页也不会改变
        # 「整个库里各类有多少」——算了是纯白工（实测占 15%）。
        facets = {} if cards_only else count_facets(
            session, library_id=library_id, view=view, tag_ids=tag_ids, folder_id=folder_id,
            group_id=group_id, query=query,
        )
    except (TagGroupNotFound, TagNotFound, FolderNotFound):
        raise HTTPException(status_code=400, detail="筛选条件里有不存在的标签/分组/文件夹") from None
    except ValueError as error_detail:
        raise HTTPException(status_code=400, detail=str(error_detail)) from None
    total_pages = max(1, -(-library_page.total // page_size))

    # 逐条 N+1 查询——和 library_browse 自己给 tags/folders/attachments 用的
    # 是同一个权衡（见它自己的 docstring）：一页几十条，批量版本不值得为此
    # 多开一个 features/exporting 的函数。
    #
    # 只在 all 视图算：trash 条目没有必要重新点评，展示它上一次的点评
    # 结果也没意义——和下面模板里笔记/元数据编辑面板只在 all 视图露出
    # 是同一个方向。卡片内"Cite"这个单独入口已经按计划拿掉（工具栏的
    # 引用▾才是 Cite 的唯一入口），`citation_by_work_id`/`cite_formatted`
    # 这个逐条格式化不再有消费者，不留着白算。
    #
    # 点评结果本身现在是 `domain/ai_reviews` 的小节（用户可以改、能存），
    # **一条 IN 查询拿完整页**——不是上面 provenance 那种逐条 N+1。
    # provenance 里那条 `ai_review` 记录仍然在写（只追加的历史），但卡片不读
    # 它：卡片要显示的是"现在这几节写着什么"，而历史是另一件事。
    ai_sections_by_work_id = {}
    ai_template_count = 0
    ai_tag_template_count = 0
    if view == "all":
        ai_sections_by_work_id = sections_for_works(
            session, work_ids=[card.work.id for card in library_page.items]
        )
        # 用来在"一节都还没有"的时候说清楚下一步：模板一个都没建的话，点
        # 「AI 点评」会自动把推荐模板填上（features/ai_enrichment 那边做的），
        # 所以这里不需要拦，只是让文案说得准。
        ai_template_count = len(list_selected_templates(session, account_id=account.id))
        # 「AI 标签」按钮同款的"下一步"文案要用的数字——和点评那个数字分开算，
        # 两组模板各自独立启停（见 domain/ai_tag_templates）。
        ai_tag_template_count = len(list_selected_tag_templates(session, account_id=account.id))

    # 卡片上"这篇正卡在取件流程上"的状态（等你解验证码 / 等你登录 / 正在取）。
    # 只扫 running 的 fulltext job，所以代价和"同时在跑几条"成正比，和这个库
    # 有多少篇文献无关——不是上面那种逐条 N+1。
    fulltext_states = latest_states_for_works(
        session,
        account_id=account.id,
        work_ids=[card.work.id for card in library_page.items],
    )

    side = sidebar_data(session, library_id)
    folders, all_tags, tag_groups = side["folders"], side["all_tags"], side["tag_groups"]
    # "其他库"（多库切换）：`list_libraries_for_account` 早就存在，此前只
    # 用来算 `/library` 入口重定向目标。一次查询里把"当前库"和"其他库"
    # 都切出来——侧栏要把"其他库"挂在当前库名下面做成可折叠切换器，需要
    # 当前库的 `name`（之前只有 `library_id` 这个裸整数，没有名字）。
    # URL 在这里（而不是模板里）拼好——拼它的 `library_path` 没注册成 Jinja filter，
    # `_library_url` 已经是这页自己现成的唯一真源（`/library` 重定向用的
    # 就是它），不重新发明一套拼接规则。
    # 当前筛着哪一组。模板要它的**名字**（分面面板里那条「分组：X ✕ 不按分组筛」
    # 和计数行上那个小标签），而 group_id 只是个数字。从已经查过的 tag_groups 里
    # 挑，不另查一次。
    current_group = next((group for group in tag_groups if group.id == group_id), None)
    account_libraries = list_libraries_for_account(session, account.id)
    current_library = next((lib for lib in account_libraries if lib.id == library_id), None)
    other_libraries = [(lib, _library_url(lib)) for lib in account_libraries if lib.id != library_id]

    return {
        "active_nav": "library",
        **sidebar_view(side, tag_ids=tag_ids, folder_id=folder_id),
        "slug_and_id": slug_and_id,
        # 栈那个图标要把库 id 告诉 `/activity`（去重候选是**按库**的，§81）。
        # 从 `slug_and_id` 的尾号反解也能拿到，但那是在模板里做字符串切割——
        # 这个值本来就在手上。
        "library_id": library_id,
        # ＋Add 导入弹框要的上限和 WebDAV 连接，和导入的实现同住 `routes_import.py`
        **import_panel_context(session, account.id),
        **export_dialog_context(session, account.id),
        "library_page": library_page,
        "ai_sections_by_work_id": ai_sections_by_work_id,
        "ai_template_count": ai_template_count,
        "ai_tag_template_count": ai_tag_template_count,
        "fulltext_states": fulltext_states,
        "folders": folders,
        "folder_counts": side["folder_counts"],
        "folder_meta": side["folder_meta"],
        "all_tags": all_tags,
        "tag_counts": side["tag_counts"],
        "tag_colors": side["tag_colors"],
        "tag_palette": side["tag_palette"],
        "tag_groups": tag_groups,
        "tag_group_counts": side["tag_group_counts"],
        "tags_by_group": side["tags_by_group"],
        "ungrouped_tags": side["ungrouped_tags"],
        "item_types": sorted(ITEM_TYPES),
        "all_count": side["all_count"],
        "starred_count": side["starred_count"],
        # 没有链接本身（拿不回明文），只有够用来决定"撤不撤"的那几项。
        "active_shares": list_shares(session, library_id=library_id),
        # 分享面板里的邮件入口要不要给。没配 SMTP 时摆一个发不出去的输入框，
        # 比直接说"先去设置页配一下"更糟（§31.3 同一条规矩）。
        "mail_configured": _mail_is_configured(session, account.id),
        "trash_count": side["trash_count"],
        "current_library": current_library,
        "other_libraries": other_libraries,
        "facets": facets,
        # 分面面板里那行"不完整 = …"的说明。和 domain/works 的判定共用同一句
        # 常量，免得解释和实际筛出来的东西对不上。
        "incomplete_reason": INCOMPLETE_REASON,
        "query": query,
        # 面板里那排可点的字段胶囊。**从 caps 读，不在模板里写死**——加一个
        # 可搜字段时只改 caps.searchquery.FIELDS 一处。
        "search_fields": SEARCH_FIELDS,
        # 解析器把认不出的字段名当普通词搜了（刻意不报错），页面要说一句。
        "search_ignored_fields": parse_query(query or "").ignored_fields,
        "facet": facet,
        "item_type": item_type,
        # 单篇视图：模板靠它决定要不要画「只看这一篇 ✕」那条筛选条、要不要
        # 把摘要默认展开。**面板里的分面计数刻意不受它影响**（和 facet/item_type
        # 同一条规矩，见 count_facets），不然点开一篇之后每一行都会变成 0 或 1。
        "only_work_id": only_work_id,
        # 取件历史**只在单篇视图里查**：列表页一页几十张卡片，每张都扫一遍
        # job + trace 是几十次查询换一块没人在列表里看的东西。
        "fulltext_history": (
            history_for_work(session, account_id=account.id, work_id=only_work_id)
            if only_work_id
            else ()
        ),
        "view": view,
        "sort_by": sort_by,
        "sort_dir": sort_dir,
        "page": page,
        "tag_ids": tag_ids,
        "folder_id": folder_id,
        # 侧栏靠它给当前这一组的小标题加 .active；GET 链接靠它把这个筛选条件
        # 带着走（`_macros.html` 的 filter_qs）。
        "group_id": group_id,
        "current_group": current_group,
        "total_pages": total_pages,
        "error": error,
        "notice": notice,
        "viewable_content_types": VIEWABLE_CONTENT_TYPES,
    }
