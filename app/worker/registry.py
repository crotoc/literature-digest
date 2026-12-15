"""worker 能跑什么——**这张表是那个问题唯一的住处**。

一个 kind 要能被 worker 跑，必须在下面 `_TABLE` 里有一行。没有登记的 kind
`claim_next_job` 压根不会去抢（它只问自己登记过的那几个 kind），所以"忘了登记"
的症状是**任务一直停在 queued、什么都不发生**——这正是 §10.2 那句「排队会让按钮
点了什么都不发生」描述的那个病，所以：

★ **往队列里塞一个 kind 之前，先确认这张表里有它。**

为什么这张表在 `app/` 而不在 `domain/jobs`：`domain/jobs` 刻意不认识任何具体
kind（它的模块 docstring 第一句就是这件事），"哪个 kind 交给哪个函数跑"是**装配
层的知识**——和 `app/shell/registry.py` 决定"哪些页面挂进这个应用"是同一层的
决定。分界的完整版写在 `domain/jobs/README.md` 的「为什么 claim_next_job 住在
这里」那一节。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.shell.deps import blob_store
from app.worker.attachment_job import (
    ATTACHMENT_CHECK_TRANSITIONS,
    ATTACHMENT_MIGRATE_TRANSITIONS,
    ATTACHMENT_MOVE_TRANSITIONS,
    ATTACHMENT_SYNC_TRANSITIONS,
    ATTACHMENT_TIDY_TRANSITIONS,
    JOB_KIND_ATTACHMENT_CHECK,
    JOB_KIND_ATTACHMENT_MIGRATE,
    JOB_KIND_ATTACHMENT_MOVE,
    JOB_KIND_ATTACHMENT_SYNC,
    JOB_KIND_ATTACHMENT_TIDY,
    run_attachment_check_job,
    run_attachment_migrate_job,
    run_attachment_move_job,
    run_attachment_sync_job,
    run_attachment_tidy_job,
)
from app.worker.backup_job import (
    JOB_KIND_LOCAL_BACKUP,
    JOB_KIND_REMOTE_BACKUP,
    LOCAL_BACKUP_TRANSITIONS,
    REMOTE_BACKUP_TRANSITIONS,
    run_local_backup_job,
    run_remote_backup_job,
)
from app.worker.intent_pipeline import JOB_KIND_RUN_INTENT, RUN_INTENT_TRANSITIONS, run_intent_pipeline_job
from app.worker.library_export_job import EXPORT_TRANSITIONS, JOB_KIND_ZOTERO_EXPORT, run_export_job
from app.worker.library_import_job import (
    IMPORT_TRANSITIONS,
    JOB_KIND_IMPORT_ANALYSE,
    JOB_KIND_LIBRARY_IMPORT,
    run_analyse_job,
    run_import_job,
)
from domain.jobs import JobDTO
from features.ai_enrichment import (
    BULK_ASSESS_TRANSITIONS,
    BULK_TAG_TRANSITIONS,
    JOB_KIND_BULK_ASSESS,
    JOB_KIND_BULK_TAG,
    default_ai_profile_id,
    resolve_ai_profile,
    run_bulk_review_job,
    run_bulk_tag_job,
)
from features.fulltext import (
    FULLTEXT_TRANSITIONS,
    JOB_KIND_BULK_FULLTEXT,
    run_bulk_fulltext_job,
)
from features.metadata_lookup import (
    BULK_REFRESH_TRANSITIONS,
    JOB_KIND_BULK_REFRESH_METADATA,
    make_ai_judge,
    run_bulk_refresh_job,
)
from features.pdf_index import (
    BULK_INDEX_TRANSITIONS,
    JOB_KIND_BULK_INDEX,
    run_bulk_index_job,
)
from features.tag_grouping import (
    JOB_KIND_MERGE,
    JOB_KIND_PROPOSE,
    PROPOSE_TRANSITIONS,
    run_propose_job,
)
from features.uploading import (
    JOB_KIND_RENAME,
    RENAME_TRANSITIONS,
    rename_attachment_to_template,
    run_rename_job,
)


@dataclass(frozen=True)
class Handler:
    """「这个 kind 怎么跑」。

    `run(session, job)` 拿到的 `job` 已经是 `running` 状态（`claim_next_job`
    抢的时候就改了），参数在 `job.payload` 里。

    ★ **handler 必须自己遵守 §12.2**：进入长时间 I/O（HTTP、大文件）之前先把写
    事务 commit 掉。worker 在把活交给它之前已经 commit 过一次了，但 handler 自己
    写几行再去联网的话，那段网络时间就又攥着写锁——而 web 进程和它共用一个
    SQLite，表现出来是用户点任何东西都转圈（§12.2 记过这个真实事故）。

    `transitions` 是这个 kind 自己的转移表，从它所属 feature 的 contract 里拿
    （**不要在这里手抄一份**——每个 feature 都在自己的 contract.py 里声明过，
    抄第二份必然漂）。worker 只在 handler 跑完而 job 还停在 `running` 时，拿它
    来把 job 收到终态。

    `timeout_seconds` 是**上限不是预算**：超了 worker 会把这一条标成失败，而不是
    让它把 worker 一直占住。0 = 不设限（给测试和纯本地计算用）。
    """

    kind: str
    run: Callable[[Session, JobDTO], None]
    transitions: dict[str, set[str]] = field(default_factory=dict)
    timeout_seconds: int = 600


def _run_bulk_fulltext(db: Session, job: JobDTO) -> None:
    """★★ 这一行**必须**是 app 层的一小段胶水，不能直接指向那个 feature 函数。

    两个理由，各自都够：

    1. **`blob_store` 在这一层才拿得到。** PDF 的字节要落进
       `caps/blobstore`，而"用哪个后端"是 `app/shell/deps.blob_store()` 这个装配点
       的答案（路由平时靠 `Depends(blob_store)` 拿它）。worker 不是路由，没法
       `Depends`；而 feature 自己不许 import `app/`。所以只能由这里供上——
       **和路由拿的是同一个单例**，不是第二个装配点。
    2. **「取完全文按模板改名」是跨 feature 的组合，只有 app 层能做。**
       取件在 `features/fulltext`、改名在 `features/uploading`，而 features 之间
       禁止互相 import（lint 规则 4）。2026-10-27 为这件事开过一次规则 4 的例外，
       当天就撤了（§62→§63）：代价是 `features/uploading` 从此不能单独删。
       现在网页和命令端点那两个同步入口各写一行调用，而这里是**第三个**调用点
       ——"这个 kind 交给谁跑"本来就是这张表的职责，所以胶水放这儿不是新开住处。

    ★ 改名放在**整批跑完之后**，和那两个同步入口一个顺序（它们也是先跑完批量、
      再循环改名）。不是"顺手"：换成逐篇改名就等于这条路和那两条的行为不一样，
      而"同一个设置两种结果"正是 §63 要治的病。
      代价说清楚：父 job 在改名**之前**就已经是终态了（那是 handler 自己收的），
      所以轮询看到 succeeded 的那一瞬间，最后几个文件名可能还是旧的。那两个同步
      入口也是这样——响应回去之前 job 早就终态了。
    """
    result = run_bulk_fulltext_job(db, job, blob_store=blob_store())
    for outcome in result.outcomes:
        rename_attachment_to_template(db, outcome.attachment_id, account_id=job.account_id)
    db.commit()


def _run_bulk_pdf_index(db: Session, job: JobDTO) -> None:
    """★ `blob_store` 只有在这一层才拿得到——理由和 `_run_bulk_fulltext` 顶部
    说明的第 1 条完全一样（worker 不是路由，没法 `Depends`；`features/pdf_index`
    不许 import `app/`）。用的是同一个单例，不是第二个装配点。

    和 `_run_bulk_fulltext` 不同的是：这里**没有**第 2 条理由（跨 feature 组合）
    ——`run_bulk_index_job` 本身就是最终结果，不需要再调别的 feature 接着处理，
    所以这段胶水比那边短。
    """
    run_bulk_index_job(db, job, blob_store=blob_store())


def _run_tag_grouping_propose(db: Session, job: JobDTO) -> None:
    """★ `resolve_ai_profile` 只有在这一层才拿得到——它是 `features.ai_enrichment`
    的函数，`features/tag_grouping` 不能 import 它（lint 规则 4：features 之间
    零互依赖）。`enqueue_propose` 只把 `connection_id` 存进 payload，真正解析
    成 provider/model/api_key/base_url 这一步，只能放在这层能同时认识两个
    feature 的胶水里——和 `_run_bulk_fulltext` 顶部说明的第 2 条（跨 feature
    组合只有 app 层能做）同一个道理。
    """
    payload = job.payload or {}
    provider, model, base_url, api_key = resolve_ai_profile(db, int(payload["connection_id"]))
    run_propose_job(db, job, provider=provider, model=model, api_key=api_key, base_url=base_url)


def _run_bulk_refresh_metadata(db: Session, job: JobDTO) -> None:
    """「自动」补元数据遇到标题分不出是哪篇时，要请 AI 裁决——**设了 AI 才请**。

    `default_ai_profile_id`/`resolve_ai_profile` 属于 `features.ai_enrichment`，
    `features/metadata_lookup` 不能 import 它（lint 规则 4），所以由这层把裸的
    provider/model/key 交给它造的裁决函数。没配 AI、或 AI 连接解析不了，就不带裁决
    函数跑——那时取排序最靠前的一篇，补元数据不该因为没有 AI 就停。
    """
    judge = None
    if (job.payload or {}).get("source") == "auto":
        try:
            connection_id = default_ai_profile_id(db, account_id=job.account_id)
            if connection_id is not None:
                provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
                judge = make_ai_judge(provider=provider, model=model, api_key=api_key, base_url=base_url)
        except ValueError:
            judge = None
    run_bulk_refresh_job(db, job, judge=judge)


def _build(handlers: tuple[Handler, ...]) -> dict[str, Handler]:
    """把那个 tuple 变成按 kind 索引的表，顺手挡掉重复登记。

    `_build` 收参数（而不是直接读 `_TABLE`）只为一件事：让"同一个 kind 登记两次
    要报错"这条**测得到**。不收参数的话那个 `raise` 只能靠读代码确认——而一个
    测不到的护栏和没有护栏差不多。
    """
    table: dict[str, Handler] = {}
    for handler in handlers:
        if handler.kind in table:
            raise RuntimeError(
                f"同一个 kind 登记了两次：{handler.kind!r}。后一行会静默盖掉前一行，"
                f"那是看不见的丢功能，所以这里直接拒。"
            )
        table[handler.kind] = handler
    return table


#: ★★ **这里就是那张表。worker 能跑什么 = 这个 tuple 里有什么。**
#:
#: 加一个 kind 就在这里加一行：`Handler(kind=..., run=..., transitions=...)`，
#: `transitions` 从那个 feature 自己的 contract 里 import，**不要手抄**。
_TABLE: tuple[Handler, ...] = (
    Handler(
        kind=JOB_KIND_ATTACHMENT_SYNC,
        run=run_attachment_sync_job,
        transitions=ATTACHMENT_SYNC_TRANSITIONS,
        # 第一次可能要传几个 GB；超时了下一轮接着传。★ 必须 < `loop.LEASE_SECONDS`。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_ATTACHMENT_MOVE,
        run=run_attachment_move_job,
        transitions=ATTACHMENT_MOVE_TRANSITIONS,
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_ATTACHMENT_CHECK,
        run=run_attachment_check_job,
        transitions=ATTACHMENT_CHECK_TRANSITIONS,
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_ATTACHMENT_MIGRATE,
        run=run_attachment_migrate_job,
        transitions=ATTACHMENT_MIGRATE_TRANSITIONS,
        timeout_seconds=3600,       # 超时了重点一次接着传：新网盘上已有的会跳过
    ),
    Handler(
        kind=JOB_KIND_ATTACHMENT_TIDY,
        run=run_attachment_tidy_job,
        transitions=ATTACHMENT_TIDY_TRANSITIONS,
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_IMPORT_ANALYSE,
        run=run_analyse_job,
        transitions=IMPORT_TRANSITIONS,
        timeout_seconds=1800,
    ),
    Handler(
        kind=JOB_KIND_LIBRARY_IMPORT,
        run=run_import_job,
        transitions=IMPORT_TRANSITIONS,
        # 一段约两分钟，但段内最后一个附件可能很大、网盘可能很慢
        timeout_seconds=1800,
    ),
    Handler(
        kind=JOB_KIND_ZOTERO_EXPORT,
        run=run_export_job,
        transitions=EXPORT_TRANSITIONS,
        timeout_seconds=3600,                  # 附件不在服务器上的要先从网盘取回
    ),
    Handler(
        kind=JOB_KIND_LOCAL_BACKUP,
        run=run_local_backup_job,
        transitions=LOCAL_BACKUP_TRANSITIONS,
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_REMOTE_BACKUP,
        run=run_remote_backup_job,
        transitions=REMOTE_BACKUP_TRANSITIONS,
        # 带文献文件时是几个 GB 的打包加上传。★ 必须 < `loop.LEASE_SECONDS`。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_BULK_ASSESS,
        run=run_bulk_review_job,
        transitions=BULK_ASSESS_TRANSITIONS,
        # 一篇点评是一次 LLM 调用，几秒到几十秒；选几十篇就是十几分钟。1 小时是
        # "再长就肯定是卡住了"那条线，不是预算。
        # ★ 它必须 < `loop.LEASE_SECONDS`，否则一条正常但很慢的 job 会被这个
        #   进程自己的扫租约标成 `worker_lost`。有测试钉着这条不变式
        #   （app/worker/tests 里 test_every_handler_fits_inside_the_lease）。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_BULK_TAG,
        run=run_bulk_tag_job,
        transitions=BULK_TAG_TRANSITIONS,
        # 一篇打标签也是一次 LLM 调用，几秒到几十秒——和 JOB_KIND_BULK_ASSESS
        # 同一个数量级，照抄它的上限。★ 同样必须 < `loop.LEASE_SECONDS`
        # （test_every_handler_fits_inside_the_lease 钉着）。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_BULK_REFRESH_METADATA,
        run=_run_bulk_refresh_metadata,
        transitions=BULK_REFRESH_TRANSITIONS,
        # 一篇就是一次外部查询，PubMed 那边还有 0.34s 的限流，所以一篇算一秒上下；
        # 整个库（几百到上千篇）选下去就是十几分钟。1 小时是"再长就肯定是卡住了"
        # 那条线，不是预算。★ 必须 < `loop.LEASE_SECONDS`（3900），否则一条正常
        # 但很慢的 job 会被这个进程自己的扫租约标成 `worker_lost`——有测试钉着
        # （test_every_handler_fits_inside_the_lease）。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_BULK_FULLTEXT,
        run=_run_bulk_fulltext,
        # 单篇和批量父 job 共用这张表（`features/fulltext` 自己声明的那一份），
        # 这里只是把它传进来，**不手抄**。
        transitions=FULLTEXT_TRANSITIONS,
        # 一篇要解析候选页、真下一个 PDF，几秒到几十秒；最坏的一篇按一分钟算。
        # ★ 这个数和 `features.fulltext.FULLTEXT_BATCH_SIZE` 是**一对**：一批的篇数
        #   × 最坏单篇耗时必须装得进这个超时，而这个超时又必须 <
        #   `loop.LEASE_SECONDS`（3900），否则一条正常但很慢的 job 会被这个进程自己
        #   的扫租约标成 `worker_lost`。两条都有测试钉着：
        #   `test_a_full_batch_fits_inside_the_handler_timeout`（这一对的乘积）和
        #   `test_every_handler_fits_inside_the_lease`（超时 < 租约）。
        # ★ 2026-11-02 之前对面那个数叫 `MAX_FULLTEXT`、住在 `app/api/v1`，语义是
        #   「选超了就 413」。现在是「选超了就切成几条」——所以"一批装得进超时"这件
        #   事不再依赖调用方记得校验，是 `enqueue_bulk_fulltext` 切出来的。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_BULK_INDEX,
        run=_run_bulk_pdf_index,
        transitions=BULK_INDEX_TRANSITIONS,
        # 一篇是本地 CPU 活（pypdf 抽文本 + 写 SQLite），没有网络、没有 LLM
        # 调用，比这张表里其它几个 handler 快一个数量级。30 分钟是"再长就肯定
        # 是卡住了"那条线（比如一份几千页的畸形 PDF 把 pypdf 拖死），不是预算。
        # ★ 必须 < `loop.LEASE_SECONDS`（3900），否则一条正常但很慢的 job 会被
        #   这个进程自己的扫租约标成 `worker_lost`（test_every_handler_fits_
        #   inside_the_lease 钉着）。
        timeout_seconds=1800,
    ),
    Handler(
        kind=JOB_KIND_RUN_INTENT,
        run=run_intent_pipeline_job,
        transitions=RUN_INTENT_TRANSITIONS,
        # discovery 两次 HTTP 调用（几秒）+ 最多 candidate_limit（默认 40）条
        # 候选各一次判相关性的 LLM 调用（几秒到几十秒）——和
        # JOB_KIND_BULK_ASSESS 同一个数量级，照抄它的上限。
        # ★ 必须 < `loop.LEASE_SECONDS`（3900），否则一条正常但很慢的 job 会被
        #   这个进程自己的扫租约标成 `worker_lost`（test_every_handler_fits_
        #   inside_the_lease 钉着）。
        timeout_seconds=3600,
    ),
    Handler(
        kind=JOB_KIND_RENAME,
        run=run_rename_job,
        transitions=RENAME_TRANSITIONS,
        # 纯数据库活：按模板算个名字、改一列文字，没有网络也没有文件 I/O
        # （字节按 digest 存，改名不碰字节）。一个账号上万个附件也是分钟级。
        # 10 分钟是"再长就肯定是卡住了"那条线，不是预算。
        timeout_seconds=600,
    ),
    Handler(
        kind=JOB_KIND_PROPOSE,
        run=_run_tag_grouping_propose,
        transitions=PROPOSE_TRANSITIONS,
        # 一次提案是一次 LLM 调用，但提示词是整个标签池（可以到几百条），
        # 实测几十秒到接近两分钟；比单篇点评/打标签慢一个量级，但量级上限
        # 仍然摸得到，照抄 JOB_KIND_BULK_ASSESS 的上限。
        # ★ 必须 < `loop.LEASE_SECONDS`（3900），否则一条正常但很慢的 job
        #   会被这个进程自己的扫租约标成 `worker_lost`
        #   （test_every_handler_fits_inside_the_lease 钉着）。
        timeout_seconds=3600,
    ),
)

HANDLERS: dict[str, Handler] = _build(_TABLE)

#: worker **不跑**、但要替它们收尸的 kind：在请求里一个事务就走完的 job。停在
#: `running` 上的只可能是死掉的那种，而它们没有租约，扫租约那一步看不见。
INLINE_JOB_KINDS: tuple[str, ...] = (JOB_KIND_MERGE,)


def handled_kinds() -> tuple[str, ...]:
    """喂给 `claim_next_job(kinds=...)`——worker 只抢自己跑得动的那几个 kind。

    排过序，所以日志和测试里的顺序是稳的。
    """
    return tuple(sorted(HANDLERS))


def handler_for(kind: str) -> Handler | None:
    return HANDLERS.get(kind)
