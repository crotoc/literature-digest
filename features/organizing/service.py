"""features/organizing 的业务逻辑：对一批文献做批量打标签/去标签/加入或
移出文件夹、移入回收站/恢复/彻底删除——每一种都是"瞬时批量"（父 job 一行
+ counts_json，只有失败项才建子行），和"导入"那种每项一行的长流程批量不
是同一个粒度规则。

组合 domain/{tags,folders,notes,attachments,works,jobs} + caps/slug。
本模块不开表。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from caps.slug import normalize
from domain.attachments import delete_attachment, list_attachments_for_work
from domain.folders import (
    WorkFolderNotFound,
    add_work_to_folder,
    get_folder,
    list_folders_for_work,
    remove_work_from_folder,
)
from domain.jobs import JobDTO, create_job, transition, update_counts
from domain.notes import set_note
from domain.tags import (
    TAG_DISABLED_HINT,
    TagDisabled,
    TagDTO,
    WorkTagNotFound,
    add_tag_to_work,
    create_tag,
    get_tag,
    list_tags_for_work,
    list_work_tags,
    remove_ai_tags_from_work,
    remove_tag_from_work,
)
from domain.works import (
    WorkDTO,
    duplicate_work,
    get_work,
    purge_work,
    restore_work,
    soft_delete_work,
)
from infra.errors import AppError, Conflict

JOB_KIND_ADD_TAG = "organize_add_tag"
JOB_KIND_REMOVE_TAG = "organize_remove_tag"
JOB_KIND_REMOVE_AI_TAGS = "organize_remove_ai_tags"
JOB_KIND_ADD_FOLDER = "organize_add_folder"
JOB_KIND_REMOVE_FOLDER = "organize_remove_folder"
JOB_KIND_SOFT_DELETE = "organize_soft_delete"
JOB_KIND_RESTORE = "organize_restore"
JOB_KIND_PURGE = "organize_purge"
JOB_KIND_DUPLICATE = "organize_duplicate"
JOB_KIND_ITEM = "organize_batch_item"
# 瞬时批量：和 features/uploading 的 upload_batch 同一个粒度规则（父 job
# 一行 + counts_json，只有失败项才建子行）。计划里"两处已定"把"打标签/去
# 标签/加移文件夹/删除"明确列进瞬时批量这一类，这里是字面落实。
_PARENT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
_CHILD_TRANSITIONS = {"queued": {"failed"}}

# 复制复制了什么、没复制什么——单篇和批量两个入口的提示文案都读这一句，
# 免得哪天改了范围只改一处（而用户看到的那句话正是他判断"复制完整不完整"
# 的唯一依据）。
DUPLICATE_SCOPE_NOTE = "标签和文件夹跟着复制了；标识符和附件没有"


class WorkNotInTrash(Conflict):
    """彻底删除前必须先移入回收站——防止跳过回收站这层安全网直接硬删。"""

    code = "work_not_in_trash"


@dataclass(frozen=True)
class BatchOutcome:
    work_id: int
    status: str  # "done" | "failed"
    reason: str | None = None


@dataclass(frozen=True)
class BatchResult:
    job: JobDTO
    outcomes: tuple[BatchOutcome, ...]


def _run_batch(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    kind: str,
    work_ids: Sequence[int],
    apply_one: Callable[[int], None],
) -> BatchResult:
    total = len(work_ids)
    job = create_job(
        db, account_id=account_id, kind=kind, library_id=library_id,
        counts={"total": total, "done": 0, "failed": 0},
    )
    job = transition(db, job.id, "running", allowed=_PARENT_TRANSITIONS)

    outcomes: list[BatchOutcome] = []
    done = 0
    failed = 0
    for work_id in work_ids:
        try:
            apply_one(work_id)
        except (AppError, ValueError) as exc:
            failed += 1
            child = create_job(
                db, account_id=account_id, kind=JOB_KIND_ITEM, library_id=library_id, parent_job_id=job.id
            )
            transition(db, child.id, "failed", reason=str(exc), allowed=_CHILD_TRANSITIONS)
            outcomes.append(BatchOutcome(work_id=work_id, status="failed", reason=str(exc)))
        else:
            done += 1
            outcomes.append(BatchOutcome(work_id=work_id, status="done"))
        update_counts(db, job.id, {"total": total, "done": done, "failed": failed})

    final_status = "failed" if failed else "succeeded"
    job = transition(db, job.id, final_status, allowed=_PARENT_TRANSITIONS)
    return BatchResult(job=job, outcomes=tuple(outcomes))


def _check_work_scope(
    db: Session, *, library_id: int, work_id: int, include_deleted: bool = False
) -> WorkDTO:
    work = get_work(db, work_id, include_deleted=include_deleted)
    if work.library_id != library_id:
        raise ValueError(f"work_id 不属于这个库：{work_id}")
    return work


# ── 标签 ─────────────────────────────────────────────────────────────────


def bulk_add_tag(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int], tag_id: int
) -> BatchResult:
    tag = get_tag(db, tag_id)
    if tag.library_id != library_id:
        raise ValueError(f"tag_id 不属于这个库：{tag_id}")
    # ★ 停用的标签打不上。**拦在批量开跑之前**（和上面那条库边界检查一起）：
    # 让它在 `apply_one` 里逐条抛的话，会留下一条"10 篇全失败"的 job，而页面
    # 只会说"10 篇失败"、不说为什么。
    if not tag.enabled:
        raise TagDisabled(TAG_DISABLED_HINT.format(name=tag.name))

    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id)
        add_tag_to_work(db, library_id=library_id, work_id=work_id, tag_id=tag_id)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_ADD_TAG,
        work_ids=work_ids, apply_one=apply_one,
    )


def bulk_remove_ai_tags(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int]
) -> BatchResult:
    """把选中这些文献上**AI 贴的**标签全摘掉（标签本身留在标签池里）。

    **没有 `tag_id`**——这是"按来源"而不是"按某个标签"的批量操作，也正是
    `WorkTag.origin` 那一列的直接用处：在它之前，"把 AI 加的全撤掉"这句话在
    这个系统里根本表达不出来，只能一个 pill 一个 pill 点 ×。

    一篇文献上没有任何 AI 标签不算失败：目标状态（"没有 AI 贴的标签"）已经
    达成，而混合选区里这是常态——和 `bulk_remove_tag` 同一个判断。
    """

    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id)
        remove_ai_tags_from_work(db, work_id=work_id)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_REMOVE_AI_TAGS,
        work_ids=work_ids, apply_one=apply_one,
    )


def bulk_remove_tag(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int], tag_id: int
) -> BatchResult:
    tag = get_tag(db, tag_id)
    if tag.library_id != library_id:
        raise ValueError(f"tag_id 不属于这个库：{tag_id}")

    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id)
        try:
            remove_tag_from_work(db, work_id=work_id, tag_id=tag_id)
        except WorkTagNotFound:
            # 这个文献本来就没打这个标签——目标状态（"没有这个标签"）已经
            # 达成，不该算批量失败。混合选区里这种情况是常态（三态勾选框
            # 的"部分"态，批量去标签本就是冲着"把剩下有的也去掉"去的），
            # 不是真的出了错。和 remove_from_folder 同一个判断。
            pass

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_REMOVE_TAG,
        work_ids=work_ids, apply_one=apply_one,
    )


def create_tag_and_apply(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int], name: str
) -> tuple[TagDTO, BatchResult]:
    """"顺手新建标签再打上"：先用 caps.slug.normalize 收敛掉全角/半角、
    首尾空白这类琴面差异（避免用户敲错一个空格就建出两个看起来一样的
    标签），再交给 domain.tags.create_tag——它自己的同名幂等判断是大小写
    敏感的精确匹配，这条收敛只做在它之前，不改它本身的语义。
    """
    normalized = normalize(name)
    tag = create_tag(db, library_id=library_id, name=normalized)
    result = bulk_add_tag(db, account_id=account_id, library_id=library_id, work_ids=work_ids, tag_id=tag.id)
    return tag, result


# ── 文件夹 ───────────────────────────────────────────────────────────────


def bulk_add_to_folder(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int], folder_id: int
) -> BatchResult:
    folder = get_folder(db, folder_id)
    if folder.library_id != library_id:
        raise ValueError(f"folder_id 不属于这个库：{folder_id}")

    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id)
        add_work_to_folder(db, library_id=library_id, work_id=work_id, folder_id=folder_id)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_ADD_FOLDER,
        work_ids=work_ids, apply_one=apply_one,
    )


def bulk_remove_from_folder(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int], folder_id: int
) -> BatchResult:
    folder = get_folder(db, folder_id)
    if folder.library_id != library_id:
        raise ValueError(f"folder_id 不属于这个库：{folder_id}")

    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id)
        try:
            remove_work_from_folder(db, work_id=work_id, folder_id=folder_id)
        except WorkFolderNotFound:
            pass  # 本来就不在这个文件夹里，目标状态已达成，同 bulk_remove_tag

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_REMOVE_FOLDER,
        work_ids=work_ids, apply_one=apply_one,
    )


# ── 回收站 ───────────────────────────────────────────────────────────────


def bulk_soft_delete(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int]
) -> BatchResult:
    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id, include_deleted=True)
        soft_delete_work(db, work_id)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_SOFT_DELETE,
        work_ids=work_ids, apply_one=apply_one,
    )


def bulk_restore(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int]
) -> BatchResult:
    def apply_one(work_id: int) -> None:
        _check_work_scope(db, library_id=library_id, work_id=work_id, include_deleted=True)
        restore_work(db, work_id)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_RESTORE,
        work_ids=work_ids, apply_one=apply_one,
    )


def _purge_cascade(db: Session, *, library_id: int, work_id: int, blob_store) -> None:
    """跨 5 个 domain 的级联顺序。domain.works.purge_work 自己的文档写明
    "不级联 tags/folders/notes/attachments……跨 domain 的级联顺序由
    features/organizing 编排，它会依次调各个 domain 自己的 purge 函数"——
    这里就是那段编排。顺序本身不敏感（互不依赖），但必须在最后才删
    works 行本身，否则前面几步会失去 work_id 还指向一篇真实文献这个
    前提（虽然这几个 domain 其实都不检查 work_id 是否存在，但语义上
    "先清关联、再删本体"更安全）。
    """
    # `include_disabled=True`：这是在**清关联**，漏掉停用的那几条就会留下
    # 指向一篇已经不存在的文献的 work_tags 行。
    for tag in list_tags_for_work(db, work_id, include_disabled=True):
        remove_tag_from_work(db, work_id=work_id, tag_id=tag.id)
    for folder in list_folders_for_work(db, work_id):
        remove_work_from_folder(db, work_id=work_id, folder_id=folder.id)
    set_note(db, library_id=library_id, work_id=work_id, content=None)
    for attachment in list_attachments_for_work(db, work_id):
        orphaned = delete_attachment(db, attachment.id)
        if orphaned:
            blob_store.delete(attachment.digest)
    purge_work(db, work_id)


def purge_works(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int], blob_store
) -> BatchResult:
    """彻底删除。只对已经在回收站里的文献生效——`WorkNotInTrash` 就是这道
    安全网：不能跳过"先移入回收站"这一步直接硬删，误操作至少还有一次
    回收站里的缓冲。
    """

    def apply_one(work_id: int) -> None:
        work = _check_work_scope(db, library_id=library_id, work_id=work_id, include_deleted=True)
        if work.deleted_at is None:
            raise WorkNotInTrash(f"文献 {work_id} 还没有移入回收站，不能彻底删除")
        _purge_cascade(db, library_id=library_id, work_id=work_id, blob_store=blob_store)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_PURGE,
        work_ids=work_ids, apply_one=apply_one,
    )


# ── 复制一份 ─────────────────────────────────────────────────────────────


def duplicate_one_work(db: Session, *, library_id: int, work_id: int) -> WorkDTO:
    """复制一篇文献，连它的标签和文件夹一起。

    **横向组合在这一层，不在 domain 里**：`domain.works.duplicate_work` 只复制
    `works` 表上的标量字段——它不认识标签/文件夹那两张别人的表，也刻意不复制
    标识符（同一个库里一个 DOI 只能属于一条记录，见它自己的 docstring）。
    "要不要连标签和文件夹一起复制"是编排决定，而 features 这一层的职责就是
    编排多个 domain。

    **刻意裁剪：不复制附件，也不复制笔记。** 复制附件要新建 blob（同一份字节
    落两份）、要决定主附件归谁，是一个独立决策。范围写在 `DUPLICATE_SCOPE_NOTE`
    里，两个入口的提示文案都读它。

    标签/文件夹**先读后建**：`duplicate_work` 之后再读的话读到的是副本自己
    （那时它还没有任何标签），顺序反了就等于什么都不复制。
    """
    _check_work_scope(db, library_id=library_id, work_id=work_id)
    # `include_disabled=True`：这是在**搬关联**。漏掉停用的那几条就是静默丢
    # 数据——而停用的全部意义就是"关联都还在，启用就回来"。
    tags = list_tags_for_work(db, work_id, include_disabled=True)
    # 连 origin 一起复制（同 dedupe_review._migrate_tags 的理由）：副本上那几个
    # AI 贴的标签还是 AI 贴的，不会因为复制一下就变成人工的。
    tag_origins = {link.tag_id: link.origin for link in list_work_tags(db, work_id)}
    folders = list_folders_for_work(db, work_id)
    copy = duplicate_work(db, work_id)
    for tag in tags:
        add_tag_to_work(
            db,
            library_id=library_id,
            work_id=copy.id,
            tag_id=tag.id,
            origin=tag_origins.get(tag.id, "manual"),
            # 搬一条已有的关联，不是新声明——停用的也要跟过来，否则静默丢数据
            allow_disabled=True,
        )
    for folder in folders:
        add_work_to_folder(db, library_id=library_id, work_id=copy.id, folder_id=folder.id)
    return copy


def bulk_duplicate(
    db: Session, *, account_id: int, library_id: int, work_ids: Sequence[int]
) -> BatchResult:
    """批量复制。瞬时批量（父 job 一行 + counts，只有失败项落子行）。

    单项失败**不回滚已经建好的副本**：那几份确实复制出来了，删掉它们比留着更
    难解释（用户会以为"一份都没复制"）。失败的那几篇走子 job 行，提示里单独计数。
    """
    def apply_one(work_id: int) -> None:
        duplicate_one_work(db, library_id=library_id, work_id=work_id)

    return _run_batch(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_DUPLICATE,
        work_ids=work_ids, apply_one=apply_one,
    )
