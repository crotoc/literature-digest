"""`GET /activity`：这个账号还有什么后台任务没跑完。

## 为什么要有这一个接口（它替掉了什么）

在它之前，**每迁一条同步 I/O 进 worker 就欠一个新的轮询接口**：批量 AI 点评有
`/l/{slug}/ai-review/progress`，按模板改名有
`/settings/naming-templates/rename-progress`，而 2026-10-29 刚排队化的批量补
元数据**干脆没有**——所以它的提示语里刻意不敢写"这一页会自己刷进度"（承诺一个
不存在的刷新比不承诺糟）。再加一个就是同一个问题第三个住处。

病根是那两个接口各自只认**一种** kind。这一个不认 kind：它问的是
`domain.jobs.list_active_jobs`——「这个账号还有什么没跑完」。于是**往
`app/worker/registry._TABLE` 加一行之后，这一层一个字都不用改**，新 kind 自动
出现在横幅上。

## 它**没有**替掉什么，以及为什么

`/l/{slug}/fulltext/states` 和 `/settings/…/rename-progress` 都留着。它们答的
不是「跑完了吗」，而是**「那张卡片现在该显示什么」**：前者要回每篇的状态字 +
PDF 按钮 + 📎 角标，后者还管着「跑完了把按钮放出来」。那是页面特有的渲染，
**不会随着 kind 变多而变多**，所以不是重复。

真正收口的是**轮询策略**：原来三套各自的间隔（4000 / 4000 / 1500→3000）、各自的
停止规则（空转 3 轮 / `!running` / `!d.running`）、以及三个都没看
`document.hidden`。现在只有 `base.html` 里一个调度器，见那里的注释。

## 不按库过滤

见 `domain.jobs.list_active_jobs` 的 docstring：「我点的事跑完了吗」是按**人**
问的；而且按模板改名那条 job 压根没有 `library_id`，按库过滤会让它从所有页面
上一起消失。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from app.pages.activity.attention import attention_sections
from app.shell import library_export, library_import
from app.shell.deps import current_account, db
from app.shell.liburl import library_path
from app.worker.attachment_job import (
    JOB_KIND_ATTACHMENT_CHECK,
    JOB_KIND_ATTACHMENT_MIGRATE,
    JOB_KIND_ATTACHMENT_MOVE,
    JOB_KIND_ATTACHMENT_SYNC,
    JOB_KIND_ATTACHMENT_TIDY,
)
from app.worker.backup_job import JOB_KIND_LOCAL_BACKUP, JOB_KIND_REMOTE_BACKUP
from app.worker.intent_pipeline import JOB_KIND_RUN_INTENT
from app.worker.library_export_job import JOB_KIND_ZOTERO_EXPORT
from app.worker.library_import_job import JOB_KIND_IMPORT_ANALYSE, JOB_KIND_LIBRARY_IMPORT, active_tokens
from domain.accounts import AccountDTO
from domain.jobs import JobDTO, list_active_jobs
from domain.libraries import list_libraries_for_account
from features.ai_enrichment import JOB_KIND_BULK_ASSESS, JOB_KIND_BULK_TAG
from features.fulltext import JOB_KIND_BULK_FULLTEXT, JOB_KIND_FULLTEXT, JOB_KIND_PROXY_TEST
from features.metadata_lookup import JOB_KIND_BULK_REFRESH_METADATA
from features.pdf_index import JOB_KIND_BULK_INDEX
from features.tag_grouping import JOB_KIND_PROPOSE
from features.uploading import JOB_KIND_RENAME

router = APIRouter()

#: 这个 kind 用人话怎么说。**加一个 worker kind 就在这里加一行**——
#: `app/pages/activity/tests` 里有一条测试拿 `app.worker.registry.handled_kinds()`
#: 逐个对照这张表，漏一行就红（否则用户会在横幅上看到 `fulltext_batch`）。
#:
#: 表里**没有**那一大堆同步批量操作的 kind（`organize_*`、`import_item` …）：
#: 它们在请求里就跑完了，建出来的时候已经是终态，`list_active_jobs` 查不到。
#: 真有一条卡在 `running`（请求半路炸了），下面那个兜底会把原始 kind 原样显示
#: 出来——难看，但那正是一条该被看见的异常，比显示成"未知任务"有用。
JOB_KIND_LABELS = {
    JOB_KIND_BULK_ASSESS: "AI 点评",
    JOB_KIND_BULK_TAG: "AI 标签",
    JOB_KIND_BULK_REFRESH_METADATA: "补元数据",
    JOB_KIND_BULK_FULLTEXT: "取全文",
    JOB_KIND_FULLTEXT: "取全文",
    JOB_KIND_BULK_INDEX: "PDF 索引",
    JOB_KIND_PROXY_TEST: "代理测试",
    JOB_KIND_RENAME: "按模板改名",
    JOB_KIND_PROPOSE: "AI 标签提案",
    JOB_KIND_RUN_INTENT: "去发现",
    JOB_KIND_IMPORT_ANALYSE: "分析导入文件",
    JOB_KIND_LIBRARY_IMPORT: "导入文献",
    JOB_KIND_ZOTERO_EXPORT: "导出到 Zotero",
    JOB_KIND_LOCAL_BACKUP: "生成备份",
    JOB_KIND_REMOTE_BACKUP: "备份到网盘",
    JOB_KIND_ATTACHMENT_SYNC: "附件传到网盘",
    JOB_KIND_ATTACHMENT_MOVE: "附件在网盘里搬位置",
    JOB_KIND_ATTACHMENT_TIDY: "按命名规则整理网盘文件名",
    JOB_KIND_ATTACHMENT_MIGRATE: "附件迁到另一个网盘",
    JOB_KIND_ATTACHMENT_CHECK: "核对网盘上的附件（检查索引）",
}


def label_of(kind: str) -> str:
    """这个 kind 的人话。认不出来就把原始 kind 原样交出去（见上面那条注释）。"""
    return JOB_KIND_LABELS.get(kind, kind)


def _done_of(counts: dict) -> int:
    """「已经处理了几件」。

    ★ **不认具体的键名**，因为每个 kind 的键都不一样：补元数据是
    `done`/`failed`，取全文是 `done`/`skipped`/`failed`，按模板改名是
    `renamed`/`unchanged`/`failed`。把它们列出来的话，这张表就成了第二个
    "有哪些 kind"的住处，而漏掉一个键的症状是进度条永远差那么一点、而且不报错。

    所以规则是「除了分母以外全算已处理」——`total` 是分母，其余每一个键都是
    一件已经有结论的事。这条规则对今天四个 kind 全部成立，而且加一个 kind
    不用改这里。

    ★ `JOB_KIND_PROPOSE`（AI 标签提案）打破了"剩下的键都是数字"这条假设——
    它在 `counts_json` 里存的是 `result`/`error`，内容是一整份提案的 JSON
    字符串，不是计数（见 `features.tag_grouping.run_propose_job` 的
    docstring）。所以这里**跳过转不成数字的值**，而不是让它们炸穿这条通用
    轮询接口——转不动就当它不是一个"已处理计数"，不是错误。
    """
    total = 0
    for key, value in counts.items():
        if key == "total":
            continue
        try:
            total += int(value or 0)
        except (TypeError, ValueError):
            continue
    return total


def progress_text(jobs: tuple[JobDTO, ...] | list[JobDTO]) -> str:
    """横幅上那一句话。**这是它唯一的住处**——它只有一个消费方（下面那个路由），
    页面上那一行是轮询填进去的，不在服务端整页渲染时拼第二遍。

    为什么页面不服务端渲染它：`base.html` 的上下文是启动时装进
    `templates.env.globals` 的静态值（`nav_items`），**没有按请求注入的机制**，
    所以要在每个页面上渲染这一句就得让每个页面的 context 各算一遍——那就是
    N 个住处。代价是每次打开页面多一个很轻的请求（两条走索引的查询）；没有
    任何任务在跑时它回空、调度器当场停住，不留定时器。

    按 kind 合并，不是一条 job 一行：同时排了两批点评时用户想知道的是"点评这件事
    到哪了"，不是"第 12 号 job 到哪了"。

    ★ **传进来的必须是真在跑的那些**（见 `split_by_who_is_waiting`）。`blocked` 的
      job 混进来的话这句话就是**假话**：它说"后台正在跑：取全文 0 / 1"，而实际上
      后台一个字节都没在动，球在用户那边。这个洞是加 `blocked`（§79）那一轮
      带进来的——在那之前 `list_active_jobs` 回的东西确实都在跑。
    """
    if not jobs:
        return ""
    # ★ 按**人话名字**分组，不是按 kind：`fulltext` 和 `fulltext_batch` 两个 kind
    #   都叫「取全文」（单篇那张卡片点的和批量排的），按 kind 分会出现两条一模
    #   一样的「取全文」。用户问的是"后台在干什么"，而那是按人话数的。
    order: list[str] = []
    buckets: dict[str, dict[str, int]] = {}
    for job in jobs:
        label = label_of(job.kind)
        bucket = buckets.get(label)
        if bucket is None:
            order.append(label)
            bucket = buckets[label] = {"total": 0, "done": 0, "failed": 0, "queued": 0}
        counts = job.counts or {}
        bucket["total"] += int(counts.get("total", 0) or 0)
        bucket["done"] += _done_of(counts)
        bucket["failed"] += int(counts.get("failed", 0) or 0)
        if job.status == "queued":
            bucket["queued"] += 1

    parts: list[str] = []
    for label in order:
        bucket = buckets[label]
        piece = label
        if bucket["total"] > 0:
            piece += f" {bucket['done']} / {bucket['total']}"
        if bucket["failed"]:
            piece += f"（{bucket['failed']} 件失败）"
        if bucket["queued"]:
            # 排着队还没被 worker 捡起来——和"正在跑"不是一回事，别让用户以为卡住了。
            piece += "（排队中）"
        parts.append(piece)
    return "后台正在跑：" + " · ".join(parts)


def import_links(session, account_id: int, jobs) -> list[dict]:
    """导航栏上关于导入的链接：在跑的（点回进度页）和还没看过结果的。"""
    links = [
        {"token": job.payload.get("token"), "library_id": job.library_id, "text": "查看导入进度"}
        for job in jobs if job.kind in (JOB_KIND_IMPORT_ANALYSE, JOB_KIND_LIBRARY_IMPORT)]
    running = {link["token"] for link in links}
    exports = [{**n, "what": "export"} for n in library_export.notices(account_id)]
    links = list({link["token"]: link for link in links}.values())
    links += [n for n in library_import.notices(account_id, active=active_tokens(session, account_id))
              if n["token"] not in running]
    links += exports
    mine = {lib.id: lib for lib in list_libraries_for_account(session, account_id)} if links else {}
    return [{"what": "import", **link,
             "url": f"{library_path(mine[link['library_id']])}?{link.get('what', 'import')}={link['token']}"}
            for link in links if link["library_id"] in mine]


def split_by_who_is_waiting(
    jobs: tuple[JobDTO, ...] | list[JobDTO],
) -> tuple[list[JobDTO], list[JobDTO]]:
    """把「还没跑完」的那堆分成两摞：**后台在跑的** 和 **在等你的**。

    判据是 `status == "blocked"`，一个字段（见 `domain/jobs` 的状态表）。不看 reason
    ——"球在不在用户那边"在 §79.4 之后只有 `status` 一个住处。
    """
    waiting = [job for job in jobs if job.status == "blocked"]
    running = [job for job in jobs if job.status != "blocked"]
    return running, waiting


@router.get("/activity")
def activity_route(
    library: int | None = None,
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
) -> JSONResponse:
    """横幅的数据源。只读，一条 SQL 都不写。

    ★ 未登录回 **401 + 一句话**，不回登录页的 HTML：这段响应会被塞进横幅那个
    元素里，回整页等于把登录表单注进横幅（和 `/settings/logs/fragment`、
    原来那条 `/ai-review/progress` 同一条，§33.6）。

    `fingerprint` 是给调度器用的：它不比较整份 JSON，只看这个串变没变。
    **这是「还值得继续盯吗」的判据**，而且刻意不是「还有没有任务在跑」——
    一条 `awaiting_extension` 的取件任务可以在 `running` 上停好几天（它在等用户
    去浏览器里点一下），拿"还在跑"当判据的话轮询就永远停不下来。
    """
    if account is None:
        raise HTTPException(status_code=401, detail="请先登录")
    running, waiting = split_by_who_is_waiting(list_active_jobs(session, account_id=account.id))
    # 栈那一节的内容由 `attention.py` 拼（**唯一住处**）：它要把 `domain/jobs` 的
    # `blocked` 和 `features/dedupe_review` 的待确认候选放到一起，而 features 之间
    # 零互依赖，所以拼装只能在 app 层。
    attention = attention_sections(
        session,
        account_id=account.id,
        library_id=library,
        blocked_jobs=waiting,
        label_of=label_of,
    )
    return JSONResponse(
        {
            "running": {
                "text": progress_text(running),
                "jobs": [
                    {
                        "id": job.id,
                        "kind": job.kind,
                        "label": label_of(job.kind),
                        "status": job.status,
                        "counts": job.counts,
                        "library_id": job.library_id,
                    }
                    for job in running
                ],
            },
            "attention": attention,
            "imports": import_links(session, account.id, running),
            # ★ 一个指纹盖住两边。`blocked` 那些也要进来：一条卡住的任务被解开
            #   （或者耐心用完被钉成失败）时指纹会变，调度器于是知道还值得再看一眼。
            "fingerprint": ";".join(
                f"{job.id}:{job.status}:{_done_of(job.counts or {})}"
                for job in [*running, *waiting]
            ),
        }
    )
