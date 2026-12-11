"""intent 的"发现 → AI 判相关性 → 入库 → 归档 → 推送"链路。

跨 `features/discovery` + `features/query_planner` + `features/importing` +
`features/organizing` + `features/chat_delivery` 五个 feature——features 之间
禁止互相 import（规则 4），所以编排只能放在这一层，和
`app/worker/registry.py` 里的 `_run_bulk_fulltext` 是同一类胶水，只是这次
跨的 feature 更多，拆成独立模块而不是塞进 registry.py 本身。

**会调 `features/ai_enrichment.tag_work` 和 `review_work`**（2026-11-27
用户反馈补的两条；原设计决定"不调 review_work"已被用户推翻——见该分支
`STATE.md` 第3节决策⑦的修订）：导入成功之后，除了固定的 `intent:<名字>`
标签，顺手按账号配好的标签模板/点评模板各跑一轮，让新发现的文献和手动
导入的文献在"富化"这件事上待遇一致，包括卡片上那个按模板名字叫的 AI
点评小节（比如一个叫"文章总结"的模板）。推送消息里的内容就用
`review_work` 跑出来的这几节正文，不是另起一套"推送专用摘要"——"要用
aisummary 的模板那样子"指的正是这条现成路径，不是重新发明一个结构化
摘要的 schema。

**两者都是"失败不影响这篇文献已经导入成功这件事"**：没配模板、LLM
调用失败都只是跳过这一步富化，不回滚导入、不算这条候选处理失败（import/
归档/intent 标签这几步已经各自提交过了）。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.shell.liburl import library_path
from app.shell.push_routing import PushResult, route_push
from caps.bibformats.record import Person, Record
from domain.folders import ensure_folder_path
from domain.intents import (
    CandidateDTO,
    delete_candidate,
    get_intent,
    get_latest_ready_version,
    list_candidates,
    set_seen_outcome,
)
from domain.jobs import JobDTO, create_job, update_counts
from domain.libraries import default_library_for_account
from domain.schedules import ScheduleDTO, list_due_schedules, mark_run
from features.ai_enrichment import (
    AiEnrichmentError,
    default_ai_profile_id,
    resolve_ai_profile,
    review_work,
    tag_work,
)
from features.discovery import IntentDisabled, NoReadyQuery, run_discovery
from features.exporting import cite_formatted, resolve_citation_style
from features.importing import import_parsed_records
from features.organizing import bulk_add_to_folder, create_tag_and_apply
from features.query_planner import RelevanceJudgeFailed, judge_relevance
from infra.config import settings
from infra.db import bind_library

_SCHEDULE_TARGET_KIND = "intent"

#: `_build`（`app/worker/registry.py`）按这个字符串登记 handler；和其它 kind
#: 常量一样，调用方从这里 import，不手抄字符串。
JOB_KIND_RUN_INTENT = "intent_pipeline_run"

#: worker 的 `claim_next_job` 走的是 `queued → running` 这条边；跑完是
#: `running → succeeded/failed`。这条流水线内部的"筛掉一条候选"不是 job
#: 失败，是正常业务结果，所以转移表只有这两级，和 `discovery_run`/
#: `BULK_ASSESS_TRANSITIONS` 形状一样。
RUN_INTENT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


@dataclass(frozen=True)
class SummarySection:
    heading: str
    body: str


@dataclass(frozen=True)
class ImportedWork:
    work_id: int
    title: str | None
    url: str | None
    reason: str
    tags: tuple[str, ...] = ()
    library_url: str | None = None
    summary_sections: tuple[SummarySection, ...] = ()
    #: 一条格式化好的引用串（账号配的默认引用样式，APA/Vancouver），和
    #: `cmd=cite`/文献卡片上"复制引用"用的是同一个 `cite_formatted`——推送
    #: 里加这一行是用户要求的，方便直接复制进文献管理软件或手稿里，不用
    #: 再跳回文献库现查一遍。
    citation: str | None = None


@dataclass(frozen=True)
class IntentPipelineResult:
    intent_id: int
    discovery_status: str
    discovery_error: str | None
    candidate_count: int
    imported: tuple[ImportedWork, ...] = field(default_factory=tuple)
    dismissed_count: int = 0
    failed_count: int = 0
    delivered: bool = False
    #: 每个目的地各自的推送结果（成败+备注）；`delivered` = 其中至少一个成功
    deliveries: tuple[PushResult, ...] = ()


def enqueue_run_intent(db, *, account_id: int, intent_id: int, connection_id: int) -> JobDTO:
    """排一次"跑这个 intent"：发现 → 判相关性 → 入库 → 归档 → 推送，整条链路
    在 worker 里跑，不再像旧的 `run-now`/`cmd=discover` 那样同步跑完——一旦
    每条候选要过一次 AI 判相关性，耗时就不再是"几秒"，必须进队列
    （intent-pipeline-rebuild 决策⑥）。

    ★ **配置校验仍然同步做**，和 `enqueue_bulk_review` 同一条理由：意图停用
    了、还没编译检索式、AI 连接解析不出来，用户必须**当场**知道，不该排进
    队列再在几分钟后失败——他看到的会是一个莫名其妙失败的任务，而原因是
    他自己点之前就能改掉的那种。真正的网络故障（Crossref/PubMed 打不通、
    LLM 调用超时）才留给 handler 在 job 里报失败。

    `payload` 不装 api_key：`connection_id` 由 handler 自己解析，密钥不会
    以明文躺在 `jobs` 表里（和 `enqueue_bulk_review` 同一条理由）。
    """
    intent = get_intent(db, intent_id)
    if intent.account_id != account_id:
        raise ValueError(f"研究意图不属于这个账号：{intent_id}")
    if not intent.enabled:
        raise IntentDisabled(f"研究意图 #{intent_id} 已停用，不能跑发现")
    if get_latest_ready_version(db, intent_id) is None:
        raise NoReadyQuery(f"研究意图 #{intent_id} 还没有可用的检索式，请先编译一次查询")
    resolve_ai_profile(db, connection_id)  # 连接配错立刻报，不建 job

    job = create_job(
        db, account_id=account_id, kind=JOB_KIND_RUN_INTENT,
        counts={"total": 0, "imported": 0, "dismissed": 0, "failed": 0},
        payload={"intent_id": int(intent_id), "connection_id": int(connection_id)},
    )
    db.flush()
    return job


def _payload_to_record(candidate: CandidateDTO) -> Record:
    """`Candidate.payload_json` 本来就是 `features/discovery._record_to_
    payload` 序列化出来的，这里是它的逆运算——不重新打一次 Crossref/
    PubMed，候选里存的元数据就够导入用。"""
    payload = candidate.payload or {}
    authors = tuple(
        Person(family=person.get("family"), given=person.get("given"), literal=person.get("literal"))
        for person in payload.get("authors", [])
    )
    return Record(
        item_type=payload.get("item_type") or "journal_article",
        title=payload.get("title") or candidate.title,
        authors=authors,
        year=payload.get("year"),
        month=payload.get("month"),
        day=payload.get("day"),
        container_title=payload.get("container_title"),
        volume=payload.get("volume"),
        issue=payload.get("issue"),
        pages=payload.get("pages"),
        publisher=payload.get("publisher"),
        doi=payload.get("doi"),
        pmid=payload.get("pmid"),
        isbn=payload.get("isbn"),
        issn=payload.get("issn"),
        url=payload.get("url") or candidate.url,
        abstract=payload.get("abstract"),
        language=payload.get("language"),
        note=payload.get("note"),
    )


def _folder_segment(name: str) -> str:
    """intent 名字直接当文件夹名用；名字里带 `/` 会被 `_split_folder_path`
    当成多级路径，所以这里把它换成全角斜杠，不让一个 intent 名字意外建出
    好几层嵌套文件夹。"""
    return name.replace("/", "／")


_HASHTAG_UNSAFE_RE = re.compile(r"[^\w]+", re.UNICODE)


def _as_hashtag(name: str) -> str:
    """Telegram 只把**连续的字母/数字/下划线**那一串识别成可点的 hashtag——
    带空格、连字符的标签原样加个 `#` 不会被认出来（用户反馈的正是这个）。
    库里存的标签名本身不受影响，这只是推送消息里的展示形式，不回写
    `domain.tags`。"""
    safe = _HASHTAG_UNSAFE_RE.sub("_", name.strip()).strip("_")
    return f"#{safe}" if safe else ""


def _library_work_url(library, work_id: int) -> str | None:
    """这篇文献在文献库里的链接。`library_path` 只给路径（`/l/<slug>-<id>/`），
    绝对地址要靠 `infra.config.settings().public_base_url`——worker 没有
    HTTP request 可以借 `request.base_url`（`routes_share.py` 那条路只对
    网页请求成立）。没配就不给链接，不是报错：Telegram 消息本来就不是
    唯一的查看渠道。"""
    base = settings().public_base_url
    if not base:
        return None
    return f"{base.rstrip('/')}{library_path(library)}?work_id={work_id}"


#: Telegram 一条文本消息上限 4096（算的是 UTF-16 code unit，不是字符数）——
#: 这里留足余量，不精确顶格算。`_SECTION_PREVIEW_CHARS` 是**每节**摘要在
#: 推送里截多长：`review_work` 的正文是写给卡片看的，可以是好几段；一轮
#: 导入几篇文献全挤进一条 Telegram 消息时，完整正文会轻易把整条消息顶爆
#: （真实验证撞到过一次 400 Bad Request）。截断不等于丢内容——卡片上和
#: `item.library_url` 那条链接点进去永远是完整版。
_TELEGRAM_MAX_CHARS = 3800
_SECTION_PREVIEW_CHARS = 350
#: 引用串同样要截——真实账号里见过作者几百个的联盟论文（GWAS consortium
#: 那种），APA/Vancouver 把全部作者名字都列出来，一条引用串就能有几千字，
#: 单篇就能把整条消息顶爆。截的是推送文案，`cmd=cite`/卡片上永远是完整版。
_CITATION_PREVIEW_CHARS = 400


def _truncate(text: str, limit: int, *, suffix: str = "…") -> str:
    if len(text) <= limit:
        return text
    return text[: limit - len(suffix)].rstrip() + suffix


#: 不同文献之间的分隔符——和同一篇文献内部"段落间空一行"区分开，不然
#: 篇数一多，眼睛分不出"换段"和"换下一篇"。
_ITEM_SEPARATOR = "\n\n┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n\n"


def _format_item(idx: int, item: ImportedWork) -> str:
    """单篇文献的推送文案。标题用 `<b>` 加粗——要配 `parse_mode="HTML"`
    一起发，所以这里凡是来自外部元数据的字段（标题/理由/点评正文）都要
    `html.escape`：真实标题里见过原样带 `<i>…</i>` 这种 JATS 残留标签，不转义
    直接发会被 Telegram 当成（残缺的）HTML 解析，轻则样式错，重则整条
    `400`。链接和 hashtag 不转义——都是程序自己拼的，不含用户/外部文本，
    且 Telegram 的 URL/hashtag 自动识别和 `parse_mode` 无关，原样放着就行。
    """
    title = html.escape(item.title or "（无标题）")
    # ★ 段落之间空一行，不是紧挨着换行——紧挨着挤在一起正是这次要改的问题。
    paragraphs = [f"{idx}. <b>{title}</b>"]
    if item.tags:
        hashtags = " ".join(_as_hashtag(tag) for tag in item.tags if _as_hashtag(tag))
        if hashtags:
            paragraphs.append(hashtags)
    paragraphs.append(f"📝 {html.escape(item.reason)}")
    # ★ 正文用 `review_work` 跑出来的那几节（按账号配的点评模板，比如
    # 一个叫"文章总结"的模板）——这就是"aisummary 的模板"，不是另起
    # 一套推送专用摘要。没配模板/这次点评失败时这里是空的，不补位，
    # 上面那句 📝 已经给了最低限度的说明。截到 `_SECTION_PREVIEW_CHARS`
    # （截在转义**之前**的原文上，避免把半个 `&amp;` 之类的实体切断）——
    # 完整内容在卡片/文献库链接里，推送只是提醒，不是全文搬运。
    for section in item.summary_sections:
        body = html.escape(_truncate(section.body, _SECTION_PREVIEW_CHARS))
        paragraphs.append(f"【{html.escape(section.heading)}】{body}")
    # ★ 用户要求加的一行：账号配的默认引用样式（APA/Vancouver）渲染出来的
    # 真实引用串，和 `cmd=cite`/文献卡片"复制引用"同一条函数——方便直接
    # 复制进手稿，不用跳回文献库现查一遍。渲染失败不该发生（纯字符串拼接，
    # 见 `caps/citation` 的 docstring），但这是外部元数据拼出来的文本，和
    # 标题/摘要一样要转义。
    if item.citation:
        paragraphs.append(f"📚 {html.escape(_truncate(item.citation, _CITATION_PREVIEW_CHARS))}")
    if item.library_url:
        paragraphs.append(f"🔗 文献库：{item.library_url}")
    if item.url:
        paragraphs.append(f"🌐 原文：{item.url}")
    return "\n\n".join(paragraphs)


def _format_message(intent_name: str, imported: list[ImportedWork]) -> str:
    header = f"📡 研究意图「{html.escape(intent_name)}」发现 {len(imported)} 篇新文献"
    item_texts = [_format_item(idx, item) for idx, item in enumerate(imported, start=1)]

    # ★ 兜底：篇数一多（比如一轮导入了十几篇），即使每节都截过，整条消息
    # 仍然可能超限——Telegram 拒收的后果是**整条推送都发不出去**（真实
    # 验证撞到过一次 400）。但这次标题带 `<b>` 标签，不能再像以前那样对
    # 拼好的整条字符串硬切一刀：切在标签中间会让 Telegram 连"能解析的
    # 那部分"都发不出来。改成按**整篇**取舍——宁可整篇不放进这条消息，
    # 不切半篇。
    kept: list[str] = []
    total = len(header)
    for text in item_texts:
        cost = len(_ITEM_SEPARATOR) + len(text)
        if kept and total + cost > _TELEGRAM_MAX_CHARS:
            omitted = len(item_texts) - len(kept)
            kept.append(f"…（还有 {omitted} 篇因消息过长未显示，完整列表见文献库）")
            break
        kept.append(text)
        total += cost
    return header + _ITEM_SEPARATOR + _ITEM_SEPARATOR.join(kept)


def run_intent_pipeline_job(db, job: JobDTO, *, transport=None, resolve=None) -> IntentPipelineResult:
    """worker 的 handler。`job.payload` 里的 `connection_id` 同时喂给"判
    相关性"（`features.query_planner.judge_relevance`）和"跑发现时打
    Crossref/PubMed 用哪条数据源凭据"（走 `run_discovery` 自己的解析，这里
    不重复）——AI 这一半统一用这一个连接，没理由让用户为同一条流水线分别
    选两次。
    """
    account_id = job.account_id
    intent_id = job.payload["intent_id"]
    connection_id = job.payload["connection_id"]

    intent = get_intent(db, intent_id)
    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    library = default_library_for_account(db, account_id)
    bind_library(db, library.id)
    citation_style = resolve_citation_style(db, account_id=account_id)

    # ★ `resolve` 不能无条件转发：`run_discovery` 自己的默认值是
    # `caps.httpfetch.default_resolve`（真实 DNS），不是 `None`——这里的
    # `resolve=None`（没人覆盖时的默认）字面传下去会把那个默认值**顶掉**，
    # 变成"拿 None 当函数调用"，生产环境一跑就炸。只有真的给了值才传。
    discovery_kwargs: dict = {"transport": transport}
    if resolve is not None:
        discovery_kwargs["resolve"] = resolve
    run = run_discovery(db, account_id=account_id, intent_id=intent_id, **discovery_kwargs)
    db.commit()  # §12.2：discovery 已经打完网络请求，先放锁再进下面的 AI 调用

    if run.status != "succeeded":
        # 和 `run_discovery` 自己的哲学一致：失败是记录下来的业务结果，不是
        # 异常——handler 正常跑完，job 照样 succeeded，想知道这次发现失败
        # 的理由去看 `DiscoveryRun.error`。
        return IntentPipelineResult(
            intent_id=intent_id, discovery_status=run.status, discovery_error=run.error,
            candidate_count=0,
        )

    candidates = list_candidates(db, intent_id=intent_id, discovery_run_id=run.id)
    counts = {"total": len(candidates), "imported": 0, "dismissed": 0, "failed": 0}
    update_counts(db, job.id, counts)
    db.commit()

    imported: list[ImportedWork] = []
    dismissed_count = 0
    failed_count = 0
    folder_id: int | None = None

    def _report_progress() -> None:
        # ★ 每条候选处理完（无论导入/判掉/失败）都要调这一下——不是只在
        # "导入成功"这一条路上调：进度轮询（`cmd=job`）看的就是这几个数字，
        # 只在一条路径上更新会让它在大部分候选被判掉的那种轮次里长时间
        # 看起来像"卡住了"。
        update_counts(
            db, job.id,
            {"total": len(candidates), "imported": len(imported),
             "dismissed": dismissed_count, "failed": failed_count},
        )
        db.commit()

    for candidate in candidates:
        try:
            verdict = judge_relevance(
                db, intent_id=intent_id, candidate_title=candidate.title,
                candidate_abstract=(candidate.payload or {}).get("abstract"),
                provider=provider, model=model, api_key=api_key, base_url=base_url,
                transport=transport, resolve=resolve,
            )

            if not verdict.relevant:
                set_seen_outcome(
                    db, intent_id=intent_id, source=candidate.source,
                    source_id=candidate.source_id, outcome="dismissed",
                )
                delete_candidate(db, candidate.id)
                dismissed_count += 1
                db.commit()
                _report_progress()
                continue

            record = _payload_to_record(candidate)
            result = import_parsed_records(
                db, account_id=account_id, library_id=library.id, records=[record],
            )
            work_id = result.outcomes[0].work_id
            if work_id is None:
                # 候选的 payload 本来就是我们自己序列化出来的，理论上不该
                # 走到这——真走到了，候选留着不删，下一轮重试，不当成已处理。
                db.rollback()
                failed_count += 1
                _report_progress()
                continue

            if folder_id is None:
                folder, _ = ensure_folder_path(
                    db, library_id=library.id, path=f"intent/{_folder_segment(intent.name)}",
                )
                folder_id = folder.id
            bulk_add_to_folder(
                db, account_id=account_id, library_id=library.id,
                work_ids=[work_id], folder_id=folder_id,
            )
            create_tag_and_apply(
                db, account_id=account_id, library_id=library.id,
                work_ids=[work_id], name=f"intent:{intent.name}",
            )
            set_seen_outcome(
                db, intent_id=intent_id, source=candidate.source,
                source_id=candidate.source_id, outcome="imported",
            )
            delete_candidate(db, candidate.id)
            db.commit()

            # ★ 按账号配好的标签模板顺手打一轮 AI 主题标签——和手动导入的
            # 文献待遇一致（见模块 docstring"会调 tag_work"那一节）。单独
            # commit/rollback：没配模板或这次 LLM 调用失败都不该回滚上面
            # 已经成立的导入，只是这篇文献这次没打上主题标签。
            topic_tags: tuple[str, ...] = ()
            try:
                tag_result = tag_work(
                    db, account_id=account_id, library_id=library.id, work_id=work_id,
                    connection_id=connection_id, transport=transport, resolve=resolve,
                )
                topic_tags = tag_result.tags
                db.commit()
            except AiEnrichmentError:
                db.rollback()

            # ★ 同一个理由，换成 `review_work`——卡片上那个按模板名字叫的
            # AI 点评小节（用户设的"文章总结"模板）。推送消息直接用这几节
            # 正文，不另起一套"推送专用摘要"（见模块 docstring）。
            summary_sections: tuple[SummarySection, ...] = ()
            try:
                review_result = review_work(
                    db, account_id=account_id, library_id=library.id, work_id=work_id,
                    connection_id=connection_id, transport=transport, resolve=resolve,
                )
                summary_sections = tuple(
                    SummarySection(heading=section.heading, body=section.body)
                    for section in review_result.sections
                )
                db.commit()
            except AiEnrichmentError:
                db.rollback()

            imported.append(
                ImportedWork(
                    work_id=work_id, title=candidate.title, url=candidate.url,
                    reason=verdict.reason, tags=topic_tags,
                    library_url=_library_work_url(library, work_id),
                    summary_sections=summary_sections,
                    citation=cite_formatted(db, work_id=work_id, style=citation_style),
                )
            )
            _report_progress()
        except RelevanceJudgeFailed:
            # LLM 这一条临时故障（网络/额度）——候选留着不删，下一轮/下次重试
            # 再判，不当成"判定不相关"悄悄吞掉（见 RelevanceJudgeFailed 的
            # docstring）。
            db.rollback()
            failed_count += 1
            _report_progress()
            continue

    delivered = False
    deliveries: tuple[PushResult, ...] = ()
    if imported:
        # 没配/发失败都不回滚已经导入的文献——推送只是通知渠道，不是这次流水线成不成立的条件。
        # 扇出到该意图选的目的地（没选 = 默认），每个的成败都记在 `deliveries`。
        deliveries = tuple(route_push(
            db, account_id=account_id, intent=intent, text=_format_message(intent.name, imported),
            html=True, transport=transport,
        ))
        delivered = any(item.ok for item in deliveries)

    return IntentPipelineResult(
        intent_id=intent_id, discovery_status=run.status, discovery_error=None,
        candidate_count=len(candidates), imported=tuple(imported),
        dismissed_count=dismissed_count, failed_count=failed_count, delivered=delivered,
        deliveries=deliveries,
    )


def enqueue_due_intents(db, *, as_of: datetime | None = None) -> list[JobDTO]:
    """按 `domain.schedules` 挑出此刻该跑的、`target_kind="intent"` 的调度，
    逐个**排队**（不再同步跑）。取代原来 `features/discovery.run_due_intents`
    ——那个函数直接同步调 `run_discovery`，在"发现只打两次网络请求"的年代
    没问题，现在每条候选要过一次 AI 判相关性，必须排进队列，而排队要调
    `enqueue_run_intent`（这一层的函数），`features/discovery` 不能 import
    `app/`（依赖方向反了），所以这个职责搬到这里，原函数已删（它搬家前的
    最后形态见 git 历史，不是被推翻，是跟着职责一起挪了地方）。

    单个意图排队失败（停用了、还没编译检索式、这个账号没配 AI 连接）不
    打断整批——跳过这一个，照样标记 `last_run_at`（不标记的话每次轮询都
    会重新认领同一个坏掉的调度，没有意义），继续排其余到期的意图。
    """
    moment = as_of or datetime.now(UTC).replace(tzinfo=None)
    due: list[ScheduleDTO] = [
        schedule for schedule in list_due_schedules(db, as_of=moment)
        if schedule.target_kind == _SCHEDULE_TARGET_KIND
    ]

    jobs: list[JobDTO] = []
    for schedule in due:
        connection_id = default_ai_profile_id(db, account_id=schedule.account_id)
        if connection_id is not None:
            try:
                job = enqueue_run_intent(
                    db, account_id=schedule.account_id, intent_id=schedule.target_id,
                    connection_id=connection_id,
                )
            except (IntentDisabled, NoReadyQuery, ValueError):
                pass
            else:
                jobs.append(job)
        mark_run(db, target_kind=_SCHEDULE_TARGET_KIND, target_id=schedule.target_id, when=moment)
    return jobs
