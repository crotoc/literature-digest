"""app/pages/settings：账号级设置页。

计划里设置页一共 10 个分区（intents/tags/ai/telegram/sources/proxy/
data-files/citations/schedule/logs），装配方式是"每个模块在自己
contract.py 声明设置表单片段，这页只负责拼"。目前落地了三个分区：

- citations：features/exporting 的 `resolve_citation_style`/
  `set_default_citation_style`（账号→站点→代码默认三级回退）。
- naming：附件命名模板。**2026-10-23 从"一个输入框存一条模板"改成
  「列表 + 一条生效」**（用户 2026-10-22：「附件命名也是一样的格式」），
  存在 `domain/naming` 的一张小表上，校验和"第一条直接生效"在
  `features/uploading`。这张卡片**只有 ★ 一种标记**：表上没有 `enabled`
  ——"能不能用"和"是不是现在用的那条"在命名模板上是同一个问题（不像机构
  代理有一条退路链）。
- sources：features/connection_setup 管理的数据源凭据（v1 只有
  source_credential 一种 kind，对应 Crossref/PubMed）——创建/改名改
  mailto/启停用/设默认/换 PubMed API key/删除/测试连接。
- logs：features/logs_viewer 的 `list_entries`/`clear_log`/`export_log`。
  这个分区不碰任何 domain——日志文件是 `infra.config.settings().log_file`
  指向的单个 JSON Lines 文件，和"账号"这个概念本来就不是一一对应关系
  （整个进程共用一份日志），所以这里没有、也不需要任何按账号过滤的
  ownership 检查：任何登录账号都能看/清/导全部日志，这和旧单体的权限
  边界一致（这个项目目前没有管理员/普通用户的角色区分，domain/accounts
  里没有 role 字段）。真正的安全边界在 features/logs_viewer 内部——
  读取链路强制过一遍 caps/redact 脱敏，页面层拿到的 LogEntryDTO 里已经
  不含明文密钥。日志文件路径没有在这里直接调 `settings().log_file`，
  而是经 `app/shell/deps.log_file` 依赖注入——和 `blob_store()` 同一个
  理由：`clear_log()` 真的会截断那个文件，测试和部署环境解析出的默认
  路径是同一个（`tests/conftest.py` 没单独配 `LOG_FILE`），不走依赖
  注入换成临时文件，跑一次测试就会清空真实的 `data/app.log`。

- ai：features/ai_enrichment 管理的 ai_profile 连接（provider +
  model + api_key + base_url，provider 目前支持 openai_compat/
  anthropic）——创建/改名改 model/base_url/启停用/设默认/换 key/删除/
  测试连接，和 sources 分区结构对称。
- intents：`domain/intents` 的研究意图 CRUD（名称/研究问题/候选上限/
  回溯天数/手写检索式覆盖）+ `features/query_planner.compile_intent_query`
  （编译检索式，要选一个 ai_profile 连接，内部复用 `ai_llm_transport`/
  `ai_llm_resolve` 这两个已有依赖——和 `/ai-assess` 走的是同一条 LLM
  边界）+ `domain/schedules.upsert_schedule`（调度，`target_kind="intent"`
  是这个页面和 `features.discovery` 两边分别认定的字符串约定，`discovery`
  自己不对外导出这个常量——见该模块 README「调度认领」一节）。E3 阶段
  的「立即运行」按钮放在首页，不在这里（见 `app/pages/home`）。

v1/E2 范围的刻意裁剪：telegram/proxy 两个分区（domain/connections 同一
张表能装，但"怎么管理某一种 kind"是各自 feature 的业务知识，留给
E4/E5 阶段）、data-files 概览全部不在这个增量。
分区还没多到需要抽"设置分区注册"机制的程度，继续手写拼页面。

安全：features/connection_setup 和 features/ai_enrichment 的
update/rotate_*_key/delete/set_default/check 这组函数都只用
`get_connection(db, connection_id)` + "kind 对不对" 两道检查，**不核对
这个连接是不是真的属于当前账号**——和 _require_work_in_library/
_require_attachment_in_library 同一类问题，必须在页面层补
`_require_source_credential_owned`/`_require_ai_profile_owned`，否则
账号 A 能对着 /settings 页面、拿一个属于账号 B 的 connection_id 去改/删/
转走 B 的凭据。`domain/intents.get_intent`/`domain/schedules` 同样不核对
账号归属，这里补一个结构相同的 `_require_intent_owned`。
"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from app.shell.deps import (
    ai_llm_resolve,
    ai_llm_transport,
    current_account,
    db,
    metadata_lookup_resolve,
    metadata_lookup_transport,
)
from app.shell.deps import log_file as log_file_dependency
from app.shell.registry import NavItem
from app.shell.tagcolors import TAG_COLOR_LABELS, TAG_COLOR_PALETTE, tag_color_class
from app.shell.templating import local_time, templates
from caps.bibformats import NAMING_KEY_HINTS
from caps.citation import list_styles
from caps.proxylist import institution_count, search_institutions
from caps.schedule import InvalidCronExpression
from caps.template import TemplateError
from domain.accounts import (
    AccountDTO,
    TokenNotFound,
    create_api_token,
    list_api_tokens,
    revoke_api_token,
)
from domain.ai_reviews import (
    MAX_TEMPLATES as MAX_REVIEW_TEMPLATES,
)
from domain.ai_reviews import (
    TemplateNotFound,
    TooManyTemplates,
    create_template,
    delete_template,
    instruction_is_ai_written,
    instruction_is_stale,
    update_template,
)
from domain.ai_reviews import (
    get_template as get_review_template,
)
from domain.ai_reviews import (
    list_templates as list_review_templates,
)
from domain.ai_reviews import (
    move_template as move_review_template,
)
from domain.ai_tag_templates import (
    MAX_TEMPLATES as MAX_TAG_TEMPLATES,
)
from domain.ai_tag_templates import (
    TemplateNotFound as TagTemplateNotFound,
)
from domain.ai_tag_templates import (
    TooManyTemplates as TooManyTagTemplates,
)
from domain.ai_tag_templates import (
    create_template as create_tag_template,
)
from domain.ai_tag_templates import (
    delete_template as delete_tag_template,
)
from domain.ai_tag_templates import (
    get_template as get_tag_template,
)
from domain.ai_tag_templates import (
    instruction_is_ai_written as tag_instruction_is_ai_written,
)
from domain.ai_tag_templates import (
    instruction_is_stale as tag_instruction_is_stale,
)
from domain.ai_tag_templates import (
    list_templates as list_tag_templates,
)
from domain.ai_tag_templates import (
    move_template as move_tag_template,
)
from domain.ai_tag_templates import (
    update_template as update_tag_template,
)
from domain.connections import ConnectionDTO, ConnectionNotFound, get_connection
from domain.intents import (
    IntentDTO,
    IntentNotFound,
    create_intent,
    delete_intent,
    get_intent,
    list_discovery_runs,
    list_intent_versions,
    list_intents,
    update_intent,
)
from domain.libraries import LibraryNotFound, list_libraries_for_account, resolve_scope
from domain.naming import (
    NamingTemplateNotFound,
    clear_active_naming_template,
    delete_naming_template,
    get_naming_template,
    list_naming_templates,
    set_active_naming_template,
)
from domain.schedules import delete_schedule, list_schedules, upsert_schedule
from domain.tags import (
    TagGroupNotFound,
    TagNameTaken,
    TagNotFound,
    create_tag_group,
    delete_tag,
    delete_tag_group,
    list_group_member_ids,
    list_tag_group_ids,
    list_tag_groups,
    list_tags,
    list_work_ids_for_tag,
    move_tag_group,
    rename_tag_group,
    set_group_members,
    set_tag_color,
    set_tag_enabled,
    set_tag_group_enabled,
    set_tag_groups,
)
from features.ai_enrichment import (
    KIND as AI_PROFILE_KIND,
)
from features.ai_enrichment import (
    NO_AI_PROFILE_ERROR,
    PROVIDERS,
    TAG_LANGUAGE_LABELS,
    AiEnrichmentError,
    check_ai_profile,
    compile_review_template,
    compile_tag_template,
    create_ai_profile,
    default_ai_profile_id,
    delete_ai_profile,
    list_ai_profiles,
    resolve_ai_profile,
    rotate_ai_profile_key,
    set_default_ai_profile,
    set_tag_language,
    tag_language,
    update_ai_profile,
)
from features.connection_setup import (
    KIND as SOURCE_CREDENTIAL_KIND,
)
from features.connection_setup import (
    SOURCES,
    check_connection,
    create_source_credential,
    delete_source_credential,
    list_source_credentials,
    rotate_api_key,
    set_default_source_credential,
    update_source_credential,
)
from features.discovery import IntentDisabled, NoReadyQuery, run_discovery
from features.exporting import resolve_citation_style, set_default_citation_style
from features.fulltext import (
    PROXY_CONNECTION_KIND,
    active_proxy,
    add_proxy,
    delete_proxy,
    list_proxies,
    proxy_login_running,
    proxy_template_of,
    proxy_test_status,
    set_active_proxy,
    set_proxy_enabled,
    start_proxy_login,
    start_proxy_test,
    update_proxy,
)
from features.logs_viewer import clear_log, export_log, list_entries
from features.mail_delivery import (
    MAIL_CONNECTION_KIND,
    SECURITY_MODES,
    MailNotConfigured,
    SmtpError,
    active_mail_profile,
    add_mail_profile,
    check_mail_profile,
    delete_mail_profile,
    list_mail_profiles,
    mail_config_of,
    set_active_mail_profile,
    set_mail_profile_enabled,
    update_mail_profile,
)
from features.query_planner import compile_intent_query
from features.tag_grouping import (
    MIN_POOL_FOR_GROUPING,
    TagGroupingError,
    apply_tag_groups,
    merge_tags,
    propose_ai_duplicates,
    propose_ai_groups,
)
from features.uploading import (
    add_naming_template,
    edit_naming_template,
    enqueue_rename_to_template,
    last_rename_job,
    pending_rename_job,
    preview_naming,
)
from infra.errors import AppError

router = APIRouter()
nav = NavItem(key="settings", label="设置", path="/settings", icon="gear", order=50)

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

#: 日志卡片一次显示多少条。**刻意是个小数**：这张卡片是用来"扫一眼最近出了
#: 什么事"的，真要翻历史就用旁边那个「导出」拿整份 JSONL（它不受这个上限约束）。
#: 200 条的时候光这一张卡片就占了设置页 HTML 的大半。
LOG_LIST_LIMIT = 50

# `domain/schedules` 的 `target_kind` 没有枚举类型，字符串约定由认领它的
# feature（`features.discovery`）和调它的页面各自认定——discovery 自己的
# `_SCHEDULE_TARGET_KIND` 是私有常量，不对外导出，这里独立声明同一个字符串。
INTENT_SCHEDULE_TARGET_KIND = "intent"

#: 左边那份菜单，**也是"这一页一共有哪几块"的唯一依据**。
#:
#: 每一项的 id 同时是三样东西，这不是巧合：
#:   ① 卡片的 `id=`（没有 JS 时 `#<id>` 就是滚过去的锚点）
#:   ② 卡片的 `data-tab=`（有 JS 时按它决定显示哪一块）
#:   ③ 各处重定向带的 `anchor=`（`_back_to_settings(anchor="mail")`）
#: tab 切换就是靠 URL 的 `#片段` 做的，所以"操作完回到那张卡片"和"操作完回到
#: 那个 tab"本来就是一件事——没有另造一套状态，也没有第二份"我在哪一块"。
#:
#: 分组只是为了让菜单扫得过来（11 项平铺太长）。**分组和卡片在 DOM 里的先后
#: 无关**：菜单是独立一份列表，想怎么排就怎么排，不用搬卡片。
SETTINGS_TAB_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "AI",
        (
            ("ai", "AI 模型连接"),
            # 2026-11-10 改名"AI 模板"：这一项下面现在挂两张卡片——
            # `id="ai-review"`（点评模板，tab id 没跟着改，一大批 anchor/
            # 测试/路由都认它，改 tab id 的代价远大于只改菜单显示文字）和
            # `id="ai-tag-templates"`（标签模板，新）。和下面"标签库"同一个
            # "一个 tab 挂多张卡片"的做法。
            ("ai-review", "AI 模板"),
            # 「标签分组」那张卡片也挂在这一项下面（它的 data-tab 也是
            # "tags"）——两张卡片是同一件事的两半，而且共用同一个"操作哪个
            # 库"的作用域。一个 tab 可以有不止一张卡片：显隐是按 data-tab
            # 的值来的，不是一项一张。
            ("tags", "标签库"),
            ("intents", "研究意图"),
        ),
    ),
    (
        "取全文",
        (
            ("extension", "浏览器扩展"),
            ("proxy", "机构代理"),
            ("sources", "数据源凭据"),
        ),
    ),
    (
        "文献",
        (
            ("citation", "引用样式"),
            ("naming", "附件命名"),
        ),
    ),
    (
        "其他",
        (
            ("mail", "邮件发送"),
            ("logs", "日志"),
        ),
    ),
)

#: 扁平的 id 清单。模板和测试都用它核对"菜单项和卡片一一对得上"。
SETTINGS_TAB_IDS: tuple[str, ...] = tuple(
    tab_id for _, tabs in SETTINGS_TAB_GROUPS for tab_id, _ in tabs
)

#: 没指定的时候进哪一块。= 菜单第一项（排在最前面的就是最常改的那几个）。
DEFAULT_SETTINGS_TAB = SETTINGS_TAB_IDS[0]


def _require_source_credential_owned(session, account_id: int, connection_id: int) -> ConnectionDTO:
    try:
        connection = get_connection(session, connection_id)
    except ConnectionNotFound:
        raise HTTPException(status_code=404, detail="连接不存在") from None
    if connection.account_id != account_id or connection.kind != SOURCE_CREDENTIAL_KIND:
        raise HTTPException(status_code=404, detail="连接不存在或不属于这个账号") from None
    return connection


def _require_ai_profile_owned(session, account_id: int, connection_id: int) -> ConnectionDTO:
    try:
        connection = get_connection(session, connection_id)
    except ConnectionNotFound:
        raise HTTPException(status_code=404, detail="连接不存在") from None
    if connection.account_id != account_id or connection.kind != AI_PROFILE_KIND:
        raise HTTPException(status_code=404, detail="连接不存在或不属于这个账号") from None
    return connection


def _require_own_proxy(session, account_id: int, proxy_id: int) -> ConnectionDTO:
    """这条机构代理是不是这个账号的。形状和上面两个一样，刻意不合并——
    三个 kind 各自是独立的概念，合成一个按 kind 分支的函数只会更难读。"""
    try:
        connection = get_connection(session, proxy_id)
    except ConnectionNotFound:
        raise HTTPException(status_code=404, detail="机构代理不存在") from None
    if connection.account_id != account_id or connection.kind != PROXY_CONNECTION_KIND:
        raise HTTPException(status_code=404, detail="机构代理不存在或不属于这个账号") from None
    return connection


def _require_own_mail_profile(session, account_id: int, profile_id: int) -> ConnectionDTO:
    """这条发信配置是不是这个账号的。形状和上面那几个一样，刻意不合并——
    四个 kind 各自是独立的概念，合成一个按 kind 分支的函数只会更难读。"""
    try:
        connection = get_connection(session, profile_id)
    except ConnectionNotFound:
        raise HTTPException(status_code=404, detail="发信配置不存在") from None
    if connection.account_id != account_id or connection.kind != MAIL_CONNECTION_KIND:
        raise HTTPException(status_code=404, detail="发信配置不存在或不属于这个账号") from None
    return connection


def _naming_rename_status(session, account_id: int) -> dict:
    """「附件命名」卡片上那一行状态——**整页渲染和轮询接口读的是同一个函数**。

    两个消费方各自拼一遍这句话的话，它们迟早会说得不一样，而不一致的那一次
    没人会发现（页面刚打开说一套、三秒后轮询回来说另一套）。

    `text` 里的数字和时间全部从那条 job 算出来（`finished_at` + `counts`），
    **没有另存一个"上次成功时间"字段**：另存一个就等于让同一件事有两个住处，
    而它们能各说各话。
    """
    pending = pending_rename_job(session, account_id=account_id)
    if pending is not None:
        return {"running": True, "text": "正在后台重整……"}
    last = last_rename_job(session, account_id=account_id)
    if last is None:
        return {"running": False, "text": ""}
    counts = last.counts or {}
    when = local_time(last.finished_at) or "？"
    parts = [f"上次成功 {when}", f"改了 {counts.get('renamed', 0)} 个"]
    #: 「没动的」要说出来：用户点完看到"改了 0 个"会以为按钮坏了，而真相往往是
    #: 名字本来就已经对了。
    if counts.get("unchanged"):
        parts.append(f"{counts['unchanged']} 个本来就对")
    return {"running": False, "text": " · ".join(parts)}


def _require_own_naming_template(session, account_id: int, template_id: int):
    """这条命名模板是不是这个账号的。**不区分"没有"和"不是你的"**，两种都回
    404——区分开的话，拿一串 id 来试就能探测别人建过几条。"""
    try:
        template = get_naming_template(session, template_id)
    except NamingTemplateNotFound:
        raise HTTPException(status_code=404, detail="命名模板不存在") from None
    if template.account_id != account_id:
        raise HTTPException(status_code=404, detail="命名模板不存在或不属于这个账号") from None
    return template


def _require_intent_owned(session, account_id: int, intent_id: int) -> IntentDTO:
    try:
        intent = get_intent(session, intent_id)
    except IntentNotFound:
        raise HTTPException(status_code=404, detail="研究意图不存在") from None
    if intent.account_id != account_id:
        raise HTTPException(status_code=404, detail="研究意图不存在或不属于这个账号") from None
    return intent


def _back_to_settings(
    error: str | None = None,
    *,
    notice: str | None = None,
    tag_library_id: int | None = None,
    edit_panel: str | None = None,
    anchor: str | None = None,
) -> RedirectResponse:
    """回设置页。

    `anchor` = 回到哪一块（= `SETTINGS_TAB_IDS` 里的一个 id）。**每条路由都要
    带**：设置页是左菜单 + tab，不带的话用户每存一次都被扔回默认那一块。值从
    路由自己的路径前缀来（`/settings/ai-profiles/...` → `ai`），有一条测试钉住
    "这个文件里出现的每个 anchor 都是菜单上真有的那几个"。

    `tag_library_id` 是给「标签」那一块用的：它是设置页上唯一一块**库级**的内容
    （标签池本身就是库内范围，见下面 `_require_own_library`），操作完要回到同一
    个库，而不是弹回默认库。
    """
    url = "/settings"
    params = {}
    if error:
        params["error"] = error
    if notice:
        params["notice"] = notice
    if tag_library_id is not None:
        params["tag_library_id"] = str(tag_library_id)
    # 存失败了要让那一块**继续展开着**，不然用户填的东西连错在哪都看不见
    # （错误提示在页面顶部，而那张卡片在中间）。
    #
    # 值是那一块的 DOM id（`tpl-edit-3` / `tok-new`），**不是某张卡片自己的
    # 记录 id**——所以 9 张卡片共用这一个参数，加一张卡片不用在这里加一行。
    if edit_panel:
        params["edit"] = edit_panel
    if params:
        url += "?" + "&".join(f"{key}={quote(value)}" for key, value in params.items())
    if anchor:
        url += f"#{anchor}"
    return RedirectResponse(url, status_code=303)


def _require_own_library(session, account_id: int, library_id: int) -> int:
    """这个库归不归你。不是你的就 404，不区分"没有"和"不是你的"。

    和 `app/pages/library` 里那个 `_require_library` 是同一件事的两份实现——
    **刻意不复用**：禁止跨 page 模块 import（架构硬约束），而这里的入口形状也
    不一样（设置页收的是裸 `library_id`，文献库页收的是 `<slug>-<id>` 这种
    URL 片段）。两边都只是 `resolve_scope` 外面包一层 404。
    """
    try:
        resolve_scope(session, account_id=account_id, library_id=library_id)
    except LibraryNotFound:
        raise HTTPException(status_code=404, detail="文库不存在或你不是它的成员") from None
    return library_id


def _pick_tag_library(session, account_id: int, requested: int | None) -> tuple[list, int | None]:
    """挑出「标签」那一块要操作哪个库。

    ★ **标签操作不能跨库，所以这里必须选一个库。** 标签是库内实体：
    `tags` 上是 `UNIQUE(library_id, name)`、`work_tags` 自己也带 `library_id`，
    而 `merge_tags` 第一件事就是逐个检查 `tag.library_id != library_id` 并拒绝。
    合并之后那个标签只能活在一个库里，另一个库的文献挂不上它——"跨库合并"不是
    没做，是无法表达（`features/tag_grouping/README.md` 的刻意裁剪表里也写着）。

    没指定就用第一个库（`list_libraries_for_account` 已经排好序）。指定了就
    校验归属——否则换个 `library_id` 就能读到别人库里的标签名。
    """
    libraries = list_libraries_for_account(session, account_id)
    if requested is not None:
        return libraries, _require_own_library(session, account_id, requested)
    return libraries, libraries[0].id if libraries else None


def _tag_group_context(session, library_id: int | None, tags) -> dict:
    """「标签分组」那张卡片 + 标签行上那个分组勾选面板要的东西。

    整页上下文和"合并/分组完回的那个片段"都要用它——抄两份的话加一个键只会
    改到一处。

    多对多之后这里出**两个方向**的映射，各自一条查询（挂在 `TagDTO` 上的话
    每次 `list_tags` 都带一个 N+1）：

      · `tag_group_ids`    标签 → 它属于哪些组（标签行上那串灰字、那一行的勾选面板）
      · `group_member_ids` 组 → 它有哪些标签（组那一行的计数、组的成员勾选面板）

    「未分组」的判据是"**不属于任何一个已知组**"，不是"零条成员关系"：万一有
    一条指向已经删掉的组，那个标签要照样被算成未分组，而不是从两边都消失
    （和文献库页侧栏同一条，§46.6）。
    """
    groups = (
        list_tag_groups(session, library_id=library_id, include_disabled=True)
        if library_id is not None
        else []
    )
    known = {group.id for group in groups}
    member_map = (
        list_group_member_ids(session, library_id=library_id) if library_id is not None else {}
    )
    raw = list_tag_group_ids(session, library_id=library_id) if library_id is not None else {}
    # 只留"已知组"那一半（停用的组也算已知——设置页是 include_disabled=True）
    tag_groups_map = {
        tag_id: tuple(gid for gid in gids if gid in known) for tag_id, gids in raw.items()
    }
    ungrouped = sum(1 for tag in tags if not tag_groups_map.get(tag.id))
    return {
        "tag_groups": groups,
        "tag_group_counts": {group.id: len(member_map.get(group.id, ())) for group in groups},
        "tag_group_names": {group.id: group.name for group in groups},
        "tag_group_ids": tag_groups_map,
        "group_member_ids": member_map,
        "tag_ungrouped_count": ungrouped,
    }


def _tag_palette() -> list[tuple[str, str]]:
    """调色板下拉里的选项。整页上下文和合并完回的那个片段都要用它——抄两份的话
    改了 `app/shell/tagcolors` 只会改到一处。"""
    return [(name, TAG_COLOR_LABELS.get(name, name)) for name in TAG_COLOR_PALETTE]


def _settings_context(
    *,
    session,
    account: AccountDTO,
    error: str | None,
    notice: str | None,
    log_min_level: str | None,
    log_search: str | None,
    new_api_token: str | None = None,
    tag_library_id: int | None = None,
    tag_proposals: tuple = (),
    tag_proposal_kind: str | None = None,
    tag_proposal_error: str | None = None,
    review_proposal: dict | None = None,
    tag_template_proposal: dict | None = None,
    edit_panel: str | None = None,
) -> dict:
    """设置页的整份上下文。

    抽出来是因为"生成扩展令牌"那条路由**不能重定向**：明文令牌只在创建那一次
    存在（库里只有哈希），走 `?notice=<明文>` 会把它写进浏览器历史和服务端访问
    日志。所以那条路由直接渲染这一页并把明文塞进 `new_api_token`，代价是刷新会
    重发表单（会多发一个令牌，但那是用户自己点的，且可以单独吊销）。
    """
    libraries, tag_library_id = _pick_tag_library(session, account.id, tag_library_id)
    tags = (
        list_tags(session, library_id=tag_library_id, include_disabled=True)
        if tag_library_id is not None
        else []
    )
    tag_counts = {tag.id: len(list_work_ids_for_tag(session, tag.id)) for tag in tags}
    # 每个标签现在显示成什么颜色（自定义优先，否则按名字 hash）+ 可选的调色板。
    # 和文献库页侧栏用的是 `app/shell/tagcolors` 同一份规则——不然这边选的色
    # 那边显示不出来。
    tag_color_classes = {tag.id: tag_color_class(tag.name, tag.color) for tag in tags}

    # AI 标签语言是**账号级**的（和下面那个库级的标签池不一样）：它约束的是
    # "以后 AI 产出的标签用什么语言"，跨库共用一个答案。
    current_tag_language = tag_language(session, account.id)
    review_templates = list_review_templates(session, account_id=account.id)
    tag_templates = list_tag_templates(session, account_id=account.id)

    current_style = resolve_citation_style(session, account_id=account.id)
    naming_templates = list_naming_templates(session, account_id=account.id)
    proxies = list_proxies(session, account.id)
    active = active_proxy(session, account.id)
    connections = list_source_credentials(session, account_id=account.id)
    ai_profiles = list_ai_profiles(session, account_id=account.id)
    intents = list_intents(session, account_id=account.id)
    intent_latest_versions = {}
    for intent in intents:
        versions = list_intent_versions(session, intent.id)
        intent_latest_versions[intent.id] = versions[0] if versions else None
    intent_schedules = {
        schedule.target_id: schedule
        for schedule in list_schedules(session, account_id=account.id)
        if schedule.target_kind == INTENT_SCHEDULE_TARGET_KIND
    }
    #: 每条意图最近一次「去发现」跑成什么样。2026-11-02 从首页搬过来的
    #: （`app/pages/home/` 整个删了，用户：「去掉首页」）——这是那张页面上
    #: **唯一一样设置页没有的信息**，不搬过来删页就是净损失（③.4 同一条教训：
    #: 删页之前先把页上独有的信息搬走）。
    #: 逐条查而不是一条 IN：意图数量级和 AI 连接一样小（个位数），和上面
    #: `intent_latest_versions` 同一个权衡。
    intent_latest_runs = {}
    for intent in intents:
        runs = list_discovery_runs(session, intent_id=intent.id, limit=1)
        intent_latest_runs[intent.id] = runs[0] if runs else None
    # ★ 整页上下文**不读日志文件**。原来每次渲染设置页都要把整份 app.log
    # 解析一遍（`list_entries` 是读完全文再倒序切片的），哪怕根本没人看这张
    # 卡片——用户的原话是"直接显示日志非常的啥……会显著拖慢 loading"。
    # 现在日志条目走 `GET /settings/logs/fragment`，只在用户展开那张卡片时拉。
    log_min_level = log_min_level or None
    log_search = log_search or None
    return {
            "active_nav": "settings",
            # 左边那份菜单 + 默认进哪一块。模板只读它，不自己列卡片名字——
            # 列两份的话加一张卡片只会改到一处，于是那张卡片在菜单上不存在。
            "settings_tab_groups": SETTINGS_TAB_GROUPS,
            "default_settings_tab": DEFAULT_SETTINGS_TAB,
            "styles": sorted(list_styles()),
            "current_style": current_style,
            "naming_templates": naming_templates,
            # 生效的那一条（= 上传时真正会用的）。0 = 一条都没有 / 都没生效，
            # 那就是"保留原始文件名"。模板拿它和 row.id 比来决定 ★ 画在哪行。
            "active_naming_id": next((row.id for row in naming_templates if row.is_active), 0),
            # 每条模板在一条**固定的假记录**上渲染出来是什么样（`preview_naming`）。
            # 用假数据是因为用户填模板时手上没有文献，而且一条固定示例让几条
            # 模板的效果可以横着比。
            "naming_previews": {row.id: preview_naming(row.pattern) for row in naming_templates},
            # 占位名 → 一句人话。**清单只有一处定义**（`caps/bibformats`），
            # 页面不自己抄一份——抄了就会和上传时真能填出来的那些漂。
            "naming_key_hints": NAMING_KEY_HINTS,
            # 「重整已有附件」那一行。轮询接口读的是同一个函数，见它的 docstring。
            "naming_rename": _naming_rename_status(session, account.id),
            "proxies": proxies,
            # 生效的那条（= 取件真正会用的）。0 = 一条都没有，模板拿它和
            # `proxy.id` 比来决定 ★ 画在哪一行。
            "active_proxy_id": active.id if active else 0,
            # 地址模板埋在 config 这个自由 dict 里，统一经 `proxy_template_of`
            # 取出来，模板那边不碰 config 的结构。
            "proxy_templates": {row.id: proxy_template_of(row) for row in proxies},
            "proxy_status": proxy_test_status(session, account.id),
            "institution_total": institution_count(),
            **_mail_context(session, account.id),
            "connections": connections,
            "sources": sorted(SOURCES),
            "ai_profiles": ai_profiles,
            "ai_providers": sorted(PROVIDERS),
            "intents": intents,
            "intent_latest_versions": intent_latest_versions,
            "intent_schedules": intent_schedules,
            "intent_latest_runs": intent_latest_runs,
            "error": error,
            "notice": notice,
            "log_levels": LOG_LEVELS,
            "log_min_level": log_min_level or "",
            "log_search": log_search or "",
            "api_tokens": list_api_tokens(session, account_id=account.id),
            "new_api_token": new_api_token,
            "libraries": libraries,
            "tag_library_id": tag_library_id,
            "tags": tags,
            "tag_counts": tag_counts,
            **_tag_group_context(session, tag_library_id, tags),
        "tag_color_classes": tag_color_classes,
        "tag_language": current_tag_language,
        # AI 刚编译出来的那份要求（**没落库**）。模板行按 template_id 认领它，
        # 填进输入框等用户确认——`template_id=0` 是"新建"那一行。只有没 JS 的
        # 那条路会用到它（有 JS 的话 fetch 回来直接填框，不重渲染整页）。
        "review_proposal": review_proposal,
        "review_templates": review_templates,
        # 「这段要求是 AI 写的吗 / 描述后来改过吗」——判定在 domain 一处定义，
        # 模板只读结果（见 domain/ai_reviews.instruction_is_stale 的 docstring）。
        "review_ai_written": {t.id: instruction_is_ai_written(t) for t in review_templates},
        "review_stale": {t.id: instruction_is_stale(t) for t in review_templates},
        # 哪一块内嵌编辑面板一开始就是展开的（值 = 那一块的 DOM id）。有 JS
        # 时「编辑」/「＋」自己开关，这个值只为**没有 JS**那条路和"存失败了
        # 重新渲染"服务。整页**一次只开一块**，所以它是一个值而不是一个集合。
        "edit_panel": edit_panel,
        "review_template_max": MAX_REVIEW_TEMPLATES,
        "review_selected_count": sum(1 for t in review_templates if t.enabled),
        # AI 标签模板——理由同上面那组 review_*，供 `ai-tag-templates` 卡片用。
        "tag_template_proposal": tag_template_proposal,
        "tag_templates": tag_templates,
        "tag_template_ai_written": {t.id: tag_instruction_is_ai_written(t) for t in tag_templates},
        "tag_template_stale": {t.id: tag_instruction_is_stale(t) for t in tag_templates},
        "tag_template_max": MAX_TAG_TEMPLATES,
        "tag_template_selected_count": sum(1 for t in tag_templates if t.enabled),
        "tag_language_labels": TAG_LANGUAGE_LABELS,
        "tag_palette": _tag_palette(),
            "tags_by_id": {tag.id: tag for tag in tags},
            "tag_proposals": tag_proposals,
            "tag_proposal_kind": tag_proposal_kind,
            # 提案失败的话写在那一块自己身上，不写页面顶部的全局横幅——
            # 标签卡片在页面中间，滚回去看一条横幅没道理。
            "tag_proposal_error": tag_proposal_error,
    }


@router.get("/settings", response_class=HTMLResponse)
def settings_view(
    request: Request,
    error: str | None = None,
    notice: str | None = None,
    log_min_level: str | None = None,
    log_search: str | None = None,
    tag_library_id: int | None = None,
    edit: str | None = None,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "settings/index.html",
        _settings_context(
            session=session,
            account=account,
            error=error,
            notice=notice,
            log_min_level=log_min_level,
            log_search=log_search,
            tag_library_id=tag_library_id,
            edit_panel=edit,
        ),
    )


@router.post("/settings/extension/tokens/create", response_class=HTMLResponse)
def create_extension_token_route(
    request: Request,
    name: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """给浏览器扩展发一个访问令牌。

    **直接渲染，不重定向**：`create_api_token` 返回的明文只有这一次能拿到
    （库里只存哈希），重定向会把它带进 URL → 浏览器历史 + 访问日志。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _, plaintext = create_api_token(session, account.id, name=name.strip() or "浏览器扩展")
    session.commit()
    return templates.TemplateResponse(
        request,
        "settings/index.html",
        _settings_context(
            session=session,
            account=account,
            error=None,
            notice="令牌已生成。**现在就复制**——离开这一页之后就看不到了。",
            log_min_level=None,
            log_search=None,
            new_api_token=plaintext,
        ),
    )


@router.post("/settings/extension/tokens/{token_id}/revoke")
def revoke_extension_token_route(
    token_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """吊销一个令牌。装了这个令牌的那台浏览器下一次轮询就会收到 401。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        revoke_api_token(session, token_id, account_id=account.id)
    except TokenNotFound:
        return _back_to_settings(error="这个令牌不存在", anchor="extension")
    session.commit()
    return _back_to_settings(notice="令牌已吊销", anchor="extension")


@router.post("/settings/citation-style")
def save_citation_style_route(
    style: str = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    if style not in list_styles():
        raise HTTPException(status_code=400, detail=f"不支持的引用样式：{style!r}")

    set_default_citation_style(session, account_id=account.id, style=style)
    return _back_to_settings(anchor="citation")


# ---- 附件命名：列表 + 一条生效（§39.G） ------------------------------------
#
# 2026-10-23 从「一个输入框存一条模板」改成这个形状（用户 2026-10-22：
# 「附件命名也是一样的格式」）。存法是 `domain/naming` 的一张小表——它**不是**
# 一条"连接"（没有外部端点、没有凭据），所以没有往 `domain/connections` 的
# `kind` 上塞；也放不进 `domain/settings`（一个 key 对一个值，装不了列表）。
#
# 这张表上**没有 `enabled`**：命名模板的"能不能用"和"是不是现在用的那条"是同
# 一个问题（没有退路链、也不该有），所以只有 ★ 一种标记，不是两种（§39.G1 的
# 前提在这里不成立）。
#
# **固定路径段的路由声明在 `{template_id}` 那几条前面**（§46.10 J15）。


@router.post("/settings/naming-templates")
def create_naming_template_route(
    name: str = Form(""),
    pattern: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """加一条命名模板。**第一条直接生效**（和机构代理一样：刚建的时候手上只有
    这一条，还要再点一次"设为生效"是白要一步）。

    pattern 里有不认识的占位时，`caps.template.validate_bracket_template` 抛
    `UnknownPlaceholder`，它的消息本来就是"模板里有不认识的占位：[...]；可用的
    是 [...]"这种可读文案，原样显示就行。**在保存这一刻拒**，而不是等几天后
    上传附件时才发现名字写错了。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        add_naming_template(session, account_id=account.id, name=name, pattern=pattern)
    except (TemplateError, ValueError) as error:
        # 带着 edit= 回来，让新建那一块**继续开着**，否则用户填的全没了（§39.D6）
        return _back_to_settings(str(error), edit_panel="naming-new", anchor="naming")
    return _back_to_settings(notice="加好了", anchor="naming")


@router.post("/settings/naming-templates/clear-active")
def clear_active_naming_template_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """一条都不生效 = **保留用户上传时的原始文件名**。

    这不是"关掉一个功能"，它本身就是一个合理的选择（而且是默认的那个），所以
    给了一个明确的出口——不然用户只能把模板删掉才能回到不改名。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    clear_active_naming_template(session, account_id=account.id)
    return _back_to_settings(notice="以后上传的附件保留原始文件名", anchor="naming")


@router.post("/settings/naming-templates/rename-existing")
def rename_existing_attachments_route(
    confirm: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """按**现在生效**的那条模板，把已有附件的名字重整一遍。排队，worker 去跑。

    ★ 要 `confirm`（§10.4：不可撤销的要拦一道）。这件事**技术上**是可撤销的
    ——原名存在 `attachments.original_filename` 里，把生效模板清掉再点一次就
    全部还原——但界面上没有一个写着"撤销"的按钮，所以对用户来说它仍然是一次
    说不清怎么回头的全账号批量改动。等哪天真做了那个按钮，这道确认可以去掉。

    ★ **不在请求里跑**：一个账号可能有上万个附件，同步跑完就是用户点一下按钮
    然后浏览器转圈几分钟，而这期间 SQLite 的写锁攥在手里，别人点什么都卡
    （§12.2 记过这个真实事故）。用户的原话就是「背景里面做」。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if confirm != "true":
        return _back_to_settings("要先勾上确认，才会对已有附件改名", anchor="naming")
    if pending_rename_job(session, account_id=account.id) is not None:
        #: 已经有一次在跑。再排一条不会更快，只会让两条 job 互相覆盖对方刚写
        #: 好的名字，而最后谁赢取决于时序。
        return _back_to_settings("已经有一次重整在跑了，等它跑完", anchor="naming")
    enqueue_rename_to_template(session, account_id=account.id)
    return _back_to_settings(notice="排好队了，正在后台重整", anchor="naming")


@router.get("/settings/naming-templates/rename-progress")
def rename_progress_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
) -> JSONResponse:
    """后台重整跑到哪了——给卡片上那一行做局部刷新用。

    形状照 `/l/{slug_and_id}/fulltext/states`（§16.3）：很窄的只读接口，
    页面每几秒拉一次、**只改那一个 `<span>`**，不碰页面其它任何部分。用户的
    原话是「局部刷新」。

    ★ 2026-10-30 轮询收口时**没有**把它并进 `/activity`，理由是它答的不是
    「跑完了吗」而是「这张卡片现在该显示什么」——它还管着跑完了把按钮放出来。
    那是页面特有的渲染，不会随着 job kind 变多而变多，所以不是重复。节奏归
    `base.html` 那个调度器管，这里只提供探针。

    ★ 未登录回 401 + 一句话，**不回登录页的 HTML**：后者会被原样塞进那个 span
    里（和 `/settings/logs/fragment` 同一条，§33.6）。
    """
    if account is None:
        raise HTTPException(status_code=401, detail="请先登录")
    return JSONResponse(_naming_rename_status(session, account.id))


@router.post("/settings/naming-templates/{template_id}/update")
def update_naming_template_route(
    template_id: int,
    name: str = Form(""),
    pattern: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改名字和 pattern。**生效不在这儿改**——它有自己的按钮（§42.3②）。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_naming_template(session, account.id, template_id)
    try:
        edit_naming_template(session, template_id=template_id, name=name, pattern=pattern)
    except (TemplateError, ValueError) as error:
        return _back_to_settings(
            str(error), edit_panel=f"naming-edit-{template_id}", anchor="naming"
        )
    return _back_to_settings(notice="改好了", anchor="naming")


@router.post("/settings/naming-templates/{template_id}/set-active")
def set_active_naming_template_route(
    template_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把这一条设成生效的那条（原来那条自动让位）。**传目标，不是翻转**（§39.G2）。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_naming_template(session, account.id, template_id)
    set_active_naming_template(session, template_id)
    return _back_to_settings(anchor="naming")


@router.post("/settings/naming-templates/{template_id}/delete")
def delete_naming_template_route(
    template_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删掉一条。**不要勾确认**（§10.4 可撤销的不拦）：删错了把 pattern 再填一遍
    就是了，**已经上传的附件一个都不会改名**（名字是上传那一刻定的）。

    删掉生效的那条之后就没有生效的了 = 回到保留原始文件名。不替用户顺手把别的
    一条顶上去——他可能就是想暂时不改名。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_naming_template(session, account.id, template_id)
    name = delete_naming_template(session, template_id)
    return _back_to_settings(notice=f"删掉了「{name}」", anchor="naming")


#: 加密方式的中文标签。**键必须覆盖 `SECURITY_MODES` 的全部**——adapter 那边
#: 加了一种而这里漏了的话，那种方式在页面上**根本选不到**，而且没有任何报错。
#: 认不出来的就用原名显示（宁可丑，不要消失），测试里钉住了覆盖率。
_SECURITY_LABELS = {"starttls": "STARTTLS", "ssl": "SSL/TLS", "none": "不加密"}


def _mail_context(session, account_id: int) -> dict:
    """SMTP 卡片要的几项。

    ★ **密码永远不进上下文**——页面上那个框一直是空的，留空 = 不改原来那个。
    把密码回填到 HTML 里等于让任何能看到这个页面的人（或者浏览器的
    「查看源代码」）拿到它。所以这里只给 `has_secret`（有没有存过），
    不给密码本身。
    """
    profiles = list_mail_profiles(session, account_id)
    active = active_mail_profile(session, account_id)
    return {
        "mail_profiles": profiles,
        # 生效的那条（= 发信真正会用的）。0 = 一条都没有 / 都没生效，那就是
        # 发不出信。模板拿它和 `profile.id` 比来决定 ★ 画在哪一行。
        "active_mail_id": active.id if active else 0,
        # 五个字段埋在 config 这个自由 dict 里，统一经 `mail_config_of` 取出来，
        # 模板那边不碰 config 的结构（和代理那张的 `proxy_templates` 同一个做法）。
        "mail_configs": {row.id: mail_config_of(row) for row in profiles},
        # 下拉里的加密方式**从 adapter 的清单来**，不在模板里写死一份——
        # 写死的那份会和 adapter 真支持的那些漂。
        "mail_security_modes": [(mode, _SECURITY_LABELS.get(mode, mode)) for mode in SECURITY_MODES],
    }


# ---- 邮件发送：列表 + 一条生效（§39.G） ------------------------------------
#
# 2026-10-23 从「一个账号恰好一条」改成这个形状（用户：「邮件发送也是一样，
# 都按照一个逻辑」）。为什么「用哪个发」不是又一个要问的问题，见
# `features/mail_delivery` 的 docstring 和 README。
#
# **零数据迁移**：老代码建行时就是 `enabled=True` + `is_default=True`，所以
# 库里已有的每一条本来就满足「生效的那条」的条件。四张卡片里只有这一张不用
# 迁移（机构代理那条要从 `domain/settings` 搬家）。
#
# 这里**没有** `/settings/mail-profiles/<固定段>` 这种路由，所以不存在
# §46.10 J15 那个声明顺序的坑（代理那边有 `/test`、`/search`、`/status`，
# 必须声明在 `{proxy_id}` 前面）。「测一下」在这张卡片上是按行给的，所以它的
# 路径是 `/{profile_id}/test`，和路径参数不同位，撞不上。


@router.post("/settings/mail-profiles")
def create_mail_profile_route(
    name: str = Form(""),
    host: str = Form(""),
    port: str = Form(""),
    username: str = Form(""),
    from_addr: str = Form(""),
    security: str = Form("starttls"),
    password: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """加一条发信配置。名字留空就用主机名兜底。

    **这个账号的第一条自动生效**，否则只配一个邮箱的人加完会发现信发不出去，
    而页面上看不出是少做了「设为生效」这一步。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        add_mail_profile(
            session,
            account_id=account.id,
            name=name,
            host=host,
            port=int(port) if port.strip().isdigit() else None,
            username=username,
            from_addr=from_addr,
            security=security,
            password=password or None,
        )
    except AppError as exc:
        # 带着 edit= 回来，让新建那一块**继续开着**，否则用户填的东西全没了（§39.D6）
        return _back_to_settings(str(exc), edit_panel="mail-new", anchor="mail")
    return _back_to_settings(notice="加好了", anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/update")
def update_mail_profile_route(
    profile_id: int,
    name: str = Form(""),
    host: str = Form(""),
    port: str = Form(""),
    username: str = Form(""),
    from_addr: str = Form(""),
    security: str = Form("starttls"),
    password: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改这一条的名字和那五个字段。

    ★ **密码留空 = 不动已经存着的那个。** 页面上那个框永远是空的（我们不回填
    密码），把空串当「清空」会让用户每改一次端口就把密码弄丢。要清掉得点面板里
    那个「清掉存着的密码」勾选框（它传 `password=""`，一个**明确**的空值）。

    **`enabled` / 生效不在这儿改**——它们各有自己的按钮（§42.3②/§49）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_mail_profile(session, account.id, profile_id)
    try:
        update_mail_profile(
            session,
            account_id=account.id,
            profile_id=profile_id,
            name=name,
            host=host,
            port=int(port) if port.strip().isdigit() else None,
            username=username,
            from_addr=from_addr,
            security=security,
            password=password if password else None,
        )
    except AppError as exc:
        return _back_to_settings(
            str(exc), edit_panel=f"mail-edit-{profile_id}", anchor="mail"
        )
    return _back_to_settings(notice="改好了", anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/clear-password")
def clear_mail_password_route(
    profile_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """清掉这一条存着的密码（有些内网中继不要认证）。

    **单独一条路由，不是编辑表单里的一个空值**：那个密码框永远是空的，所以
    「我没打算改」和「我要清掉」在同一个表单里长得一模一样。要把它们分开，
    「清掉」就必须是一个**独立的、用户明确按下去的动作**。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    profile = _require_own_mail_profile(session, account.id, profile_id)
    config = mail_config_of(profile)
    update_mail_profile(
        session,
        account_id=account.id,
        profile_id=profile_id,
        name=profile.name,
        host=config["host"],
        port=int(config["port"]) if str(config["port"]).strip().isdigit() else None,
        username=config["username"],
        from_addr=config["from_addr"],
        security=config["security"],
        password="",
    )
    return _back_to_settings(notice="密码清掉了", anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/toggle")
def toggle_mail_profile_route(
    profile_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """启用 / 停用——**目标值从表单来，不是「翻一下」**（§39.G2）。

    为什么不能在服务端翻：见 `toggle_source_credential_route`。§49 那一轮四个
    按钮就是栽在这上面的，而且单次点击看着完全正常，两周都没人发现。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_mail_profile(session, account.id, profile_id)
    set_mail_profile_enabled(
        session, account_id=account.id, profile_id=profile_id, enabled=enabled
    )
    return _back_to_settings(anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/set-active")
def set_active_mail_profile_route(
    profile_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把这一条设成生效的那条（原来那条自动让位）。同样是传目标，不是翻转。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_mail_profile(session, account.id, profile_id)
    set_active_mail_profile(session, account_id=account.id, profile_id=profile_id)
    return _back_to_settings(anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/test")
def test_mail_profile_route(
    profile_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """「测一下」：连一次、登一次、校验发件人，**不发信**。

    ★ **按行给的**，和机构代理那张卡片不一样：SMTP 凭据本来就在服务端，所以
    这一条服务端自己就能做。代理那条必须交给浏览器扩展（代理会话在用户自己的
    浏览器里），而扩展那条命令循环是**账号级**的、没有载体能带「刚才测的是
    哪一行」（§52.6）。

    失败**不是 4xx**：测不通是"这次没测通"，不是页面坏了（和取件那边同一套）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_mail_profile(session, account.id, profile_id)
    try:
        result = check_mail_profile(session, account_id=account.id, profile_id=profile_id)
    except (MailNotConfigured, SmtpError) as exc:
        return _back_to_settings(str(exc), anchor="mail")
    if not result.ok:
        return _back_to_settings(result.message, anchor="mail")
    return _back_to_settings(notice=result.message, anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/delete")
def delete_mail_profile_route(
    profile_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删掉一条。

    **不要勾确认**（§10.4 可撤销的不拦）。这一条是四张卡片里最接近边界的——
    删掉之后库里那个应用密码就没了，而应用密码在 Gmail/Outlook 那边只显示
    一次。考虑过加确认框，没加：另外两张同样存着凭据的卡片（AI 连接、数据源
    凭据）都不拦，单独给这一张加一道闸只会让「什么时候要确认」变得没规律；
    而真正不可撤销的是「数据没了」（删一个标签会把它和几十篇文献的关联一起
    带走，那张卡片因此要勾确认），这里丢的是一个用户**自己随时能再生成**的
    凭据。代价写在按钮的 `title` 上，让他在按之前就看见。

    删掉生效的那条之后，发信会自己退到别的启用着的那条——不替用户补一条上去。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_mail_profile(session, account.id, profile_id)
    name = delete_mail_profile(session, account_id=account.id, profile_id=profile_id)
    return _back_to_settings(notice=f"删掉了「{name}」", anchor="mail")


# ---- 机构代理：列表 + 一条生效（§39.G） ------------------------------------
#
# 2026-10-23 从「一个输入框存一条模板」改成这个形状，照真实 Paperpile 的
# Proxy connection（它也是一行一条 + Set as default）。存法见
# `features/fulltext.PROXY_CONNECTION_KIND` 上面那段。
#
# **固定路径段的路由声明在 `{proxy_id}` 那几条前面**（§46.10 J15）：FastAPI 按
# 声明顺序匹配，反过来的话 `/settings/proxies/test` 会先撞上路径参数、422。


@router.get("/settings/proxies/search", response_class=HTMLResponse)
def search_institutions_route(
    request: Request,
    q: str = "",
    account: AccountDTO | None = Depends(current_account),
):
    """机构清单的搜索结果片段（`caps/proxylist`，1002 所学校）。

    **按需拉，不整页渲染**：1002 条铺进每一次 `/settings` 要多发近 90 KB，而
    绝大多数时候没人点开那个选择框——和日志卡片那条教训是同一个（§33.6）。
    """
    if account is None:
        # 片段的「未登录」不该回登录页的 HTML——它会被原样塞进那个 div 里。
        return HTMLResponse("请先登录", status_code=401)
    return templates.TemplateResponse(
        request,
        "settings/_proxy_picks.html",
        {"picks": search_institutions(q), "query": q},
    )


@router.post("/settings/proxies")
def create_proxy_route(
    name: str = Form(""),
    template: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """加一条机构代理。名字留空就用地址里的主机名兜底。

    存的就是学校图书馆给的那条带 `$@` 的地址（`$@` 代表文章地址）。这里只做
    「有没有 `$@`」这一道格式检查——通不通要连上去才知道，那是「测一下」的事。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        add_proxy(session, account_id=account.id, name=name, template=template)
    except ValueError as error:
        # 带着 edit= 回来，让新建那一块**继续开着**，否则用户填的东西全没了（§39.D6）
        return _back_to_settings(str(error), edit_panel="proxy-new", anchor="proxy")
    return _back_to_settings(notice="加好了", anchor="proxy")


@router.post("/settings/proxies/test")
def test_proxy_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """「测一下」：用**用户自己的浏览器**连一次代理的探针页，看落在哪儿。

    和 Paperpile 的 `Test proxy` 同一回事。服务端自己去连没有意义——代理会话
    （EZproxy 的 cookie）在用户浏览器的 profile 里，服务端这边一个字节都没有，
    连过去只会看到登录页。所以这里只是**开一条任务**，真正跑的是浏览器扩展。

    **测的是生效的那一条**，结果也落在它身上。和 Paperpile 每行一个
    `Test proxy` 不一样——我们这条探针走的是扩展那条**账号级**的命令循环
    （`/pending` → `/next` → `open_hidden` → `/observe`），回报里没有地方带
    「刚才测的是哪一条」，而 trace 的 source_url 是脱敏存的（§18.10②）取不回来。
    要做成每行一个，得先给那条循环加一个载体，是单独一件事。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    return _back_to_settings(
        notice=start_proxy_test(session, account_id=account.id), anchor="proxy"
    )


@router.get("/settings/proxies/status")
def proxy_status_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """代理测试的状态，给页面轮询用（和文献库卡片那条 `/fulltext/states` 同一个意思）。

    测试是交给扩展去跑的，几秒到半分钟才有结果。没有这条的话用户点完只能自己
    一遍遍刷新页面。
    """
    if account is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    status = proxy_test_status(session, account.id)
    return JSONResponse(
        {
            "label": status.label,
            "running": status.running,
            "ok": status.ok,
            "tested_at": status.tested_at,
        }
    )


@router.post("/settings/proxies/login")
def login_proxy_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """「去登录」：和「测一下」走的是同一条命令循环，唯一区别是扩展开的是
    **真实可见**的标签页，让人在上面走完 SSO（`start_proxy_login` 的 docstring
    有完整说明）。

    以前这里没有路由——模板里直接是一个裸 `<a href=... target=_blank>`，点开的
    标签页不归任何 job 管，登完也没人关。现在走 job，标签页的开/关复用单篇
    文章卡片「去解决」早就验证过的那套生命周期。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    return _back_to_settings(
        notice=start_proxy_login(session, account_id=account.id), anchor="proxy"
    )


@router.get("/settings/proxies/login-status")
def proxy_login_status_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """「去登录」是不是还在等扩展开标签页/等用户登完，给页面轮询用。

    登完之后的结论（通没通、落在哪儿）**不在这条里**——它和「测一下」写的是
    同一个住处（`_finish_proxy_test` 两边共用），页面直接去刷 `/settings/
    proxies/status` 拿那句话就行，不用这里重复一份。
    """
    if account is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse({"running": proxy_login_running(session, account.id)})


@router.post("/settings/proxies/{proxy_id}/update")
def update_proxy_route(
    proxy_id: int,
    name: str = Form(""),
    template: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改名字和地址。

    **`enabled` / 生效不在这儿改**——它们各有自己的按钮。混进来的话，用户只改了
    个名字就会悄悄把它停用掉、或者从生效上摘下来（§42.3② 踩过的同款）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_proxy(session, account.id, proxy_id)
    try:
        update_proxy(
            session, account_id=account.id, proxy_id=proxy_id, name=name, template=template
        )
    except ValueError as error:
        return _back_to_settings(
            str(error), edit_panel=f"proxy-edit-{proxy_id}", anchor="proxy"
        )
    return _back_to_settings(notice="改好了", anchor="proxy")


@router.post("/settings/proxies/{proxy_id}/toggle")
def toggle_proxy_route(
    proxy_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """启用 / 停用——**目标值从表单来，不是「翻一下」**（§39.G2）。

    为什么不能在服务端翻：见 `toggle_source_credential_route`。§49 那一轮四个
    按钮就是栽在这上面的，而且单次点击看着完全正常，两周都没人发现。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_proxy(session, account.id, proxy_id)
    set_proxy_enabled(session, account_id=account.id, proxy_id=proxy_id, enabled=enabled)
    return _back_to_settings(anchor="proxy")


@router.post("/settings/proxies/{proxy_id}/set-active")
def set_active_proxy_route(
    proxy_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把这一条设成生效的那条（原来那条自动让位）。同样是传目标，不是翻转。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_proxy(session, account.id, proxy_id)
    set_active_proxy(session, account_id=account.id, proxy_id=proxy_id)
    return _back_to_settings(anchor="proxy")


@router.post("/settings/proxies/{proxy_id}/delete")
def delete_proxy_route(
    proxy_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删掉一条。**不要勾确认**：删错了从清单里再挑一次就行（§10.4 可撤销的不拦），
    和删标签那种「关联一起没了、没法撤销」不是一回事。

    删掉生效的那条之后，取件会自己退到别的启用着的那条——不替用户补一条上去，
    他可能就是想暂时不走代理。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_proxy(session, account.id, proxy_id)
    name = delete_proxy(session, account_id=account.id, proxy_id=proxy_id)
    return _back_to_settings(notice=f"删掉了「{name}」", anchor="proxy")


@router.post("/settings/connections/create")
def create_source_credential_route(
    source: str = Form(...),
    name: str = Form(...),
    mailto: str = Form(""),
    api_key: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    if source not in SOURCES:
        raise HTTPException(status_code=400, detail=f"不支持的来源：{source!r}")
    if not name.strip():
        return _back_to_settings("连接名不能为空", edit_panel="src-new", anchor="sources")

    try:
        create_source_credential(
            session,
            account_id=account.id,
            source=source,
            name=name.strip(),
            mailto=mailto.strip() or None,
            api_key=api_key.strip() or None,
        )
    except ValueError as error:
        return _back_to_settings(str(error), edit_panel="src-new", anchor="sources")
    return _back_to_settings(anchor="sources")


@router.post("/settings/connections/{connection_id}/toggle")
def toggle_source_credential_route(
    connection_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """启用 / 停用这条凭据——一个按钮，标签跟着当前状态翻。

    **目标值从表单来，不是在服务端"翻一下"**（§39.G2）。这个按钮是从一屏
    *可能已经过期* 的 HTML 上点的：翻的语义依赖"现在库里是什么状态"，于是
    连点两下、两个标签页同时点、或者在一屏过期的页面上点，结果取决于到达
    顺序——按钮上写着「停用」，点完却变成了启用。模板渲染那一刻就把目标值
    （当前状态的反面）写进隐藏字段，同一个请求重放多少次结果都一样。
    和 `domain/works.set_work_starred` 同一条理由。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_source_credential_owned(session, account.id, connection_id)

    update_source_credential(session, connection_id, enabled=enabled)
    return _back_to_settings(anchor="sources")


@router.post("/settings/connections/{connection_id}/set-default")
def set_default_source_credential_route(
    connection_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_source_credential_owned(session, account.id, connection_id)

    set_default_source_credential(session, connection_id)
    return _back_to_settings(anchor="sources")


@router.post("/settings/connections/{connection_id}/update")
def update_source_credential_route(
    connection_id: int,
    name: str = Form(...),
    mailto: str = Form(""),
    api_key: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改一个数据源凭据：名字 +（按 source）mailto 或 API key。

    **两个 source 的形状是不对称的**，所以这条路由按**库里那条记录真实的
    `config["source"]` 分派**，不按表单里恰好带了哪几个字段——伪造一个表单
    只会被忽略，不会变成一句看不懂的报错：

    | source | 那个字段 | 存法 | 空的时候 |
    |---|---|---|---|
    | crossref | `mailto` | 明文进 config（polite pool 本来就是公开约定） | **清空**它 |
    | pubmed | `api_key` | 加密存库、永不回填 | **别动**它 |

    最后那一列的差别不是随手定的，它跟着"这个字段回填得回来吗"走：
    mailto 在页面上看得见，所以把框清空就是"我要去掉它"；api_key 永远看不见，
    所以框是空的只能是"我没打算改"——否则改一下名字就把 key 弄丢了，而且一点
    提示都没有（和「邮件发送」那张卡片的密码、AI 连接那张的 key 同一条规矩）。

    `enabled` / `is_default` **不在这里**：它们各有自己的按钮，而且必须传目标值
    而不是"翻一下"（§39.G2）。混进这个部分更新里的话，用户只改了个名字就会悄悄
    把它停用掉（§38.3 那个坑的同款）。

    这条路由取代了原来的 `/rotate-key`：那一条只收一个 `api_key`，而 §39.D5 的
    编辑面板是"这条记录的全部字段"——留着就是同一件事两个入口，而且其中一个在
    页面上没有任何触发点。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    connection = _require_source_credential_owned(session, account.id, connection_id)

    panel = f"src-edit-{connection_id}"
    if not name.strip():
        return _back_to_settings("连接名不能为空", edit_panel=panel, anchor="sources")

    source = connection.config.get("source")

    # 填了**不属于这个 source** 的那个字段 → 照实拒掉，不要默默忽略。
    # 页面上渲染不出这种组合（编辑面板按 source 只给一个框），所以走到这儿
    # 的只能是脚本/老书签——而"默默当没看见"会让它以为 key 换好了。
    # 原来 `/rotate-key` 在 crossref 上就是这么拒的，那条语义要留着。
    if source == "crossref" and api_key.strip():
        return _back_to_settings(
            "source='crossref' 没有 api_key（它的凭据只有 mailto）",
            edit_panel=panel, anchor="sources",
        )
    if source == "pubmed" and mailto.strip():
        return _back_to_settings(
            "source='pubmed' 没有 mailto（它的凭据是 api_key）",
            edit_panel=panel, anchor="sources",
        )

    fields = {"name": name.strip()}
    if source == "crossref":
        fields["mailto"] = mailto.strip()

    try:
        update_source_credential(session, connection_id, **fields)
        if source == "pubmed" and api_key.strip():
            rotate_api_key(session, connection_id, api_key=api_key.strip())
    except ValueError as error:
        return _back_to_settings(str(error), edit_panel=panel, anchor="sources")
    return _back_to_settings(notice=f"「{name.strip()}」存好了", anchor="sources")


@router.post("/settings/connections/{connection_id}/check")
def check_source_credential_route(
    connection_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_source_credential_owned(session, account.id, connection_id)

    check_connection(session, connection_id)
    return _back_to_settings(anchor="sources")


@router.post("/settings/connections/{connection_id}/delete")
def delete_source_credential_route(
    connection_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_source_credential_owned(session, account.id, connection_id)

    delete_source_credential(session, connection_id)
    return _back_to_settings(anchor="sources")


# ── ai_profile 连接 ──────────────────────────────────────────────────────


@router.post("/settings/ai-profiles/create")
def create_ai_profile_route(
    provider: str = Form(...),
    name: str = Form(...),
    model: str = Form(...),
    api_key: str = Form(...),
    base_url: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    if provider not in PROVIDERS:
        raise HTTPException(status_code=400, detail=f"不支持的 provider：{provider!r}")
    if not name.strip():
        return _back_to_settings("连接名不能为空", edit_panel="ai-new", anchor="ai")

    try:
        create_ai_profile(
            session,
            account_id=account.id,
            provider=provider,
            name=name.strip(),
            model=model.strip(),
            api_key=api_key.strip(),
            base_url=base_url.strip() or None,
        )
    except ValueError as error:
        return _back_to_settings(str(error), anchor="ai")
    return _back_to_settings(anchor="ai")


@router.post("/settings/ai-profiles/{connection_id}/toggle")
def toggle_ai_profile_route(
    connection_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """启用 / 停用这条 AI 连接——目标值从表单来，不是"翻一下"。

    为什么不能在服务端翻：见 `toggle_source_credential_route`（§39.G2）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_ai_profile_owned(session, account.id, connection_id)

    update_ai_profile(session, connection_id, enabled=enabled)
    return _back_to_settings(anchor="ai")


@router.post("/settings/ai-profiles/{connection_id}/set-default")
def set_default_ai_profile_route(
    connection_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_ai_profile_owned(session, account.id, connection_id)

    set_default_ai_profile(session, connection_id)
    return _back_to_settings(anchor="ai")


@router.post("/settings/ai-profiles/{connection_id}/update")
def update_ai_profile_route(
    connection_id: int,
    name: str = Form(...),
    model: str = Form(...),
    base_url: str = Form(""),
    api_key: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改一个 AI 连接：名字 / 模型 / base_url / API key。

    **key 留空 = 别动它**（和「邮件发送」那张卡片的密码同一条规矩）：密文存库、
    永不回填到页面上，所以"没填"只能是"别动"，不能是"清空"——否则每次改一下
    模型名就把 key 弄丢了。

    `enabled` 和 `is_default` **不在这里**：它们各有自己的按钮，而且那两个按钮
    是从一屏可能已经过期的 HTML 上点的，必须传目标值而不是"翻一下"（§39.G2）。
    混进这个部分更新里的话，用户只改了个模型名就会悄悄把它停用掉（§38.3 那个
    坑的同款）。

    这条路由取代了原来的 `/rotate-key`：它完全盖住那一条，留着就是一条没有任何
    UI 入口的路由。

    **存失败要带着 `edit=` 回来**（§39.D6）：错误提示在页面顶部、这张卡片在页面
    中间，不把那一块留在开着的状态的话，用户只看到一条错误、自己填的东西全没了。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_ai_profile_owned(session, account.id, connection_id)

    panel = f"ai-edit-{connection_id}"
    if not name.strip():
        return _back_to_settings("连接名不能为空", edit_panel=panel, anchor="ai")
    if not model.strip():
        return _back_to_settings("模型名不能为空", edit_panel=panel, anchor="ai")

    try:
        update_ai_profile(
            session,
            connection_id,
            name=name.strip(),
            model=model.strip(),
            base_url=base_url.strip(),
        )
        if api_key.strip():
            rotate_ai_profile_key(session, connection_id, api_key=api_key.strip())
    except ValueError as error:
        return _back_to_settings(str(error), anchor="ai")
    return _back_to_settings(notice=f"「{name.strip()}」存好了", anchor="ai")


@router.post("/settings/ai-profiles/{connection_id}/check")
def check_ai_profile_route(
    connection_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_ai_profile_owned(session, account.id, connection_id)

    check_ai_profile(session, connection_id)
    return _back_to_settings(anchor="ai")


@router.post("/settings/ai-profiles/{connection_id}/delete")
def delete_ai_profile_route(
    connection_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_ai_profile_owned(session, account.id, connection_id)

    delete_ai_profile(session, connection_id)
    return _back_to_settings(anchor="ai")


# ── 研究意图（intents）────────────────────────────────────────────────────


@router.post("/settings/intents/create")
def create_intent_route(
    name: str = Form(...),
    question_text: str = Form(...),
    candidate_limit: int = Form(40),
    lookback_days: int = Form(7),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    try:
        create_intent(
            session,
            account_id=account.id,
            name=name,
            question_text=question_text,
            candidate_limit=candidate_limit,
            lookback_days=lookback_days,
        )
    except ValueError as error:
        return _back_to_settings(str(error), anchor="intents")
    return _back_to_settings(anchor="intents")


@router.post("/settings/intents/{intent_id}/update")
def update_intent_route(
    intent_id: int,
    name: str = Form(...),
    question_text: str = Form(...),
    candidate_limit: int = Form(...),
    lookback_days: int = Form(...),
    query_override: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    try:
        update_intent(
            session,
            intent_id,
            name=name,
            question_text=question_text,
            candidate_limit=candidate_limit,
            lookback_days=lookback_days,
            query_override=query_override.strip() or None,
        )
    except ValueError as error:
        return _back_to_settings(str(error), anchor="intents")
    return _back_to_settings(anchor="intents")


@router.post("/settings/intents/{intent_id}/toggle")
def toggle_intent_route(
    intent_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """定时发现的时候用不用这个意图——目标值从表单来，不是"翻一下"。

    为什么不能在服务端翻：见 `toggle_source_credential_route`（§39.G2）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    update_intent(session, intent_id, enabled=enabled)
    return _back_to_settings(anchor="intents")


@router.post("/settings/intents/{intent_id}/delete")
def delete_intent_route(
    intent_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    delete_schedule(session, target_kind=INTENT_SCHEDULE_TARGET_KIND, target_id=intent_id)
    delete_intent(session, intent_id)
    return _back_to_settings(anchor="intents")


@router.post("/settings/intents/{intent_id}/compile")
def compile_intent_query_route(
    intent_id: int,
    connection_id: int | None = Form(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    """选哪个 ai_profile 连接来编译是调用方（这个页面）的决定，`query_planner`
    本身不认识 `domain/connections`——和 `/l/.../ai-assess` 走的是同一条
    `resolve_ai_profile()` 解析路径（provider/model/api_key/base_url），
    理由见 `features/ai_enrichment.resolve_ai_profile` 自己的 docstring。
    编译失败时 `compile_intent_query` 不抛异常，而是落一条 `status="failed"`
    的版本（见 `features/query_planner` README）——这里读返回值的
    `status` 字段来决定提示文案，不是 try/except。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    # 没指定就用账号默认的那个连接——和这一页另外两处调 LLM 的地方
    # （AI 点评模板的编译、标签库那两个 AI 按钮）同一条解析路径。页面上因此
    # 不用在每一行摆一个下拉问同一个问题。显式传了的话还是用传来那个。
    if connection_id is None:
        connection_id = default_ai_profile_id(session, account_id=account.id)
        if connection_id is None:
            return _back_to_settings(NO_AI_PROFILE_ERROR, anchor="intents")
    _require_ai_profile_owned(session, account.id, connection_id)

    provider, model, base_url, api_key = resolve_ai_profile(session, connection_id)
    version = compile_intent_query(
        session,
        intent_id=intent_id,
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        transport=transport,
        resolve=resolve,
    )
    if version.status == "failed":
        return _back_to_settings(f"检索式编译失败：{version.error}", anchor="intents")
    return _back_to_settings(notice="检索式编译成功", anchor="intents")


@router.post("/settings/intents/{intent_id}/run-now")
def run_intent_now_route(
    intent_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(metadata_lookup_transport),
    resolve=Depends(metadata_lookup_resolve),
):
    """「立即运行」：不等定时，现在就去发现一次。

    ★ 2026-11-02 从 `app/pages/home/` 搬过来的（用户：「去掉首页」）。它是那张
    页面上**唯一一个设置页没有的动作**——意图列表、启用/停用、编译、定时早就在
    这儿了（首页那个 toggle 是第二份）。

    ★ **同步跑，不排队。** 和搬家前一个字没改：`run_discovery` 打的是
    Crossref/PubMed，一条意图几秒。「`discover` 手动那条进 worker」是 backlog
    里单独一条，不在这一轮——搬家就只搬，不顺手改语义。

    `transport`/`resolve` 复用 `features/metadata_lookup` 已经声明好的那两个依赖：
    discovery 打的是同一条网络边界（Crossref/PubMed），没必要再声明一组新的。
    （这段理由原来写在 `home/page.py` 的模块 docstring 里，跟着一起搬过来。）

    两种**可预期**的失败不是 500，是一句人话：意图停用了（`IntentDisabled`）、
    还没有检索式（`NoReadyQuery`）。前者页面上那个按钮本来就 disabled，但表单
    可以被重放，所以这里也要挡。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    try:
        run = run_discovery(
            session, account_id=account.id, intent_id=intent_id,
            transport=transport, resolve=resolve,
        )
    except (IntentDisabled, NoReadyQuery) as error:
        return _back_to_settings(str(error), anchor="intents")
    if run.status != "succeeded":
        return _back_to_settings(f"这次发现失败了：{run.error}", anchor="intents")
    return _back_to_settings(
        notice=f"发现完了：新增候选 {run.new_candidate_count} 篇（共看 {run.candidate_count} 篇）",
        anchor="intents",
    )


@router.post("/settings/intents/{intent_id}/schedule")
def upsert_intent_schedule_route(
    intent_id: int,
    cron: str = Form(...),
    enabled: str | None = Form(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    try:
        upsert_schedule(
            session,
            account_id=account.id,
            target_kind=INTENT_SCHEDULE_TARGET_KIND,
            target_id=intent_id,
            cron=cron.strip(),
            enabled=enabled is not None,
        )
    except InvalidCronExpression as error:
        return _back_to_settings(str(error), anchor="intents")
    return _back_to_settings(anchor="intents")


@router.post("/settings/intents/{intent_id}/schedule/delete")
def delete_intent_schedule_route(
    intent_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_intent_owned(session, account.id, intent_id)

    delete_schedule(session, target_kind=INTENT_SCHEDULE_TARGET_KIND, target_id=intent_id)
    return _back_to_settings(anchor="intents")


@router.get("/settings/logs/fragment", response_class=HTMLResponse)
def log_fragment_route(
    request: Request,
    log_min_level: str | None = None,
    log_search: str | None = None,
    account: AccountDTO | None = Depends(current_account),
    log_path=Depends(log_file_dependency),
):
    """只返回日志表格那一块 HTML，给设置页那张卡片展开时 fetch 用。

    和文献库页的标签三态下拉（`/tags/states`）同一个做法：**要看才查**。
    日志卡片是设置页上唯一一块代价和"库里有多少东西"无关、却和"日志文件
    多大"成正比的区域，摊进整页渲染里不值。

    筛选也走这条路由（不再整页刷新）——否则筛一次就把展开状态和页面位置
    丢了，而这张卡片在页面最底下。
    """
    if account is None:
        # 片段的"未登录"不该回登录页的 HTML（它会被塞进那个 div 里）。
        return HTMLResponse("请先登录", status_code=401)
    entries = list_entries(
        log_file=log_path,
        min_level=log_min_level or None,
        search=log_search or None,
        limit=LOG_LIST_LIMIT,
    )
    return templates.TemplateResponse(
        request,
        "settings/_log_entries.html",
        {"log_entries": entries, "log_list_limit": LOG_LIST_LIMIT},
    )


@router.post("/settings/logs/clear")
def clear_log_route(
    account: AccountDTO | None = Depends(current_account),
    log_path=Depends(log_file_dependency),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    cleared_bytes = clear_log(log_file=log_path)
    return _back_to_settings(notice=f"已清空日志（{cleared_bytes} 字节）", anchor="logs")


@router.get("/settings/logs/export")
def export_log_route(
    log_min_level: str | None = None,
    log_search: str | None = None,
    account: AccountDTO | None = Depends(current_account),
    log_path=Depends(log_file_dependency),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)

    body = export_log(
        log_file=log_path,
        min_level=log_min_level or None,
        search=log_search or None,
    )
    return PlainTextResponse(
        body,
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="app-log-export.jsonl"'},
    )


# ── 标签库治理 ─────────────────────────────────────────────────────────────
#
# 这三条路由原来在 app/pages/library 里（`/l/{slug_and_id}/tags/...`），E7 把
# 触发表单从文献库页摘掉之后它们变成了"有后端没入口"的死面，现在搬到这里。
#
# 为什么该在设置页：合并标签 / AI 分组提案 / AI 重复标签合并都是**标签库整体
# 治理**动作，不是"在浏览文献时顺手对这一篇做点什么"——Paperpile 的文献库页上
# 也没有它们。
#
# 为什么要选库：见 `_pick_tag_library` 的 docstring（标签是库内实体，跨库合并
# 无法表达）。设置页其余每一块都是账号级的，**只有这一块带 `library_id`**。


def _require_own_template(session, account_id: int, template_id: int):
    """这个模板是不是这个账号的。

    不是你的 → 404，**不区分"没有"和"不是你的"**（和这一页别处、以及
    `app/pages/library` 的 `_require_*` 同一套）：区分开的话，拿一串 id 探一遍
    就能知道别人建了几个模板。
    """
    try:
        template = get_review_template(session, template_id)
    except TemplateNotFound:
        raise HTTPException(status_code=404, detail="没有这个模板") from None
    if template.account_id != account_id:
        raise HTTPException(status_code=404, detail="没有这个模板")
    return template


def _require_own_tag_template(session, account_id: int, template_id: int):
    """同 `_require_own_template`，查的是 AI 标签模板（`domain/ai_tag_templates`）。"""
    try:
        template = get_tag_template(session, template_id)
    except TagTemplateNotFound:
        raise HTTPException(status_code=404, detail="没有这个模板") from None
    if template.account_id != account_id:
        raise HTTPException(status_code=404, detail="没有这个模板")
    return template


@router.post("/settings/ai-review-templates")
def create_review_template_route(
    name: str = Form(""),
    description: str = Form(""),
    instruction: str = Form(""),
    instruction_from_description: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """新建一个点评模板。

    描述和要求**至少填一个**（domain 那边校验）：只写了描述的话点评直接拿描述
    当要求用，所以"还没让 AI 编译"不是一个存不下来的状态。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        create_template(
            session,
            account_id=account.id,
            name=name,
            description=description,
            instruction=instruction,
            instruction_from_description=instruction_from_description,
        )
    except (TooManyTemplates, ValueError) as exc:
        # `tpl-edit-0` = 新建那一块（`0` 是"还没有 id"）。建失败了得让它
        # **继续开着**，不然用户只看到页面顶部一条错误、输入框连影子都没了。
        return _back_to_settings(str(exc), edit_panel="tpl-edit-0", anchor="ai-review")
    session.commit()
    return _back_to_settings(notice=f"加了模板「{name.strip()}」", anchor="ai-review")


@router.post("/settings/ai-review-templates/compile", response_class=HTMLResponse)
def compile_review_template_route(
    request: Request,
    template_id: int = Form(0),
    name: str = Form(""),
    description: str = Form(""),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    """让 AI 把一段自然语言描述编译成"给模型的要求"。

    **不能走"POST 后 303 重定向"那套惯例**，和两个 AI 标签提案按钮同一个理由：
    编译结果**不落库**（用户看一眼、可以改、点保存才写），重定向会把它丢掉。

    `template_id=0` = "新建"那一行（还没有 id）。非 0 的要过归属校验——它从
    页面上来、不可信。

    `fragment=True`（页面上的 JS 走这条）只回一小段 JSON：要编译出来的那段
    文字，JS 填进输入框。**这里没有"渲染好的 HTML 片段"可回**——要换的就是一个
    textarea 的内容，而那一行里还有用户没保存的改动，整块换掉反而会把它冲掉。
    没有 JS 的时候整页重渲染，把它放进 `review_proposal` 由模板填框。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if template_id:
        template = _require_own_template(session, account.id, template_id)
        name = name or template.name

    def done(instruction: str = "", error: str | None = None):
        if fragment:
            return JSONResponse(
                {"instruction": instruction, "error": error},
                status_code=200 if instruction else 400,
            )
        return templates.TemplateResponse(
            request,
            "settings/index.html",
            _settings_context(
                session=session,
                account=account,
                error=error,
                notice=None if error else "AI 写好了要求——看一眼，改也行，然后点保存",
                log_min_level=None,
                log_search=None,
                review_proposal=(
                    None
                    if error
                    else {"template_id": template_id, "name": name, "instruction": instruction}
                ),
            ),
        )

    connection_id = default_ai_profile_id(session, account_id=account.id)
    if connection_id is None:
        return done(error=NO_AI_PROFILE_ERROR)
    try:
        compiled = compile_review_template(
            session,
            connection_id=connection_id,
            name=name,
            description=description,
            transport=transport,
            resolve=resolve,
        )
    except (AiEnrichmentError, ValueError) as exc:
        return done(error=str(exc))
    # 刻意**不** commit：这条路径一个字都没写库（编译结果是提案）。
    return done(compiled.instruction)


@router.post("/settings/ai-review-templates/{template_id}")
def update_review_template_route(
    template_id: int,
    name: str = Form(""),
    description: str = Form(""),
    instruction: str = Form(""),
    instruction_from_description: str = Form(""),
    enabled: bool | None = Form(None),
    sort_order: int | None = Form(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改一个模板：名字 / 描述 / 要求。

    **`enabled` 和 `sort_order` 是可选的，这一点不能省。** 行内那个编辑面板只
    有名字/描述/要求三个输入框——启停走旁边那个按钮、顺序走 ⇅ 两个按钮。要是
    这里写成 `Form(False)` / `Form(0)`，每存一次编辑就会把这个模板**悄悄停用
    并挪到最前面**，而用户只是改了个名字。没传 = 别动。

    **不动已经生成的那几节**——它们存着当时的标题快照，而用户可能已经手改过
    内容；改模板只影响下一次点评。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_template(session, account.id, template_id)
    # `instruction_from_description` 是那个隐藏字段：点过「✨ 生成」之后 JS 把
    # 当时那句描述写进去，用户一手改要求又会把它清空。所以它和 `instruction`
    # 永远一起来、一起算（domain 那边会归一化）。
    changes: dict = {
        "name": name,
        "description": description,
        "instruction": instruction,
        "instruction_from_description": instruction_from_description,
    }
    if enabled is not None:
        changes["enabled"] = enabled
    if sort_order is not None:
        changes["sort_order"] = sort_order
    try:
        update_template(session, template_id, **changes)
    except ValueError as exc:
        return _back_to_settings(
            str(exc), edit_panel=f"tpl-edit-{template_id}", anchor="ai-review"
        )
    session.commit()
    return _back_to_settings(notice=f"「{name.strip()}」存好了", anchor="ai-review")


@router.post("/settings/ai-review-templates/{template_id}/toggle")
def toggle_review_template_route(
    template_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """点评的时候用不用这个模板——目标值从表单来，不是"翻一下"。

    为什么不能在服务端翻：见 `toggle_source_credential_route`（§39.G2）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    template = _require_own_template(session, account.id, template_id)
    update_template(session, template_id, enabled=enabled)
    session.commit()
    word = "启用了" if enabled else "停用了"
    return _back_to_settings(notice=f"{word}「{template.name}」", anchor="ai-review")


@router.post("/settings/ai-review-templates/{template_id}/move")
def move_review_template_route(
    template_id: int,
    direction: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """上移 / 下移一位。顺序就是卡片上那几段的先后。

    已经在头/尾了是**幂等的**（domain 那边什么都不做、不报错），所以这里也
    照常回一句"挪好了"——为"你已经在最上面了"弹一条错误提示只是噪音。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    template = _require_own_template(session, account.id, template_id)
    try:
        move_review_template(session, template_id, direction=direction)
    except ValueError as exc:
        return _back_to_settings(str(exc), anchor="ai-review")
    session.commit()
    return _back_to_settings(notice=f"挪了「{template.name}」", anchor="ai-review")


@router.post("/settings/ai-review-templates/{template_id}/delete")
def delete_review_template_route(
    template_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删一节模板。**已经生成的小节不跟着删**（可能是用户自己改过的字），
    它们在卡片上标成「模板已删」，可以逐条删掉。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    template = _require_own_template(session, account.id, template_id)
    delete_template(session, template_id)
    session.commit()
    return _back_to_settings(
        notice=f"删了「{template.name}」——已经生成的那几节留着（卡片上标成「模板已删」）",
        anchor="ai-review",
    )


# ── AI 标签模板 ──────────────────────────────────────────────────────────
#
# 和上面「AI 点评模板」那组路由结构上完全对称（同一个产品形状：一行 = 一个
# 模板，CRUD + AI 编译），区别只在落到 `domain/ai_tag_templates`，而且没有
# "小节"要处理——`delete_tag_template` 删了就是删了，不用管孤立小节。
#
# `anchor="ai-tag-templates"` 指向 `settings/index.html` 里那张同 id 的卡片
# （⑧.6 加的，和「AI 点评模板」共用同一个菜单项/tab id `ai-review`，显示
# 名已经改成"AI 模板"）。


@router.post("/settings/ai-tag-templates")
def create_tag_template_route(
    name: str = Form(""),
    description: str = Form(""),
    instruction: str = Form(""),
    instruction_from_description: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """新建一个标签模板。描述和要求至少填一个（domain 那边校验），理由同
    `create_review_template_route`。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        create_tag_template(
            session,
            account_id=account.id,
            name=name,
            description=description,
            instruction=instruction,
            instruction_from_description=instruction_from_description,
        )
    except (TooManyTagTemplates, ValueError) as exc:
        return _back_to_settings(str(exc), edit_panel="ttpl-edit-0", anchor="ai-tag-templates")
    session.commit()
    return _back_to_settings(notice=f"加了模板「{name.strip()}」", anchor="ai-tag-templates")


@router.post("/settings/ai-tag-templates/compile", response_class=HTMLResponse)
def compile_tag_template_route(
    request: Request,
    template_id: int = Form(0),
    name: str = Form(""),
    description: str = Form(""),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    """让 AI 把一段自然语言描述编译成"给模型的要求"——`compile_review_template_route`
    的标签版，同一套"不落库、`fragment` 回 JSON、没有 JS 整页重渲染"的处理。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if template_id:
        template = _require_own_tag_template(session, account.id, template_id)
        name = name or template.name

    def done(instruction: str = "", error: str | None = None):
        if fragment:
            return JSONResponse(
                {"instruction": instruction, "error": error},
                status_code=200 if instruction else 400,
            )
        return templates.TemplateResponse(
            request,
            "settings/index.html",
            _settings_context(
                session=session,
                account=account,
                error=error,
                notice=None if error else "AI 写好了要求——看一眼，改也行，然后点保存",
                log_min_level=None,
                log_search=None,
                tag_template_proposal=(
                    None
                    if error
                    else {"template_id": template_id, "name": name, "instruction": instruction}
                ),
            ),
        )

    connection_id = default_ai_profile_id(session, account_id=account.id)
    if connection_id is None:
        return done(error=NO_AI_PROFILE_ERROR)
    try:
        compiled = compile_tag_template(
            session,
            connection_id=connection_id,
            name=name,
            description=description,
            transport=transport,
            resolve=resolve,
        )
    except (AiEnrichmentError, ValueError) as exc:
        return done(error=str(exc))
    # 刻意**不** commit：这条路径一个字都没写库（编译结果是提案）。
    return done(compiled.instruction)


@router.post("/settings/ai-tag-templates/{template_id}")
def update_tag_template_route(
    template_id: int,
    name: str = Form(""),
    description: str = Form(""),
    instruction: str = Form(""),
    instruction_from_description: str = Form(""),
    enabled: bool | None = Form(None),
    sort_order: int | None = Form(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改一个标签模板，理由同 `update_review_template_route`：`enabled` /
    `sort_order` 必须是可选的，没传就别动。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_tag_template(session, account.id, template_id)
    changes: dict = {
        "name": name,
        "description": description,
        "instruction": instruction,
        "instruction_from_description": instruction_from_description,
    }
    if enabled is not None:
        changes["enabled"] = enabled
    if sort_order is not None:
        changes["sort_order"] = sort_order
    try:
        update_tag_template(session, template_id, **changes)
    except ValueError as exc:
        return _back_to_settings(
            str(exc), edit_panel=f"ttpl-edit-{template_id}", anchor="ai-tag-templates"
        )
    session.commit()
    return _back_to_settings(notice=f"「{name.strip()}」存好了", anchor="ai-tag-templates")


@router.post("/settings/ai-tag-templates/{template_id}/toggle")
def toggle_tag_template_route(
    template_id: int,
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """打标签的时候用不用这个模板——目标值从表单来，不是"翻一下"（理由同
    `toggle_review_template_route`）。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    template = _require_own_tag_template(session, account.id, template_id)
    update_tag_template(session, template_id, enabled=enabled)
    session.commit()
    word = "启用了" if enabled else "停用了"
    return _back_to_settings(notice=f"{word}「{template.name}」", anchor="ai-tag-templates")


@router.post("/settings/ai-tag-templates/{template_id}/move")
def move_tag_template_route(
    template_id: int,
    direction: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """上移/下移一位。已经在头/尾是幂等的（domain 那边什么都不做、不报错）。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    template = _require_own_tag_template(session, account.id, template_id)
    try:
        move_tag_template(session, template_id, direction=direction)
    except ValueError as exc:
        return _back_to_settings(str(exc), anchor="ai-tag-templates")
    session.commit()
    return _back_to_settings(notice=f"挪了「{template.name}」", anchor="ai-tag-templates")


@router.post("/settings/ai-tag-templates/{template_id}/delete")
def delete_tag_template_route(
    template_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删一个标签模板。没有小节要处理——跟点评模板不一样，这里删了就是删了。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    template = _require_own_tag_template(session, account.id, template_id)
    delete_tag_template(session, template_id)
    session.commit()
    return _back_to_settings(notice=f"删了「{template.name}」", anchor="ai-tag-templates")


@router.post("/settings/tags/language")
def set_tag_language_route(
    language: str = Form(""),
    tag_library_id: int | None = Form(None),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """AI 产出的标签用什么语言。

    用户 2026-10-20 反馈："ai 点评产生的关键词居然有时候中文有时候英文，算做
    了不同的两个。" 这是账号级设置，不是库级——所以 `tag_library_id` 只用来
    跳回同一个库的那一块，不参与存储。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        value = set_tag_language(session, account_id=account.id, language=language)
    except ValueError as exc:
        return _back_to_settings(str(exc), tag_library_id=tag_library_id, anchor="tags")
    session.commit()
    return _back_to_settings(
        notice=f"AI 标签语言已设为「{TAG_LANGUAGE_LABELS[value]}」",
        tag_library_id=tag_library_id,
        anchor="tags",
    )


def _tag_pool_fragment(request: Request, session, library_id: int) -> HTMLResponse:
    """合并完之后的标签池那一块（名字/篇数/颜色都变了）。

    **只回这一块**：AI 提案不落库，整页重渲染会把用户手里那份提案弄丢；而剩下
    的几条建议不需要重算（提案之间互斥，合掉一组不会让别的组失效）。
    """
    tags = list_tags(session, library_id=library_id, include_disabled=True)
    return templates.TemplateResponse(
        request,
        "settings/_tag_pool.html",
        {
            "tag_library_id": library_id,
            "tags": tags,
            "tag_counts": {tag.id: len(list_work_ids_for_tag(session, tag.id)) for tag in tags},
            "tag_color_classes": {tag.id: tag_color_class(tag.name, tag.color) for tag in tags},
            "tag_palette": _tag_palette(),
            **_tag_group_context(session, library_id, tags),
            # 合并完所有面板都该是收着的，显式传 None 而不是靠 Jinja 的
            # Undefined 去和字符串比（那个也是 False，但不写出来下一个人看不出
            # 这是想好的还是漏的）。
            "edit_panel": None,
        },
    )


@router.post("/settings/tags/merge")
def merge_tags_route(
    request: Request,
    library_id: int = Form(...),
    tag_ids: list[int] = Form([]),
    target_name: str = Form(""),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """手动建组——勾选 ≥2 个标签 + 填合并后的名字。

    `merge_tags` 自己会去重 `tag_ids`、校验它们都属于这个库（见
    features/tag_grouping 的 docstring），这里只做"至少选两个、名字不能空"
    这道页面层能直接拒绝的检查，省一次往返。

    AI 提案确认合并走的也是这一条路由——模板里那几份表单只是预填了
    `tag_ids`/`target_name` 的同款表单。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    # 片段这条路（提案行上的「确认」走它）把失败回成 4xx + 一句话：JS 据此
    # 把那一行留着、错误写在行内。整页那条路照旧走全局横幅。
    def failed(message: str):
        if fragment:
            return HTMLResponse(message, status_code=400)
        return _back_to_settings(message, tag_library_id=library_id, anchor="tags")

    if len(set(tag_ids)) < 2 or not target_name.strip():
        return failed("合并标签至少需要选 2 个不同的标签，并填写合并后的标签名")

    try:
        merge_tags(
            session, account_id=account.id, library_id=library_id, tag_ids=tag_ids, target_name=target_name
        )
    except (TagNotFound, TagGroupingError, ValueError) as error_detail:
        return failed(str(error_detail))
    session.commit()
    if fragment:
        return _tag_pool_fragment(request, session, library_id)
    return _back_to_settings(
        notice=f"已合并成标签「{target_name.strip()}」", tag_library_id=library_id, anchor="tags"
    )


def _proposal_labels(action: str, confirm: str, title: str, empty: str) -> dict:
    """提案那一块的 action 和文案。

    ★ **两种提案长得一样但后果完全不同**，所以这几个字必须跟着提案的种类走：
    「建议分组」→ `/settings/tag-groups/apply`（建组、把标签放进去，**可逆**），
    「找重复」→ `/settings/tags/merge`（标签合成一个，**不可逆**）。
    模板里写死一个 action 的话，有一天会出现"按钮说分组、点下去在合并"——
    §34.1 那笔债就是这么欠下的。
    """
    return {
        "proposal_action": action,
        "proposal_confirm_label": confirm,
        "proposal_confirm_title": title,
        "proposal_empty_text": empty,
    }


def _propose_tag_clusters(
    propose_fn,
    kind_label: str,
    *,
    apply_action: str,
    confirm_label: str,
    confirm_title: str,
    empty_text: str,
    request: Request,
    library_id: int,
    account: AccountDTO | None,
    session,
    transport,
    resolve,
    fragment: bool = False,
):
    """跑一次 AI 提案。

    **不能走"POST 后 303 重定向"那套惯例**：提案是无状态的（不落库，确认合并
    才会真的改库——这是 features/tag_grouping 刻意的产品选择），重定向会把这次
    算出来的提案丢掉。和「生成扩展令牌」那条路由同一个理由。

    `fragment=True`（页面上的 JS 走这条）只渲染 `settings/_tag_proposals.html`
    那一块。**原来是整页重渲染**，而 AI 那一下要几秒到几十秒，渲染完还会把
    用户弹回页面顶部——标签卡片在中间。没有 JS 的时候仍然走整页那条路，
    两条路由都保留。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    connection_id = default_ai_profile_id(session, account_id=account.id)
    error: str | None = None
    proposals: tuple = ()
    if connection_id is None:
        error = NO_AI_PROFILE_ERROR
    else:
        try:
            provider, model, base_url, api_key = resolve_ai_profile(session, connection_id)
            proposals = tuple(
                propose_fn(
                    session, library_id=library_id, provider=provider, model=model,
                    api_key=api_key, base_url=base_url,
                    # 账号选的那个语言同时喂给两头：ai_enrichment 管"以后别再
                    # 产出混着的"，这里管"已经混在库里的并到一起时留哪个名字"。
                    prefer_language=tag_language(session, account.id),
                    transport=transport, resolve=resolve,
                )
            )
        except (ValueError, TagGroupingError) as error_detail:
            error = str(error_detail)

    if fragment:
        # 片段这条路**要自己带上 tags_by_id**：模板里要按 id 显示标签名。
        # 整页那条路由靠 `_settings_context` 提供，这里只渲染一个片段，
        # 所以得把它用到的几个键都备齐。
        return templates.TemplateResponse(
            request,
            "settings/_tag_proposals.html",
            {
                "tag_library_id": library_id,
                "tags_by_id": {
                    tag.id: tag
                    for tag in list_tags(
                        session, library_id=library_id, include_disabled=True
                    )
                },
                "tag_proposals": proposals,
                "tag_proposal_kind": kind_label,
                "tag_proposal_error": error,
                **_proposal_labels(apply_action, confirm_label, confirm_title, empty_text),
            },
        )

    # 整页这条路（没有 JS）**把错误放回页面顶部那条全局横幅**：标签卡片里
    # 那块提案区嵌在"有标签才渲染"的 if 里，而"没配 AI 连接"这种错误和有没有
    # 标签无关——放进去的话，一个空标签池的库上点下来什么都看不到。
    # 片段那条路没有这个问题（它渲染的就是那一块），所以错误留在块内。
    context = _settings_context(
        session=session,
        account=account,
        error=error,
        notice=None,
        log_min_level=None,
        log_search=None,
        tag_library_id=library_id,
        tag_proposals=proposals,
        tag_proposal_kind=kind_label,
    )
    # `_settings_context` 的参数是"这一页有哪些块"，提案那几个文案是**这一次
    # 提案**的属性，不该变成它的第 13 个关键字参数（加一种提案就加一个参数）。
    context.update(_proposal_labels(apply_action, confirm_label, confirm_title, empty_text))
    return templates.TemplateResponse(request, "settings/index.html", context)


@router.post("/settings/tags/propose-groups", response_class=HTMLResponse)
def propose_tag_groups_route(
    request: Request,
    library_id: int = Form(...),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    return _propose_tag_clusters(
        propose_ai_groups, "AI 分组提案",
        apply_action="/settings/tag-groups/apply",
        confirm_label="确认分组",
        confirm_title="新建这个分组，把这几个标签放进去（标签本身不动，随时能改）",
        empty_text=(
            f"没有提出分组方案——要么标签还太少（分组是为了让侧栏上百个标签能扫得过来，"
            f"少于 {MIN_POOL_FOR_GROUPING} 个用不上，这种情况下压根不会去问 AI），"
            f"要么 AI 觉得这些标签现在这样就挺好。"
        ),
        request=request, library_id=library_id, account=account, session=session,
        transport=transport, resolve=resolve, fragment=fragment,
    )


@router.post("/settings/tags/propose-duplicates", response_class=HTMLResponse)
def propose_tag_duplicates_route(
    request: Request,
    library_id: int = Form(...),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    return _propose_tag_clusters(
        propose_ai_duplicates, "AI 重复标签",
        apply_action="/settings/tags/merge",
        confirm_label="确认合并",
        confirm_title="把这几个标签合并成一个——不可逆",
        empty_text="AI 没有找到写法重复的标签。",
        request=request, library_id=library_id, account=account, session=session,
        transport=transport, resolve=resolve, fragment=fragment,
    )


# ── 标签分组 ─────────────────────────────────────────────────────────────


def _require_own_group(session, account_id: int, library_id: int, group_id: int):
    """这个分组归不归你。先校验库归属，再校验这个组在**这个**库里。

    只校验库不够：`group_id` 是从页面上来的，换一个就能改别人库里的分组。
    """
    _require_own_library(session, account_id, library_id)
    try:
        group = next(
            g
            for g in list_tag_groups(session, library_id=library_id, include_disabled=True)
            if g.id == group_id
        )
    except StopIteration:
        raise HTTPException(status_code=404, detail="标签分组不存在") from None
    return group


@router.post("/settings/tag-groups")
def create_tag_group_route(
    library_id: int = Form(...),
    name: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)
    try:
        group = create_tag_group(session, library_id=library_id, name=name)
    except ValueError as exc:
        return _back_to_settings(
            str(exc), tag_library_id=library_id, edit_panel="grp-edit-0", anchor="tag-groups"
        )
    session.commit()
    return _back_to_settings(
        notice=f"加了分组「{group.name}」", tag_library_id=library_id, anchor="tag-groups"
    )


# ★ 这一条必须声明在 `/settings/tag-groups/{group_id}` **之前**：FastAPI 按声明
# 顺序匹配，`/{group_id}` 在前面的话 `/apply` 先撞上它、`"apply"` 转不成 int
# → 422，页面上那个「确认分组」直接是死的（2026-10-21 被测试抓到）。
@router.post("/settings/tag-groups/apply", response_class=HTMLResponse)
def apply_tag_group_route(
    request: Request,
    library_id: int = Form(...),
    tag_ids: list[int] = Form([]),
    target_name: str = Form(""),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """AI 分组提案点「确认分组」走这条。

    和 `/settings/tags/merge` 形状一样（同一个 `__mergeOneProposal` 发的
    fetch、同样回标签池那一块），但**后果完全不同**：这一条只是建组 + 指派，
    标签一个没动，可逆。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    def failed(message: str):
        if fragment:
            return HTMLResponse(message, status_code=400)
        return _back_to_settings(message, tag_library_id=library_id, anchor="tags")

    try:
        group = apply_tag_groups(
            session, library_id=library_id, name=target_name, tag_ids=tag_ids
        )
    except (TagNotFound, ValueError) as error_detail:
        return failed(str(error_detail))
    session.commit()
    if fragment:
        return _tag_pool_fragment(request, session, library_id)
    return _back_to_settings(
        notice=f"这 {len(set(tag_ids))} 个标签放进了分组「{group.name}」",
        tag_library_id=library_id,
        anchor="tag-groups",
    )


@router.post("/settings/tag-groups/{group_id}")
def update_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    name: str = Form(""),
    tag_ids: list[int] = Form([]),
    members_submitted: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改组名 + 一次把成员定下来（勾上的属于这个组，取消勾的回到未分组）。

    ★ `members_submitted` 这个隐藏标记不能省。全都取消勾的时候浏览器**一个
    `tag_ids` 都不发**，和"这个表单压根没带成员那一段"（旧书签、脚本、以后
    拆出去的另一个表单）长得一模一样。没有这个标记的话后者会被当成"清空"
    ——一个只想改名字的请求把整组成员洗掉，而且什么提示都没有。

    ★ **只碰这个组的成员关系**（`set_group_members` 传的是这个组的成员全集）。
    一个标签还属于别的哪些组，这儿一条都不动——这个面板回答的是"这个组里有
    哪些标签"，不是"每个标签该在哪个组"。
    多对多之前这件事要靠"只动两种标签"的循环来保证；现在是那个函数自己的
    语义，循环没了。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_group(session, account.id, library_id, group_id)
    try:
        group = rename_tag_group(session, group_id, name)
    except (ValueError, TagNameTaken) as exc:
        return _back_to_settings(
            str(exc),
            tag_library_id=library_id,
            edit_panel=f"grp-edit-{group_id}",
            anchor="tag-groups",
        )

    moved = added = removed = 0
    if members_submitted:
        try:
            added, removed = set_group_members(session, group_id, tag_ids=tag_ids)
        except (TagNotFound, ValueError) as exc:
            return _back_to_settings(
                str(exc),
                tag_library_id=library_id,
                edit_panel=f"grp-edit-{group_id}",
                anchor="tag-groups",
            )
        moved = added + removed

    session.commit()
    tail = f"，加了 {added} 个、摘了 {removed} 个标签" if moved else ""
    return _back_to_settings(
        notice=f"存好了：分组「{group.name}」{tail}",
        tag_library_id=library_id,
        anchor="tag-groups",
    )


@router.post("/settings/tag-groups/{group_id}/toggle")
def toggle_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """停用 / 启用一个分组，**连里面的标签一起**。传目标值、不用勾确认。

    分组是长在标签上面的一层「超功能」：组上这个开关是对**当前成员**的一次
    批量赋值，真写进每个标签的 `enabled`（所以"能不能用"只有一个住处，组停用
    之后标签那一行的红点说的是实话）。反过来**不成立**——"这个标签能不能用"
    从来不去问它所属的组，组停用/删掉/悬空都带不坏标签。整条理由见
    `domain.tags.set_tag_group_enabled` 的 docstring。

    `group_id` 一个都不改，所以启用回来归属原样。提示里要把"连几个标签一起"
    说出来：那是用户判断自己点对没点对的唯一依据（对称级联会把组里本来单独
    停用的那一个也启用回来）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    group = _require_own_group(session, account.id, library_id, group_id)
    _, changed = set_tag_group_enabled(session, group_id, enabled=enabled)
    session.commit()
    word = "启用" if enabled else "停用"
    tail = f"，连里面 {changed} 个标签一起{word}了" if changed else "（组里没有标签）"
    return _back_to_settings(
        notice=f"分组「{group.name}」已{word}{tail}",
        tag_library_id=library_id,
        anchor="tag-groups",
    )


@router.post("/settings/tag-groups/{group_id}/move")
def move_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    direction: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """上移/下移一位。已经在头/尾了是幂等的（什么都不做、不报错，§39.B6）。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_group(session, account.id, library_id, group_id)
    try:
        move_tag_group(session, group_id, direction=direction)
    except ValueError as exc:
        return _back_to_settings(str(exc), tag_library_id=library_id, anchor="tag-groups")
    session.commit()
    return _back_to_settings(tag_library_id=library_id, anchor="tag-groups")


@router.post("/settings/tag-groups/{group_id}/delete")
def delete_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    confirm: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删掉一个分组。**里面的标签不删**，只是回到「未分组」。

    仍然要勾确认（§10.4「不可撤销的拦」）：标签和文献都没事，但**归属没了**
    ——一个二十个标签的组删掉之后，要把它们一个一个点回去，没有哪一个动作能
    把它变回来。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    group = _require_own_group(session, account.id, library_id, group_id)
    if not confirm:
        return _back_to_settings(
            "删分组得勾上那个确认框——组里标签的归属没法一键恢复",
            tag_library_id=library_id,
            edit_panel=f"grp-del-{group_id}",
            anchor="tag-groups",
        )
    orphaned = delete_tag_group(session, group_id)
    session.commit()
    return _back_to_settings(
        notice=f"删了分组「{group.name}」，{orphaned} 个标签回到未分组（标签本身没动）",
        tag_library_id=library_id,
        anchor="tag-groups",
    )


@router.post("/settings/tags/{tag_id}/groups")
def set_tag_groups_route(
    tag_id: int,
    library_id: int = Form(...),
    group_ids: list[int] = Form([]),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把一个标签归到**哪几个**分组里。一个都不勾 = 退出所有组（未分组）。

    ★ **传全集，不是加一个/减一个**（同 `set_tag_color` / `set_work_starred`）：
    这是从一屏可能已经过期的 HTML 上勾的，"加一个"的语义依赖"现在有哪些"，
    两次提交的结果就取决于到达顺序。

    ★ **这个面板不需要 `members_submitted` 那种标记**（组那一侧的编辑面板要，
    §48.6）：那个表单同时带着组名，所以"零个勾"和"一个只改名字的提交"长得
    一模一样；而这个表单**只装分组这一件事**，零个勾只可能是"我要它退出所有
    组"。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)
    tags = list_tags(session, library_id=library_id, include_disabled=True)
    tag = next((t for t in tags if t.id == tag_id), None)
    if tag is None:
        raise HTTPException(status_code=404, detail="标签不存在")

    # 每个组都过一遍归属校验：id 是从页面上来的，不是你的就 404（和这一页
    # 别处一样，不区分"没有"和"不是你的"）。
    groups = [_require_own_group(session, account.id, library_id, gid) for gid in group_ids]

    try:
        set_tag_groups(session, tag_id, group_ids=[g.id for g in groups])
    except (TagGroupNotFound, TagNotFound, ValueError) as exc:
        return _back_to_settings(str(exc), tag_library_id=library_id, anchor="tags")
    session.commit()
    # 拼提示用的是上面**已经查过**的那几行，不再查一遍。
    where = (
        "，现在不属于任何分组"
        if not groups
        else "，现在在 " + "、".join(f"「{g.name}」" for g in groups)
    )
    return _back_to_settings(
        notice=f"「{tag.name}」的分组改好了{where}", tag_library_id=library_id, anchor="tags"
    )


@router.post("/settings/tags/{tag_id}/merge-into")
def merge_tag_into_route(
    tag_id: int,
    library_id: int = Form(...),
    into_tag_id: int = Form(...),
    target_name: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把**这一个**标签并进**那一个**（§39.H2 的行级「合并到…」）。

    和 `/settings/tags/merge` 的关系：底下调的是同一个
    `features/tag_grouping.merge_tags`，但这两条路由回答的不是同一个问题——
    那一条是"把这 N 个合并成一个叫 X 的标签"（AI 提案走它，一组可能有三四个），
    这一条是"把这一个塞进那一个"。所以不是两个入口做同一件事，而是两种操作
    共用一个 feature 调用。

    `target_name` 留空 = **用目标标签的名字**（也就是真正的"并进去"）。填了
    就是顺手改个名——`merge_tags` 的 `target_name` 走 `create_tag` 的同名幂等
    逻辑，所以填目标自己的名字和留空是一回事。

    名字在**服务端**从 `into_tag_id` 解析出来，不让页面把它传上来：页面上那个
    下拉的 value 是 id，而 `merge_tags` 要的是名字——让页面同时传两份（id 和
    name）就等于把"这个 id 叫什么"这件事复制一份到前端，改了名字两边就对不上。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    panel = f"tag-merge-{tag_id}"
    tags = {tag.id: tag for tag in list_tags(session, library_id=library_id, include_disabled=True)}
    # 两个 id 都要查一遍。只校验库归属是不够的：它们都是从表单来的，不查的话
    # 换个 id 就能动别人库里的标签（和 `/color` 那条同一个理由）。
    for candidate in (tag_id, into_tag_id):
        if candidate not in tags:
            raise HTTPException(status_code=404, detail="标签不存在或不属于这个库")
    if tag_id == into_tag_id:
        return _back_to_settings(
            "合并到自己没有意义——选一个别的标签",
            tag_library_id=library_id, edit_panel=panel, anchor="tags",
        )

    name = target_name.strip() or tags[into_tag_id].name
    try:
        merge_tags(
            session,
            account_id=account.id,
            library_id=library_id,
            tag_ids=[tag_id, into_tag_id],
            target_name=name,
        )
    except (TagNotFound, TagGroupingError, ValueError) as error_detail:
        return _back_to_settings(
            str(error_detail), tag_library_id=library_id, edit_panel=panel, anchor="tags"
        )
    session.commit()
    return _back_to_settings(
        notice=f"已把「{tags[tag_id].name}」并进「{name}」",
        tag_library_id=library_id,
        anchor="tags",
    )


@router.post("/settings/tags/{tag_id}/delete")
def delete_tag_route(
    tag_id: int,
    library_id: int = Form(...),
    confirm: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删掉一个标签，连它在 `work_tags` 里的全部关联一起（不碰文献本身）。

    ★ **这一条要勾确认框才生效**，和这一页别的「删除」都不一样。规矩是
    §10.4 定的那条——**可撤销的不拦，不可撤销的拦**：

    - 回收站里的软删、吊销令牌、删 AI 连接 → 都不拦（删错了重配一个就是了，
      或者本来就能 Restore）；
    - 删标签 → **没有撤销**。一个用在 40 篇文献上的标签删掉之后，那 40 条
      关联也一起没了，重建一个同名标签是空的。所以照"彻底删除"那一条的办法
      加一道确认（`features/library_browse` 的 purge 也是这么拦的）。

    面板里把篇数写出来，让用户在按之前就看见代价。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    tags = {tag.id: tag for tag in list_tags(session, library_id=library_id, include_disabled=True)}
    if tag_id not in tags:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个库")

    panel = f"tag-del-{tag_id}"
    if not confirm:
        return _back_to_settings(
            "删标签没法撤销——要勾上那个确认框才会真删",
            tag_library_id=library_id, edit_panel=panel, anchor="tags",
        )

    name = tags[tag_id].name
    used = len(list_work_ids_for_tag(session, tag_id))
    delete_tag(session, tag_id)
    session.commit()
    return _back_to_settings(
        notice=f"标签「{name}」删掉了（从 {used} 篇文献上摘掉了它）",
        tag_library_id=library_id,
        anchor="tags",
    )


@router.post("/settings/tags/{tag_id}/toggle")
def toggle_tag_route(
    tag_id: int,
    library_id: int = Form(...),
    enabled: bool = Form(...),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """停用 / 启用一个标签。

    **传目标值，不是"翻一下"**（§39.G2）：这个按钮是从一屏可能已经过期的
    HTML 上点的，toggle 的语义依赖"现在是什么状态"，两次快点或者两个标签页
    同时点，结果取决于到达顺序——用户看到的是"点了没反应"。

    **不用勾确认**（§10.4「可撤销的不拦，不可撤销的拦」）：停用是可逆的，
    关联一条都不动，启用回来就什么都回来了。和这张卡片上的「删除」正好相反。

    停用之后它在界面上彻底不可见（标签▾ 下拉、侧栏、卡片上的 pill 全没了），
    所以**正常路径上压根选不到它** = 打不上。后端那句拒绝（`add_tag_to_work`
    里的 `TagDisabled`）兜的是过期的表单和按名字打标签那条路，目的不是加一道
    功能，是别让"关联建了而 pill 藏着"表现成点了没反应。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    tags = {tag.id: tag for tag in list_tags(session, library_id=library_id, include_disabled=True)}
    if tag_id not in tags:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个库")

    set_tag_enabled(session, tag_id, enabled=enabled)
    session.commit()
    word = "启用" if enabled else "停用"
    return _back_to_settings(
        notice=f"标签「{tags[tag_id].name}」已{word}",
        tag_library_id=library_id,
        anchor="tags",
    )


@router.post("/settings/tags/bulk")
def bulk_tag_action_route(
    library_id: int = Form(...),
    tag_ids: list[int] = Form([]),
    action: str = Form(...),
    confirm: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """标签库卡片上的多选框 + 「批量停用」「批量删除」。

    和上面两条单条路由（`toggle_tag_route`/`delete_tag_route`）调的是同一对
    domain 函数，这条只是省掉"一个一个点"——语义和代价跟单条完全一样：
    批量停用可逆、不用勾确认；批量删除和单条删除同一道闸（§10.4），没有
    「批量就不用确认」这种特例。

    `tag_ids` 里混进不属于这个库的 id（换个库之间切换时表单没刷新过就会
    发生）直接忽略，不报错——跟 `move_tag_route` 对不认识的 id 的处理一样，
    静默过滤比 404 掉整个批量操作更不惊扰人。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    tags = {tag.id: tag for tag in list_tags(session, library_id=library_id, include_disabled=True)}
    picked = [tag_id for tag_id in tag_ids if tag_id in tags]
    if not picked:
        return _back_to_settings(
            "先勾选至少一个标签", tag_library_id=library_id, anchor="tags",
        )

    if action == "disable":
        for tag_id in picked:
            set_tag_enabled(session, tag_id, enabled=False)
        session.commit()
        return _back_to_settings(
            notice=f"已停用 {len(picked)} 个标签",
            tag_library_id=library_id,
            anchor="tags",
        )

    if action == "delete":
        if not confirm:
            return _back_to_settings(
                "删标签没法撤销——要勾上那个确认框才会真删",
                tag_library_id=library_id, anchor="tags",
            )
        used_total = 0
        for tag_id in picked:
            used_total += len(list_work_ids_for_tag(session, tag_id))
            delete_tag(session, tag_id)
        session.commit()
        return _back_to_settings(
            notice=f"删掉了 {len(picked)} 个标签（从总共 {used_total} 篇文献上摘掉了关联）",
            tag_library_id=library_id,
            anchor="tags",
        )

    raise HTTPException(status_code=400, detail=f"不认识的批量操作：{action!r}")


@router.post("/settings/tags/{tag_id}/color")
def set_tag_color_route(
    tag_id: int,
    library_id: int = Form(...),
    color: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """给一个标签设颜色。空串 = 回到按名字 hash 的默认配色。

    **先校验这个标签属不属于这个库**，不能只校验库归属：`tag_id` 是从表单来
    的，不查一遍的话换个 id 就能改别人库里的标签颜色（`set_tag_color` 本身只
    按主键取行，它不认识"库"这个概念，这是 domain 层刻意的机械）。

    颜色值不在这里校验。展示层 `tag_color_class()` 对不认识的值一律退回默认
    配色，所以存进去一个怪值最坏的结果是"看起来没生效"，不会把页面弄坏——
    而把校验放在这里会让以后往调色板里加颜色变成要同时改两处。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    tags = {tag.id: tag for tag in list_tags(session, library_id=library_id, include_disabled=True)}
    if tag_id not in tags:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个库")

    set_tag_color(session, tag_id, color=color.strip())
    session.commit()
    return _back_to_settings(
        notice=f"标签「{tags[tag_id].name}」的颜色改好了",
        tag_library_id=library_id,
        anchor="tags",
    )
