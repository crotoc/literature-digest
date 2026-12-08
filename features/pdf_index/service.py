"""features/pdf_index：把一篇已下载 PDF 的正文变成可检索的本地索引——
「AI 聊文献」链条（E6 第一期）的编排层。组合 `caps/pdftext`（抽块）、
`domain/attachments`（找主 PDF）、`domain/pdf_chunks`（存+搜）。

`blob_store` 由调用方（`app/pages`）注入，鸭子类型——约定和
`features/pdf_reading` 一致（本模块不 import `caps/blobstore`，见那边
service.py 顶部说明）。

本模块不校验 `work_id` 对应的文献是否存在（调用方职责，和 `domain/attachments`
同一个分工），也不 import 其它 feature（lint 规则 4 没有例外）——
`features/pdf_reading` 已经有一份"找主 PDF"的逻辑，但那边回答的是"内嵌阅读器
该打开哪个"，这里独立写一份小的，不跨 feature 借。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from caps.pdftext import PdfTextError, extract_chunks
from domain.attachments import AttachmentDTO, list_attachments_for_work
from domain.jobs import JobDTO, create_job, transition, update_counts
from domain.pdf_chunks import (
    ChunkInput,
    RetrievalHit,
    clear_index,
    index_work,
    list_chunks_for_work,
    search,
)
from infra.worker_wake import wake_worker

#: 目前只有 PDF 能抽块。和 `features/pdf_reading.VIEWABLE_CONTENT_TYPES` 恰好
#: 一样，但是两个独立的常量——它们回答不同的问题（能不能嵌入查看 / 能不能
#: 抽正文索引），以后可能分开演化，不应该共用一个名字。
INDEXABLE_CONTENT_TYPES = frozenset({"application/pdf"})

JOB_KIND_BULK_INDEX = "pdf_index_bulk"
JOB_KIND_INDEX_ITEM = "pdf_index_item"

#: 批量索引父 job 的转移表——仿 `features/ai_enrichment.BULK_ASSESS_TRANSITIONS`
#: 的形状，分开声明是为了不让以后改哪个都牵连另一个（那边的 docstring
#: 记过这条理由）。
BULK_INDEX_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
_CHILD_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


@dataclass(frozen=True)
class IndexResult:
    work_id: int
    indexed: bool  #: False = 没有符合条件的主 PDF，诚实跳过了
    chunk_count: int  #: indexed=True 时也可能是 0（PDF 有，但没有文本层）


def find_main_pdf_for_index(db, work_id: int) -> AttachmentDTO | None:
    """这篇文献要索引的那份 PDF——和内嵌阅读器默认打开的是同一份
    （`role="main"` 且 `content_type` 是 PDF）。一篇文献可能挂着好几个附件，
    "聊文献"聊的应该是用户默认打开的那份，不能随意挑一个 PDF 附件。

    没有符合条件的（没有 main、或 main 不是 PDF）返回 `None`，不是错误——
    `index_attachment` 靠这个判断"诚实跳过"。
    """
    for attachment in list_attachments_for_work(db, work_id):
        if attachment.role == "main" and attachment.content_type in INDEXABLE_CONTENT_TYPES:
            return attachment
    return None


def index_is_stale(db, work_id: int) -> bool:
    """现有索引是不是比当前主 PDF 还旧（= 不可能是从它抽出来的）。

    块表不记来源附件/digest，只能比时间：主 PDF 附件晚于全部块才算过期。
    **单向可靠**：把一个早就挂着的附件改设为 main（`set_main_attachment`）
    看不出来，那种情况靠聊天面板的「重建索引」。没有索引/没有主 PDF 返回
    `False`。
    """
    attachment = find_main_pdf_for_index(db, work_id)
    if attachment is None:
        return False
    chunks = list_chunks_for_work(db, work_id)
    return bool(chunks) and attachment.created_at > max(c.created_at for c in chunks)


def index_attachment(db, work_id: int, *, blob_store) -> IndexResult:
    """给一篇文献建（或重建）正文索引。

    没有符合条件的主 PDF 时（被删了、换成了别的类型）**连带清掉这篇旧的
    索引**，不是单纯什么都不做：`domain.pdf_chunks.index_work` 的幂等保证
    只覆盖"重复调用不留旧块"，这里补的是"主 PDF 本身消失了也要让索引归零"，
    否则搜索会命中一个已经不对应任何附件的旧内容。

    `caps.pdftext.extract_chunks` 可能抛的 `NotPdf`（字节其实不是 PDF，比如
    `content_type` 元数据记错了）**不在这里捕获**——批量场景下"一篇炸不连累
    后面"的隔离是调用方（`run_bulk_index_job`）的职责，本函数只处理单篇。
    """
    attachment = find_main_pdf_for_index(db, work_id)
    if attachment is None:
        clear_index(db, work_id)
        return IndexResult(work_id=work_id, indexed=False, chunk_count=0)

    db.commit()  # §12.2：解析 PDF 是几秒级的 CPU 活，期间不持有写事务
    with blob_store.open(attachment.digest) as stream:
        pdf_text = extract_chunks(stream)
    current = find_main_pdf_for_index(db, work_id)
    if current is None or current.digest != attachment.digest:
        # 解析期间主 PDF 被换掉/删掉了（现在没锁库，这事做得到）——按新状态重来
        return index_attachment(db, work_id, blob_store=blob_store)

    chunks = [
        ChunkInput(
            page=chunk.page,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            hash=chunk.hash,
            text=chunk.text,
            section=chunk.section,
        )
        for chunk in pdf_text.chunks
    ]
    stored = index_work(db, work_id, chunks)
    return IndexResult(work_id=work_id, indexed=True, chunk_count=len(stored))


def search_work(db, work_id: int, query: str, *, limit: int = 20) -> list[RetrievalHit]:
    """只在这一篇文献的索引范围内检索——"聊文献"聊的是这一篇，不是整个库。"""
    return search(db, query, limit=limit, work_id=work_id)


@dataclass(frozen=True)
class BulkIndexOutcome:
    work_id: int
    status: str  #: "done"（真的索引了）｜"skipped"（没有符合条件的主 PDF）｜"failed"
    reason: str | None = None
    chunk_count: int = 0


@dataclass(frozen=True)
class BulkIndexResult:
    job: JobDTO
    outcomes: tuple[BulkIndexOutcome, ...]


def enqueue_bulk_index(db, *, account_id: int, library_id: int, work_ids: Sequence[int]) -> JobDTO:
    """把一批文献的索引任务**排进队列**——`features/ai_enrichment.enqueue_bulk_tag`
    的索引版，同一个理由（选几十篇一篇篇同步跑会让请求卡住，必须走 worker）。

    和点评/打标签不同，这里没有"配置解析不出来就当场拒"那一步——索引不依赖
    任何外部连接，没有东西可以提前校验失败。
    """
    if not work_ids:
        raise ValueError("没有选中任何文献")

    job = create_job(
        db,
        account_id=account_id,
        kind=JOB_KIND_BULK_INDEX,
        library_id=library_id,
        counts={"total": len(work_ids), "done": 0, "skipped": 0, "failed": 0},
        payload={"work_ids": [int(work_id) for work_id in work_ids]},
    )
    db.commit()
    wake_worker()
    return job


def run_bulk_index_job(db, job: JobDTO, *, blob_store) -> BulkIndexResult:
    """worker 的 handler：把排队好的那条批量索引跑完——
    `run_bulk_tag_job` 的索引版，同一套"长流程批量·每项一个子 job·每项一
    commit"规则（理由见那边 docstring，这里不重复）。

    `index_attachment` 本身对"没有主 PDF"的情况诚实跳过、不抛异常，所以这里
    区分出 `skipped`（没 PDF，不是失败）和 `failed`（`PdfTextError`：主附件
    的 `content_type` 声称是 PDF，字节其实不是——数据有问题，不是正常状态）。
    只有 `failed` 计入"一篇炸不连累后面"的隔离；其它异常（比如 blob 存储层
    炸了）不在这里捕获，直接让整个 job 失败——那种情况不是"这一篇有没有
    文本"的业务问题，是基础设施坏了，吞掉反而会让故障看不见。
    """
    payload = job.payload or {}
    work_ids = [int(work_id) for work_id in payload.get("work_ids", [])]
    account_id = job.account_id
    library_id = job.library_id
    assert library_id is not None, "批量索引的 job 一定带 library_id"

    total = len(work_ids)
    outcomes: list[BulkIndexOutcome] = []
    done = skipped = failed = 0
    for work_id in work_ids:
        error = None
        try:
            result = index_attachment(db, work_id, blob_store=blob_store)
        except PdfTextError as exc:
            error = str(exc)
            failed += 1
            outcomes.append(BulkIndexOutcome(work_id=work_id, status="failed", reason=error))
        else:
            if result.indexed:
                done += 1
                outcomes.append(
                    BulkIndexOutcome(work_id=work_id, status="done", chunk_count=result.chunk_count)
                )
            else:
                skipped += 1
                outcomes.append(BulkIndexOutcome(work_id=work_id, status="skipped"))
        # ★ 子 job 在解析**之后**才建（理由同 `features/ai_enrichment.run_bulk_tag_job`）
        child = create_job(
            db, account_id=account_id, kind=JOB_KIND_INDEX_ITEM, library_id=library_id, parent_job_id=job.id
        )
        transition(db, child.id, "running", allowed=_CHILD_TRANSITIONS)
        transition(
            db, child.id, "succeeded" if error is None else "failed",
            reason=error, allowed=_CHILD_TRANSITIONS,
        )
        update_counts(db, job.id, {"total": total, "done": done, "skipped": skipped, "failed": failed})
        # ★ 每项一 commit：放锁（§12.2）+ 让进度边跑边可见
        db.commit()

    final_status = "failed" if failed else "succeeded"
    job = transition(db, job.id, final_status, allowed=BULK_INDEX_TRANSITIONS)
    return BulkIndexResult(job=job, outcomes=tuple(outcomes))
