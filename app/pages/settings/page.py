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

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from app.bot.config import (
    MAX_IDLE_MINUTES,
    MIN_IDLE_MINUTES,
    forget_destination,
    get_bot_settings,
    save_bot_settings,
)
from app.pages.settings import examples as seed_examples
from app.shell.deps import (
    ai_llm_resolve,
    ai_llm_transport,
    current_account,
    db,
    metadata_lookup_resolve,
    metadata_lookup_transport,
    telegram_transport,
)
from app.shell.deps import log_file as log_file_dependency
from app.shell.registry import NavItem
from app.shell.settings_tabs import (
    ANCHOR_TABS,
    DEFAULT_SETTINGS_TAB,
    SETTINGS_TAB_IDS,
    menu_context,
    tab_url,
)
from app.shell.tagcolors import TAG_COLOR_LABELS, TAG_COLOR_PALETTE, tag_color_class
from app.shell.templating import local_time, templates
from app.shell.tenant import each_library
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
    detach_template_sections,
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
    SEARCH_KINDS,
    IntentDTO,
    IntentNotFound,
    create_intent,
    delete_intent,
    get_intent,
    list_discovery_runs,
    list_intent_destination_ids,
    list_intent_versions,
    list_intents,
    set_intent_destinations,
    update_intent,
)
from domain.intents import (
    forget_destination as forget_intent_routes,
)
from domain.jobs import JobNotFound, get_job, list_jobs
from domain.libraries import LibraryNotFound, list_libraries_for_account, resolve_scope
from domain.naming import (
    NamingTemplateNotFound,
    clear_active_naming_template,
    delete_naming_template,
    get_naming_template,
    list_naming_templates,
    set_active_naming_template,
)
from domain.rooms import forget_destination as forget_rooms_of_destination
from domain.schedules import delete_schedule, list_schedules, upsert_schedule
from domain.tags import (
    TagGroupNotFound,
    TagNameTaken,
    TagNotFound,
    count_works_by_tag,
    create_tag_group,
    delete_tag,
    delete_tag_group,
    get_tag,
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
from features.chat_delivery import (
    APPRISE_CONNECTION_KIND,
    PURPOSE_COMMAND,
    TelegramError,
    TelegramNotConfigured,
    add_apprise_destination,
    add_telegram_destination,
    check_telegram_destination,
    create_topic_for_destination,
    delete_telegram_destination,
    destination_bot_ids,
    destination_credentials,
    destination_purposes,
    list_destinations,
    list_push_targets,
    list_telegram_destinations,
    replace_bot_token,
    set_default_telegram_destination,
    set_telegram_destination_enabled,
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
    list_source_specs,
    rotate_secret_value,
    set_default_source_credential,
    source_spec,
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
    add_outlook_profile,
    check_mail_profile,
    delete_mail_profile,
    is_outlook,
    list_mail_profiles,
    mail_config_of,
    outlook_pending,
    outlook_poll,
    outlook_start,
    set_active_mail_profile,
    set_mail_profile_enabled,
    update_mail_profile,
)
from features.query_planner import compile_intent_query
from features.tag_grouping import (
    JOB_KIND_PROPOSE,
    MIN_POOL_FOR_GROUPING,
    TagGroupingError,
    apply_tag_groups,
    enqueue_propose,
    merge_tags,
    parse_propose_result,
)
from features.uploading import (
    add_naming_template,
    edit_naming_template,
    enqueue_rename_to_template,
    last_rename_job,
    pending_rename_job,
    preview_naming,
)
from infra.config import settings
from infra.db import bind_library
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

#: `domain.intents.SEARCH_KINDS` 里每个值在设置页复选框上显示成什么人话
#: ——`SEARCH_KINDS` 本身只是给校验用的一组合法字符串，不带展示文案，
#: 这份标签只在这一层（页面）需要，不下沉进 domain。
INTENT_SEARCH_KIND_LABELS = {
    "literature": "文献（Crossref + PubMed）",
    "grant": "资助项目（NIH RePORTER）",
}
#: ★ 漏标文案的后果是复选框上出现一个没有名字的选项——这条断言在 import
#: 时就把漏写的那一个拦住，不用等到有人手动点开设置页才发现。
assert set(INTENT_SEARCH_KIND_LABELS) == SEARCH_KINDS, "INTENT_SEARCH_KIND_LABELS 和 SEARCH_KINDS 不同步"

#: 标签库一次画多少行；「再显示 50 个」每次加这么多。
TAGS_STEP = 50


@dataclass(frozen=True)
class TagView:
    """标签库现在看的是哪一段（搜索词 + 画几行）。表单带着它走，操作完回到同一个样子。"""

    q: str = ""
    shown: int = TAGS_STEP

    def params(self) -> dict[str, str]:
        out = {}
        if self.q:
            out["tag_q"] = self.q
        if self.shown > TAGS_STEP:
            out["tags_shown"] = str(self.shown)
        return out


def _tag_view(q: str, shown: int) -> TagView:
    return TagView(q=q.strip(), shown=max(shown, TAGS_STEP))


def tag_view_form(tag_q: str = Form(""), tags_shown: int = Form(TAGS_STEP)) -> TagView:
    return _tag_view(tag_q, tags_shown)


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
    anchor: str,
    notice: str | None = None,
    tag_library_id: int | None = None,
    edit_panel: str | None = None,
    view: TagView | None = None,
) -> RedirectResponse:
    """回设置页。

    `anchor` = 回到哪张卡片（`ANCHOR_TABS` 里的一个）。它同时决定回到哪个 tab
    （`?tab=`）——设置页一次只渲染一个 tab。

    `tag_library_id` / `view` 是给「标签库」那个 tab 用的：操作完要回到同一个库、
    同一个搜索词和显示行数。
    """
    params = {"tab": ANCHOR_TABS[anchor]}
    if error:
        params["error"] = error
    if notice:
        params["notice"] = notice
    if error or notice:
        params["at"] = anchor        # 提示显示在这张卡片里（见 shell 的 _feedback.html / base.html）
    if tag_library_id is not None:
        params["tag_library_id"] = str(tag_library_id)
    if view is not None:
        params.update(view.params())
    # 存失败了要让那一块**继续展开着**，不然用户填的东西连错在哪都看不见。
    # 值是那一块的 DOM id（`tpl-edit-3` / `tok-new`），不是某张卡片自己的记录 id。
    if edit_panel:
        params["edit"] = edit_panel
    query = "&".join(f"{key}={quote(value)}" for key, value in params.items())
    return RedirectResponse(f"/settings?{query}#{anchor}", status_code=303)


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
    bind_library(session, library_id)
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
    if not libraries:
        return libraries, None
    bind_library(session, libraries[0].id)
    return libraries, libraries[0].id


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


def _visible_tags(tags: list, view: TagView, edit_panel: str | None) -> tuple[list, int]:
    """这一次画哪几行标签，以及还有几个没画。正在展开面板的那个标签永远画出来。"""
    needle = view.q.casefold()
    matched = [t for t in tags if needle in t.name.casefold()] if needle else tags
    shown = matched[: view.shown]
    hidden = len(matched) - len(shown)
    target = re.fullmatch(r"tag-(?:color|group|merge|del)-(\d+)", edit_panel or "")
    if target:
        wanted = int(target.group(1))
        if all(t.id != wanted for t in shown):
            shown = [*shown, *(t for t in tags if t.id == wanted)]
    return shown, hidden


def _tag_pool_context(session, library_id: int | None, view: TagView, edit_panel: str | None) -> dict:
    """标签池（+ 分组卡片）要的东西。整页和「确认合并」回的那个片段共用。"""
    tags = (
        list_tags(session, library_id=library_id, include_disabled=True)
        if library_id is not None
        else []
    )
    visible, hidden = _visible_tags(tags, view, edit_panel)
    # 一条查询数全部标签，不是逐个标签查，见 count_works_by_tag。
    counts = count_works_by_tag(session, library_id=library_id) if library_id is not None else {}
    view_query = urlencode(view.params())
    return {
        "tag_library_id": library_id,
        "tags": tags,
        "visible_tags": visible,
        "hidden_tag_count": hidden,
        "tags_step": TAGS_STEP,
        "tag_q": view.q,
        "tags_shown": view.shown,
        "tag_view_query": f"&{view_query}" if view_query else "",
        "tag_counts": counts,
        # 和文献库页侧栏用同一份配色规则（`app/shell/tagcolors`）。
        "tag_color_classes": {tag.id: tag_color_class(tag.name, tag.color) for tag in tags},
        "tag_palette": _tag_palette(),
        "edit_panel": edit_panel,
        **_tag_group_context(session, library_id, tags),
    }


# 每个 tab 一个取数函数：**只查自己这一块要的东西**。


def _ai_tab(session, account: AccountDTO, opts: dict) -> dict:
    return {
        "ai_profiles": list_ai_profiles(session, account_id=account.id),
        "ai_providers": sorted(PROVIDERS),
    }


def _ai_review_tab(session, account: AccountDTO, opts: dict) -> dict:
    review_templates = list_review_templates(session, account_id=account.id)
    tag_templates = list_tag_templates(session, account_id=account.id)
    return {
        # AI 刚编译出来的那份要求（**没落库**）。只有没 JS 的那条路会用到它。
        "review_proposal": opts.get("review_proposal"),
        "review_templates": review_templates,
        # 「这段要求是 AI 写的吗 / 描述后来改过吗」——判定在 domain 一处定义。
        "review_ai_written": {t.id: instruction_is_ai_written(t) for t in review_templates},
        "review_stale": {t.id: instruction_is_stale(t) for t in review_templates},
        "review_template_max": MAX_REVIEW_TEMPLATES,
        "review_selected_count": sum(1 for t in review_templates if t.enabled),
        "tag_template_proposal": opts.get("tag_template_proposal"),
        "tag_templates": tag_templates,
        "tag_template_ai_written": {t.id: tag_instruction_is_ai_written(t) for t in tag_templates},
        "tag_template_stale": {t.id: tag_instruction_is_stale(t) for t in tag_templates},
        "tag_template_max": MAX_TAG_TEMPLATES,
        "tag_template_selected_count": sum(1 for t in tag_templates if t.enabled),
    }


def _tags_tab(session, account: AccountDTO, opts: dict) -> dict:
    libraries, library_id = _pick_tag_library(session, account.id, opts.get("tag_library_id"))
    return {
        "libraries": libraries,
        **_tag_pool_context(session, library_id, opts["view"], opts.get("edit_panel")),
        # AI 标签语言是**账号级**的：跨库共用一个答案。
        "tag_language": tag_language(session, account.id),
        "tag_language_labels": TAG_LANGUAGE_LABELS,
        # 整页渲染时重新接上"最近一次 AI 提案"，见 `_recent_propose_job_ids`。
        "recent_propose_job_ids": (
            _recent_propose_job_ids(session, account_id=account.id, library_id=library_id)
            if library_id is not None
            else {}
        ),
    }


def _intents_tab(session, account: AccountDTO, opts: dict) -> dict:
    intents = list_intents(session, account_id=account.id)
    # 逐条查：意图数量级是个位数。
    latest_versions, latest_runs = {}, {}
    for intent in intents:
        versions = list_intent_versions(session, intent.id)
        latest_versions[intent.id] = versions[0] if versions else None
        runs = list_discovery_runs(session, intent_id=intent.id, limit=1)
        latest_runs[intent.id] = runs[0] if runs else None
    return {
        "intents": intents,
        "intent_latest_versions": latest_versions,
        "intent_latest_runs": latest_runs,
        "intent_schedules": {
            schedule.target_id: schedule
            for schedule in list_schedules(session, account_id=account.id)
            if schedule.target_kind == INTENT_SCHEDULE_TARGET_KIND
        },
        # 复选框顺序固定——"文献"排第一。
        "intent_search_kind_options": [
            (kind, INTENT_SEARCH_KIND_LABELS[kind]) for kind in ("literature", "grant")
        ],
        "push_targets": [(row.id, row.name) for row in list_push_targets(session, account.id)],
        "intent_routes": {
            intent.id: set(list_intent_destination_ids(session, intent.id)) for intent in intents
        },
    }


def _extension_tab(session, account: AccountDTO, opts: dict) -> dict:
    return {
        "api_tokens": list_api_tokens(session, account_id=account.id),
        "new_api_token": opts.get("new_api_token"),
    }


def _proxy_tab(session, account: AccountDTO, opts: dict) -> dict:
    proxies = list_proxies(session, account.id)
    active = active_proxy(session, account.id)
    return {
        "proxies": proxies,
        # 生效的那条（= 取件真正会用的）。0 = 一条都没有。
        "active_proxy_id": active.id if active else 0,
        "proxy_templates": {row.id: proxy_template_of(row) for row in proxies},
        "proxy_status": proxy_test_status(session, account.id),
        "institution_total": institution_count(),
    }


def _sources_tab(session, account: AccountDTO, opts: dict) -> dict:
    return {
        "connections": list_source_credentials(session, account_id=account.id),
        # `SourceSpec` 是"这个来源长什么样"唯一的住处。
        "source_specs": list_source_specs(),
        "source_spec_by_key": {spec.key: spec for spec in list_source_specs()},
    }


def _citation_tab(session, account: AccountDTO, opts: dict) -> dict:
    return {
        "styles": sorted(list_styles()),
        "current_style": resolve_citation_style(session, account_id=account.id),
    }


def _naming_tab(session, account: AccountDTO, opts: dict) -> dict:
    rows = list_naming_templates(session, account_id=account.id)
    return {
        "naming_templates": rows,
        # 生效的那一条。0 = 保留原始文件名。
        "active_naming_id": next((row.id for row in rows if row.is_active), 0),
        "naming_previews": {row.id: preview_naming(row.pattern) for row in rows},
        "naming_other_previews": {
            row.id: preview_naming(row.other_pattern, original_filename="mmc1.xlsx") if row.other_pattern
            else "保留原始文件名" for row in rows},
        # 占位清单只有一处定义（`caps/bibformats`）。
        "naming_key_hints": {**NAMING_KEY_HINTS, "filename": "附件上传时的原名（不含后缀），给其他附件用"},
        "naming_rename": _naming_rename_status(session, account.id),
    }


def _logs_tab(session, account: AccountDTO, opts: dict) -> dict:
    # ★ **不读日志文件**：条目走 `GET /settings/logs/fragment`，展开才拉。
    return {"log_levels": LOG_LEVELS}


_TAB_CONTEXTS = {
    "ai": _ai_tab,
    "ai-review": _ai_review_tab,
    "tags": _tags_tab,
    "intents": _intents_tab,
    "extension": _extension_tab,
    "proxy": _proxy_tab,
    "sources": _sources_tab,
    "citation": _citation_tab,
    "naming": _naming_tab,
    "mail": lambda session, account, opts: _mail_context(session, account.id),
    "telegram": lambda session, account, opts: _telegram_bot_context(session, account.id),
    "logs": _logs_tab,
}
assert set(_TAB_CONTEXTS) | {"backups", "drives"} == set(SETTINGS_TAB_IDS), "tab 清单和取数函数不同步"


def _render_settings(
    request: Request,
    session,
    account: AccountDTO,
    tab: str,
    *,
    error: str | None = None,
    notice: str | None = None,
    edit_panel: str | None = None,
    at: str | None = None,
    **opts,
) -> HTMLResponse:
    """渲染设置页的**一个** tab。

    有几条路由不能重定向（扩展令牌的明文、AI 编译出来的提案都只存在这一次），
    它们直接调这里，指明自己是哪个 tab。
    """
    opts.setdefault("view", TagView())
    return templates.TemplateResponse(
        request,
        "settings/index.html",
        {
            **menu_context(tab),
            "error": error,
            "notice": notice,
            "feedback_at": at if at in ANCHOR_TABS else None,
            # 哪一块内嵌编辑面板一开始就是展开的（值 = 那一块的 DOM id）。
            "edit_panel": edit_panel,
            **_TAB_CONTEXTS[tab](session, account, {**opts, "edit_panel": edit_panel}),
        },
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_view(
    request: Request,
    tab: str | None = None,
    error: str | None = None,
    notice: str | None = None,
    at: str | None = None,
    tag_library_id: int | None = None,
    tag_q: str = "",
    tags_shown: int = TAGS_STEP,
    edit: str | None = None,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if tab is None and tag_library_id is not None:
        tab = "tags"
    if tab not in SETTINGS_TAB_IDS:
        tab = DEFAULT_SETTINGS_TAB
    if tab not in _TAB_CONTEXTS:          # 别的页面模块渲染的 tab（备份与迁移）
        return RedirectResponse(tab_url(tab), status_code=303)
    return _render_settings(
        request, session, account, tab,
        error=error, notice=notice, edit_panel=edit, at=at,
        tag_library_id=tag_library_id, view=_tag_view(tag_q, tags_shown),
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
    return _render_settings(
        request, session, account, "extension",
        notice="令牌已生成。**现在就复制**——离开这一页之后就看不到了。",
        new_api_token=plaintext,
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
    other_pattern: str = Form(""),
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
        add_naming_template(session, account_id=account.id, name=name, pattern=pattern, other_pattern=other_pattern)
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
    other_pattern: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改名字和 pattern。**生效不在这儿改**——它有自己的按钮（§42.3②）。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_naming_template(session, account.id, template_id)
    try:
        edit_naming_template(session, template_id=template_id, name=name, pattern=pattern,
                             other_pattern=other_pattern)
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
        # Outlook（OAuth）：正在等用户在微软页面上点同意的那次授权；服务器配了微软应用才能连
        "outlook_pending": {row.id: outlook_pending(session, account_id=account_id, profile_id=row.id)
                            for row in profiles if is_outlook(row)},
        "outlook_available": bool(settings().onedrive_client_id),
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

# ── Telegram 命令机器人（refs/telegram-bot-design.md）────────────────────────
# 配置存在账号级设置里（`app/bot/config.py`），bot 进程（`python -m app.bot`）每 30 秒对账一次，
# 所以这里改完不用重启。**不新建机器人**：命令频道 = 一条 `telegram_destination`，可以直接选已有的，
# 也可以「复用已有 bot 的 token + 填一个新频道」建一条新目的地。


def _telegram_bot_context(session, account_id: int) -> dict:
    bot = get_bot_settings(session, account_id)
    destinations = list_telegram_destinations(session, account_id)
    bot_ids = destination_bot_ids(session, account_id)
    shared = {did: sum(1 for other in bot_ids.values() if other == bid) for did, bid in bot_ids.items()}
    from app.shell.telegram_mirror import source_chats
    return {
        "mirror_sources": source_chats(session, account_id, ""),
        "mirror_targets": [(row.id, row.name, str(row.config.get("chat_id") or "")) for row in destinations
                           if not row.config.get("thread_id") and str(row.config.get("chat_id") or "").startswith("-")],
        "tg_bot_ids": bot_ids, "tg_shared": shared, "instance_name": settings().instance_name,
        "tg_command_bot": bot_ids.get(bot.destination_id, "") if bot.destination_id else "",
        "dest_rows": [
            (row, row.id == bot.destination_id, destination_purposes(row),
             row.kind == APPRISE_CONNECTION_KIND)
            for row in list_destinations(session, account_id)
        ],
        "tgbot": bot,
        "tg_rows": [(row, row.id == bot.destination_id) for row in destinations],
        "tgbot_destinations": [
            (row.id, row.name, str(row.config.get("chat_id") or "")) for row in destinations
        ],
        "tgbot_idle_range": (MIN_IDLE_MINUTES, MAX_IDLE_MINUTES),
    }


@router.post("/settings/telegram-bot")
def save_telegram_bot_route(
    enabled: str = Form(""),
    destination_id: str = Form(""),
    idle_minutes: str = Form("30"),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """存开关、命令频道和聊天空闲超时。开着开关却没选频道会被拒——开了也没有地方收消息。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    turn_on = enabled == "on"
    chosen = int(destination_id) if destination_id.strip().isdigit() else None
    if chosen is not None:
        owned = {row.id for row in list_telegram_destinations(session, account.id)}
        if chosen not in owned:
            return _back_to_settings("没有这条 Telegram 目的地", anchor="telegram")
    if turn_on and chosen is None and get_bot_settings(session, account.id).destination_id is None:
        return _back_to_settings("要先选一个命令频道才能开启", anchor="telegram")
    save_bot_settings(
        session, account.id, enabled=turn_on, destination_id=chosen,
        idle_minutes=int(idle_minutes) if idle_minutes.strip().isdigit() else 30,
    )
    return _back_to_settings(notice="已保存" + ("，机器人最迟 30 秒后开始收消息" if turn_on else "，机器人已关闭"),
                             anchor="telegram")


@router.post("/settings/telegram-bot/auto-topic")
def auto_topic_telegram_bot_route(
    reuse_destination_id: str = Form(""),
    name: str = Form("📚 文献命令"),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(telegram_transport),
):
    """一键：在已有 Telegram 目的地所在的群里**自动新建一个命令话题**，并选为命令频道。
    复用那条目的地的 bot token 和群，不动那条推送目的地本身。群要开了话题功能、bot 要有
    「管理话题」权限，不满足时 Telegram 的原话会带回页面。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if not reuse_destination_id.strip().isdigit():
        return _back_to_settings("先选一个已有的 Telegram 目的地（它所在的群会用来新建话题）", anchor="telegram")
    destination_id = int(reuse_destination_id)
    try:
        source, token = destination_credentials(session, account_id=account.id, destination_id=destination_id)
        thread_id = create_topic_for_destination(
            session, account_id=account.id, destination_id=destination_id,
            name=name.strip() or "📚 文献命令", transport=transport)
        created = add_telegram_destination(
            session, account_id=account.id, name=f"命令话题 {name.strip() or '文献命令'}",
            chat_id=str(source.config.get("chat_id") or ""), thread_id=thread_id, bot_token=token,
            purposes=[PURPOSE_COMMAND])
    except (ConnectionNotFound, TelegramNotConfigured, TelegramError, AppError) as exc:
        return _back_to_settings(f"没建成话题：{exc}", anchor="telegram")
    current = get_bot_settings(session, account.id)
    save_bot_settings(session, account.id, enabled=current.enabled, destination_id=created.id,
                      idle_minutes=current.idle_minutes)
    return _back_to_settings(notice="命令话题建好了，已选为命令频道；记得打开上面的开关", anchor="telegram")


def _own_telegram_destination_or_back(session, account_id: int, destination_id: int):
    """这条目的地是我的才放行；不是（或不存在）回同一句——不泄露存在性。"""
    if destination_id not in {row.id for row in list_destinations(session, account_id)}:
        return _back_to_settings("没有这条 Telegram 目的地", anchor="telegram")
    return None


@router.post("/settings/telegram/destinations")
def add_telegram_destination_route(
    chat_id: str = Form(""),
    thread_id: str = Form(""),
    name: str = Form(""),
    reuse_destination_id: str = Form(""),
    bot_token: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """加一条 Telegram 目的地：填 bot token，或者**复用已有目的地的 bot token**（只填新的群/频道/话题）。
    这个账号的第一条自动成为默认推送目的地；之后加的不抢默认。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    chat_id = chat_id.strip()
    if not chat_id:
        return _back_to_settings("chat id 不能是空的（形如 -100123… 或 @频道名）", anchor="telegram")
    token = bot_token.strip()
    if not token:
        if not reuse_destination_id.strip().isdigit():
            return _back_to_settings("选一个已有目的地来复用它的 bot，或者填 bot token", anchor="telegram")
        try:
            _row, token = destination_credentials(
                session, account_id=account.id, destination_id=int(reuse_destination_id))
        except (ConnectionNotFound, TelegramNotConfigured) as exc:
            return _back_to_settings(str(exc), anchor="telegram")
    try:
        add_telegram_destination(
            session, account_id=account.id, name=name.strip(), chat_id=chat_id,
            thread_id=int(thread_id) if thread_id.strip().isdigit() else None, bot_token=token)
    except AppError as exc:
        return _back_to_settings(str(exc), anchor="telegram")
    return _back_to_settings(notice="加好了", anchor="telegram")


@router.post("/settings/telegram/apprise")
def add_apprise_destination_route(
    name: str = Form(""),
    url: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """加一条 Apprise 通用目的地（Discord/企业微信/Slack/Bark/ntfy…，一条 URL）。只能**推送**；
    URL 里有 token，加密存库，页面上看不到、取不回来。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        add_apprise_destination(session, account_id=account.id, name=name.strip(), url=url)
    except AppError as exc:
        return _back_to_settings(str(exc), anchor="telegram")
    return _back_to_settings(notice="加好了，点「测一下」可以校验 URL 格式", anchor="telegram")


def _mirror_page(request: Request, session, account: AccountDTO, source: str, target_id: int, error: str | None = None):
    from app.shell import telegram_mirror
    target, _token = destination_credentials(session, account_id=account.id, destination_id=target_id)
    items = telegram_mirror.plan_mirror(session, account.id, source_chat=source, target_destination_id=target_id)
    pending = sum(1 for item in items if not item.done)
    steps = pending + sum(item.intent_topics for item in items if not item.done)
    return templates.TemplateResponse(request, "settings/mirror.html", {
        **menu_context("telegram"), "items": items, "source": source, "target": target, "error": error,
        "seconds": int(steps * telegram_mirror.PAUSE_SECONDS) + 5,
    })


@router.get("/settings/telegram/mirror", response_class=HTMLResponse)
def telegram_mirror_preview_route(
    request: Request, source: str = "", target_id: str = "",
    account: AccountDTO | None = Depends(current_account), session=Depends(db),
):
    """预览：旧群里的哪些话题目的地会在新群里重建（话题名可改），不联网、不改任何东西。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if not source.strip() or not target_id.strip().isdigit():
        return _back_to_settings("先选旧群和新群那条目的地", anchor="telegram")
    gone = _own_telegram_destination_or_back(session, account.id, int(target_id))
    if gone is not None:
        return gone
    from app.shell.telegram_mirror import MirrorError
    try:
        return _mirror_page(request, session, account, source.strip(), int(target_id))
    except (MirrorError, TelegramNotConfigured) as exc:
        return _back_to_settings(str(exc), anchor="telegram")


@router.post("/settings/telegram/mirror")
def telegram_mirror_run_route(
    source: str = Form(""),
    target_id: str = Form(""),
    source_ids: list[int] = Form([]),
    titles: list[str] = Form([]),
    switch: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(telegram_transport),
):
    """真的去新群里建话题和目的地。要几十秒（Telegram 限制建话题的频率）。重复点没有害处：建过的会跳过。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    if not source.strip() or not target_id.strip().isdigit():
        return _back_to_settings("先选旧群和新群那条目的地", anchor="telegram")
    gone = _own_telegram_destination_or_back(session, account.id, int(target_id))
    if gone is not None:
        return gone
    from app.shell.telegram_mirror import MirrorError, run_mirror
    try:
        result = run_mirror(
            session, account.id, source_chat=source.strip(), target_destination_id=int(target_id),
            titles=dict(zip(source_ids, titles, strict=False)), switch=switch == "on", transport=transport)
    except (MirrorError, TelegramNotConfigured, TelegramError, ConnectionNotFound) as exc:
        return _back_to_settings(str(exc), anchor="telegram")
    parts = [f"新建 {len(result.created)} 个话题和目的地", f"{result.intent_topics} 个意向专属话题"]
    if result.skipped:
        parts.append(f"{result.skipped} 个以前建过、已跳过")
    if result.switched:
        parts.append("已把" + "、".join(result.switched) + "换成新的")
    if result.failed:
        failed = "；".join(result.failed)
        return _back_to_settings(
            "；".join(parts) + f"。没建成：{failed}。再点一次会接着做没做完的", anchor="telegram")
    return _back_to_settings(notice="；".join(parts), anchor="telegram")


@router.post("/settings/telegram/destinations/{destination_id}/token")
def replace_telegram_token_route(
    destination_id: int,
    new_token: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(telegram_transport),
):
    """换令牌：共用同一个令牌的目的地一起换；新令牌先 getMe 验证，不能用就一条都不改。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    gone = _own_telegram_destination_or_back(session, account.id, destination_id)
    if gone is not None:
        return gone
    try:
        changed = replace_bot_token(
            session, account_id=account.id, destination_id=destination_id, new_token=new_token, transport=transport)
    except (TelegramNotConfigured, TelegramError, ConnectionNotFound) as exc:
        return _back_to_settings(str(exc), anchor="telegram")
    return _back_to_settings(notice=f"令牌已换，共 {changed} 条目的地一起更新", anchor="telegram")


@router.post("/settings/telegram/destinations/{destination_id}/enabled")
def set_telegram_destination_enabled_route(
    destination_id: int,
    enabled: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    refused = _own_telegram_destination_or_back(session, account.id, destination_id)
    if refused is not None:
        return refused
    set_telegram_destination_enabled(
        session, account_id=account.id, destination_id=destination_id, enabled=enabled == "1")
    return _back_to_settings(notice="已启用" if enabled == "1" else "已停用", anchor="telegram")


@router.post("/settings/telegram/destinations/{destination_id}/default")
def set_default_telegram_destination_route(
    destination_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    refused = _own_telegram_destination_or_back(session, account.id, destination_id)
    if refused is not None:
        return refused
    set_default_telegram_destination(session, account_id=account.id, destination_id=destination_id)
    return _back_to_settings(notice="已设为默认推送", anchor="telegram")


@router.post("/settings/telegram/destinations/{destination_id}/check")
def check_telegram_destination_route(
    destination_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    transport=Depends(telegram_transport),
):
    """`getMe`：只验证 bot token，**不发消息**。结果落在那一行上，页面显示上一次的结论。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    refused = _own_telegram_destination_or_back(session, account.id, destination_id)
    if refused is not None:
        return refused
    result = check_telegram_destination(
        session, account_id=account.id, destination_id=destination_id, transport=transport)
    if result.ok:
        return _back_to_settings(notice=f"通了：{result.message}", anchor="telegram")
    return _back_to_settings(f"没通：{result.message}", anchor="telegram")


@router.post("/settings/telegram/destinations/{destination_id}/delete")
def delete_telegram_destination_route(
    destination_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """删一条目的地（连它存着的 bot token）。它如果是命令频道，命令机器人同时关掉。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    refused = _own_telegram_destination_or_back(session, account.id, destination_id)
    if refused is not None:
        return refused
    delete_telegram_destination(session, account_id=account.id, destination_id=destination_id)
    forget_intent_routes(session, destination_id)
    forget_rooms_of_destination(session, account.id, destination_id)
    session.commit()
    stopped = forget_destination(session, account.id, destination_id)
    return _back_to_settings(
        notice="已删除" + ("；它是命令频道，命令机器人已关闭" if stopped else ""), anchor="telegram")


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


# ---- Outlook / Microsoft 365：用微软账号授权，不用 SMTP 密码 ---------------------


@router.post("/settings/mail-profiles/outlook")
def create_outlook_profile_route(
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """加一条 Outlook 配置并立刻向微软要登录码——页面回来就显示码和步骤。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    try:
        profile = add_outlook_profile(session, account_id=account.id)
        outlook_start(session, account_id=account.id, profile_id=profile.id)
    except (AppError, SmtpError) as exc:
        session.commit()                         # 配置已建好，只是没要到码：留着，用户可点「连接」重试
        return _back_to_settings(str(exc), anchor="mail")
    return _back_to_settings(notice="已向微软要到登录码，按下面的步骤完成授权", anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/outlook/start")
def start_outlook_route(
    profile_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_mail_profile(session, account.id, profile_id)
    try:
        outlook_start(session, account_id=account.id, profile_id=profile_id)
    except (AppError, SmtpError) as exc:
        return _back_to_settings(str(exc), anchor="mail")
    return _back_to_settings(notice="已向微软要到登录码，按下面的步骤完成授权", anchor="mail")


@router.post("/settings/mail-profiles/{profile_id}/outlook/poll")
def poll_outlook_route(
    profile_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """页面每隔几秒问一次：用户在微软页面上点完了没有。"""
    if account is None:
        return JSONResponse({"status": "error", "message": "登录已过期，请刷新页面"}, status_code=401)
    _require_own_mail_profile(session, account.id, profile_id)
    try:
        status = outlook_poll(session, account_id=account.id, profile_id=profile_id)
    except (AppError, SmtpError) as exc:
        session.commit()                         # 码过期/被拒绝时已清掉待授权状态
        return JSONResponse({"status": "error", "message": str(exc)})
    session.commit()
    return JSONResponse({"status": status})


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
    plain_value: str = Form(""),
    secret_value: str = Form(""),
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
            plain_value=plain_value.strip() or None,
            secret_value=secret_value.strip() or None,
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
    plain_value: str = Form(""),
    secret_value: str = Form(""),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """改一个数据源凭据：名字 +（这个来源真的有的话）明文配置项 / 凭据。

    **按这条连接真实的 `SourceSpec` 分派，不按表单里恰好带了哪几个字段**
    ——伪造一个表单只会被拒掉，不会变成一句看不懂的报错：

    | 字段类型 | 存法 | 空的时候 |
    |---|---|---|
    | 明文配置项（比如 crossref 的 `mailto`） | 明文进 config | **清空**它 |
    | 凭据（比如 pubmed 的 `api_key`） | 加密存库、永不回填 | **别动**它 |

    最后那一列的差别不是随手定的，它跟着"这个字段回填得回来吗"走：明文
    字段在页面上看得见，所以把框清空就是"我要去掉它"；凭据字段永远看不
    见，所以框是空的只能是"我没打算改"——否则改一下名字就把 key 弄丢了，
    而且一点提示都没有（和「邮件发送」那张卡片的密码、AI 连接那张的 key
    同一条规矩）。

    `enabled` / `is_default` **不在这里**：它们各有自己的按钮，而且必须传目标值
    而不是"翻一下"（§39.G2）。混进这个部分更新里的话，用户只改了个名字就会悄悄
    把它停用掉（§38.3 那个坑的同款）。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    connection = _require_source_credential_owned(session, account.id, connection_id)

    panel = f"src-edit-{connection_id}"
    if not name.strip():
        return _back_to_settings("连接名不能为空", edit_panel=panel, anchor="sources")

    spec = source_spec(connection.config.get("source"))

    # 填了**这个来源没有**的那个字段 → 照实拒掉，不要默默忽略。页面上
    # 渲染不出这种组合（编辑面板只给这个来源真的有的那几个框），所以走到
    # 这儿的只能是脚本/老书签——而"默默当没看见"会让它以为换好了。
    if plain_value.strip() and spec.plain_field is None:
        return _back_to_settings(
            f"source={spec.key!r}（{spec.label}）没有明文配置项",
            edit_panel=panel, anchor="sources",
        )
    if secret_value.strip() and spec.secret_field is None:
        return _back_to_settings(
            f"source={spec.key!r}（{spec.label}）没有凭据字段",
            edit_panel=panel, anchor="sources",
        )

    fields = {"name": name.strip()}
    if spec.plain_field:
        fields["plain_value"] = plain_value.strip()

    try:
        update_source_credential(session, connection_id, **fields)
        if spec.secret_field and secret_value.strip():
            rotate_secret_value(session, connection_id, secret_value=secret_value.strip())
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


# ── 载入示例 ──────────────────────────────────────────────────────────────

_EXAMPLE_ANCHORS = {
    "naming": "naming",
    "review": "ai-review",
    "tag": "ai-tag-templates",
    "intent": "intents",
}


@router.post("/settings/examples/{kind}")
def load_examples_route(
    kind: str,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """把这一类的示例补进来。只补不覆盖：同名的跳过，用户自己写的不动。"""
    if account is None:
        return RedirectResponse("/login", status_code=303)
    anchor = _EXAMPLE_ANCHORS.get(kind)
    if anchor is None:
        raise HTTPException(status_code=404, detail="没有这类示例")
    try:
        if kind == "naming":
            result = seed_examples.load_naming(session, account_id=account.id)
        elif kind == "review":
            result = seed_examples.load_review(session, account_id=account.id, too_many=TooManyTemplates)
        elif kind == "tag":
            result = seed_examples.load_tag(session, account_id=account.id, too_many=TooManyTagTemplates)
        else:
            result = seed_examples.load_intent(session, account_id=account.id)
    except (TemplateError, ValueError) as error:
        return _back_to_settings(str(error), anchor=anchor)
    session.commit()
    return _back_to_settings(notice=result.message(), anchor=anchor)


# ── 研究意图（intents）────────────────────────────────────────────────────


@router.post("/settings/intents/create")
def create_intent_route(
    name: str = Form(...),
    question_text: str = Form(...),
    candidate_limit: int = Form(40),
    lookback_days: int = Form(7),
    search_kinds: list[str] = Form(default_factory=lambda: ["literature"]),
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
            search_kinds=search_kinds,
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
    #: ★ 复选框"没勾"在 HTML 表单里**不会提交这个字段**（不是提交一个空
    #: 值）——和 `toggle_intent_route` 的 `enabled: bool = Form(...)` 不
    #: 同一种情况（那边是单个 checkbox，这里是同名的一组）。默认空列表
    #: 是对的：表单页面本身在模板里保证"至少勾一个"（和 `create_intent`
    #: 这一层的"不能是空的"校验是两道独立的闸，前端拦不住的后端仍然挡）。
    search_kinds: list[str] = Form(default_factory=list),
    #: 推送去向：勾的目的地 id。`route_form` 是表单里的标记——它在才说明这一块出现过（没勾任何一个
    #: = 回到跟随默认）；缺了就不碰路由，避免旧表单/别的入口误清掉。
    route_form: str = Form(""),
    destination_ids: list[str] = Form(default_factory=list),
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
            search_kinds=search_kinds,
        )
    except ValueError as error:
        return _back_to_settings(str(error), anchor="intents")
    if route_form:
        allowed = {row.id for row in list_push_targets(session, account.id)}
        wanted = [int(x) for x in destination_ids if x.strip().isdigit() and int(x) in allowed]
        set_intent_destinations(session, intent_id, wanted)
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
        return _render_settings(
            request, session, account, "ai-review",
            error=error,
            notice=None if error else "AI 写好了要求——看一眼，改也行，然后点保存",
            review_proposal=(
                None
                if error
                else {"template_id": template_id, "name": name, "instruction": instruction}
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
    for _library_id in each_library(session, account.id):
        detach_template_sections(session, template_id)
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
        return _render_settings(
            request, session, account, "ai-review",
            error=error,
            notice=None if error else "AI 写好了要求——看一眼，改也行，然后点保存",
            tag_template_proposal=(
                None
                if error
                else {"template_id": template_id, "name": name, "instruction": instruction}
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
    view: TagView = Depends(tag_view_form),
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
        return _back_to_settings(str(exc), tag_library_id=tag_library_id, anchor="tags", view=view)
    session.commit()
    return _back_to_settings(
        notice=f"AI 标签语言已设为「{TAG_LANGUAGE_LABELS[value]}」",
        tag_library_id=tag_library_id,
        anchor="tags", view=view,
    )


#: 批量确认（`__batchConfirmProposals`）连续点几十条时，`merge_tags_route`/
#: `toggle_tag_route` 原来每一条都要重渲染整个标签池（几百个标签、
#: 每个还要查分组关系/算颜色），2026-12-04 实测单条 ~0.45-0.5s，批量
#: 二三十条时这笔重渲染的钱**付了二三十遍**，而中间那些渲染结果展示出来
#: 立刻又被下一条覆盖掉，没人看得到——真正要紧的只有批量跑完之后那一次。
#: 批量循环里中间那些请求带上 `skip_render=true`，服务端照常把那条真正的
#: 合并/停用提交掉，只是跳过这笔白花的渲染，回一个空响应；最后一条照常
#: 渲染，标签池换成批量跑完之后的样子。单条手动点"确认"不受影响——还是
#: 老样子立刻看到最新的标签池。
_SKIP_RENDER_ACK = HTMLResponse("", status_code=200)


def _tag_pool_fragment(request: Request, session, library_id: int, view: TagView) -> HTMLResponse:
    """合并完之后的标签池那一块（名字/篇数/颜色都变了）。

    **只回这一块**：AI 提案不落库，整页重渲染会把用户手里那份提案弄丢；而剩下
    的几条建议不需要重算（提案之间互斥，合掉一组不会让别的组失效）。
    搜索词和显示行数跟页面上现在的一样。
    """
    return templates.TemplateResponse(
        request, "settings/_tag_pool.html", _tag_pool_context(session, library_id, view, None)
    )


@router.post("/settings/tags/merge")
def merge_tags_route(
    request: Request,
    library_id: int = Form(...),
    tag_ids: list[int] = Form([]),
    target_name: str = Form(""),
    fragment: bool = Form(False),
    skip_render: bool = Form(False),
    view: TagView = Depends(tag_view_form),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """手动建组——勾选 ≥2 个标签 + 填合并后的名字。

    `merge_tags` 自己会去重 `tag_ids`、校验它们都属于这个库（见
    features/tag_grouping 的 docstring），这里只做"至少选两个、名字不能空"
    这道页面层能直接拒绝的检查，省一次往返。

    AI 提案确认合并走的也是这一条路由——模板里那几份表单只是预填了
    `tag_ids`/`target_name` 的同款表单。

    `skip_render`：批量确认（`__batchConfirmProposals`）连续点好几十条时用——
    见 `toggle_tag_route` 同名参数的docstring，道理一样。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    # 片段这条路（提案行上的「确认」走它）把失败回成 4xx + 一句话：JS 据此
    # 把那一行留着、错误写在行内。整页那条路照旧走全局横幅。
    def failed(message: str):
        if fragment:
            return HTMLResponse(message, status_code=400)
        return _back_to_settings(message, tag_library_id=library_id, anchor="tags", view=view)

    if len(set(tag_ids)) < 2 or not target_name.strip():
        return failed("合并标签至少需要选 2 个不同的标签，并填写合并后的标签名")

    try:
        merge_tags(
            session, account_id=account.id, library_id=library_id, tag_ids=tag_ids, target_name=target_name
        )
    except TagNotFound as error_detail:
        # 分库布局下别的库的标签在这个库里根本查不到，话要和单库时一样
        return failed(f"标签不存在或不属于这个库：{error_detail}")
    except (TagGroupingError, ValueError) as error_detail:
        return failed(str(error_detail))
    session.commit()
    if fragment:
        if skip_render:
            return _SKIP_RENDER_ACK
        return _tag_pool_fragment(request, session, library_id, view)
    return _back_to_settings(
        notice=f"已合并成标签「{target_name.strip()}」", tag_library_id=library_id, anchor="tags", view=view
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


#: 三种提案各自的"卡片标题"+确认按钮指向哪条路由+文案。`run_propose_job`
#: 存的 `result["kind"]`（`"groups"`/`"duplicates"`/`"simplify"`）就是这张
#: 表的 key——结果路由靠它决定渲染哪个模板、填哪些文案，不用额外传参数。
_PROPOSE_KIND_META = {
    "groups": {
        "label": "AI 分组提案",
        "slot_id": "tag-groups-proposals",
        "apply_action": "/settings/tag-groups/apply",
        "confirm_label": "确认分组",
        "confirm_title": "新建这个分组，把这几个标签放进去（标签本身不动，随时能改）",
        "empty_text": (
            f"没有提出分组方案——要么标签还太少（分组是为了让侧栏上百个标签能扫得过来，"
            f"少于 {MIN_POOL_FOR_GROUPING} 个用不上，这种情况下压根不会去问 AI），"
            f"要么 AI 觉得这些标签现在这样就挺好。"
        ),
    },
    "duplicates": {
        "label": "AI 重复标签",
        "slot_id": "tag-duplicates-proposals",
        "apply_action": "/settings/tags/merge",
        "confirm_label": "确认合并",
        "confirm_title": "把这几个标签合并成一个——不可逆",
        "empty_text": "AI 没有找到写法重复的标签。",
    },
}

#: 「精简」提案形状不一样（合并簇+停用列表混在一起，渲染用的是
#: `_tag_simplify_proposals.html`），不在上面那张表里，槏位 id 单独记一个。
_SIMPLIFY_SLOT_ID = "tag-simplify-proposals"

#: 三种提案类型全集。`features.tag_grouping._PROPOSE_KINDS` 是那个模块的
#: 私有常量，没有经 contract.py 导出，这里按 `_PROPOSE_KIND_META` 的两个
#: 键加上 "simplify" 自己记一份——两边各自是"这个模块认哪些取值"，不是同
#: 一份数据硬要拆成两处。
_PROPOSE_KINDS = (*_PROPOSE_KIND_META.keys(), "simplify")


def _slot_id_for(proposal_kind: str | None) -> str:
    """三种提案各自的结果槏位 id——2026-12-03 从共用的 `tag-proposals` 拆成
    三个独立槏位（`tag-groups-proposals`/`tag-duplicates-proposals`/
    `tag-simplify-proposals`），这样三个提案能同时跑、互不覆盖，前端
    (`index.html`) 把它们各自包成一个下拉，来回切换看结果。
    """
    if proposal_kind == "simplify":
        return _SIMPLIFY_SLOT_ID
    return _PROPOSE_KIND_META.get(proposal_kind, _PROPOSE_KIND_META["duplicates"])["slot_id"]


#: 整页刷新时还要不要把"最近一次 AI 提案"捞出来重新接上——超过这个时间就
#: 不找了，免得几天前随手点过一次、早忘了的提案每次开设置页都跳出来。
_RECENT_PROPOSE_WINDOW = timedelta(hours=24)


def _recent_propose_job_ids(session, *, account_id: int, library_id: int) -> dict[str, int]:
    """这个库每种提案（分组/重复/精简）**最近一次**的 job id，整页渲染时用。

    ★ 排队之后（2026-12-03 的改动）`data-pending-job-id` 只活在浏览器内存
    的 DOM 属性里——`__onBackgroundWorkDone` 靠它才知道该去问哪条 job。
    用户只要刷新一下这个页面、或者过一会儿才回来看，这个属性就没了：job
    在数据库里早就跑完、结果也在，但页面上**没有任何东西知道该去问它**，
    表现成"提交了却看不到结果"（不是真的慢，是页面把线索丢了）。

    这里把线索在整页渲染时**重新接上**：找到每种 kind 最近一条 job，原样
    标成"待解析"（`tag_proposal_pending.html` 的 `data-pending-job-id`），
    不管它实际是 queued/running 还是早就 succeeded——页面加载时那段 JS
    （见 `index.html` 的 `__resolvePendingProposals`）会立刻去问一次结果，
    真的还没跑完的话就原样换回"正在后台算"，跑完的话立刻换成真结果，
    两种情况不用在这里分别判断。
    """
    cutoff = datetime.now(UTC).replace(tzinfo=None) - _RECENT_PROPOSE_WINDOW
    found: dict[str, int] = {}
    for job in list_jobs(session, account_id=account_id, kind=JOB_KIND_PROPOSE):
        if len(found) == len(_PROPOSE_KINDS):
            break
        if job.created_at < cutoff:
            break  # list_jobs 按 created_at desc 排好，更早的只会更老
        if job.library_id != library_id:
            continue
        kind = (job.payload or {}).get("proposal_kind")
        if kind not in _PROPOSE_KINDS or kind in found:
            continue
        found[kind] = job.id
    return found


def _enqueue_tag_proposal(
    proposal_kind: str,
    *,
    request: Request,
    library_id: int,
    account: AccountDTO | None,
    session,
    fragment: bool,
):
    """排队一次 AI 提案（建议分组/找重复/精简建议），**不再同步跑**。

    提示词是整个标签池，池子一大（几百条）要几十秒到接近两分钟——同步跑
    的话这几个按钮点一下，发请求的那个 HTTP 连接就得一直攥着等那么久，
    网页表现成"卡住了"。改成排队之后这条请求只做"配置对不对"这一道同步
    校验（连接解析不出来当场报错，不排一条注定失败的 job），真正的 LLM
    调用交给 worker，前端靠 `/activity` 那套通用轮询 + `__onBackgroundWorkDone`
    发现跑完了再来 `/settings/tags/propose-result/{job_id}` 取结果——和
    `features.ai_enrichment.enqueue_bulk_tag` 那条批量打标签路线同一个道理。

    `proposal_kind`："groups" | "duplicates" | "simplify"。三者的提案形状
    不一样（前两个是一份 clusters 列表，精简是合并簇+停用列表混在一起），
    但"排队"这一步对三者是同一件事，所以这里收口；渲染哪个模板留给结果
    路由按 `result["kind"]` 分派。
    """
    kind_label = "AI 精简建议" if proposal_kind == "simplify" else _PROPOSE_KIND_META[proposal_kind]["label"]
    slot_id = _slot_id_for(proposal_kind)

    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    connection_id = default_ai_profile_id(session, account_id=account.id)
    error: str | None = None
    job_id: int | None = None
    if connection_id is None:
        error = NO_AI_PROFILE_ERROR
    else:
        try:
            resolve_ai_profile(session, connection_id)  # 配置错了立刻报，不排队
        except (ValueError, TagGroupingError) as error_detail:
            error = str(error_detail)
        else:
            job = enqueue_propose(
                session, account_id=account.id, library_id=library_id,
                proposal_kind=proposal_kind, connection_id=connection_id,
                prefer_language=tag_language(session, account.id),
            )
            job_id = job.id

    if fragment:
        return templates.TemplateResponse(
            request,
            "settings/_tag_proposal_pending.html",
            {
                "slot_id": slot_id,
                "tag_proposal_kind": kind_label,
                "tag_proposal_error": error,
                "tag_proposal_job_id": job_id,
            },
        )

    # 没有 JS 的话排队之后没法轮询——没法做得比"告诉用户去哪儿看"更好，
    # 老实说清楚就是了，不假装整页刷新能等到结果。
    notice = None if error else f"{kind_label}已经提交到后台，跑完之后刷新这个页面就能看到结果"
    return _render_settings(
        request, session, account, "tags", error=error, notice=notice, tag_library_id=library_id,
    )


@router.post("/settings/tags/propose-groups", response_class=HTMLResponse)
def propose_tag_groups_route(
    request: Request,
    library_id: int = Form(...),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    return _enqueue_tag_proposal(
        "groups", request=request, library_id=library_id, account=account, session=session, fragment=fragment,
    )


@router.post("/settings/tags/propose-duplicates", response_class=HTMLResponse)
def propose_tag_duplicates_route(
    request: Request,
    library_id: int = Form(...),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    return _enqueue_tag_proposal(
        "duplicates", request=request, library_id=library_id, account=account, session=session, fragment=fragment,
    )


@router.post("/settings/tags/propose-simplify", response_class=HTMLResponse)
def propose_tag_simplify_route(
    request: Request,
    library_id: int = Form(...),
    fragment: bool = Form(False),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    return _enqueue_tag_proposal(
        "simplify", request=request, library_id=library_id, account=account, session=session, fragment=fragment,
    )


@router.get("/settings/tags/propose-result/{job_id}", response_class=HTMLResponse)
def tag_proposal_result_route(
    request: Request,
    job_id: int,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
):
    """提案跑完了没——`__onBackgroundWorkDone` 发现 `/activity` 报过
    `tag_grouping_propose` 之后，拿页面上记着的 `job_id` 来问这条路由。

    **还在跑就原样再回一次"正在后台算"那块**：轮询可能提前问到（`/activity`
    那条通用接口按账号扫全部活跃 job，不是按这一个 job 精确推送），这里是
    幂等的，不会因为问早了就报错。
    """
    if account is None:
        raise HTTPException(status_code=401, detail="请先登录")
    try:
        job = get_job(session, job_id)
    except JobNotFound:
        raise HTTPException(status_code=404, detail="任务不存在") from None
    if job.account_id != account.id or job.kind != JOB_KIND_PROPOSE:
        raise HTTPException(status_code=404, detail="任务不存在")

    library_id = job.library_id
    assert library_id is not None
    bind_library(session, library_id)

    if job.status not in {"succeeded", "failed"}:
        pending_kind = (job.payload or {}).get("proposal_kind")
        return templates.TemplateResponse(
            request,
            "settings/_tag_proposal_pending.html",
            {
                "slot_id": _slot_id_for(pending_kind),
                "tag_proposal_kind": "AI 精简建议"
                if pending_kind == "simplify"
                else _PROPOSE_KIND_META.get(pending_kind, {}).get("label", "AI 提案"),
                "tag_proposal_error": None,
                "tag_proposal_job_id": job.id,
            },
        )

    tags_by_id = {
        tag.id: tag for tag in list_tags(session, library_id=library_id, include_disabled=True)
    }

    if job.status == "failed":
        error = (job.counts or {}).get("error") or "AI 提案失败"
        proposal_kind = (job.payload or {}).get("proposal_kind")
        if proposal_kind == "simplify":
            return templates.TemplateResponse(
                request,
                "settings/_tag_simplify_proposals.html",
                {
                    "tag_library_id": library_id, "tags_by_id": tags_by_id,
                    "tag_simplify_proposal": None, "tag_simplify_error": error,
                },
            )
        meta = _PROPOSE_KIND_META.get(proposal_kind, _PROPOSE_KIND_META["duplicates"])
        return templates.TemplateResponse(
            request,
            "settings/_tag_proposals.html",
            {
                "tag_library_id": library_id, "tags_by_id": tags_by_id, "slot_id": meta["slot_id"],
                "tag_proposals": (), "tag_proposal_kind": meta["label"], "tag_proposal_error": error,
                **_proposal_labels(
                    meta["apply_action"], meta["confirm_label"], meta["confirm_title"], meta["empty_text"]),
            },
        )

    result = parse_propose_result(job) or {}
    kind = result.get("kind")
    if kind == "simplify":
        return templates.TemplateResponse(
            request,
            "settings/_tag_simplify_proposals.html",
            {
                "tag_library_id": library_id, "tags_by_id": tags_by_id,
                "tag_simplify_proposal": result, "tag_simplify_error": None,
            },
        )
    meta = _PROPOSE_KIND_META.get(kind, _PROPOSE_KIND_META["duplicates"])
    return templates.TemplateResponse(
        request,
        "settings/_tag_proposals.html",
        {
            "tag_library_id": library_id, "tags_by_id": tags_by_id, "slot_id": meta["slot_id"],
            "tag_proposals": result.get("proposals", ()), "tag_proposal_kind": meta["label"],
            "tag_proposal_error": None,
            **_proposal_labels(
                meta["apply_action"], meta["confirm_label"], meta["confirm_title"], meta["empty_text"]),
        },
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
    view: TagView = Depends(tag_view_form),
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
            str(exc), tag_library_id=library_id, edit_panel="grp-edit-0", anchor="tag-groups", view=view
        )
    session.commit()
    return _back_to_settings(
        notice=f"加了分组「{group.name}」", tag_library_id=library_id, anchor="tag-groups", view=view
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
    view: TagView = Depends(tag_view_form),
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
        return _back_to_settings(message, tag_library_id=library_id, anchor="tags", view=view)

    try:
        group = apply_tag_groups(
            session, library_id=library_id, name=target_name, tag_ids=tag_ids
        )
    except (TagNotFound, ValueError) as error_detail:
        return failed(str(error_detail))
    session.commit()
    if fragment:
        return _tag_pool_fragment(request, session, library_id, view)
    return _back_to_settings(
        notice=f"这 {len(set(tag_ids))} 个标签放进了分组「{group.name}」",
        tag_library_id=library_id,
        anchor="tag-groups", view=view,
    )


@router.post("/settings/tag-groups/{group_id}")
def update_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    name: str = Form(""),
    tag_ids: list[int] = Form([]),
    members_submitted: bool = Form(False),
    view: TagView = Depends(tag_view_form),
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
            anchor="tag-groups", view=view,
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
                anchor="tag-groups", view=view,
            )
        moved = added + removed

    session.commit()
    tail = f"，加了 {added} 个、摘了 {removed} 个标签" if moved else ""
    return _back_to_settings(
        notice=f"存好了：分组「{group.name}」{tail}",
        tag_library_id=library_id,
        anchor="tag-groups", view=view,
    )


@router.post("/settings/tag-groups/{group_id}/toggle")
def toggle_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    enabled: bool = Form(...),
    view: TagView = Depends(tag_view_form),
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
        anchor="tag-groups", view=view,
    )


@router.post("/settings/tag-groups/{group_id}/move")
def move_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    direction: str = Form(""),
    view: TagView = Depends(tag_view_form),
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
        return _back_to_settings(str(exc), tag_library_id=library_id, anchor="tag-groups", view=view)
    session.commit()
    return _back_to_settings(tag_library_id=library_id, anchor="tag-groups", view=view)


@router.post("/settings/tag-groups/{group_id}/delete")
def delete_tag_group_route(
    group_id: int,
    library_id: int = Form(...),
    confirm: bool = Form(False),
    view: TagView = Depends(tag_view_form),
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
            anchor="tag-groups", view=view,
        )
    orphaned = delete_tag_group(session, group_id)
    session.commit()
    return _back_to_settings(
        notice=f"删了分组「{group.name}」，{orphaned} 个标签回到未分组（标签本身没动）",
        tag_library_id=library_id,
        anchor="tag-groups", view=view,
    )


@router.post("/settings/tags/{tag_id}/groups")
def set_tag_groups_route(
    tag_id: int,
    library_id: int = Form(...),
    group_ids: list[int] = Form([]),
    view: TagView = Depends(tag_view_form),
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
        return _back_to_settings(str(exc), tag_library_id=library_id, anchor="tags", view=view)
    session.commit()
    # 拼提示用的是上面**已经查过**的那几行，不再查一遍。
    where = (
        "，现在不属于任何分组"
        if not groups
        else "，现在在 " + "、".join(f"「{g.name}」" for g in groups)
    )
    return _back_to_settings(
        notice=f"「{tag.name}」的分组改好了{where}", tag_library_id=library_id, anchor="tags", view=view
    )


@router.post("/settings/tags/{tag_id}/merge-into")
def merge_tag_into_route(
    tag_id: int,
    library_id: int = Form(...),
    into_tag_id: int = Form(...),
    target_name: str = Form(""),
    view: TagView = Depends(tag_view_form),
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
            tag_library_id=library_id, edit_panel=panel, anchor="tags", view=view,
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
            str(error_detail), tag_library_id=library_id, edit_panel=panel, anchor="tags", view=view
        )
    session.commit()
    return _back_to_settings(
        notice=f"已把「{tags[tag_id].name}」并进「{name}」",
        tag_library_id=library_id,
        anchor="tags", view=view,
    )


@router.post("/settings/tags/{tag_id}/delete")
def delete_tag_route(
    tag_id: int,
    library_id: int = Form(...),
    confirm: bool = Form(False),
    view: TagView = Depends(tag_view_form),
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
            tag_library_id=library_id, edit_panel=panel, anchor="tags", view=view,
        )

    name = tags[tag_id].name
    used = len(list_work_ids_for_tag(session, tag_id))
    delete_tag(session, tag_id)
    session.commit()
    return _back_to_settings(
        notice=f"标签「{name}」删掉了（从 {used} 篇文献上摘掉了它）",
        tag_library_id=library_id,
        anchor="tags", view=view,
    )


@router.post("/settings/tags/{tag_id}/toggle")
def toggle_tag_route(
    request: Request,
    tag_id: int,
    library_id: int = Form(...),
    enabled: bool = Form(...),
    fragment: bool = Form(False),
    skip_render: bool = Form(False),
    view: TagView = Depends(tag_view_form),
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

    `fragment=True`——AI「精简」提案里「确认停用」走的就是这条，和
    `merge_tags_route` 同一个理由：只换标签池那一块，不整页重渲染丢掉
    提案的其余条目。

    `skip_render`：批量确认连续点几十条时，中间那些不需要真的渲染标签池
    （马上就被下一条覆盖），见 `_SKIP_RENDER_ACK` 的docstring。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    _require_own_library(session, account.id, library_id)

    # 2026-12-04：这里原来靠 `list_tags(..., include_disabled=True)` 查全库
    # 几百个标签只为确认 `tag_id` 存在——和 `_tag_pool_fragment` 同量级的
    # 开销，`skip_render` 根本省不掉它，是批量停用"还是卡"的真正原因。
    # `get_tag` 是主键单行查询，换掉这个全表扫描，语义不变（标签不存在/不
    # 属于这个库都还是 404）。
    try:
        tag = get_tag(session, tag_id)
    except TagNotFound:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个库") from None
    if tag.library_id != library_id:
        raise HTTPException(status_code=404, detail="标签不存在或不属于这个库")

    set_tag_enabled(session, tag_id, enabled=enabled)
    session.commit()
    if fragment:
        if skip_render:
            return _SKIP_RENDER_ACK
        return _tag_pool_fragment(request, session, library_id, view)
    word = "启用" if enabled else "停用"
    return _back_to_settings(
        notice=f"标签「{tag.name}」已{word}",
        tag_library_id=library_id,
        anchor="tags", view=view,
    )


@router.post("/settings/tags/bulk")
def bulk_tag_action_route(
    library_id: int = Form(...),
    tag_ids: list[int] = Form([]),
    action: str = Form(...),
    confirm: bool = Form(False),
    view: TagView = Depends(tag_view_form),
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
            "先勾选至少一个标签", tag_library_id=library_id, anchor="tags", view=view,
        )

    if action == "disable":
        for tag_id in picked:
            set_tag_enabled(session, tag_id, enabled=False)
        session.commit()
        return _back_to_settings(
            notice=f"已停用 {len(picked)} 个标签",
            tag_library_id=library_id,
            anchor="tags", view=view,
        )

    if action == "delete":
        if not confirm:
            return _back_to_settings(
                "删标签没法撤销——要勾上那个确认框才会真删",
                tag_library_id=library_id, anchor="tags", view=view,
            )
        used_total = 0
        for tag_id in picked:
            used_total += len(list_work_ids_for_tag(session, tag_id))
            delete_tag(session, tag_id)
        session.commit()
        return _back_to_settings(
            notice=f"删掉了 {len(picked)} 个标签（从总共 {used_total} 篇文献上摘掉了关联）",
            tag_library_id=library_id,
            anchor="tags", view=view,
        )

    raise HTTPException(status_code=400, detail=f"不认识的批量操作：{action!r}")


@router.post("/settings/tags/{tag_id}/color")
def set_tag_color_route(
    tag_id: int,
    library_id: int = Form(...),
    color: str = Form(""),
    view: TagView = Depends(tag_view_form),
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
        anchor="tags", view=view,
    )
