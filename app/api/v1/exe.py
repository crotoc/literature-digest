"""`POST /api/v1/exe?cmd=…` —— 一个端点，一张命令表，参数全走 query。

存在的理由（用户 2026-10-28）：

> 「这么复杂的命令，只有你能操作，而人类是不可能记住这么多参数啥的」
> 「所有的参数能够这么穿 `?term=""&type="title"&dir="testdir/mydir"`，这样就
>   非常好记了」
> 「把目前的很多功能都统一成 `api/v1/exe?cmd=import&term=""&dir=""` 这样的实现」

病根不是功能少，是**接口的形状不是人能手打的**：拼 JSON 要 jq、文库要记数字 id、
每个功能一个 URL。治法是一个 URL + 一个 `cmd` 名 + 全部走 query 的参数。

    POST /api/v1/exe?cmd=import&term=34069890&dir=testdir/mydir
    GET  /api/v1/exe                      ← 列出所有 cmd 和各自的参数
    GET  /api/v1/exe?cmd=ls&dir=testdir   ← 只读的 cmd 才允许 GET

★ **`_TABLE` 是「有哪些 cmd」唯一的住处**，而 `GET /api/v1/exe` 直接把它打出来。
形状照抄 `app/worker/registry.py` 的 `_TABLE`（那张表是「worker 能跑什么」唯一的
住处），理由也一样：表自己零业务判断，每一行只指向一个现成的函数。

调研过的反面教材：Radarr 的 `POST /api/v3/command` 用**反射**按类名找
`<Name>Command`（`src/Radarr.Api.V3/Commands/CommandController.cs`），于是"有哪些
命令"这个问题在它的 API 里**没有住处**——官方文档都列不全。

几条规矩（都在这一层，不由各 cmd 自己判断）：

- **只读的 cmd 才允许 GET**，写的走 GET 一律 405。GET 会被预取、被重试、被
  `<img src=…>` 触发，那几样都不该改别人的文献库。由 `Cmd.writes` 决定。
- **参数名打错 → 422，不是静悄悄忽略**（`extra="forbid"`）。`creat_dir=true` 被
  忽略掉的症状是"我开了啊怎么没建"，而那是查不出来的。
- **令牌只认请求头**，永远不认 `?apikey=`：URL 会进服务器日志、浏览器历史和
  Referer，而这个 token 等于整个账号（§65.3）。
- **不可撤销的 cmd 必须 `confirm=true`**（§10.4），由 `Cmd.confirm` 决定。
- **会写的 cmd 可以有一个只读的预演**（`Cmd.preview`，目前只有 `merge`）：同一条
  URL 走 GET 就是"真做会发生什么"，一个字都不改。预演和真做共用同一段"选中哪几
  篇、留哪一篇"的判断，不然预演说的和真做的能不一样——那比没有预演更坏。
- **「对谁动手」只有一个住处**：`_select_works` → `resolve_selection
  (mode="all_filtered")`，也就是网页批量表单走的那一个，所以 `exe` 和界面上
  「全选所有筛选结果」选中的是同一批。
- 异常 → 状态码的翻译在 `app/api/v1/errors.as_http`，和 `works.py` 共用一份。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.api.deps import get_api_account
from app.api.v1.errors import as_http
from app.api.v1.libraries import resolve_library
from app.api.v1.works import ItemIn, ItemType, add_works_from_items, item_type_of
from app.shell import backups as backup_service
from app.shell import storage_targets
from app.shell.chat_rooms import drop_room_for_thread
from app.shell.deps import (
    ai_llm_resolve,
    ai_llm_transport,
    blob_store,
    db,
    metadata_lookup_transport,
    telegram_transport,
)
from app.shell.push_routing import resolve_destinations
from app.shell.tenant import bind_library_of_thread
from app.shell.work_chat import chat_turn, end_chat
from app.worker.backup_job import enqueue_remote_backup
from app.worker.intent_pipeline import enqueue_run_intent
from caps.bibformats import SUPPORTED_FORMATS
from domain.accounts import get_account
from domain.ai_control import (
    SegmentNotFound,
    get_segment,
    list_segments,
    search_history,
    segment_messages,
    sync_segments,
    unlink_telegram,
)
from domain.ai_reviews import list_sections as list_review_sections
from domain.backups import BackupNotFound
from domain.backups import get_record as get_backup_record
from domain.backups import list_records as list_backup_records
from domain.backups import note_download as note_backup_download
from domain.chat_threads import (
    ChatThreadNotFound,
    create_thread,
    delete_thread,
    get_thread,
    list_threads_for_account,
    search_thread_messages,
)
from domain.chat_threads import list_messages as list_chat_messages
from domain.folders import (
    delete_folder,
    ensure_folder_path,
    folder_path_of,
    list_folder_paths,
    move_folder,
    resolve_folder_path,
)
from domain.intents import (
    SEARCH_KINDS,
    create_intent,
    delete_intent,
    forget_unimported_seen,
    list_intent_destination_ids,
    list_intents,
    set_intent_destinations,
    update_intent,
)
from domain.jobs import JobDTO, get_job
from domain.libraries import list_libraries_for_account, list_members
from domain.notes import set_note
from domain.rooms import (
    KIND_CHAT,
    KIND_INTENT,
    forget_room,
    get_room,
    list_rooms,
    set_room,
)
from domain.schedules import delete_schedule, get_schedule, upsert_schedule
from domain.tags import delete_tag, list_tags
from domain.works import WorkNotFound, find_by_identifier, get_work, list_works, metadata_field_count
from features.ai_chat import AiChatError
from features.ai_enrichment import (
    NO_AI_PROFILE_ERROR,
    AiEnrichmentError,
    default_ai_profile_id,
    enqueue_bulk_review,
    enqueue_bulk_tag,
    resolve_ai_profile,
)
from features.annotating import get_work_note, set_work_note
from features.chat_delivery import (
    APPRISE_CONNECTION_KIND,
    TELEGRAM_CONNECTION_KIND,
    TelegramError,
    TelegramNotConfigured,
    create_topic_for_destination,
    default_push_destinations,
    delete_topic_for_destination,
    destination_purposes,
    list_destinations,
    list_push_targets,
)
from features.command_planner import PlannerError, screen_works
from features.dedupe_review import (
    bulk_dismiss_candidates,
    list_pending_candidates,
    merge_works,
)
from features.discovery import IntentDisabled, NoReadyQuery
from features.exporting import (
    FORMAT_CONTENT_TYPES,
    FORMAT_EXTENSIONS,
    cite_formatted_many,
    cite_keys,
    cite_latex,
    export_bibliography,
    export_with_attachments_zip,
    resolve_citation_style,
)
from features.fulltext import FULLTEXT_BATCH_SIZE, enqueue_bulk_fulltext, start_proxy_test
from features.library_browse import (
    DEFAULT_PAGE_SIZE,
    DEFAULT_SORT_BY,
    DEFAULT_SORT_DIR,
    DEFAULT_VIEW,
    list_library_page,
    resolve_selection,
)
from features.mail_delivery import check_mail_profile, list_mail_profiles
from features.metadata_lookup import AUTO, REFRESH_SOURCES, enqueue_bulk_refresh_metadata
from features.organizing import (
    bulk_add_to_folder,
    bulk_remove_from_folder,
    bulk_remove_tag,
    bulk_restore,
    bulk_soft_delete,
    create_tag_and_apply,
    purge_works,
)
from features.pdf_index import enqueue_bulk_index
from features.query_planner import compile_intent_query
from features.uploading import enqueue_rename_to_template

router = APIRouter()


def _as_list(value: Any) -> Any:
    """一个值也当一条。**「重复参数怎么读」只有这一个住处。**

    `?term=a&term=b` 给的是两条，`?term=a` 给的是一条——而 query string 里没有
    "长度 1 的列表"这种写法，所以标量要在这里包成列表，不能让每个 cmd 自己判。
    """
    return value if isinstance(value, list) else [value]


#: 可以重复给的参数（`?term=a&term=b`）。
Repeatable = Annotated[list[str], BeforeValidator(_as_list)]


class Params(BaseModel):
    """每个 cmd 的参数模型都继承它。

    `extra="forbid"` 是承重的：参数名打错就 422，而不是被忽略。被忽略的症状是
    "我明明传了"——`create_dir` 打成 `creat_dir` 时会多出一个没建的文件夹错觉。
    """

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True)
class Ctx:
    """一个 cmd 跑起来要的全部东西。

    为什么不是 `(session, account_id)` 两个参数：`purge` 要 `blob_store`、
    `discover` 要 `transport`——那几样都是 `app/shell/deps` 注入的依赖，而各 cmd
    不是路由、没法自己 `Depends`。收进一个 Ctx，路由声明一次，
    **「这个端点依赖什么」因此只有一个住处**。

    ★ `lookup_resolve` 2026-10-29 **删掉了**：`refresh` 排队之后那段 I/O 发生在
    worker 里，这一层再没有人读它。一个没人读的依赖比没有依赖糟——路由仍然声明
    它、它仍然被构造，而读它的人已经不存在了，于是下一个人会以为这里还管着它。

    `ai_transport`/`ai_resolve`：`mkintent` 编译检索式要同步打一次 LLM
    （和 `_run_discover` 不同——`enqueue_run_intent` 本身不联网，判相关性
    那部分留给 worker），用的是 `app/shell/deps.ai_llm_transport`，不是
    `lookup_transport`（那个是 Crossref/PubMed 的边界）。两条边界各自在
    测试里都默认是"确定性失败"，混用的话查起来会以为是另一条边界的问题。

    `telegram_transport`：`mktopic` 建 intent 专属话题要同步打一次
    Telegram Bot API（`createForumTopic`），第三条独立边界，同样默认
    "确定性失败"。
    """

    session: Session
    account_id: int
    blob_store: Any
    lookup_transport: Any
    ai_transport: Any
    ai_resolve: Any
    telegram_transport: Any


@dataclass(frozen=True)
class Cmd:
    """「这个 cmd 是什么、调谁」。

    `run(session, account_id, params)` 返回**可直接 JSON 化的东西**（dict / list）
    ——信封由这一层加，各 cmd 不自己拼 `{"ok": …}`。

    `writes=False` 才允许走 GET。这个标记在表里，不在各 cmd 的函数里：一个会写库
    的 cmd 忘了标记的后果是它能被 GET 触发，而那种错误必须在**一处**就能看完。

    `confirm=True` 的 cmd 必须带 `confirm=true` 才跑（§10.4：不可撤销的要拦一道）。
    这道闸也在这一层，不在各 cmd 里；参数模型必须声明 `confirm` 字段，下面
    `_TABLE` 后面那条断言会在 import 时就把漏声明的拦住。

    `run(ctx, params)` 返回的 dict 里如果有 `job_id`，分派器会把它**挪到信封上**——「这次
    留下了哪条 job」只有一个住处，不会既在 `result` 里又在信封上。

    `preview` 是**只读的预演**（给 `merge` 那种不可撤销又要点名的 cmd 用）：有它
    的话走 GET 不再 405，而是跑它、告诉你"真做会发生什么"，一个字都不改。它和
    `run` 必须共用"选中哪几篇、留哪一篇"那段判断（`merge` 是靠
    `_resolve_merge_pair` 做到的），否则预演说的和真做的能不一样——那比没有预演
    更坏。

    `returns="file"` 的那条**不走信封**：它的返回值不是"一个结果"，是一个文件
    （`export`）。把文件塞进 JSON 的代价是具体的——要先把字符串反转义才能得到一份
    能用的 .bib，而这条 cmd 存在的理由正是 `curl … -o refs.bib`。所以标在表里，
    让「这条 cmd 回什么形状」有一个住处，而不是散在文档里。
    """

    name: str
    params: type[Params]
    run: Callable[[Ctx, Any], Any]
    writes: bool = True
    confirm: bool = False
    help: str = ""
    preview: Callable[[Ctx, Any], Any] | None = None
    returns: str = "json"


# ── cmd: import ──────────────────────────────────────────────────────────────


class ImportParams(Params):
    term: Repeatable = Field(description="PMID 或标题；重复给几个就是几条")
    type: ItemType | None = Field(None, description="不给就按值本身定（全数字 = pmid）")
    dir: str | None = Field(None, description="从文库根开始的完整路径")
    dir_id: int | None = Field(None, description="`dir` 指不到时（名字带 /、同名兄弟）用它")
    create_dir: bool = Field(False, description="`dir` 缺的那几级自动建；默认关")
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


def _run_import(ctx: Ctx, p: ImportParams) -> Any:
    """直接调 `works.add_works_from_items`——**编排不在这里复制一份**。
    `POST /api/v1/works`（JSON 批量）走的是同一个它。
    """
    out = add_works_from_items(
        ctx.session,
        account_id=ctx.account_id,
        library=p.library,
        items=[ItemIn(type=p.type or item_type_of(value), value=value) for value in p.term],
        dir=p.dir,
        dir_id=p.dir_id,
        create_dir=p.create_dir,
    )
    return out.model_dump()


# ── cmd: ls ──────────────────────────────────────────────────────────────────


class SelectorParams(Params):
    """「对谁动手」这组参数。所有按条件选的 cmd（`ls` / `cp` / `mv` / `unfile` /
    `tag` / `untag`）都继承它，所以这组参数名在整套接口里只有一套写法。

    **刻意没有 `work_id`**（用户 2026-10-28：「work_id 没有意义」）：内部自增 id
    记不住也抄不对，和「文库 33」是同一个毛病。要点名确定的一篇就用 `q=`，
    以后再加 `pmid=` / `doi=`——外部标识是能抄的。
    """

    library: str | None = None
    dir: str | None = Field(None, description="只看这个文件夹（完整路径）")
    tag: Repeatable | None = Field(None, description="只看带这些标签的；可重复")
    q: str | None = Field(None, description="搜索框那一行原始文本")
    view: str = Field(DEFAULT_VIEW, description="all / trash 等")


class LsParams(SelectorParams):
    sort: str = Field(DEFAULT_SORT_BY)
    order: str = Field(DEFAULT_SORT_DIR, description="asc / desc")
    page: int = Field(1, ge=1)
    limit: int = Field(DEFAULT_PAGE_SIZE, ge=1, le=200)


def _tag_ids(session: Session, *, library_id: int, names: list[str]) -> list[int]:
    """标签**按名字**找。`(library_id, name)` 上有唯一约束，所以恰好 0 或 1 个。

    `include_disabled=True`：停用的标签上仍然挂着文献，而这里是"列出来看"不是
    "贴上去"。报错把这个库的标签列出来——只说"找不到"会让人回去翻网页。
    """
    pool = {tag.name: tag.id for tag in list_tags(session, library_id=library_id,
                                                  include_disabled=True)}
    out: list[int] = []
    for name in names:
        if name not in pool:
            raise HTTPException(
                status_code=404,
                detail=f"没有叫 {name!r} 的标签。这个库的标签："
                + ("、".join(sorted(pool)) or "（一个都没有）"),
            )
        out.append(pool[name])
    return out


def _filters(session: Session, *, library_id: int, p: SelectorParams) -> tuple[int | None, list[int]]:
    """`dir` / `tag` 这两个**名字** → id。`ls` 和「按条件选」共用一份。

    各写一份的后果是其中一条慢慢长歪，而长歪的那一次表现为「列出来的和动手的
    不是同一批」——那种错最难发现，也最贵。
    """
    with as_http():
        folder = (
            resolve_folder_path(session, library_id=library_id, path=p.dir)
            if p.dir is not None
            else None
        )
    return (folder.id if folder else None), _tag_ids(
        session, library_id=library_id, names=p.tag or []
    )


#: screen 一次最多读多少篇（每 15 篇一次 AI 请求）
SCREEN_MAX = 120


class ScreenParams(SelectorParams):
    question: str = Field(min_length=2, description="要判断的问题，比如「用了单细胞或空间转录组数据吗」")


def _run_screen(ctx: Ctx, p: ScreenParams) -> Any:
    """让 AI 读标题和摘要，逐篇判断哪些符合 `question`。**只读**，不打标签不改任何数据。
    范围和 `ls` 一样用 dir / tag / q 圈定（至少一个）。"""
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
    if connection_id is None:
        raise HTTPException(status_code=400, detail=NO_AI_PROFILE_ERROR)
    provider, model, base_url, api_key = resolve_ai_profile(ctx.session, connection_id)
    rows = list_works(ctx.session, library_id=resolved.id, work_ids=ids[:SCREEN_MAX]) if ids else []
    works = [{"id": w.id, "title": w.title, "year": w.year, "abstract": w.abstract} for w in rows]
    ctx.session.commit()      # 等 AI 的这段时间不能攥着 SQLite 写事务
    try:
        verdicts = screen_works(
            p.question, works, provider=provider, model=model, api_key=api_key, base_url=base_url,
            transport=ctx.ai_transport, resolve=ctx.ai_resolve,
        ) if works else {}
    except PlannerError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None

    def picked(kind: str) -> list[dict]:
        return [{"id": w["id"], "title": w["title"], "year": w["year"], "reason": verdicts[w["id"]][1]}
                for w in works if verdicts.get(w["id"], ("", ""))[0] == kind]

    out: dict[str, Any] = {
        "question": p.question, "in_scope": len(ids), "read": len(works),
        "yes": picked("yes"), "maybe": picked("maybe"),
        "no_count": sum(1 for v, _r in verdicts.values() if v == "no"),
        "without_abstract": sum(1 for w in works if not w["abstract"]),
        "unjudged": [w["id"] for w in works if w["id"] not in verdicts],
    }
    if len(ids) > len(works):
        out["_note"] = f"范围里有 {len(ids)} 篇，只读了前 {len(works)} 篇；缩小范围再查剩下的"
    return out


def _select_works(session: Session, *, library_id: int, p: SelectorParams) -> list[int]:
    """★ **「这一批对谁动手」唯一的住处**，而且它就是网页批量表单走的那个
    `resolve_selection(mode="all_filtered")`——所以 `exe` 和界面上「全选所有筛选
    结果」选中的是同一批，不可能长歪。

    **至少要给一个条件**：三个都不给就是整个库，而「对整个库动手」这件事必须
    是用户说出来的，不能是他漏了一个参数的后果。
    """
    if p.dir is None and not p.tag and not p.q:
        raise HTTPException(
            status_code=400,
            detail="要给 dir / tag / q 至少一个——三个都不给就是对整个库动手，"
            "那种操作必须明确说出来",
        )
    folder_id, tag_ids = _filters(session, library_id=library_id, p=p)
    with as_http():
        return resolve_selection(
            session,
            library_id=library_id,
            mode="all_filtered",
            view=p.view,
            tag_ids=tag_ids,
            folder_id=folder_id,
            query=p.q,
        )


def _batch_out(job: JobDTO, *, total: int, counts: dict | None = None, **extra) -> dict:
    """批量 cmd 的回声，一个形状。

    ★ **它收 `JobDTO`，不收「任何带 `.job` 的结果」**。排队的那几条 cmd
    （`review` / `refresh`）手里只有一条 job，没有 `outcomes`——收结果的话它们就
    只能自己拼一份同样的 dict，而那正是「同一个回声两个住处」：哪天这里多一个
    字段，排队那几条会悄悄少掉它。同步那几条自己传 `result.job`。

    ★ **`status` 承重**：这个端点上两种 job 都有——

    - **同步跑完的**（`rm` / `cp` / `tag` / `purge` …，和网页批量操作同一套）：
      回来时 `status` 已经是终态，`counts` 就是最终结果，`job_id` 是**历史记录**，
      给事后 `cmd=job&id=…` 复查用的。
    - **真排队的**（`review` / `refresh`）：`status` 是 `queued`，`counts` 里
      done/failed 全是 0 ——因为一篇都还没跑，但 `total` 已经是真的。这时
      `job_id` 才是**要轮询的那个**。

    两种长得一模一样的话，调用方只能靠「我打的是哪条 cmd」去记，而那是文档里的
    知识，不是回声里的事实。所以状态由这一个字段回答，不靠 help 里的散文。

    ★ **`counts` 可以显式传**，而这只有一个用处：切成几条 job 的那条 cmd
    （`fulltext`）。那时候 `job` 只是**第一批**，照 `job.counts` 回的话回声里会出现
    `total=482` 配 `counts.total=20` 这种自相矛盾的数。调用方传的是那几条加起来的
    那份。不传就还是这条 job 自己的（其余所有 cmd）。
    """
    return {"total": total, "status": job.status,
            "counts": job.counts if counts is None else counts,
            "job_id": job.id, **extra}


def _run_ls(ctx: Ctx, p: LsParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    folder_id, tag_ids = _filters(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        page = list_library_page(
            ctx.session,
            library_id=resolved.id,
            view=p.view,
            tag_ids=tag_ids,
            folder_id=folder_id,
            query=p.q,
            sort_by=p.sort,
            sort_dir=p.order,
            limit=p.limit,
            offset=(p.page - 1) * p.limit,
        )
    return {
        "library_id": resolved.id,
        "library_name": resolved.name,
        "total": page.total,
        "page": p.page,
        "limit": p.limit,
        "items": [
            {
                "id": card.work.id,
                "title": card.work.title,
                "year": card.work.year,
                # 作者**原样给结构**，不在这里编一套"显示用的姓名拼法"——仓库里
                # 那个答案只在模板里有，再写一份就是第二个住处。
                "authors": [
                    {"family": person.family, "given": person.given,
                     "literal": person.literal}
                    for person in card.work.authors
                ],
                "container_title": card.work.container_title,
                "tags": [tag.name for tag in card.tags],
                "dirs": [folder.name for folder in card.folders],
                "attachments": len(card.attachments),
            }
            for card in page.items
        ],
    }


# ── cmd: dirs / libs ─────────────────────────────────────────────────────────


class LibraryOnlyParams(Params):
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


def _run_dirs(ctx: Ctx, p: LibraryOnlyParams) -> Any:
    """每个文件夹的**完整路径**——`path` 可以原样填进 `dir`。"""
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    return [
        {"id": folder.id, "path": path, "name": folder.name}
        for folder, path in list_folder_paths(ctx.session, library_id=resolved.id)
    ]


class NoParams(Params):
    pass


class TagsParams(LibraryOnlyParams):
    #: 单独一个参数类，**不**往 `LibraryOnlyParams` 上加——那样 `dirs` 会白捡
    #: 一个它根本不看的参数，而"收下再忽略"正是 `extra="forbid"` 要拦的东西
    #: （`cmd=job` 不收 `library` 同一条理由，§71.9）。
    include_disabled: bool = Field(
        False, description="连停用的标签一起列（停用的筛不到也打不上，默认不列）"
    )


def _run_tags(ctx: Ctx, p: TagsParams) -> Any:
    """这个库里有哪些标签名——**可以原样填进 `tag=`**。

    ★ 它和 `dirs` / `libs` 是同一类问题的三个答案：「那个参数能填什么」。少了
    这一条的症状很具体：`tag=` 这个筛选器能用，但要知道有哪些标签名，只能故意
    写一个不存在的、靠 `_tag_ids` 那条 404 的报错把清单骗出来——而那是报错，
    不是出口（§66.3 给 `dirs` 写的理由逐字适用）。

    **默认不给停用的**（跟着 `domain.tags.list_tags` 的默认走，那条规则只有一个
    住处）。`include_disabled=true` 是管理视角，所以要显式说；回声里每条都带
    `enabled`，于是"为什么我筛不到它"看一眼就有答案。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    return [
        {"name": tag.name, "id": tag.id, "color": tag.color, "enabled": tag.enabled}
        for tag in list_tags(ctx.session, library_id=resolved.id,
                             include_disabled=p.include_disabled)
    ]


def _run_libs(ctx: Ctx, _p: NoParams) -> Any:
    """我能看到的所有文库（含别人分享进来的）。`role` 说明是我自己的还是别人的
    ——往别人的库里灌东西多半不是本意，所以这个区别要看得见。"""
    out = []
    for row in list_libraries_for_account(ctx.session, ctx.account_id):
        members = list_members(ctx.session, library_id=row.id, acting_account_id=ctx.account_id)
        role = next((m.role for m in members if m.account_id == ctx.account_id), None)
        out.append({"id": row.id, "name": row.name, "role": role})
    return out


# ── cmd: job ─────────────────────────────────────────────────────────────────


class JobParams(Params):
    id: int = Field(description="哪个 job（异步 cmd 的响应里回出来的那个 id）")


def _run_job(ctx: Ctx, p: JobParams) -> Any:
    """一条后台任务的状态。

    **不是我的 job 和不存在回同一个 404**：404/403 的差别本身就是一个可枚举的
    信息泄露（和 `resolve_library` 同一条规矩）。
    """
    with as_http():
        job = get_job(ctx.session, p.id)
    if job.account_id != ctx.account_id:
        raise HTTPException(status_code=404, detail=f"job {p.id} 不存在")
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "counts": job.counts,
        "reason": job.reason,
        "created_at": job.created_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }



# ── cmd: mkdir / mvdir / rmdir（文件夹本身）──────────────────────────────


class MkdirParams(Params):
    dir: str = Field(description="要建的完整路径；缺的那几级一起建")
    library: str | None = None


def _run_mkdir(ctx: Ctx, p: MkdirParams) -> Any:
    """`ensure_folder_path` 本来就是"缺几级建几级"，所以 `mkdir -p` 的语义是**它
    的**语义，这里不另加判断。已经在了就 `dir_created=false`，不报错。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    with as_http():
        folder, created = ensure_folder_path(ctx.session, library_id=resolved.id, path=p.dir)
        return {
            "library_id": resolved.id,
            "dir_id": folder.id,
            "dir_path": folder_path_of(ctx.session, folder.id),
            "dir_created": created,
        }


class MvdirParams(Params):
    dir: str = Field(description="要挪的文件夹（完整路径）")
    to: str | None = Field(None, description="挪到哪个文件夹下面；不给 = 挪到根目录")
    library: str | None = None


def _run_mvdir(ctx: Ctx, p: MvdirParams) -> Any:
    """挪**文件夹本身**（连整棵子树）。`to` 不给就是挪到根。

    挪进自己的子孙会造出环，`move_folder` 当场抛 `FolderCycle` → 400。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    with as_http():
        folder = resolve_folder_path(ctx.session, library_id=resolved.id, path=p.dir)
        parent = (
            resolve_folder_path(ctx.session, library_id=resolved.id, path=p.to)
            if p.to is not None
            else None
        )
        move_folder(ctx.session, folder.id, parent.id if parent else None)
        return {
            "library_id": resolved.id,
            "dir_id": folder.id,
            "dir_path": folder_path_of(ctx.session, folder.id),
        }


class RmdirParams(Params):
    dir: str = Field(description="要删的文件夹（完整路径）")
    confirm: bool = Field(False, description="必须 true——这一步没法撤销")
    library: str | None = None


def _run_rmdir(ctx: Ctx, p: RmdirParams) -> Any:
    """删文件夹，**连整棵子树**；文献一篇都不删，只清掉 work↔folder 的归属。

    那些归属没有任何办法一键恢复，所以 `confirm` 这道闸是必须的（§10.4）。
    回声里带上**删掉了哪几条路径**——"删了一个文件夹"和"删了一棵有 12 个子
    文件夹的树"是两件事，用户得看得见自己干了哪一件。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    with as_http():
        folder = resolve_folder_path(ctx.session, library_id=resolved.id, path=p.dir)
        root = folder_path_of(ctx.session, folder.id)
        gone = [
            path
            for _f, path in list_folder_paths(ctx.session, library_id=resolved.id)
            if path == root or path.startswith(root + "/")
        ]
        delete_folder(ctx.session, folder.id)
        return {"library_id": resolved.id, "removed": gone}


# ── cmd: cp / mv / unfile（文献的文件夹归属）────────────────────────────


class CpParams(SelectorParams):
    to: str = Field(description="目标文件夹的完整路径（要先存在；没有就先 mkdir）")


def _run_cp(ctx: Ctx, p: CpParams) -> Any:
    """选中的这些**也**放进 `to`，原来的归属不动（一篇文献可以同时在多个文件夹
    里——这是归属，不是文件系统里的位置）。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        target = resolve_folder_path(ctx.session, library_id=resolved.id, path=p.to)
        result = bulk_add_to_folder(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, folder_id=target.id,
        )
    return _batch_out(result.job, total=len(work_ids), dir_id=target.id,
                      dir_path=folder_path_of(ctx.session, target.id))


class MvParams(SelectorParams):
    to: str = Field(description="搬到哪个文件夹（完整路径，要先存在）")


def _run_mv(ctx: Ctx, p: MvParams) -> Any:
    """搬家 = 放进 `to` **并且**从来源 `dir` 里拿掉。

    所以 `dir` 必须给：没有来源就没有"搬"这件事可做（那是 `cp`）。来源和目标
    同一个文件夹时直接 400——加了又减等于把这些文献从文件夹里**拿出来**，
    而那绝不是打 `mv` 的人想要的。
    """
    if p.dir is None:
        raise HTTPException(
            status_code=400, detail="mv 要知道从哪儿搬——给 dir（只想放进去不拿走就用 cp）"
        )
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        source = resolve_folder_path(ctx.session, library_id=resolved.id, path=p.dir)
        target = resolve_folder_path(ctx.session, library_id=resolved.id, path=p.to)
        if source.id == target.id:
            raise HTTPException(status_code=400, detail="来源和目标是同一个文件夹")
        added = bulk_add_to_folder(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, folder_id=target.id,
        )
        bulk_remove_from_folder(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, folder_id=source.id,
        )
    return _batch_out(added.job, total=len(work_ids),
                      from_dir=folder_path_of(ctx.session, source.id),
                      dir_id=target.id, dir_path=folder_path_of(ctx.session, target.id))


class UnfileParams(SelectorParams):
    pass


def _run_unfile(ctx: Ctx, p: UnfileParams) -> Any:
    """从 `dir` 里拿出来，**不放进任何别的文件夹**；文献本身不动。
    （删文献是 `rm`，还没做；删文件夹是 `rmdir`。）
    """
    if p.dir is None:
        raise HTTPException(status_code=400, detail="unfile 要知道从哪个文件夹里拿出来——给 dir")
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        source = resolve_folder_path(ctx.session, library_id=resolved.id, path=p.dir)
        result = bulk_remove_from_folder(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, folder_id=source.id,
        )
    return _batch_out(result.job, total=len(work_ids), from_dir=folder_path_of(ctx.session, source.id))


# ── cmd: tag / untag ─────────────────────────────────────────────────────


class TagParams(SelectorParams):
    name: str = Field(min_length=1, description="标签名；没有就顺手建一个")


def _run_tag(ctx: Ctx, p: TagParams) -> Any:
    """按名字打标签，没有这个标签就顺手建——走的是网页上「一个框里敲名字」那条
    路同一个 `create_tag_and_apply`（它自己会先做全角/半角、首尾空白的收敛）。

    停用的标签打不上，当场 409（既不偷偷启用它，也不静悄悄跳过，§46.9②）。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        tag, result = create_tag_and_apply(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, name=p.name,
        )
    return _batch_out(result.job, total=len(work_ids), tag=tag.name, tag_id=tag.id)


class UntagParams(SelectorParams):
    name: str = Field(min_length=1, description="要摘掉的标签名")


def _run_untag(ctx: Ctx, p: UntagParams) -> Any:
    """摘掉一个标签。**标签本身不删**（删标签是设置页的事，而且不可撤销）。
    没有这个名字的标签 → 404 并列出这个库有哪些（走 `_tag_ids` 同一份判据）。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    tag_id = _tag_ids(ctx.session, library_id=resolved.id, names=[p.name])[0]
    with as_http():
        result = bulk_remove_tag(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, tag_id=tag_id,
        )
    return _batch_out(result.job, total=len(work_ids), tag=p.name, tag_id=tag_id)



# ── cmd: rm / restore / purge（回收站那三档）─────────────────────────────


class RmParams(SelectorParams):
    pass


def _run_rm(ctx: Ctx, p: RmParams) -> Any:
    """移入回收站（软删）。**可撤销**，所以**不要** confirm：
    `ls view=trash` 看得到，`restore` 能拿回来。真正不可撤销的是 `purge`。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        result = bulk_soft_delete(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id, work_ids=work_ids
        )
    return _batch_out(result.job, total=len(work_ids))


class RestoreParams(SelectorParams):
    #: ★ 默认就是 `trash`：要恢复的东西**只在回收站里**，默认 `all` 的话这条
    #: cmd 一篇都选不中，而症状是"点了什么都没发生"（§10.2 那个病）。
    view: str = Field("trash", description="默认 trash——要恢复的只在回收站里")


def _run_restore(ctx: Ctx, p: RestoreParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        result = bulk_restore(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id, work_ids=work_ids
        )
    return _batch_out(result.job, total=len(work_ids))


class PurgeParams(SelectorParams):
    view: str = Field("trash", description="默认 trash——只有回收站里的才能彻底删")
    confirm: bool = Field(False, description="必须 true——这一步不可撤销")


def _run_purge(ctx: Ctx, p: PurgeParams) -> Any:
    """彻底删除，**不可撤销**（连附件字节一起清）。两道闸：

    - `confirm=true`（表里 `confirm=True`，闸在分派器）；
    - **只对已经在回收站里的生效**——`purge_works` 自己对没进回收站的那几篇记
      一条 `WorkNotInTrash` 失败 outcome。那道安全网不在这一层，也不该被绕过：
      「先移入回收站」这一步是误操作唯一的缓冲（2026-10-26 我清空过一个库，
      §58.6）。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        result = purge_works(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids, blob_store=ctx.blob_store,
        )
    return _batch_out(result.job, total=len(work_ids))


# ── cmd: refresh（补元数据；排队交给 worker）────────────────────────────────

#: ★ **这里原来有一个 `MAX_REFRESH = 50` 的上限，连同它的理由一起去掉了。**
#: 那个数是**同步跑**的代价：每篇一次外部查询（PubMed 侧限流 0.34s/次），而整段
#: 攥着 SQLite 的写锁——50 篇最坏约 17 秒，已经是"别人点什么都卡一下"的边缘
#: （§12.2 记过这个真实事故）。现在这条路只排队、立刻返回，那段 I/O 发生在
#: worker 进程里，于是**上限没有理由继续存在**：留着它就变成一个说不出理由的
#: 限制，而说不出理由的限制下一个人就会随手改掉或者绕过。
#: 一次选 800 篇是合法的，它会在后台跑十几分钟，`cmd=job&id=…` 看进度。


class RefreshParams(SelectorParams):
    source: str = Field(
        AUTO,
        description=f"从哪儿补：{' / '.join(sorted(REFRESH_SOURCES))}。默认 auto：PubMed → Crossref → 按标题找，"
                    "标题分不出时有 AI 就让 AI 裁决，没有就取最像的第一篇；只填空字段",
    )


def _run_refresh(ctx: Ctx, p: RefreshParams) -> Any:
    """按 DOI/PMID 回外部源补齐元数据——**排进队列，立刻返回**。

    `source` **必须给**，不猜：Crossref 和 PubMed 回来的字段不一样，猜错一次的
    后果是一库文献的 container_title 被覆盖成另一种写法。而它是**一次性校验**，
    所以在这个请求里就报（422），不排队——十分钟后失败的那条 job 看起来莫名其妙，
    而原因是他打之前就能改掉的那种。逐篇才发现的错（这篇没有 DOI、Crossref 查
    不到）仍然是逐条 failed outcome，跑完用 `cmd=job` 看。

    ★ **`transport` / `resolve` 不再从这里传进去**：那段网络 I/O 现在发生在
    worker 进程里，worker 调 handler 时不带 transport（于是用真的那条）。测试要
    注入假 transport 就直接调 `run_bulk_refresh_job`，而不是经过这个端点——
    这也意味着「这条 cmd 有没有把 transport 传对」这个判据在这一层**没有了**，
    它整条搬到 `features/metadata_lookup` 的测试里。
    """
    if p.source not in REFRESH_SOURCES:
        raise HTTPException(
            status_code=422,
            detail=f"source 只能是 {' / '.join(sorted(REFRESH_SOURCES))}，给的是 {p.source!r}",
        )
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        job = enqueue_bulk_refresh_metadata(
            ctx.session,
            account_id=ctx.account_id,
            library_id=resolved.id,
            source=p.source,
            work_ids=work_ids,
        )
    return _batch_out(job, total=len(work_ids), source=p.source)


# ── cmd: fulltext（在线找 PDF；排队交给 worker，但上限留着）────────────────

#: ★ **这里没有篇数上限了**（2026-11-02 删，用户定：「提交多少无所谓，但是还是分批
#: 跑」）。原来是 `MAX_FULLTEXT = 20` + 一个 413，而且**只拦得住这道门**——网页批量
#: 那道门从来没有这个闸，同一个问题两个住处、其中一个是空的。
#:
#: 现在「一次最多几篇」住在 `features.fulltext.FULLTEXT_BATCH_SIZE`，语义是**切批**
#: 而不是拒绝：选 482 篇就排 25 条 job，worker 一条跑完才跑下一条。租约那条约束
#: （一条 job 装得进 `timeout_seconds`）由切批**结构上**保证，不再靠调用方记得校验。


class FulltextParams(SelectorParams):
    #: ★ **没有 `escalate` 这个参数了**（2026-11-02 删，用户定）。批量从不把撞墙的
    #: 那几篇交给扩展——登了机构 SSO 之后人机验证仍然是一个一个的，所以在批量上
    #: 「停下来等人」必然变成几百条人工待办。撞墙即失败，用户看到了自己再点一次。
    #: **留着一个不生效的开关比没有更糟**（§39.J17 同类：一个永远不起作用的开关），
    #: 所以是删掉而不是改默认值。「等扩展」只剩单篇那条路（网页 `routes_fulltext`）。
    pass


def _run_fulltext(ctx: Ctx, p: FulltextParams) -> Any:
    """批量在线找 PDF——**排进队列，立刻返回**。每篇一个独立子 job，失败的那几篇
    能单独看、单独重试。

    ★ **后置改名（§63）不在这里了。** 那一步现在跟着这条 job 走，由
    `app/worker/registry._run_bulk_fulltext` 做——它和这里一样是 app 层，所以仍然
    是"跨 feature 的组合只住 app"那条规矩。留在这里的话它会在**排队的瞬间**对一批
    还不存在的附件跑一遍，一个都改不到，而且不报错。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    if not work_ids:
        # ★ 切批之后「N 篇 → ceil(N/20) 条 job」对 0 的答案是 0 条，于是没有
        #   `jobs[0]` 可以回。以前这里会排一条 `total=0`、立刻成功的 job——而
        #   「你的条件没选中任何东西」比那条空 job 有用得多。
        raise HTTPException(
            status_code=400, detail="这个条件没选中任何文献——先用 cmd=ls 看看选中了谁",
        )
    with as_http():
        jobs = enqueue_bulk_fulltext(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            work_ids=work_ids,
        )
    # ★ `counts` 传的是这几条加起来的那份，不是第一批的（见 `_batch_out`）。排队的
    #   这一刻除了分母全是 0，所以"加起来"就是把分母换成全局总数。
    return _batch_out(
        jobs[0],
        total=len(work_ids),
        counts={"total": len(work_ids), "done": 0, "skipped": 0, "failed": 0},
        batches=len(jobs),
        job_ids=[job.id for job in jobs],
    )


# ── cmd: review（唯一真排队的一条）──────────────────────────────────────────


class ReviewParams(SelectorParams):
    overwrite: bool = Field(
        False, description="连人工改过的点评一起盖掉（默认跳过那几篇）"
    )


def _run_review(ctx: Ctx, p: ReviewParams) -> Any:
    """把一批 AI 点评**排进队列**，立刻返回——全站唯一一条真异步的 cmd。

    **不收 `connection_id`**：用哪个 AI 连接由
    `features.ai_enrichment.default_ai_profile_id` 回答，和网页上那个「AI 点评
    所选」同一个住处。让调用方传一个内部自增 id，等于把"文库 33"那个毛病
    （记不住也抄不对）再犯一次（用户：「work_id 没有意义」）。

    配置错（没配连接、一个模板都没勾）**当场报**，不排队——十分钟后失败的那条
    job 看起来莫名其妙，而原因是他点之前就能改掉的那种。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
    if connection_id is None:
        raise HTTPException(status_code=409, detail=NO_AI_PROFILE_ERROR)
    try:
        with as_http():
            job = enqueue_bulk_review(
                ctx.session, account_id=ctx.account_id, library_id=resolved.id,
                work_ids=work_ids, connection_id=connection_id,
                overwrite_edited=p.overwrite,
            )
    except AiEnrichmentError as exc:
        #: ★ 这一条**刻意不收进 `errors.as_http`**：`AiEnrichmentError` 有两种
        #: 含义——「LLM 调用失败」（它自己写着 `status_code = 502`）和「配置不
        #: 对」（一个点评模板都没建）。收进那张共用映射就得给两种含义挑**同一个**
        #: 状态码，而那正好是把两个问题塞进一个答案。
        #: 在这个调用点上只可能是后者：`enqueue_bulk_review` 只做配置校验 +
        #: 建 job，一次 LLM 都不调。所以这里 409（你的配置和这个请求冲突），
        #: 翻译贴着它唯一可能的含义。
        raise HTTPException(status_code=409, detail=str(exc)) from None
    #: 这里**没有** `result.outcomes` 可数：一篇都还没跑。`status` 回 `queued`，
    #: 轮询靠 `cmd=job&id=<job_id>`——`_batch_out` 是那个形状唯一的住处。
    return _batch_out(job, total=len(work_ids))


# ── cmd: aitag（AI 自动打标签，排队跑）──────────────────────────────────────


class AiTagParams(SelectorParams):
    pass


def _run_aitag(ctx: Ctx, p: AiTagParams) -> Any:
    """让 AI 给选中的文献打标签——**排进队列，立刻返回**（`review` 的标签版，同一个
    理由：一篇几秒到几十秒的 LLM 调用）。和 `tag`（你自己指定标签名）是两个问题。

    用哪个 AI 连接、用哪些标签模板由账号设置回答，不收参数；配置错（没连接、没勾
    标签模板）当场 409，不排队——和 `review` 同一条规矩。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    if not work_ids:
        raise HTTPException(status_code=400, detail="这个条件没选中任何文献——先用 cmd=ls 看看选中了谁")
    connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
    if connection_id is None:
        raise HTTPException(status_code=409, detail=NO_AI_PROFILE_ERROR)
    try:
        with as_http():
            job = enqueue_bulk_tag(
                ctx.session, account_id=ctx.account_id, library_id=resolved.id,
                work_ids=work_ids, connection_id=connection_id,
            )
    except AiEnrichmentError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return _batch_out(job, total=len(work_ids))


# ── cmd: index（PDF 正文建索引；排队跑，这期没有界面入口，只有这条）──────────


class IndexParams(SelectorParams):
    pass


def _run_index(ctx: Ctx, p: IndexParams) -> Any:
    """把一批文献的 PDF 正文**排进队列**建索引——`features/pdf_index`（E6
    第一期）目前唯一的触发入口，这期不做网页界面（④.1，见分支 PLAN）。

    和 `review`/`refresh` 不一样，这里没有"配置错当场拒"那一步：索引不依赖
    任何外部连接，没有东西可以提前校验失败。没有主 PDF 的那几篇逐条
    `skipped`，不是整条请求的错——用 `cmd=job` 轮询看 `counts`。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        job = enqueue_bulk_index(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id, work_ids=work_ids,
        )
    return _batch_out(job, total=len(work_ids))


# ── cmd: dups / dismiss（去重候选）──────────────────────────────────────────


def _run_dups(ctx: Ctx, p: LibraryOnlyParams) -> Any:
    """系统觉得哪些像重复——**和 `merge` 是两个问题**，所以是两条 cmd。

    `merge` 回答「把这两篇并了」（谁都能指，靠选择器）；这一条回答「系统按
    标题+年份的指纹觉得哪几对像」。混成一条的后果是 `merge` 得收一个 `pair=`，
    于是"只能合系统认出来的对"——而系统认不出来的重复（标题写法差一点）就永远
    合不了。

    `pair` 是**上一条回应刚给你的 handle**，原样填进 `cmd=dismiss&pair=`。
    和 `cmd=job&id=` 同一个形状：这种 id 不用事先记，所以不犯「文库 33」那个毛病。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    return [
        {"pair": pair.candidate.id, "reason": pair.candidate.reason,
         #: 两侧用 `_merge_side` 描述，和 `merge` 的回声**同一个形状**——两处各写
         #: 一套字段的话，同一篇文献在两条 cmd 里长得不一样。
         "a": _merge_side(pair.work), "b": _merge_side(pair.candidate_work)}
        for pair in list_pending_candidates(ctx.session, library_id=resolved.id)
    ]


class DismissParams(Params):
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")
    pair: Repeatable = Field(description="候选对的 id（cmd=dups 给的那个），可重复")


def _run_dismiss(ctx: Ctx, p: DismissParams) -> Any:
    """标记「这一对不是重复」，两篇都不动。

    **不要 confirm**，而且这是刻意跟网页那个按钮对齐的（它也是一下点掉，没有
    勾选）——同一个动作两个地方两种规矩的话，用户会以为自己记错了。判据是
    §10.4 的那条：它**一个字的数据都不删**，两篇文献原样留着，只是不再提示。

    ★ 但它是**单向**的：仓库里没有"撤回驳回"的入口（全站没有把候选改回
    `pending` 的路径），所以驳回之后这一对就不再出现在复核列表里。帮助里写明
    了这一点——代价要说出来，不是靠人自己发现。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    ids = []
    for raw in p.pair:
        try:
            ids.append(int(raw))
        except ValueError:
            raise HTTPException(
                status_code=422, detail=f"pair 要是数字（cmd=dups 给的那个），给的是 {raw!r}"
            ) from None
    with as_http():
        result = bulk_dismiss_candidates(
            ctx.session, account_id=ctx.account_id, library_id=resolved.id,
            candidate_ids=ids,
        )
    return _batch_out(result.job, total=len(ids))


# ── cmd: merge（点名两篇合并；不可撤销）──────────────────────────────────

#: `keep=` 收的是**规则**，不是"指哪一篇"。为什么不是指一篇：两条近似重复的
#: 记录，标题前缀常常一模一样、而且很可能两条都没有 doi/pmid（从 .bib 导进来的
#: 就是这样），所以"指"这个动作在这里没有可靠的写法——只有规则有。
KEEP_RULES = ("fullest", "newest", "oldest")


class MergeParams(SelectorParams):
    keep: str = Field(
        description=f"留哪一篇：{' / '.join(KEEP_RULES)}"
        "（fullest=元数据字段填得最全的；newest/oldest 按入库时间）"
    )
    confirm: bool = Field(False, description="必须 true——另一篇会被彻底删掉")


def _resolve_merge_pair(ctx: Ctx, p: MergeParams) -> tuple[int, Any, Any]:
    """选中恰好两篇、并按 `keep` 定下留谁 → `(library_id, keep, drop)`。

    ★ **预演和真做共用这一段**（`Cmd.preview` 的要求）：各写一份的话，预演说
    "会留 A"而真做留了 B，而这个 cmd 不可撤销——那种错只会在事后被发现。
    """
    if p.keep not in KEEP_RULES:
        raise HTTPException(
            status_code=422,
            detail=f"keep 只能是 {' / '.join(KEEP_RULES)}，给的是 {p.keep!r}",
        )
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    works = [get_work(ctx.session, wid) for wid in work_ids]
    if len(works) != 2:
        # 报错要能自教：把选中的都列出来，否则"选中了 3 篇"这句话没法照着改。
        listing = "；".join(
            f"[{w.id}] {w.title or '（无标题）'} ({w.year or '无年份'})" for w in works
        )
        raise HTTPException(
            status_code=400,
            detail=f"merge 只合两篇，这个条件选中了 {len(works)} 篇"
            + (f"：{listing}" if works else "——把条件写细一点"),
        )
    if p.keep == "fullest":
        scored = sorted(works, key=metadata_field_count)
        if metadata_field_count(scored[0]) == metadata_field_count(scored[1]):
            # ★ 平局**不猜**：这一步不可撤销，而两篇一样全的时候"留哪个"这个
            #   问题真的没有答案。让人改用 newest/oldest 说清楚。
            raise HTTPException(
                status_code=409,
                detail=f"两篇的元数据字段数一样（都是 {metadata_field_count(scored[0])} 个），"
                f"fullest 分不出来——改用 keep=newest 或 keep=oldest",
            )
        drop, keep = scored
    else:
        by_age = sorted(works, key=lambda w: (w.created_at, w.id))
        keep, drop = (by_age[-1], by_age[0]) if p.keep == "newest" else (by_age[0], by_age[-1])
    return resolved.id, keep, drop


def _merge_side(work) -> dict:
    """回声里怎么描述一篇。

    **带 `starred`** 的来历：2026-10-29 发现 `merge_works` 当时**不搬 `starred`**
    ——被并掉那篇上的星会消失。先在这里把它报出来（让人动手之前看得见），同一天
    把那个缺陷修了（`_migrate_starred`，收藏取"或"）。

    修了之后这个字段**仍然留着**，但理由换了：它现在回答的是"这两篇里哪一篇被
    收藏过"，而合并之后留下那篇一定是收藏的。留着是因为预演要让人看清自己在合
    什么，不是因为有什么会丢。
    """
    return {
        "id": work.id,
        "title": work.title,
        "year": work.year,
        "fields": metadata_field_count(work),
        "starred": work.starred,
    }


def _run_merge(ctx: Ctx, p: MergeParams) -> Any:
    """把一篇并进另一篇：标签/文件夹/笔记/标识符/附件都搬过去，另一篇**彻底
    删除**（不可撤销，所以表里 `confirm=True`）。调的是网页去重页那同一个
    `features.dedupe_review.merge_works`。
    """
    library_id, keep, drop = _resolve_merge_pair(ctx, p)
    with as_http():
        merged = merge_works(
            ctx.session, library_id=library_id,
            keep_work_id=keep.id, merge_work_id=drop.id,
        )
    return {"keep": _merge_side(merged), "dropped": _merge_side(drop),
            "rule": p.keep}


def _preview_merge(ctx: Ctx, p: MergeParams) -> Any:
    """GET 的预演：只说"真做会留哪篇、并掉哪篇"，一个字都不改。"""
    _library_id, keep, drop = _resolve_merge_pair(ctx, p)
    return {"would_keep": _merge_side(keep), "would_drop": _merge_side(drop),
            "rule": p.keep, "dry_run": True}


# ── 「指一篇」唯一的住处 ────────────────────────────────────────────────


def _select_one_work(ctx: Ctx, *, library_id: int, term: str, type_: ItemType | None) -> Any:
    """按 PMID 或标题指到**恰好一篇**（用户 2026-10-29：「note 指明文章都先调用
    搜索功能（title 或者 pubmedid）」）。

    ★ **这是「怎么指一篇」唯一的住处**，而且它和 `cmd=import` 共用
    `item_type_of` 那个判断（纯数字 = pmid，别的 = 标题）——两处各判一次的话，
    同一个 `term` 在 import 和 note 上会被当成不同的东西。

    - PMID：走 `find_by_identifier`，库里没有就 404。
    - 标题：走 `list_library_page` 那条搜索（和 `ls&q=` 同一条路，所以"我能搜到
      它"和"note 能指到它"永远一致）。命中不是恰好一篇就 400 **并把命中的列
      出来**——否则"指到了别的一篇"要等用户发现笔记写错了地方才知道。
    """
    kind = type_ or item_type_of(term)
    if kind == "pmid":
        work = find_by_identifier(ctx.session, library_id=library_id, scheme="pmid", value=term)
        if work is None:
            raise HTTPException(status_code=404, detail=f"这个库里没有 pmid={term} 的文献")
        return work
    with as_http():
        page = list_library_page(ctx.session, library_id=library_id, view="all",
                                 query=term, limit=11, offset=0)
    hits = [card.work for card in page.items]
    if len(hits) != 1:
        listing = "；".join(f"[{w.id}] {w.title or '（无标题）'} ({w.year or '无年份'})"
                            for w in hits[:10])
        raise HTTPException(
            status_code=400,
            detail=f"按标题要指到恰好一篇，{term!r} 命中了 {page.total} 篇"
            + (f"：{listing}" if hits else "——换个更长的标题片段，或者直接用 pmid"),
        )
    return hits[0]


# ── cmd: cite ───────────────────────────────────────────────────────────────

#: `cite` 回哪一种。三种是**三个不同的问题**，不是三种排版：
#: text=人读的引用串、key=BibTeX citekey、latex=一条 `\cite{...}`。
CITE_OUTPUTS = ("text", "key", "latex")


class CiteParams(SelectorParams):
    #: **不给就用默认的**（用户 2026-10-29：「style 可以设置，不设置就用默认的」）。
    #: 默认由 `features.exporting.resolve_citation_style` 回答——账号 → 站点 →
    #: 代码默认值三级回退，那个住处已经在了，这里不再写第二套回退。
    style: str | None = Field(None, description="引用样式；不给就用你设置里的默认样式")
    output: str = Field("text", description=f"回哪一种：{' / '.join(CITE_OUTPUTS)}")


def _run_cite(ctx: Ctx, p: CiteParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    if p.output not in CITE_OUTPUTS:
        raise HTTPException(
            status_code=422,
            detail=f"output 只能是 {' / '.join(CITE_OUTPUTS)}，给的是 {p.output!r}",
        )
    if p.output == "key":
        keys = cite_keys(ctx.session, work_ids=work_ids)
        return {"total": len(work_ids), "output": "key",
                "items": [{"id": wid, "key": key} for wid, key in keys.items()]}
    if p.output == "latex":
        return {"total": len(work_ids), "output": "latex",
                "latex": cite_latex(ctx.session, work_ids=work_ids)}
    style = p.style or resolve_citation_style(ctx.session, account_id=ctx.account_id)
    with as_http():
        rendered = cite_formatted_many(ctx.session, work_ids=work_ids, style=style)
    #: `style` 回出去是因为"不给就用默认的"——用了哪个默认必须说出来，否则换了
    #: 设置之后输出变了而没人知道为什么。
    return {"total": len(work_ids), "output": "text", "style": style,
            "items": [{"id": wid, "cite": text} for wid, text in rendered.items()]}


# ── cmd: export（整张表唯一不走信封的一条）──────────────────────────────


class ExportParams(SelectorParams):
    format: str = Field("bibtex", description=f"{' / '.join(sorted(SUPPORTED_FORMATS))}")
    attachments: bool = Field(False, description="连附件一起打成 zip")
    notes: bool = Field(True, description="带上记录自带的备注（works.note）")


def _run_export(ctx: Ctx, p: ExportParams) -> Any:
    """导出成文件。**回的是文件本身**，不是 JSON 信封（`Cmd.returns="file"`）。

    `attachments=true` 时是一个 zip（根目录一份书目文件 + `attachments/`），
    否则是一份纯文本书目。文件名走 `Content-Disposition`，所以
    `curl -OJ` / `curl -o refs.bib` 直接就能落地。
    """
    if p.format not in SUPPORTED_FORMATS:
        raise HTTPException(
            status_code=422,
            detail=f"format 只能是 {' / '.join(sorted(SUPPORTED_FORMATS))}，给的是 {p.format!r}",
        )
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work_ids = _select_works(ctx.session, library_id=resolved.id, p=p)
    with as_http():
        if p.attachments:
            payload = export_with_attachments_zip(
                ctx.session, library_id=resolved.id, work_ids=work_ids,
                format=p.format, blob_store=ctx.blob_store, include_notes=p.notes, include_tags=True,
            )
            return Response(
                content=payload, media_type="application/zip",
                headers={"Content-Disposition": 'attachment; filename="library.zip"'},
            )
        text = export_bibliography(
            ctx.session, library_id=resolved.id, work_ids=work_ids,
            format=p.format, include_notes=p.notes, include_tags=True,
        )
    return Response(
        content=text, media_type=FORMAT_CONTENT_TYPES[p.format],
        headers={"Content-Disposition":
                 f'attachment; filename="library.{FORMAT_EXTENSIONS[p.format]}"'},
    )


# ── cmd: note / note-set ────────────────────────────────────────────────────


class NoteParams(Params):
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")
    term: str = Field(description="PMID 或标题（纯数字当 PMID，别的当标题）")
    type: ItemType | None = Field(None, description="显式说是 pmid 还是 title")


def _run_note(ctx: Ctx, p: NoteParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work = _select_one_work(ctx, library_id=resolved.id, term=p.term, type_=p.type)
    note = get_work_note(ctx.session, work.id)
    return {"id": work.id, "title": work.title,
            "note": note.content if note else None}


def _run_reviews(ctx: Ctx, p: NoteParams) -> Any:
    """读一篇文献现有的 AI 点评各小节（只读；没点评过就是空列表）。
    指法和 `note` 一样，必须恰好指到一篇。"""
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work = _select_one_work(ctx, library_id=resolved.id, term=p.term, type_=p.type)
    sections = list_review_sections(ctx.session, work_id=work.id)
    return {"id": work.id, "title": work.title,
            "sections": [{"heading": sec.heading, "body": sec.body} for sec in sections]}


class NoteSetParams(NoteParams):
    text: str = Field(description="笔记正文；空串 = 删掉这条笔记")


def _run_note_set(ctx: Ctx, p: NoteSetParams) -> Any:
    """写笔记。**和读笔记分成两条 cmd**，不是一条带可选 `text`：

    `Cmd.writes` 决定能不能走 GET，而一条 cmd 只有一个 `writes`。合成一条的话
    要么读笔记也得用 POST，要么一条会写库的 cmd 被放开了 GET——而 GET 会被预取、
    被重试、被 `<img src>` 触发。宁可两个词（`tag`/`tags` 已经是这个形状）。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    work = _select_one_work(ctx, library_id=resolved.id, term=p.term, type_=p.type)
    with as_http():
        #: ★ **空串原样往下传**，这一层不翻译成 `None`。
        #: `domain.notes.set_note` 的 docstring 明写着「`None` 或空字符串时视为
        #: 清空笔记」——在这里再判一次就是同一个判据的第二个住处。写过
        #: `p.text or None`，变异测试证明它一行都不承重（删掉 16 条测试照样绿，
        #: §58.4 的形状），所以删了。
        note = set_work_note(ctx.session, library_id=resolved.id, work_id=work.id,
                             content=p.text)
    return {"id": work.id, "title": work.title,
            "note": note.content if note else None}


# ── cmd: chat / chatend ─────────────────────────────────────────────────────
# Telegram 命令机器人（refs/telegram-bot-design.md）的聊天通道要的两条。聊天**不是**
# 新能力：网页聊天页早就有——这两条和网页共用 `app/shell/work_chat.chat_turn` 和同一张
# `ChatThread` 表，所以机器人里聊的会话在电脑网页的聊天页里原样可见。


class ChatParams(Params):
    term: str | None = Field(None, description="聊哪一篇：PMID 或标题（和 note 同一套指法，必须恰好指到一篇）；"
                                               "给了 thread_id 就不用")
    type: ItemType | None = Field(None, description="显式说 term 是 pmid 还是 title")
    thread_id: int | None = Field(None, description="接着哪个会话聊；不给 = 新开一个会话")
    text: str = Field(description="这一轮要问的话")
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


def _thread_in_library(ctx: Ctx, *, library_id: int, thread_id: int):
    """会话 + 它的那篇文献。会话按账号私有；文献必须在这个库里。不存在/不是我的/
    不在这个库回同一个 404（不泄露存在性）。"""
    bind_library_of_thread(ctx.session, ctx.account_id, thread_id)
    try:
        thread = get_thread(ctx.session, thread_id, account_id=ctx.account_id)
    except ChatThreadNotFound:
        raise HTTPException(status_code=404, detail="会话不存在") from None
    with as_http():
        work = get_work(ctx.session, thread.work_id)
    if work is None or work.library_id != library_id:
        raise HTTPException(status_code=404, detail="会话不存在")
    return thread, work


def _run_chat(ctx: Ctx, p: ChatParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    if not p.text.strip():
        raise HTTPException(status_code=400, detail="text 不能是空的")
    if p.thread_id is not None:
        thread, work = _thread_in_library(ctx, library_id=resolved.id, thread_id=p.thread_id)
    else:
        if not p.term:
            raise HTTPException(
                status_code=400, detail="新开会话要给 term（PMID 或标题），或者给 thread_id 接着聊")
        work = _select_one_work(ctx, library_id=resolved.id, term=p.term, type_=p.type)
        thread = create_thread(ctx.session, work_id=work.id, account_id=ctx.account_id)

    new_messages = chat_turn(
        ctx.session, ctx.account_id, work, thread, p.text,
        store=ctx.blob_store, transport=ctx.ai_transport, resolve=ctx.ai_resolve,
    )
    reply = new_messages[-1] if new_messages else None
    return {
        "thread_id": thread.id,
        "title": work.title,
        # system = 配置/LLM 错误或「没检索到」的诚实兜底，不是模型的回答
        "role": reply.role if reply else None,
        "answer": reply.content if reply else None,
        "citations": reply.citations if reply else [],
    }


class ChatEndParams(Params):
    thread_id: int = Field(description="要收尾的会话（chat 的响应里回出来的那个）")
    write_note: bool = Field(True, description="把摘要追加写进这篇文献的备注；默认开")
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


class ChatRoomParams(Params):
    thread_id: int = Field(description="会话 id（chat 的响应里回出来的那个）")
    room: int = Field(description="这场聊天开的话题 id（Telegram 的 message_thread_id）")
    destination: int = Field(description="话题开在哪个推送目的地（cmd=dests 里的 id）")


def _run_chatroom(ctx: Ctx, p: ChatRoomParams) -> Any:
    """命令机器人给一场聊天开了话题之后，把「哪个目的地的哪个话题」记下来，
    以后才能用 `rooms` 删掉。平时是机器人自己调，不用手动跑。"""
    bind_library_of_thread(ctx.session, ctx.account_id, p.thread_id)
    try:
        get_thread(ctx.session, p.thread_id, account_id=ctx.account_id)
    except ChatThreadNotFound:
        raise HTTPException(status_code=404, detail=f"会话不存在：{p.thread_id}") from None
    set_room(ctx.session, ctx.account_id, KIND_CHAT, p.thread_id, p.destination, p.room)
    return {"thread_id": p.thread_id, "room": p.room, "destination": p.destination}


class RoomsParams(Params):
    kind: str | None = Field(None, description="只看这一类：chat（AI 聊天话题）或 intent（意图专属推送话题）")


def _room_rows(ctx: Ctx, kind: str | None) -> list[dict]:
    if kind not in (None, KIND_CHAT, KIND_INTENT):
        raise HTTPException(status_code=400, detail="kind 只能是 chat 或 intent")
    intents = {i.id: i.name for i in list_intents(ctx.session, account_id=ctx.account_id)}
    dests = {d.id: d.name for d in list_destinations(ctx.session, ctx.account_id)}
    rows = []
    for r in list_rooms(ctx.session, ctx.account_id, owner_kind=kind):
        if r.owner_kind == KIND_INTENT:
            title = intents.get(r.owner_id)
        else:
            bind_library_of_thread(ctx.session, ctx.account_id, r.owner_id)
            try:
                thread = get_thread(ctx.session, r.owner_id, account_id=ctx.account_id)
                title = thread.title or f"会话 #{r.owner_id}"
            except ChatThreadNotFound:
                title = None
        rows.append({"id": r.id, "kind": r.owner_kind, "owner_id": r.owner_id,
                     "title": title or "（已删除）", "destination": dests.get(r.destination_id, r.destination_id),
                     "destination_id": r.destination_id, "room": r.room_id})
    return rows


def _run_rooms(ctx: Ctx, p: RoomsParams) -> Any:
    """列出系统在 Telegram 群里替**聊天**和**意图**开的话题（`rooms` 表）。删用 `rooms-rm`。
    `title` 是它属于哪场聊天/哪个意图，主人已经删了会写「（已删除）」——话题还在群里，照样能删。"""
    return {"rooms": _room_rows(ctx, p.kind)}


class RoomsRmParams(Params):
    thread_id: int | None = Field(None, description="删这一场聊天的话题")
    intent: str | None = Field(None, description="删这个意图的专属话题（意图名字）")
    all: bool = Field(False, description="删掉（符合 kind 的）**所有**话题")
    kind: str | None = Field(None, description="配合 all：只删这一类，chat 或 intent")
    confirm: bool = Field(False, description="必须 true——话题和里面的消息删了没法恢复")


def _run_rooms_rm(ctx: Ctx, p: RoomsRmParams) -> Any:
    """删 Telegram 里替聊天/意图开的话题（连里面的消息，**不可恢复**）。聊天记录、意图本身、
    文献备注都不动。三选一：`thread_id=N` 一场聊天、`intent=名字` 一个意图、`all=true` 全部
    （可加 `kind=` 限定一类）。意图话题删了下次推送会**自动重建**；聊天话题删了就是没了。

    只能删**记录过的**话题；Telegram 没有「列出所有话题」的接口，更早开的要在群里手动删。
    bot 要有「管理话题」权限；某条失败（没权限等）不影响其它，原话在 `failed[].error`，
    失败的记录保留，可以重试。
    """
    rows = _room_rows(ctx, p.kind)
    if p.thread_id is not None:
        chosen = [r for r in rows if r["kind"] == KIND_CHAT and r["owner_id"] == p.thread_id]
    elif p.intent is not None:
        intent = _find_intent_by_name(ctx, p.intent)
        chosen = [r for r in rows if r["kind"] == KIND_INTENT and r["owner_id"] == intent.id]
    elif p.all:
        chosen = rows
    else:
        raise HTTPException(status_code=400, detail="要删哪个：给 thread_id、intent 或 all=true")
    if not chosen:
        raise HTTPException(status_code=404, detail="没有符合的话题记录（cmd=rooms 看现有的）")
    deleted, failed = [], []
    for r in chosen:
        try:
            delete_topic_for_destination(
                ctx.session, account_id=ctx.account_id, destination_id=r["destination_id"],
                thread_id=r["room"], transport=ctx.telegram_transport)
        except Exception as exc:  # noqa: BLE001 — 目的地被删/没权限等都只算这一条失败
            failed.append({**r, "error": str(exc)})
        else:
            forget_room(ctx.session, r["id"], account_id=ctx.account_id)
            # 桌面「AI 控制」里对应的会话：话题没了就不再镜像到 Telegram，桌面上的记录保留
            unlink_telegram(ctx.session, account_id=ctx.account_id, thread_id=r["room"])
            deleted.append(r)
    return {"deleted": deleted, "failed": failed}


class ChatTagParams(Params):
    thread_id: int = Field(description="会话（定位是哪一篇文献）")
    name: Repeatable = Field(description="要给这篇文献打的标签名；可重复")
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


def _run_chatend(ctx: Ctx, p: ChatEndParams) -> Any:
    """聊完了：AI 把会话整理成摘要，**追加**进文献备注（不覆盖用户原有的笔记），
    顺手给出建议标签（**只建议，不打**——要不要打由用户说了算）。收尾本身
    （总结、补标题、幂等写备注）是 `app.shell.work_chat.end_chat`，网页聊天页
    的「结束对话」按钮共用同一处。
    """
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    thread, work = _thread_in_library(ctx, library_id=resolved.id, thread_id=p.thread_id)

    connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
    if connection_id is None:
        raise HTTPException(status_code=400, detail=NO_AI_PROFILE_ERROR)
    provider, model, base_url, api_key = resolve_ai_profile(ctx.session, connection_id)
    try:
        out = end_chat(
            ctx.session, ctx.account_id, resolved.id, work, thread,
            provider=provider, model=model, api_key=api_key, base_url=base_url,
            transport=ctx.ai_transport, resolve=ctx.ai_resolve, write_note=p.write_note,
        )
    except AiChatError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None

    return {
        "thread_id": thread.id, "title": work.title,
        "summary": out.summary, "suggested_tags": out.tags,
        "note_written": p.write_note and out.summary != "没有实质讨论",
    }


def _run_chattag(ctx: Ctx, p: ChatTagParams) -> Any:
    """聊完后给那一篇打标签（用户在 Telegram 里点了建议标签的按钮）。按会话定位文献，
    不走 `q=` 选择器——标题子串可能同时命中别的文献，而会话已经精确知道是哪一篇。"""
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    _thread, work = _thread_in_library(ctx, library_id=resolved.id, thread_id=p.thread_id)
    applied = []
    for name in p.name:
        with as_http():
            tag, _result = create_tag_and_apply(
                ctx.session, account_id=ctx.account_id, library_id=resolved.id,
                work_ids=[work.id], name=name,
            )
        applied.append(tag.name)
    return {"title": work.title, "tags": applied}


# ── cmd: rename-files ───────────────────────────────────────────────────────


class ConfirmOnlyParams(Params):
    confirm: bool = Field(False, description="必须 true")


def _run_rename_files(ctx: Ctx, _p: ConfirmOnlyParams) -> Any:
    """按当前生效的命名模板重整**整个账号**的附件文件名，排进后台队列。

    要 confirm 的理由和设置页那个按钮一样（§60.2）：技术上可撤销（原名存在
    `original_filename` 里），但界面上没有一个写着"撤销"的按钮，对用户来说仍然
    是一次说不清怎么回头的全账号批量改动。

    生效的模板在 enqueue 这一刻就冻进 payload，不等 worker 跑时再读。
    """
    job = enqueue_rename_to_template(ctx.session, account_id=ctx.account_id)
    return {"status": job.status, "counts": job.counts, "job_id": job.id}


# ── cmd: proxy-test / mail-test（两条诊断）──────────────────────────────


def _run_proxy_test(ctx: Ctx, _p: NoParams) -> Any:
    """测一下机构代理通不通。

    ★ 它**只能排一条任务给浏览器扩展去跑**：代理会话（EZproxy 的 cookie）在用户
    浏览器那个 profile 里，服务端一个字节都没有，自己去连只会看到登录页
    （§52.6）。所以这里回的是那句现成的人话，结果过几秒用 `cmd=job` 或者网页看。
    """
    with as_http():
        message = start_proxy_test(ctx.session, account_id=ctx.account_id)
    return {"message": message}


class MailTestParams(Params):
    #: 只配了一条时可以不给。给错了会 404 **并列出你有哪些**（报错要能自教）。
    name: str | None = Field(None, description="哪一条发信配置；只有一条时可省")


def _run_mail_test(ctx: Ctx, p: MailTestParams) -> Any:
    """连一次、登一次、校验发件人，**不发信**。

    不发信是 `adapters/delivery/smtp.check` 刻意定下的（一次"测一下"往别人收件箱
    扔一封信是副作用），这一层不绕过它，也不另开一个"真发一封"的入口。
    """
    profiles = list_mail_profiles(ctx.session, ctx.account_id)
    if not profiles:
        raise HTTPException(status_code=409, detail="还没配过发信配置，先在设置页加一条")
    if p.name is None:
        if len(profiles) != 1:
            raise HTTPException(
                status_code=400,
                detail="配了多条发信配置，要用 name 说清测哪一条："
                + "、".join(repr(x.name) for x in profiles),
            )
        chosen = profiles[0]
    else:
        matches = [x for x in profiles if x.name == p.name]
        if len(matches) != 1:
            raise HTTPException(
                status_code=404,
                detail=f"没有叫 {p.name!r} 的发信配置。你有："
                + "、".join(repr(x.name) for x in profiles),
            )
        chosen = matches[0]
    with as_http():
        result = check_mail_profile(ctx.session, account_id=ctx.account_id,
                                    profile_id=chosen.id)
    return {"name": chosen.name, "ok": result.ok, "message": result.message}


# ── cmd: intents / mkintent / discover ───────────────────────────────────────


def _route_echo(ctx: Ctx, intent_id: int) -> dict:
    """这个意图的推送去向：`destinations` 是点名选过的目的地名字；空 = 跟随默认（`follows_default`）。"""
    by_id = {row.id: row for row in list_destinations(ctx.session, ctx.account_id)}
    ids = list_intent_destination_ids(ctx.session, intent_id)
    return {
        "destinations": [by_id[i].name for i in ids if i in by_id],
        "follows_default": not [i for i in ids if i in by_id],
    }


def _run_intents(ctx: Ctx, _p: NoParams) -> Any:
    """我有哪些"发现"意图——名字**可以原样填进 `discover&intent=`**。

    和 `dirs` / `tags` / `libs` 是同一类（「那个参数能填什么」）。没有它的话
    `discover` 就得收一个 `intent_id`，而内部自增 id 记不住也抄不对
    （用户：「work_id 没有意义」）。
    """
    out = []
    for intent in list_intents(ctx.session, account_id=ctx.account_id):
        schedule = get_schedule(ctx.session, target_kind=_INTENT_SCHEDULE_TARGET_KIND, target_id=intent.id)
        out.append({
            "name": intent.name, "enabled": intent.enabled,
            "question": intent.question_text, "candidate_limit": intent.candidate_limit,
            "search_kinds": list(intent.search_kinds),
            **_route_echo(ctx, intent.id),
            "schedule_cron": schedule.cron if schedule else None,
            "schedule_enabled": schedule.enabled if schedule else None,
        })
    return out


def _find_intent_by_name(ctx: Ctx, name: str):
    matches = [x for x in list_intents(ctx.session, account_id=ctx.account_id) if x.name == name]
    if len(matches) != 1:
        names = "、".join(repr(x.name) for x in
                          list_intents(ctx.session, account_id=ctx.account_id))
        raise HTTPException(
            status_code=404,
            detail=f"没有叫 {name!r} 的意图。你有：{names or '（一个都没有）'}",
        )
    return matches[0]


#: `domain/schedules` 的 `target_kind` 没有枚举类型，字符串约定由认领它的
#: 调用方自己独立声明（和 `app/pages/settings/page.py` 的
#: `INTENT_SCHEDULE_TARGET_KIND` 同一个字符串，不跨模块共享一份——那条
#: 规矩的理由见那边的注释）。
_INTENT_SCHEDULE_TARGET_KIND = "intent"
#: `mkintent` 顺手建的默认调度——每天一次。用户 2026-11-29 要求"REST API
#: 添加的时候自动给个更新时间"；具体几点是刻意选的：01:00 UTC = 北京时间
#: 09:00，不是随手写的占位值。想要别的频率（比如一周一次）用设置页改，
#: 这里不做"按问题文本猜频率"那种聪明——那是这次人工给 4 个老意图配
#: 调度时才做的判断，不该变成每次建意图都要猜一次的隐藏逻辑。
_DEFAULT_SCHEDULE_CRON = "0 1 * * *"


class MkintentParams(Params):
    name: str = Field(description="意图名字，库内唯一；可以原样填进 discover 的 intent")
    question: str = Field(description="用一句人话描述想关注什么，AI 会把它编译成检索式")
    candidate_limit: int = Field(40, description="每轮发现最多留几条新候选")
    lookback_days: int = Field(7, description="只看最近这么多天内发表的文献")
    search_kinds: Repeatable = Field(
        default_factory=lambda: ["literature"],
        description=f"要跑哪些搜索类型，可重复；取值：{' / '.join(sorted(SEARCH_KINDS))}"
        "（literature=Crossref+PubMed 查文献，grant=NIH RePORTER 查资助项目）",
    )
    to: Repeatable = Field(
        default_factory=list,
        description="推送发到哪些目的地（名字，可重复；`dests` 列得出来）；不给 = 跟随默认",
    )


def _run_mkintent(ctx: Ctx, p: MkintentParams) -> Any:
    """建一个研究意图，**顺手编译一次检索式 + 顺手配一个默认每天一次的调度**；
    推送去向可用 `to` 点名（不给 = 跟随默认目的地），专属 Telegram 话题在**第一次真推送时**才建
    （懒创建，换目的地不用动 Telegram）——不然建完还要再跑两三条命令才能用，
    而"建了但还不能跑/不会自动更新"不是一个有用的中间态。编译用哪个 AI
    连接走 `default_ai_profile_id`，和 `review`/网页设置页同一个住处，不
    另收一个 `connection_id`（道理同 `_run_review` 的 docstring）。

    各步都**不回滚这条意图**、互不影响彼此：编译失败（没配 AI 连接）只是
    检索式还不能用；调度这步本身不会失败（`_DEFAULT_SCHEDULE_CRON`
    是写死的合法表达式）——意图本身都已经建好了，回声里的
    `compile_status` 说明原因，用户去设置页补就行，不需要重新建一遍。默认频率不合适（比如这个课题
    一周才更新一次）就去设置页改，这里不猜。
    """
    targets = _resolve_destination_names(ctx, p.to)
    try:
        intent = create_intent(
            ctx.session, account_id=ctx.account_id, name=p.name, question_text=p.question,
            candidate_limit=p.candidate_limit, lookback_days=p.lookback_days,
            search_kinds=p.search_kinds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    upsert_schedule(
        ctx.session, account_id=ctx.account_id, target_kind=_INTENT_SCHEDULE_TARGET_KIND,
        target_id=intent.id, cron=_DEFAULT_SCHEDULE_CRON, enabled=True,
    )
    result: dict[str, Any] = {
        "name": intent.name, "search_kinds": list(intent.search_kinds),
        "schedule_cron": _DEFAULT_SCHEDULE_CRON,
    }

    if targets:
        set_intent_destinations(ctx.session, intent.id, [row.id for row in targets])
    result.update(_route_echo(ctx, intent.id))

    connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
    if connection_id is None:
        result["compile_status"] = "skipped"
        result["compile_error"] = NO_AI_PROFILE_ERROR
        return result

    provider, model, base_url, api_key = resolve_ai_profile(ctx.session, connection_id)
    with as_http():
        version = compile_intent_query(
            ctx.session, intent_id=intent.id, provider=provider, model=model,
            api_key=api_key, base_url=base_url,
            transport=ctx.ai_transport, resolve=ctx.ai_resolve,
        )
    result["compile_status"] = version.status
    result["compile_error"] = version.error
    result["query"] = version.query_json.get("query")
    return result


class DiscoverParams(Params):
    intent: str = Field(description="意图名字（cmd=intents 列得出来）")


def _run_discover(ctx: Ctx, p: DiscoverParams) -> Any:
    """排一轮"发现"：按这个意图编译好的检索式去 Crossref + PubMed 找新候选，
    判相关性，入库，归档，推送——整条链路在 worker 里跑，用 `cmd=job` 轮询。

    ★ 2026-11-27 起**不再同步跑**：每条候选要过一次 AI 判相关性，耗时不再
    是"几秒"，所以这里只排队，立刻返回 `job_id`（`intent-pipeline-rebuild`
    决策⑥）。用哪个 AI 连接走 `default_ai_profile_id`，和 `_run_review`
    同一个住处，不另收参数。
    """
    matched = _find_intent_by_name(ctx, p.intent)
    connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
    if connection_id is None:
        raise HTTPException(status_code=409, detail=NO_AI_PROFILE_ERROR)
    with as_http():
        #: ★ 这个 except **必须在 `as_http` 里面**：`IntentDisabled`/`NoReadyQuery`
        #: 都继承 `ValueError`，而 `as_http` 把 `ValueError` 一律翻成 400。放在
        #: 外面的话 400 先生成，这里的 409 永远走不到——和旧版同步 `discover`
        #: 当年踩的是同一个坑，测试当场抓到。
        #:
        #: 为什么是 409 不是 400：请求本身没写错，是这条意图**当前的状态**和它
        #: 冲突——停用了、或者检索式还没编译出来。和 `TagDisabled` 同一档。
        try:
            job = enqueue_run_intent(
                ctx.session, account_id=ctx.account_id, intent_id=matched.id,
                connection_id=connection_id,
            )
        except (IntentDisabled, NoReadyQuery) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"intent": matched.name, "job_id": job.id}


class MktopicParams(Params):
    intent: str = Field(description="意图名字（cmd=intents 列得出来）")


def _run_mktopic(ctx: Ctx, p: MktopicParams) -> Any:
    """给这个意图在它推送去向里的每个 **Telegram** 目的地建专属话题（`createForumTopic`），之后
    推送只发到这个话题。平时不用手动跑——第一次推送时会自动建；这条用来**提前建**或**重试**
    （之前被 Telegram 拒绝过的会再试一次）。

    已经建过就原样回现成的 `thread_id`，不重新建。前提：目的地必须是开了话题功能的群，
    而且 bot 在群里要有「管理话题」权限，否则 Telegram 拒绝，原话带在 `error` 里。
    """
    matched = _find_intent_by_name(ctx, p.intent)
    destinations, _note = resolve_destinations(ctx.session, account_id=ctx.account_id, intent_id=matched.id)
    topics = []
    for destination in destinations:
        if destination.kind != TELEGRAM_CONNECTION_KIND:
            continue
        existing = get_room(ctx.session, ctx.account_id, KIND_INTENT, matched.id, destination.id)
        if existing:
            topics.append({"destination": destination.name, "thread_id": existing, "created": False})
            continue
        try:
            thread_id = create_topic_for_destination(
                ctx.session, account_id=ctx.account_id, destination_id=destination.id,
                name=matched.name, transport=ctx.telegram_transport)
        except (TelegramNotConfigured, TelegramError) as exc:
            topics.append({"destination": destination.name, "thread_id": None, "created": False,
                           "error": str(exc)})
        else:
            set_room(ctx.session, ctx.account_id, KIND_INTENT, matched.id, destination.id, thread_id)
            topics.append({"destination": destination.name, "thread_id": thread_id, "created": True})
    if not topics:
        raise HTTPException(status_code=409, detail="这个意图的推送去向里没有 Telegram 目的地")
    if all(t.get("error") for t in topics):
        raise HTTPException(status_code=409, detail="；".join(t["error"] for t in topics))
    return {"intent": matched.name, "topics": topics}


# ── cmd: dests / route（推送去向）────────────────────────────────────────────


def _resolve_destination_names(ctx: Ctx, names: list[str]) -> list:
    """名字 → 能推送的目的地；`default`/空 = 跟随默认（返回空列表）。认不出的 400，并列出可选的。"""
    wanted = [n.strip() for n in names if n and n.strip() and n.strip().lower() != "default"]
    if not wanted:
        return []
    targets = {row.name: row for row in list_push_targets(ctx.session, ctx.account_id)}
    unknown = [n for n in wanted if n not in targets]
    if unknown:
        have = "、".join(repr(n) for n in targets) or "（还没有可用的目的地）"
        bad = "、".join(map(repr, unknown))
        raise HTTPException(status_code=400, detail=f"没有叫 {bad} 的推送目的地；可选：{have}")
    return [targets[n] for n in dict.fromkeys(wanted)]


def _run_dests(ctx: Ctx, _p: NoParams) -> Any:
    """我配了哪些推送/命令目的地——名字可原样填进 `route`/`mkintent` 的 `to`。"""
    defaults = {row.id for row in default_push_destinations(ctx.session, ctx.account_id)}
    pushable = {row.id for row in list_push_targets(ctx.session, ctx.account_id)}
    return [
        {
            "id": row.id,
            "name": row.name,
            "service": (f"apprise:{row.config.get('service') or ''}"
                        if row.kind == APPRISE_CONNECTION_KIND else "telegram"),
            "purposes": list(destination_purposes(row)),
            "enabled": row.enabled,
            "default_push": row.id in defaults,
            "can_push": row.id in pushable,
        }
        for row in list_destinations(ctx.session, ctx.account_id)
    ]


class RouteParams(Params):
    intent: str = Field(description="意图名字（cmd=intents 列得出来）")
    to: Repeatable = Field(
        default_factory=list,
        description="推送发到哪些目的地（名字，可重复；`dests` 列得出来）；填 default 或不给 = 回到跟随默认",
    )


def _run_route(ctx: Ctx, p: RouteParams) -> Any:
    """设定一个意图的推送去向（整组替换）。`to=default`（或不给）= 跟随默认目的地。"""
    matched = _find_intent_by_name(ctx, p.intent)
    targets = _resolve_destination_names(ctx, p.to)
    set_intent_destinations(ctx.session, matched.id, [row.id for row in targets])
    return {"intent": matched.name, **_route_echo(ctx, matched.id)}


# ── 表 ───────────────────────────────────────────────────────────────────────


# ── cmd: backup / backups / backup-file / backup-import / backup-rm ──────────
# 按账号的备份与迁移（和网页「备份与迁移」是同一套，编排在 `app/shell/backups.py`）。
# ★ 这几条的响应里**永远不出现口令**：REST/AI 控制/Telegram 的回复都会进聊天记录或日志。
#   系统生成的口令只在网页里「输登录密码」查看；想自动化就自己传 `passphrase`（不会被保存）。


class BackupParams(Params):
    tiers: Repeatable = Field(
        default_factory=lambda: ["settings", "library"],
        description="导出哪些（可重复）：settings 设置 / library 文献库数据 / files 文献文件"
                    "（files 要和 library 一起）")
    secrets: bool = Field(False, description="是否带上密钥（API key、机器人令牌）；不带则导入后要重新填")
    passphrase: str | None = Field(None, description="自己定的口令（至少 12 字符，**不会被保存**）；"
                                                     "不给就由系统生成并存档，口令不在响应里，要去网页「备份与迁移」输登录密码查看")
    to: str | None = Field(None, description="备份到网盘：填网页上配好的存储目标名字。内容和口令按那个目标的设置，"
                                             "其它参数不用给；排队执行，用 cmd=job 轮询")


class BackupIdParams(Params):
    id: int = Field(description="备份记录 id（cmd=backups 里的 id）")


class BackupImportParams(Params):
    id: int = Field(description="备份记录 id（本机上的备份）")
    passphrase: str | None = Field(None, description="口令；系统替这份备份存了口令时可以不给")
    confirm: bool = Field(False, description="必须 true 才真导入；GET 同一条 URL 是预演")


class BackupRmParams(Params):
    id: int = Field(description="备份记录 id")
    confirm: bool = Field(False, description="必须 true；文件和记录一起删，不可恢复")


def _backup_error(exc: Exception) -> HTTPException:
    from app.shell.migration import AccountScopeError, MigrationError
    from caps.sealedstream import SealedStreamError
    if isinstance(exc, backup_service.BackupError | AccountScopeError | MigrationError | SealedStreamError):
        return HTTPException(status_code=400, detail=str(exc))
    raise exc


def _backup_json(record: Any) -> dict:
    return {
        "id": record.id, "filename": record.filename, "size_bytes": record.size_bytes,
        "created_at": record.created_at.isoformat(), "tiers": record.tiers,
        "include_secrets": record.include_secrets,
        "passphrase": "stored" if record.has_stored_passphrase else "yours",
        "download": f"/backups/{record.id}/download",
    }


def _run_backup(ctx: Ctx, p: BackupParams) -> Any:
    account = get_account(ctx.session, ctx.account_id)
    if p.to:
        try:
            target = storage_targets.find_target(ctx.session, ctx.account_id, p.to)
        except storage_targets.StorageError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        job = enqueue_remote_backup(ctx.session, account_id=ctx.account_id, target_id=target.id)
        return {"job_id": job.id, "status": job.status, "target": target.name}
    try:
        created = backup_service.create_backup(ctx.session, account, tiers=set(p.tiers),
                                               include_secrets=p.secrets, passphrase=p.passphrase)
    except Exception as exc:  # noqa: BLE001
        raise _backup_error(exc) from exc
    return {**_backup_json(created.record),
            "note": ("口令由系统生成并保存，请到网页「备份与迁移」输登录密码查看；也请另存一份到密码管理器"
                     if created.passphrase else "口令由你自己保管（系统没有保存）")}


def _run_backups(ctx: Ctx, _p: NoParams) -> Any:
    return [_backup_json(r) for r in list_backup_records(ctx.session, account_id=ctx.account_id)]


def _run_backup_file(ctx: Ctx, p: BackupIdParams) -> Any:
    from fastapi.responses import FileResponse, StreamingResponse
    try:
        record = get_backup_record(ctx.session, account_id=ctx.account_id, record_id=p.id)
        if record.storage == "remote":
            chunks = backup_service.remote_chunks(ctx.session, ctx.account_id, record)
        else:
            path = backup_service.local_file(record)
    except BackupNotFound:
        raise HTTPException(status_code=404, detail="备份不存在") from None
    except backup_service.BackupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    note_backup_download(ctx.session, account_id=ctx.account_id, record_id=p.id)
    if record.storage == "remote":
        return StreamingResponse(chunks, media_type="application/octet-stream", headers={
            "Content-Disposition": f'attachment; filename="{record.filename}"'})
    return FileResponse(path, media_type="application/octet-stream", filename=record.filename)


def _import_summary(report: Any, *, dry_run: bool) -> dict:
    return {"dry_run": dry_run, "tables": report.summary(),
            "blobs_added": report.blobs_added, "blobs_already_present": report.blobs_already_present}


def _run_backup_import(ctx: Ctx, p: BackupImportParams) -> Any:
    try:
        report = backup_service.import_record(ctx.session, ctx.account_id, p.id, p.passphrase or "", dry_run=False)
    except BackupNotFound:
        raise HTTPException(status_code=404, detail="备份不存在") from None
    except Exception as exc:  # noqa: BLE001
        raise _backup_error(exc) from exc
    return _import_summary(report, dry_run=False)


def _preview_backup_import(ctx: Ctx, p: BackupImportParams) -> Any:
    try:
        report = backup_service.import_record(ctx.session, ctx.account_id, p.id, p.passphrase or "", dry_run=True)
    except BackupNotFound:
        raise HTTPException(status_code=404, detail="备份不存在") from None
    except Exception as exc:  # noqa: BLE001
        raise _backup_error(exc) from exc
    return _import_summary(report, dry_run=True)


def _run_backup_rm(ctx: Ctx, p: BackupRmParams) -> Any:
    try:
        backup_service.delete_backup(ctx.session, ctx.account_id, p.id)
    except BackupNotFound:
        raise HTTPException(status_code=404, detail="备份不存在") from None
    except backup_service.BackupError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return {"deleted": p.id}


# ── cmd: history ─────────────────────────────────────────────────────────────
# 让命令机器人能回头读之前的对话（桌面「AI 控制」和 Telegram 是同一份记录）。只读自己账号的。

HISTORY_TEXT_CHARS = 600


class HistoryParams(Params):
    q: str | None = Field(None, description="关键词（在对话内容里找）；不给 = 最近的")
    limit: int = Field(20, ge=1, le=100, description="最多回几条")
    before: int | None = Field(None, description="只看比这条 id 更早的（翻页用，用上一页最后一条的 id）")
    room: int | None = Field(None, description="只看某个聊天会话（AI 控制里的会话 id）；不给 = 命令栏")
    all_rooms: bool = Field(False, description="true = 命令栏和所有聊天会话一起查")


def _run_history(ctx: Ctx, p: HistoryParams) -> Any:
    messages, total = search_history(ctx.session, account_id=ctx.account_id, query=p.q, room_id=p.room,
                                     all_rooms=p.all_rooms, before_id=p.before, limit=p.limit)
    who = {"in": "用户", "out": "机器人"}
    items = []
    for m in messages:
        text = m.body if len(m.body) <= HISTORY_TEXT_CHARS else m.body[:HISTORY_TEXT_CHARS] + "…"
        items.append({"id": m.id, "who": "对话摘要" if m.kind == "summary" else who[m.direction],
                      "from": m.origin, "at": m.created_at.strftime("%m-%d %H:%M"), "text": text})
    return {"total": total, "items": items,
            "next_before": items[-1]["id"] if len(items) == p.limit and total > len(items) else None}


# ── cmd: chats / chat-log ────────────────────────────────────────────────────
# 论文聊天的记录留在各篇文献名下（不进命令栏的对话目录）；这两条让 REST/机器人能查、能读。


class ChatsParams(Params):
    term: str | None = Field(None, description="只看这一篇的聊天：PMID 或标题（要恰好指到一篇）")
    type: ItemType | None = Field(None, description="显式说 term 是 pmid 还是 title")
    q: str | None = Field(None, description="在聊天内容里按关键词找；命中的会话带上匹配的那几句")
    limit: int = Field(20, ge=1, le=100)
    page: int = Field(1, ge=1)
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


class ChatLogParams(Params):
    thread_id: int = Field(description="会话 id（cmd=chats 里的 thread_id）")
    limit: int = Field(50, ge=1, le=200, description="一页几条消息（按先后）")
    page: int = Field(1, ge=1)
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")


def _thread_title(thread: Any, messages: list) -> str:
    if thread.title:
        return thread.title
    first = next((m.content.strip() for m in messages if m.role == "user"), "")
    return (first[:40] + ("…" if len(first) > 40 else "")) or "新会话"


def _run_chats(ctx: Ctx, p: ChatsParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    only_work = None
    if p.term:
        only_work = _select_one_work(ctx, library_id=resolved.id, term=p.term, type_=p.type).id
    hits = search_thread_messages(ctx.session, account_id=ctx.account_id, query=p.q) if p.q else None
    rows = []
    for thread in list_threads_for_account(ctx.session, account_id=ctx.account_id):
        if (only_work is not None and thread.work_id != only_work) or (hits is not None and thread.id not in hits):
            continue
        try:
            work = get_work(ctx.session, thread.work_id)
        except WorkNotFound:          # 聊过的文章进了回收站：跳过它，别让整个列表报错
            continue
        if work.library_id != resolved.id:
            continue
        rows.append((thread, work))
    items = []
    for thread, work in rows[(p.page - 1) * p.limit: p.page * p.limit]:
        messages = list_chat_messages(ctx.session, thread.id)
        item = {"thread_id": thread.id, "work_id": work.id, "paper": work.title,
                "title": _thread_title(thread, messages), "messages": len(messages),
                "last_at": thread.updated_at.strftime("%Y-%m-%d %H:%M")}
        if hits is not None:
            item["matches"] = [{"who": m.role, "text": m.content[:300]} for m in hits[thread.id][:3]]
        items.append(item)
    return {"total": len(rows), "page": p.page, "limit": p.limit, "items": items}


def _run_chat_log(ctx: Ctx, p: ChatLogParams) -> Any:
    resolved = resolve_library(ctx.session, ctx.account_id, p.library)
    thread, work = _thread_in_library(ctx, library_id=resolved.id, thread_id=p.thread_id)
    messages = list_chat_messages(ctx.session, thread.id)
    window = messages[(p.page - 1) * p.limit: p.page * p.limit]
    return {
        "thread_id": thread.id, "work_id": work.id, "paper": work.title, "total": len(messages),
        "page": p.page, "limit": p.limit,
        "items": [{"who": m.role, "at": m.created_at.strftime("%Y-%m-%d %H:%M"), "text": m.content,
                   "pages": sorted({c.get("page") for c in m.citations if c.get("page")})} for m in window],
    }


# ── cmd: history-index / history-read ────────────────────────────────────────
# 命令对话的目录：先看目录挑段，再读那一段原文（几个月的对话也不用一次塞进上下文）。


class HistoryIndexParams(Params):
    q: str | None = Field(None, description="关键词：在标题/摘要/话题标签和段内原文里找")
    days: int | None = Field(None, ge=1, le=3650, description="只看最近这么多天")
    limit: int = Field(30, ge=1, le=100)
    page: int = Field(1, ge=1)


class HistoryReadParams(Params):
    id: int = Field(description="段 id（history-index 里的 id）")
    limit: int = Field(60, ge=1, le=200, description="一页几条消息（按先后）")
    page: int = Field(1, ge=1)


def _run_history_index(ctx: Ctx, p: HistoryIndexParams) -> Any:
    sync_segments(ctx.session, account_id=ctx.account_id)        # 惰性切段：读目录前补齐
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=p.days) if p.days else None
    segments, total = list_segments(ctx.session, account_id=ctx.account_id, query=p.q, since=since,
                                    limit=p.limit, offset=(p.page - 1) * p.limit)
    return {"total": total, "page": p.page, "limit": p.limit, "items": [
        {"id": x.id, "date": x.started_at.strftime("%Y-%m-%d %H:%M"), "title": x.title, "summary": x.summary,
         "tags": x.tags, "work_ids": x.work_ids} for x in segments]}


def _run_history_read(ctx: Ctx, p: HistoryReadParams) -> Any:
    try:
        segment = get_segment(ctx.session, account_id=ctx.account_id, segment_id=p.id)
    except SegmentNotFound:
        raise HTTPException(status_code=404, detail="没有这一段") from None
    messages = segment_messages(ctx.session, account_id=ctx.account_id, segment_id=p.id)
    window = messages[(p.page - 1) * p.limit: p.page * p.limit]
    return {"id": segment.id, "title": segment.title, "date": segment.started_at.strftime("%Y-%m-%d %H:%M"),
            "total": len(messages), "page": p.page, "limit": p.limit,
            "items": [{"who": "用户" if m.direction == "in" else "机器人", "at": m.created_at.strftime("%H:%M"),
                       "text": m.body} for m in window]}


# ── cmd: delete / setintent ──────────────────────────────────────────────────
# `delete`：**一个删除入口**（用户 2026-12-07：「ai 根据上下文判断删除什么、什么类别」）。`kind` 由调用方/AI
# 给出；不给就在 文件夹/标签/研究意图/文献 里找，恰好一个才动手，否则列出候选让它说清。一律要 confirm
# （机器人因此一定先弹确认按钮），GET 是预演：只说会删什么、后果是什么。

DELETE_KINDS = ("work", "folder", "tag", "intent", "note", "chat", "backup")
_AUTO_KINDS = ("folder", "tag", "intent", "work")        # note/chat/backup 容易和文献标题撞，必须点名 kind


class DeleteParams(Params):
    target: str = Field(description="删谁：文献的 PMID/标题、文件夹完整路径、标签名、研究意图名；"
                                    "kind=note/chat 给文献的 PMID/标题；kind=backup 给备份记录 id")
    kind: str | None = Field(None, description=f"类别：{' / '.join(DELETE_KINDS)}；按用户的意思给，别猜不准时才省略")
    library: str | None = Field(None, description="文库 id 或名字；不给就是默认库")
    confirm: bool = Field(False, description="必须 true；GET 同一条 URL 是预演")


@dataclass(frozen=True)
class _Doomed:
    kind: str
    label: str
    effect: str
    run: Callable[[], None]


def _find_doomed(ctx: Ctx, p: DeleteParams, library_id: int, kind: str) -> _Doomed | None:
    """这个类别里 `target` 指到了什么；没有返回 None。"""
    session, target = ctx.session, p.target.strip()
    if kind == "folder":
        paths = list_folder_paths(session, library_id=library_id)
        hits = ([(f, path) for f, path in paths if path == target]
                or [(f, path) for f, path in paths if f.name == target])
        if len(hits) > 1:
            listing = "、".join(h[1] for h in hits)
            raise HTTPException(status_code=409, detail=f"有多个同名文件夹，请给完整路径：{listing}")
        if not hits:
            return None
        folder, root = hits[0]
        children = sum(1 for _f, path in paths if path.startswith(root + "/"))
        return _Doomed("folder", root,
                       f"删除这个文件夹和 {children} 个子文件夹；文献不删，只是移出文件夹（归属无法恢复）",
                       lambda: delete_folder(session, folder.id))
    if kind == "tag":
        pool = list_tags(session, library_id=library_id, include_disabled=True)
        tag = next((t for t in pool if t.name == target), None)
        if tag is None:
            return None
        return _Doomed("tag", tag.name, "删除这个标签并从所有文献上摘掉，不可恢复", lambda: delete_tag(session, tag.id))
    if kind == "intent":
        intent = next((i for i in list_intents(session, account_id=ctx.account_id) if i.name == target), None)
        if intent is None:
            return None

        def drop_intent() -> None:
            delete_schedule(session, target_kind=_INTENT_SCHEDULE_TARGET_KIND, target_id=intent.id)
            delete_intent(session, intent.id)

        return _Doomed("intent", intent.name,
                       "删除研究意图、它的检索式版本、发现记录和定时任务（已入库的文献保留），不可恢复", drop_intent)
    if kind == "backup":
        if not target.isdigit():
            raise HTTPException(status_code=400, detail="删备份要给备份记录 id（cmd=backups 里的 id）")
        try:
            record = get_backup_record(session, account_id=ctx.account_id, record_id=int(target))
        except BackupNotFound:
            return None
        return _Doomed("backup", record.filename, "删除这份备份的文件和记录，不可恢复",
                       lambda: backup_service.delete_backup(session, ctx.account_id, record.id))
    try:
        work = _select_one_work(ctx, library_id=library_id, term=target, type_=None)
    except HTTPException as exc:
        # 没指 kind 时「指不到恰好一篇文献」只说明它不是在说文献；指了 kind 就把原因（命中了哪几篇）原样给出
        if p.kind is None and exc.status_code in (400, 404):
            return None
        raise
    if kind == "work":
        return _Doomed("work", work.title or str(work.id), "移入回收站（可以用 restore 找回）",
                       lambda: bulk_soft_delete(session, account_id=ctx.account_id, library_id=library_id,
                                                work_ids=[work.id]))
    if kind == "note":
        return _Doomed("note", work.title or str(work.id), "清空这篇的备注，不可恢复",
                       lambda: set_note(session, library_id=library_id, work_id=work.id, content=None))
    threads = [t for t in list_threads_for_account(session, account_id=ctx.account_id) if t.work_id == work.id]
    if not threads:
        return None

    def drop_chats() -> None:
        for thread in threads:
            drop_room_for_thread(session, ctx.account_id, thread.id)
            delete_thread(session, thread.id, account_id=ctx.account_id)

    effect = f"删除这篇的 {len(threads)} 场聊天记录（连同 AI 控制里的会话和 Telegram 话题），不可恢复"
    return _Doomed("chat", work.title or str(work.id), effect, drop_chats)


def _resolve_doomed(ctx: Ctx, p: DeleteParams) -> _Doomed:
    library_id = resolve_library(ctx.session, ctx.account_id, p.library).id
    if p.kind is not None and p.kind not in DELETE_KINDS:
        raise HTTPException(status_code=400, detail=f"kind 只能是 {' / '.join(DELETE_KINDS)}")
    with as_http():
        found = [d for k in ([p.kind] if p.kind else _AUTO_KINDS) if (d := _find_doomed(ctx, p, library_id, k))]
    if not found:
        suffix = f"（类别 {p.kind}）" if p.kind else ""
        raise HTTPException(status_code=404, detail=f"没找到可删的 {p.target!r}{suffix}")
    if len(found) > 1:
        options = "；".join(f"kind={d.kind}：{d.label}" for d in found)
        raise HTTPException(status_code=409, detail=f"{p.target!r} 同时匹配多类，请指定 kind。{options}")
    return found[0]


def _preview_delete(ctx: Ctx, p: DeleteParams) -> Any:
    doomed = _resolve_doomed(ctx, p)
    return {"dry_run": True, "kind": doomed.kind, "target": doomed.label, "effect": doomed.effect}


def _run_delete(ctx: Ctx, p: DeleteParams) -> Any:
    doomed = _resolve_doomed(ctx, p)
    try:
        with as_http():
            doomed.run()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 比如 Telegram 话题删不掉：整个不删，原话给调用方
        raise HTTPException(status_code=502, detail=f"没删成：{exc}") from exc
    return {"deleted": True, "kind": doomed.kind, "target": doomed.label, "effect": doomed.effect}


class SetintentParams(Params):
    intent: str = Field(description="要改哪个研究意图（现在的名字）")
    name: str | None = Field(None, description="改名")
    question: str | None = Field(None, description="换一句研究问题（会重新编译检索式）")
    candidate_limit: int | None = Field(None, ge=1, le=500, description="每轮最多留几条新候选")
    lookback_days: int | None = Field(None, ge=1, le=3650, description="只看最近多少天发表的")
    search_kinds: Repeatable | None = Field(None, description=f"搜索类型，可重复：{' / '.join(sorted(SEARCH_KINDS))}")
    enabled: bool | None = Field(None, description="启用/停用定时发现")
    cron: str | None = Field(None, description="定时表达式（5 段 cron，如 '0 8 * * 1' = 每周一 8 点）")
    recompile: bool = Field(False, description="不改问题也重新生成一遍检索式")


def _run_setintent(ctx: Ctx, p: SetintentParams) -> Any:
    """修改一个研究意图；只改给了的那几项。问题/搜索类型变了（或 `recompile=true`）就重新编译检索式。"""
    intent = _find_intent_by_name(ctx, p.intent)
    changes = {key: value for key, value in (
        ("name", p.name), ("question_text", p.question), ("candidate_limit", p.candidate_limit),
        ("lookback_days", p.lookback_days), ("search_kinds", p.search_kinds or None), ("enabled", p.enabled),
    ) if value is not None}
    if not changes and p.cron is None and not p.recompile:
        raise HTTPException(status_code=400, detail="没说要改什么")
    try:
        if changes:
            intent = update_intent(ctx.session, intent.id, **changes)
        if p.cron is not None:
            upsert_schedule(ctx.session, account_id=ctx.account_id, target_kind=_INTENT_SCHEDULE_TARGET_KIND,
                            target_id=intent.id, cron=p.cron, enabled=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    schedule = get_schedule(ctx.session, target_kind=_INTENT_SCHEDULE_TARGET_KIND, target_id=intent.id)
    result: dict[str, Any] = {
        "name": intent.name, "enabled": intent.enabled, "question": intent.question_text,
        "candidate_limit": intent.candidate_limit, "lookback_days": intent.lookback_days,
        "search_kinds": list(intent.search_kinds), "schedule_cron": schedule.cron if schedule else None,
        "changed": sorted(changes) + (["cron"] if p.cron is not None else []),
    }
    if p.question is not None:
        # 问题换了：之前判过「不相关」的要按新问题重新判（已入库的不重复）；文件夹、定时、话题、历史都保留
        result["will_rejudge"] = forget_unimported_seen(ctx.session, intent.id)
    if p.recompile or p.question is not None or p.search_kinds:
        connection_id = default_ai_profile_id(ctx.session, account_id=ctx.account_id)
        if connection_id is None:
            result["compile_status"], result["compile_error"] = "skipped", NO_AI_PROFILE_ERROR
        else:
            provider, model, base_url, api_key = resolve_ai_profile(ctx.session, connection_id)
            with as_http():
                version = compile_intent_query(
                    ctx.session, intent_id=intent.id, provider=provider, model=model, api_key=api_key,
                    base_url=base_url, transport=ctx.ai_transport, resolve=ctx.ai_resolve)
            result["compile_status"], result["compile_error"] = version.status, version.error
            result["query"] = version.query_json.get("query")
    return result


_TABLE: dict[str, Cmd] = {
    cmd.name: cmd
    for cmd in (
        Cmd("import", ImportParams, _run_import,
            help="按 PMID 或标题建文献；查不到的逐条报，不编"),
        Cmd("ls", LsParams, _run_ls, writes=False,
            help="列这个库里的文献，可按 dir / tag / q 筛"),
        Cmd("screen", ScreenParams, _run_screen, writes=False,
            help="AI 读标题和摘要逐篇判断哪些符合 question（需要理解内容的问题用它，不要用关键词匹配）"),
        Cmd("dirs", LibraryOnlyParams, _run_dirs, writes=False,
            help="列文件夹的完整路径，可原样填进 dir"),
        Cmd("tags", TagsParams, _run_tags, writes=False,
            help="列这个库的标签名，可原样填进 tag（默认不含停用的）"),
        Cmd("libs", NoParams, _run_libs, writes=False,
            help="列我能看到的文库（带 role）"),
        Cmd("job", JobParams, _run_job, writes=False,
            help="一条后台任务的状态"),
        Cmd("mkdir", MkdirParams, _run_mkdir,
            help="建文件夹（缺的那几级一起建）"),
        Cmd("mvdir", MvdirParams, _run_mvdir,
            help="挪文件夹本身（连子树）；to 不给 = 挪到根"),
        Cmd("rmdir", RmdirParams, _run_rmdir, confirm=True,
            help="删文件夹连整棵子树（文献不删，只清归属）；要 confirm=true"),
        Cmd("cp", CpParams, _run_cp,
            help="选中的也放进 to，原归属不动"),
        Cmd("mv", MvParams, _run_mv,
            help="选中的放进 to 并从来源 dir 拿掉"),
        Cmd("unfile", UnfileParams, _run_unfile,
            help="选中的从 dir 里拿出来，不放进别处"),
        Cmd("tag", TagParams, _run_tag,
            help="按名字打标签，没有就顺手建"),
        Cmd("untag", UntagParams, _run_untag,
            help="摘掉一个标签（标签本身不删）"),
        Cmd("rm", RmParams, _run_rm,
            help="移入回收站（可撤销，所以不要 confirm）"),
        Cmd("restore", RestoreParams, _run_restore,
            help="从回收站拿回来（view 默认就是 trash）"),
        Cmd("purge", PurgeParams, _run_purge, confirm=True,
            help="彻底删除，不可撤销；只对回收站里的生效；要 confirm=true"),
        Cmd("refresh", RefreshParams, _run_refresh,
            help="回外部源补元数据（source 必给）；排队跑，用 cmd=job 轮询"),
        Cmd("fulltext", FulltextParams, _run_fulltext,
            help="在线找 PDF 挂上去；排队跑（用 cmd=job 轮询）；"
                 f"选多少篇都行，每 {FULLTEXT_BATCH_SIZE} 篇一批依次跑，"
                 "回声里 job_ids 是全部批次"),
        Cmd("reviews", NoteParams, _run_reviews, writes=False,
            help="读一篇文献已有的 AI 点评全文（各小节标题和正文）；没点评过回空列表，要生成用 review"),
        Cmd("review", ReviewParams, _run_review,
            help="把 AI 点评排进后台队列（唯一真异步的一条；用 cmd=job 轮询）"),
        Cmd("aitag", AiTagParams, _run_aitag,
            help="让 AI 给选中的文献打标签（用你设置里勾选的标签模板）；排队跑，用 cmd=job 轮询"),
        Cmd("index", IndexParams, _run_index,
            help="给选中的文献建 PDF 正文索引（排队跑；用 cmd=job 轮询）；"
                 "没有主 PDF 的那几篇记 skipped，不算失败"),
        Cmd("cite", CiteParams, _run_cite, writes=False,
            help=f"生成引用串（style 不给就用你的默认）；output: {' / '.join(CITE_OUTPUTS)}"),
        Cmd("export", ExportParams, _run_export, writes=False, returns="file",
            help="导出成文件（**直接回文件**，不是 JSON）；attachments=true 则是 zip"),
        Cmd("note", NoteParams, _run_note, writes=False,
            help="读一篇的笔记（term 用 PMID 或标题指到恰好一篇）"),
        Cmd("note-set", NoteSetParams, _run_note_set,
            help="写一篇的笔记（text 空串 = 删掉）"),
        Cmd("chat", ChatParams, _run_chat,
            help="对一篇文献发一轮聊天（同步，等 AI 答完）；thread_id 不给就新开会话；"
                 "会话和网页聊天页是同一份"),
        Cmd("chats", ChatsParams, _run_chats, writes=False,
            help="列出/搜索论文聊天记录（可按某一篇 term，或按关键词 q 找聊过什么）"),
        Cmd("chat-log", ChatLogParams, _run_chat_log, writes=False,
            help="读一场论文聊天的完整记录（thread_id 从 chats 取），长的用 page 翻页"),
        Cmd("chatend", ChatEndParams, _run_chatend,
            help="聊完了：AI 把会话整理成摘要追加进这篇文献的备注，并给出建议标签（只建议，不打）"),
        Cmd("chatroom", ChatRoomParams, _run_chatroom,
            help="（机器人用）记下一场聊天开的 Telegram 话题在哪，之后 chatrm 才删得掉"),
        Cmd("rooms", RoomsParams, _run_rooms, writes=False,
            help="列出 Telegram 里替聊天和意图开的话题（kind=chat|intent 可限定一类）"),
        Cmd("rooms-rm", RoomsRmParams, _run_rooms_rm, confirm=True,
            help="删这些话题（thread_id=N 一场聊天；intent=名字 一个意图；all=true 全部，kind= 限定一类）；"
                 "连消息一起删，要 confirm=true。聊天记录/意图本身不动"),
        Cmd("chattag", ChatTagParams, _run_chattag,
            help="聊完后给那场会话对应的文献打标签（name 可重复）"),
        Cmd("rename-files", ConfirmOnlyParams, _run_rename_files, confirm=True,
            help="按命名模板重整整个账号的附件名；排队跑，要 confirm=true"),
        Cmd("proxy-test", NoParams, _run_proxy_test,
            help="测机构代理（排一条任务给浏览器扩展跑）"),
        Cmd("mail-test", MailTestParams, _run_mail_test,
            help="测发信配置（连+登+校验发件人，**不发信**）"),
        Cmd("intents", NoParams, _run_intents, writes=False,
            help="列发现意图的名字，可原样填进 discover 的 intent"),
        Cmd("setintent", SetintentParams, _run_setintent,
            help="修改研究意图（改名/换问题/数量/天数/启停/定时）；换问题会重新编译检索式"),
        Cmd("delete", DeleteParams, _run_delete, confirm=True, preview=_preview_delete,
            help="删除：按用户的意思给 kind（work 文献→回收站 / folder / tag / intent / note 备注 / chat 论文聊天 / "
                 "backup）和 target；要 confirm=true（会先让用户点确认），GET 是预演"),
        Cmd("mkintent", MkintentParams, _run_mkintent,
            help="建一个研究意图并顺手编译检索式"),
        Cmd("discover", DiscoverParams, _run_discover,
            help="排一轮发现：找候选→判相关性→入库→归档→推送；排队跑，用 cmd=job 轮询"),
        Cmd("mktopic", MktopicParams, _run_mktopic,
            help="提前给这个意图建（或重试）专属 Telegram 话题；平时第一次推送会自动建，"
                 "已经建过就直接回现成的 thread_id"),
        Cmd("dests", NoParams, _run_dests, writes=False,
            help="列推送/命令目的地（名字可填进 route/mkintent 的 to）"),
        Cmd("route", RouteParams, _run_route,
            help="设一个意图的推送去向：to=目的地名（可重复），to=default 回到跟随默认"),
        Cmd("dups", LibraryOnlyParams, _run_dups, writes=False,
            help="列系统觉得像重复的那些对（pair 可填进 dismiss）"),
        Cmd("dismiss", DismissParams, _run_dismiss,
            help="标记这一对不是重复（两篇都不动；**单向**，没有撤回入口）"),
        Cmd("history-index", HistoryIndexParams, _run_history_index, writes=False,
            help="命令对话的目录（每段：日期/标题/摘要/话题）；回头找以前聊过的事先看它"),
        Cmd("history-read", HistoryReadParams, _run_history_read, writes=False,
            help="读目录里某一段的原文（id 从 history-index 取）"),
        Cmd("history", HistoryParams, _run_history, writes=False,
            help="查之前的对话记录（最新的在前，可按关键词 q）——用户提到「刚才/之前说的」而你不记得时用它"),
        Cmd("backup", BackupParams, _run_backup,
            help="备份我自己账号的数据（设置/文献库/文献文件可勾选），口令加密；口令不在响应里（网页输登录密码查看）"),
        Cmd("backups", NoParams, _run_backups, writes=False, help="列出我的备份记录"),
        Cmd("backup-file", BackupIdParams, _run_backup_file, writes=False, returns="file",
            help="下载一份备份（直接回文件，口令加密的 .smb）"),
        Cmd("backup-import", BackupImportParams, _run_backup_import, confirm=True, preview=_preview_backup_import,
            help="导入一份备份记录里的备份（永不覆盖：文库作为新文库，设置按名字合并）；要 confirm=true，GET 是预演"),
        Cmd("backup-rm", BackupRmParams, _run_backup_rm, confirm=True,
            help="删一份备份（文件和记录），不可恢复，要 confirm=true"),
        Cmd("merge", MergeParams, _run_merge, confirm=True, preview=_preview_merge,
            help="把选中的两篇合成一篇（keep 定留谁）；不可撤销，要 confirm=true；"
                 "GET 同一条 URL 是预演"),
    )
}

# ★ 要勾确认的 cmd，参数模型里必须真有 `confirm` 这个字段——否则那道闸永远读到
#   False，cmd 变成怎么都跑不了（而症状是"我传了 confirm=true 还是不行"）。
#   这条断言在 import 时就跑，所以漏声明连启动都过不去。
for _cmd in _TABLE.values():
    assert not _cmd.confirm or "confirm" in _cmd.params.model_fields, _cmd.name
    #: `returns` 打错一个字母的后果是那条 cmd 悄悄回到"包信封"那条路上
    #: （`!= "file"` 就当 json），而症状是导出的文件变成一段 JSON 字符串。
    assert _cmd.returns in ("json", "file"), (_cmd.name, _cmd.returns)


class ExeOut(BaseModel):
    """统一的信封。`result` 按 cmd 各自的形状——**不强行统一**，统一了就等于编一个
    什么都装得下的万能形状，而那种形状回答不了任何问题。
    """

    cmd: str | None = None
    ok: bool = True
    result: Any = None
    #: 这次留下的那条 job。同步 cmd 的是**历史记录**，`review` 的是**要轮询的
    #: 那个**——两者靠 `result.status`（`queued` vs 终态）分辨，见 `_batch_out`。
    job_id: int | None = None


def _available() -> str:
    return "、".join(sorted(_TABLE))


def _level(cmd: Cmd) -> str:
    """命令的危险等级，给 Telegram 命令机器人（和任何想自动调用的客户端）决定
    「直接跑 / 先确认」用：`read` 只读；`write` 会改数据但可逆或影响有限；
    `irreversible` 不可撤销（要 `confirm=true` 的那几条）。

    **从 `writes`/`confirm` 两个已有标记推出来，不另设一个字段**：再加一个独立的
    "level" 就是同一件事的第二个住处，两处对不上时没人知道信哪个。新命令只要照常
    声明 `writes`/`confirm`，等级就自动有了，不会漏标。
    """
    if cmd.confirm:
        return "irreversible"
    return "write" if cmd.writes else "read"


def _describe(cmd: Cmd) -> dict:
    """这个 cmd 的参数长什么样——**从 `params` 模型里读出来的**，不手抄一份。"""
    fields = {}
    for name, field in cmd.params.model_fields.items():
        fields[name] = {
            "required": field.is_required(),
            # ★ `field.default` 是 `PydanticUndefined`（一个不可 JSON 序列化
            # 的哨兵）的情况不止"必填"一种——用 `default_factory` 声明默认值
            # 的字段（比如 `search_kinds`）同样没有 `.default`，真正的默认值
            # 要调它的 factory 才拿得到。`get_default(call_default_factory=True)`
            # 两种情况都处理了，不是只测 `is_required()`。
            "default": None if field.is_required() else field.get_default(call_default_factory=True),
            "help": field.description,
        }
    if not cmd.writes:
        method = "GET 或 POST"
    elif cmd.preview is not None:
        method = "POST（GET 是只读预演）"
    else:
        method = "POST"
    return {
        "name": cmd.name,
        "method": method,
        "writes": cmd.writes,
        "level": _level(cmd),
        "needs_confirm": cmd.confirm,
        "has_preview": cmd.preview is not None,
        "returns": cmd.returns,
        "help": cmd.help,
        "params": fields,
    }


def _resolve_cmd(name: str | None) -> Cmd:
    if not name:
        raise HTTPException(
            status_code=400, detail=f"要给 cmd。可用的：{_available()}（GET /api/v1/exe 看详细）"
        )
    cmd = _TABLE.get(name)
    if cmd is None:
        # 报错要能自教（§66.1）：只说"不认识"会让人回去翻文档/网页。
        raise HTTPException(
            status_code=400, detail=f"不认识的 cmd {name!r}。可用的：{_available()}"
        )
    return cmd


def _query_params(request: Request) -> dict:
    """query string → 参数 dict。`cmd` 是分派器自己的键，不传给 cmd。"""
    raw: dict[str, Any] = {}
    for key in request.query_params.keys():
        if key == "cmd":
            continue
        values = request.query_params.getlist(key)
        raw[key] = values if len(values) > 1 else values[0]
    return raw


def _execute(request: Request, ctx: Ctx, cmd: Cmd, *, preview: bool = False) -> Any:
    try:
        params = cmd.params.model_validate(_query_params(request))
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from None
    if preview:
        #: 预演什么都不改，所以**不**要 confirm——要了的话这道闸就不再是"不可
        #: 撤销的拦一道"，而变成"连看一眼都要勾"，于是人会养成随手带上
        #: `confirm=true` 的习惯，那道闸也就废了。
        assert cmd.preview is not None
        with as_http():
            return ExeOut(cmd=cmd.name, result=cmd.preview(ctx, params))
    if cmd.confirm and not params.confirm:
        # §10.4：不可撤销的要拦一道。闸在这一层，不在各 cmd 里——漏一个的症状是
        # 一条毁数据的 cmd 悄悄变成一打就跑。
        raise HTTPException(
            status_code=400,
            detail=f"cmd={cmd.name} 不可撤销，要显式加 confirm=true",
        )
    with as_http():
        result = cmd.run(ctx, params)
    if cmd.returns == "file":
        #: 标了 `returns="file"` 的那条直接把文件交出去，不包信封。
        #: **断言它真给了一个 Response**：标了 file 却回了 dict 的话，下面那句会
        #: 把一份 .bib 塞进 JSON 字符串，而响应 200、没有任何一步会报错。
        assert isinstance(result, Response), cmd.name
        return result
    job_id = result.pop("job_id", None) if isinstance(result, dict) else None
    return ExeOut(cmd=cmd.name, result=result, job_id=job_id)


@router.post("/exe", response_model=ExeOut)
def exe(
    request: Request,
    cmd: str | None = Query(None, description="要跑哪个 cmd；GET /api/v1/exe 列出全部"),
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    store=Depends(blob_store),
    lookup_transport=Depends(metadata_lookup_transport),
    ai_transport=Depends(ai_llm_transport),
    ai_resolve=Depends(ai_llm_resolve),
    telegram_transport_dep=Depends(telegram_transport),
) -> Any:
    """跑一个 cmd。写的 cmd 只能从这儿走。

    返回类型是 `Any` 而不是 `ExeOut`，因为 `returns="file"` 的那条回的是一个
    `Response`（FastAPI 看到 Response 就原样交出去，跳过 `response_model`）。
    """
    ctx = Ctx(
        session, auth["account_id"], store, lookup_transport, ai_transport, ai_resolve,
        telegram_transport_dep,
    )
    return _execute(request, ctx, _resolve_cmd(cmd))


@router.get("/exe", response_model=ExeOut)
def exe_help_or_read(
    request: Request,
    cmd: str | None = Query(None),
    auth: dict = Depends(get_api_account),
    session: Session = Depends(db),
    store=Depends(blob_store),
    lookup_transport=Depends(metadata_lookup_transport),
    ai_transport=Depends(ai_llm_transport),
    ai_resolve=Depends(ai_llm_resolve),
    telegram_transport_dep=Depends(telegram_transport),
) -> Any:
    """不给 `cmd` 就是**帮助**：把整张表打出来（这是"有哪些 cmd"的唯一出口）。

    给了 `cmd`：只读的直接跑；会写库的一律 405，**除非**它带了一个只读的预演
    （`Cmd.preview`），那时候 GET 跑的是预演。见模块说明。
    """
    if not cmd:
        return ExeOut(result={"commands": [_describe(c) for c in _TABLE.values()]})
    command = _resolve_cmd(cmd)
    if command.writes and command.preview is None:
        raise HTTPException(
            status_code=405,
            detail=f"cmd={command.name} 会写库，必须用 POST（GET 会被预取/重试/"
            f"img 标签触发）",
        )
    ctx = Ctx(
        session, auth["account_id"], store, lookup_transport, ai_transport, ai_resolve,
        telegram_transport_dep,
    )
    #: 会写的 cmd 走到这儿只能是因为它有预演（上面那道闸），所以 `writes` 正好
    #: 就是"这次是预演"——不需要第二个标记。
    return _execute(request, ctx, command, preview=command.writes)
