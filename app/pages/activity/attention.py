"""「有什么事在等我处理」—— **这是它唯一的住处**。

用户管它叫「我需要处理的栈」（2026-10-30）：文献库工具栏上一个带徽章的图标，点开
**先看类别**，再点某一类进去逐条处理，处理空了那一类自己消失。

## 为什么住在 `app/`，而且是 `app/pages/activity/`

它要把**两个 feature** 的东西拼在一起（`domain/jobs` 的 `blocked` + 
`features/dedupe_review` 的待确认候选），而 features 之间零互依赖（lint 规则 4），
所以拼装只能在 `app`。

而在 `app` 里它必须和 `/activity` 同一个包：栈的内容和横幅的内容来自**同一次**
请求，徽章因此不需要自己的轮询（§80.4）。住在 `app/pages/library/` 的话，跨 page
import 禁止 → 两边各开一个端点各轮一次。界面（图标 + popup）仍然在文献库页上画：
**activity 回答「有什么事」，library 负责画**。

## 进栈的判据——三条都要满足

1. **不处理它就卡着**（不是文献的特征：「元数据不完整」「没有 PDF」住在侧栏分面里）
2. **只有人能处理**（机器能自己重试的不进来）
3. **一条一条独立处理、处理完即消失**（像待办事项）

★ 第 3 条把**批量取全文被墙**挡在栈外。理由**换过一次**：原来写的是「N 篇共用一道
墙」，而用户指出墙并不共用（登了 SSO 之后人机验证仍然逐篇）。真正的理由是**篇数可以
很大，一个人不可能逐篇处理完**，所以它压根不该变成待办——见大任务 ④。

## 两种范围，刻意不一样

- **`blocked` 的 job → 按账号。**「我点的那件事卡住了吗」是按人问的（和
  `list_active_jobs` 同一条理由，§78）；而按模板改名那条 job 压根没有 `library_id`。
- **去重待确认 → 按当前这个库。**重复是**一个库内部**的事实，而且合并动作只能在
  那个库里做。拿别的库的候选来显示是个死胡同：用户在 A 库的页面上点不动 B 库的
  那一对。

所以没有 `library_id`（比如设置页）的时候，去重那一类就**不出现**——不是回 0，是
整类不在列表里，和"这一类处理空了"同一个表现。
"""

from __future__ import annotations

from app.shell.liburl import library_path
from app.shell.people import byline
from domain.jobs import JobDTO
from domain.libraries import LibraryNotFound, get_library, resolve_scope
from domain.traces import find_trace_for_job
from domain.works import get_work
from features.dedupe_review import list_pending_candidates
from infra.db import bind_library

#: 类别的 key。给前端当锚点用（哪一类展开了），**不是**给人看的文案。
CATEGORY_DEDUPE = "dedupe"


def _what_is_it_waiting_on(db, job: JobDTO) -> dict:
    """一条 `blocked` 的 job 在 popup 里要显示的东西 + 一个能点的动作。

    ★ **「去解决」那条 URL 在这里拼好，不在 JS 里拼。**那条路由的形状是
      `/l/<slug>-<id>/works/<work_id>/fulltext/<job_id>/resume`，而库前缀只有
      `app/shell/liburl.library_path` 一个住处。在前端再拼一遍就是第二个住处，
      而且前端拿不到库名、只能拼出 `/l/-33/`（能用，但 URL 里就看不出是哪个库了）。

    ★ **拿不到就不给按钮**，不编一个：
      - 没有 `library_id`（比如按模板改名那条 job 是全账号的）→ 没有 URL；
      - 没有 trace（理论上 `blocked` 一定是取件、一定有 trace，但这一层不该假设
        别的 feature 的内部结构）→ 没有 work_id 也没有标题。
      popup 那边看见没有 `resolve_url` 就只显示一行字，不画按钮——总比画一个点了
      404 的按钮好。

    代价：一条 `blocked` 走三次查询（trace / work / library）。可以接受——`blocked`
    是「在等人」，数量级是个位数；真要多了，那本身就是个该报的问题。
    """
    item: dict = {
        "job_id": job.id,
        "kind": job.kind,
        "reason": job.reason or "",
        "library_id": job.library_id,
        "work_id": None,
        "title": "",
        "resolve_url": "",
    }
    trace = find_trace_for_job(db, job.id)
    if trace is None:
        return item
    item["work_id"] = trace.work_id
    bind_library(db, trace.library_id)
    item["title"] = get_work(db, trace.work_id, include_deleted=True).title or ""
    if job.library_id is None:
        return item
    prefix = library_path(get_library(db, job.library_id))
    item["resolve_url"] = f"{prefix}works/{trace.work_id}/fulltext/{job.id}/resume"
    return item


def job_categories(db, jobs: tuple[JobDTO, ...] | list[JobDTO], *, label_of) -> list[dict]:
    """`blocked` 的 job 按**人话名字**分类。

    ★ 用 `label_of` 而不是 `job.kind`：`fulltext` 和 `fulltext_batch` 都叫「取全文」，
      按 kind 分会让 popup 里出现两条一模一样的类别。`label_of` 由调用方传进来，
      因为那张人话表住在 `page.py`（它同时给横幅用）。
    """
    order: list[str] = []
    buckets: dict[str, list[dict]] = {}
    for job in jobs:
        label = label_of(job.kind)
        if label not in buckets:
            order.append(label)
            buckets[label] = []
        buckets[label].append(_what_is_it_waiting_on(db, job))
    return [
        {
            "key": f"job:{label}",
            "label": label,
            "count": len(buckets[label]),
            "items": buckets[label],
        }
        for label in order
    ]


def dedupe_category(db, *, account_id: int, library_id: int | None) -> dict | None:
    """这个库里「可能重复，等你确认」那一类。没有待确认的就回 None。

    ★ **必须过 `resolve_scope`。** `library_id` 是用户传进来的查询参数，不校验的话
      A 账号拿 B 的库 id 一问就能读到 B 库里那些文献的标题。`resolve_scope` 是整个
      多库隔离模型的唯一入口，库不存在和不是成员报同一个错（免得被枚举）。

    ★ 回 None 而不是 `count: 0`：**空的类别不进列表**，于是"处理完最后一对，这一类
      自己消失"不需要任何清理逻辑。
    """
    # ★ 这道闸**不承重**，说清楚免得有人以为它被测着：下面那个
    #   `except LibraryNotFound` 已经盖住了 None 的情况（`library_id=None` 进
    #   `resolve_scope` 照样查不到成员行、照样抛）。留着它是两件事：把意图说出声
    #   （没有库就没有这一类），以及**省掉一次每轮轮询都会发生的无用查询**。
    #   2026-10-30 的变异检查证实过它咬不住任何东西——按 §39.J17，咬不住的判据
    #   就不该被当成判据来数。真正承重的是那个 `except`，它有自己的两条测试。
    if library_id is None:
        return None
    try:
        resolve_scope(db, account_id=account_id, library_id=library_id)
    except LibraryNotFound:
        # 不是他的库（或者压根不存在）：当成"这一类没有东西"，不报错。
        # 报错会让栈那个图标因为一个无关的 library 参数整个瘫掉。
        return None
    bind_library(db, library_id)
    pairs = list_pending_candidates(db, library_id=library_id)
    if not pairs:
        return None
    # ★ 动作的 URL 在这里拼好，理由同 `_what_is_it_waiting_on`：库前缀只有
    #   `app/shell/liburl.library_path` 一个住处，在 JS 里再拼一遍就是第二个。
    #   这一次 `get_library` 只有在**确实有待确认的候选**时才查。
    prefix = library_path(get_library(db, library_id))
    return {
        "key": CATEGORY_DEDUPE,
        "label": "可能重复，等你确认",
        "count": len(pairs),
        "items": [
            {
                "candidate_id": pair.candidate.id,
                "library_id": library_id,
                # 为什么被判成疑似重复（`title_year_key_match` / `same_doi` …）。
                # 被删掉的那张去重页面也显示它——判断"是不是同一篇"时它是条线索。
                "reason": pair.candidate.reason or "",
                # 左右两边都带标题：popup 里要能看出在判哪两篇。
                # ★ 标题之外还要给 `byline`（作者·年·期刊）。光有标题判不出是不是
                #   同一篇——两篇同名综述、或者同一篇的预印本和正式版，差别全在那
                #   一行里。被删掉的那张去重页面显示的就是这几项（§83），**功能要
                #   搬过来，不是只搬路由**。
                "left": {
                    "work_id": pair.work.id,
                    "title": pair.work.title or "",
                    "byline": byline(
                        pair.work.authors,
                        year=pair.work.year,
                        journal=pair.work.container_title or "",
                    ),
                },
                "right": {
                    "work_id": pair.candidate_work.id,
                    "title": pair.candidate_work.title or "",
                    "byline": byline(
                        pair.candidate_work.authors,
                        year=pair.candidate_work.year,
                        journal=pair.candidate_work.container_title or "",
                    ),
                },
                "dismiss_url": f"{prefix}dedupe/{pair.candidate.id}/dismiss",
                "merge_url": f"{prefix}dedupe/{pair.candidate.id}/merge",
            }
            for pair in pairs
        ],
    }


def attention_sections(
    db,
    *,
    account_id: int,
    library_id: int | None,
    blocked_jobs: tuple[JobDTO, ...] | list[JobDTO],
    label_of,
) -> dict:
    """栈那一整节：`{"count": N, "categories": [...]}`。

    `count` 是**条目数**，不是类别数——用户问的是"积压了几件"。按类别数的话三篇
    卡住的文献只会显示 1。
    """
    categories = job_categories(db, blocked_jobs, label_of=label_of)
    dedupe = dedupe_category(db, account_id=account_id, library_id=library_id)
    if dedupe is not None:
        categories.append(dedupe)
    return {
        "count": sum(category["count"] for category in categories),
        "categories": categories,
    }
