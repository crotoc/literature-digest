"""features/uploading 的业务逻辑：接收上传的字节，校验（`caps/fileprobe`）
+ 内容寻址存储（`caps/blobstore`）+ 挂到一篇文献名下（`domain/attachments`），
外加重名策略（ask/overwrite/rename）的编排和"整目录批量上传"的瞬时批量 job
追踪（`domain/jobs`）。

组合 `caps/{fileprobe,blobstore,template}` + `domain/{attachments,jobs,
settings}`。本模块不开表。

**依赖 `domain/works`，尽管计划表里只写了 `domain/{attachments,jobs}`**：
`domain/attachments/README.md` 的刻意裁剪范围里明确写着"验证 work_id 对应
的文献确实存在——调用方职责（本模块不 import domain.works）"，本模块就是
那个调用方，所以这里补上这一步（防御性的边界校验，不是访问控制，访问控制
仍然是调用方 `app/pages` 在路由层做的事，和 `features/exporting`/
`features/metadata_lookup` 同一个套路）。重命名模板还需要用到文献的
标题/年份/第一作者，这也要求本模块认识 `domain.works.WorkDTO`。
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import BinaryIO

from caps.bibformats import NAMING_KEYS, Person, Record, naming_values
from caps.fileprobe import FileProbeError, check_upload
from caps.template import (
    ON_MISSING_EMPTY,
    render_bracket,
    tidy_separators,
    validate_bracket_template,
)
from domain.attachments import (
    DEFAULT_ROLE,
    AttachmentDTO,
    create_attachment,
    delete_attachment,
    get_attachment,
    list_attachments_for_library,
    list_attachments_for_work,
    rename_attachment,
)
from domain.jobs import JobDTO, create_job, list_jobs, transition, update_counts
from domain.libraries import list_libraries_for_account
from domain.naming import active_naming_template, create_naming_template, list_naming_templates
from domain.naming import update_naming_template as _update_naming_template
from domain.works import WorkDTO, WorkNotFound, get_work
from infra.db import bind_library
from infra.errors import AppError, Conflict, ValidationFailed
from infra.worker_wake import wake_worker

ON_CONFLICT_POLICIES = frozenset({"ask", "overwrite", "rename"})
DEFAULT_ON_CONFLICT = "rename"
DEFAULT_MAX_BYTES = 50 * 1024 * 1024

#: 一条示例记录，只用来给设置页渲染"这个模板长出来大概是什么样"。
#: 刻意是**假数据**：真数据要先挑一篇文献，而用户填模板的时候手上没有文献。
_PREVIEW_RECORD = Record(
    item_type="journal_article",
    title="Trained immunity in lung macrophages",
    authors=(Person(family="Chen"), Person(family="Wang"), Person(family="Zhao")),
    year=2026,
    container_title="Nat Methods",
    container_title_full="Nature Methods",
    volume="23",
    issue="4",
    pages="511-520",
    publisher="Springer Nature",
)

JOB_KIND = "upload_batch"
JOB_KIND_ITEM = "upload_batch_item"
# 瞬时批量：父 job 一行 + counts_json，只有失败项才建子行——和"打标签/
# 删除/加移文件夹"同一类，不是"导入"那一类。理由见本模块 README：批量
# 上传里每一项的成功结果没有值得单独留痕的业务含义（不像导入要区分
# created/merged/flagged_duplicate），只有失败原因值得单独记一行。
_PARENT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
_CHILD_TRANSITIONS = {"queued": {"failed"}}

#: 「按现在生效的模板，把已有附件的名字重整一遍」。
#: 这是**长活**（一个账号可能有上万个附件），所以交给 worker，不在请求里跑。
JOB_KIND_RENAME = "uploading_rename_to_template"
#: ★ worker 从 contract 里 import 这张表，**不在 app/worker/registry.py 里手抄**
#: （抄第二份必然漂，见那个文件的 Handler.transitions 说明）。
RENAME_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}


class UploadRejected(ValidationFailed):
    """`caps.fileprobe.check_upload` 校验未通过（太大/类型不允许/损坏）时
    统一包装——调用方不需要分别认识 `FileTooLarge`/`UnsupportedMediaType`/
    `CorruptFile` 三种类型。"""

    code = "upload_rejected"


class FilenameConflict(Conflict):
    """`on_conflict="ask"` 时，撞到已有同名附件——本模块不替用户决定覆盖
    还是重命名，回 UI 问人。"""

    code = "filename_conflict"


@dataclass(frozen=True)
class UploadInput:
    filename: str
    content: bytes | BinaryIO
    rel_path: str | None = None
    role: str = DEFAULT_ROLE


@dataclass(frozen=True)
class UploadOutcome:
    filename: str
    status: str  # "created" | "failed"
    attachment_id: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class BatchUploadResult:
    job: JobDTO
    outcomes: tuple[UploadOutcome, ...]


def _check_work_scope(db, *, library_id: int, work_id: int) -> WorkDTO:
    work = get_work(db, work_id)
    if work.library_id != library_id:
        raise ValueError(f"work_id 不属于这个库：{work_id}")
    return work


def _naming_record(work: WorkDTO) -> Record:
    """把一篇文献摊成 `caps/bibformats.Record`，**只填命名用得到的那些字段**。

    标识符（doi/pmid）**不填**：它们活在另一张表上，填它们就是每上传一个文件
    多一次查询；而词表里现在也没有这两个占位（想加的话两件事要一起做，见
    本模块 README 的「刻意裁剪」）。Record 其余字段留默认 None，`naming_values`
    会把它们当缺值。
    """
    return Record(
        item_type=work.item_type,
        title=work.title,
        authors=work.authors,
        year=work.year,
        container_title=work.container_title,
        container_title_full=work.container_title_full,
        volume=work.volume,
        issue=work.issue,
        pages=work.pages,
        publisher=work.publisher,
    )


#: 文件名占位 = 文献字段 + 附件自己的原名（给补充材料用）
FILENAME_KEY = "filename"
TEMPLATE_KEYS = (*NAMING_KEYS, FILENAME_KEY)
#: 文件名主体的字节上限（文件系统一般 255，给后缀和撞名编号留余量）
MAX_STEM_BYTES = 200
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


@dataclass(frozen=True)
class NamingPatterns:
    """一条命名模板的两半：正文 PDF 和其他附件。`other` 空 = 其他附件保留原名。"""

    main: str
    other: str = ""


def _as_patterns(naming_template) -> NamingPatterns | None:
    """旧调用和排队中的旧任务给的是一个字符串：正文和其他附件同一条。"""
    if naming_template is None or isinstance(naming_template, NamingPatterns):
        return naming_template
    if isinstance(naming_template, str):
        return NamingPatterns(naming_template, naming_template)
    return NamingPatterns(naming_template["main"], naming_template.get("other", ""))


def _safe_value(value):
    """字段值里的 `/`、`:` 等换掉：它们不能进文件名，`/` 还会被当成文件夹分隔。"""
    if isinstance(value, str):
        return _UNSAFE.sub(" ", value).strip()
    if isinstance(value, list | tuple):
        return [_safe_value(v) for v in value]
    return value


def _fit(stem: str, limit: int = MAX_STEM_BYTES) -> str:
    """超长的在单词边界截断。"""
    if len(stem.encode("utf-8")) <= limit:
        return stem
    cut = stem.encode("utf-8")[:limit].decode("utf-8", "ignore")
    head, space, _tail = cut.rpartition(" ")
    return (head if space and len(head) > len(cut) // 2 else cut).rstrip(" -_.,")


def render_path(pattern: str, record: Record, original_filename: str) -> str:
    """模板渲染出的相对路径（不含后缀）。`/` 分出的前面几段是文件夹；取不到值的文件夹段记成 `_`。
    整个文件名部分渲染为空时返回空串。"""
    values = {key: _safe_value(value) for key, value in naming_values(record).items()}
    values[FILENAME_KEY] = _safe_value(os.path.splitext(original_filename)[0])
    # 原名一字不改：`[filename]` / `[Filename]` 都按混写处理（不套大小写规则）
    pattern = re.sub(r"\[(?:filename|Filename)(:\d+)?\]", r"[fileName\1]", pattern)
    segments = []
    for part in pattern.split("/"):
        text = tidy_separators(render_bracket(part, values, on_missing=ON_MISSING_EMPTY))
        segments.append(_fit(text.strip(" .")))
    if not segments[-1]:
        return ""
    return "/".join([s or "_" for s in segments[:-1]] + [segments[-1]])


def _main_id(attachments) -> int | None:
    """哪个附件算正文：标了 main 的；没标过就是最早的那个 PDF（手动上传的默认不标）。"""
    for attachment in attachments:
        if attachment.role == "main":
            return attachment.id
    pdfs = [a for a in attachments if a.original_filename.lower().endswith(".pdf")]
    return min(a.id for a in pdfs) if pdfs else None


def _resolve_filename(*, work: WorkDTO, original_filename: str, naming_template, is_main: bool) -> str:
    """按模板算出最终文件名（模板里的文件夹部分不进文件名）。后缀始终跟着原始文件名。

    **整条渲染结果为空时退回用原始文件名**：模板里的占位全都取不到值（刚导
    进来、还没补元数据的文献常常如此），不这么做的话这个附件会叫 `.pdf`
    ——一个看不见名字、下载下来也认不出是什么的文件。
    """
    patterns = _as_patterns(naming_template)
    pattern = None if patterns is None else (patterns.main if is_main else patterns.other)
    if not pattern:
        return original_filename
    ext = os.path.splitext(original_filename)[1]
    stem = render_path(pattern, _naming_record(work), original_filename).rsplit("/", 1)[-1]
    return f"{stem}{ext}" if stem else original_filename


def attachment_folder(work: WorkDTO, attachment: AttachmentDTO, siblings, naming_template) -> str:
    """网盘上放这个附件的文件夹：命名模板里最后一个 `/` 之前的部分。没配模板就不分层。"""
    patterns = _as_patterns(naming_template)
    if patterns is None:
        return ""
    is_main = attachment.id == _main_id(siblings)
    pattern = (patterns.main if is_main else patterns.other) or patterns.main
    path = render_path(pattern, _naming_record(work), attachment.original_filename)
    return path.rpartition("/")[0]


def _dedupe_filename(filename: str, existing_names: set[str]) -> str:
    if filename not in existing_names:
        return filename
    stem, ext = os.path.splitext(filename)
    n = 1
    while True:
        candidate = f"{stem} ({n}){ext}"
        if candidate not in existing_names:
            return candidate
        n += 1


def _reset(content: bytes | BinaryIO) -> None:
    """`caps.fileprobe.check_upload` 要求可 seek 的流（它要回头看 PDF 结构）
    并且读完后不保证把流复位；`caps.blobstore.BlobStore.put` 不要求可 seek，
    但如果给的是同一个流对象，必须先手动复位到开头，否则算出来的摘要只是
    "探查之后剩下的那一段"，不是完整文件——两个 cap 的 README 都各自提到了
    这条差异，这里是两者相遇的地方，必须手动接上。"""
    if hasattr(content, "seek"):
        content.seek(0)


# ── 命名模板（多条、一条生效）────────────────────────────────────────────
#
# 2026-10-23 之前这是 `domain/settings` 里的**一个值**（`uploading` /
# `attachment_filename_template`）。用户 2026-10-22 要求四张单值卡片都改成
# "添加多条，然后启用一条"，所以搬到了 `domain/naming` 的一张表上
# （迁移 `6a1f0b7c4e52`）。
#
# 本模块在那张表外面只加两件事：**校验 pattern**（合法占位有哪些取决于上传时
# 能填出什么，那是这里的业务知识），以及**"加第一条就直接生效"**这个产品决定。


def validate_naming_pattern(pattern: str) -> str:
    """去掉首尾空白并校验占位名，返回干净的 pattern。

    在**保存那一刻**就拒绝写错的字段名，而不是等到几天后上传附件时才发现名字
    不对（`caps/template.validate_bracket_template` 的 docstring 里写的就是
    这条）。

    Raises:
        ValueError: 空的。
        caps.template.UnknownPlaceholder: 有不认识的占位。
    """
    text = pattern.strip()
    if not text:
        raise ValueError("命名模板不能为空")
    validate_bracket_template(text, allowed_keys=TEMPLATE_KEYS)
    if any(part.strip() in ("", ".", "..") for part in text.split("/")):
        raise ValueError("模板里的 / 用来分文件夹：不能放在开头或结尾，也不能连用")
    return text


def preview_naming(pattern: str, *, original_filename: str = "paper.pdf") -> str:
    """拿一条**假**记录渲染一遍，给设置页显示"长出来大概是什么样"。

    用假数据是因为用户填模板的时候手上没有文献；而且一条固定的示例让几条模板
    的效果可以横着比。pattern 不合法时照实抛，调用方决定怎么说。
    """
    rendered = render_path(validate_naming_pattern(pattern), _PREVIEW_RECORD, original_filename)
    ext = os.path.splitext(original_filename)[1]
    return f"{rendered}{ext}" if rendered else "（这个模板在示例上渲染出来是空的）"


def resolve_naming_template(db, *, account_id: int) -> NamingPatterns | None:
    """上传时该用哪套模板。`None` = 保留用户上传时的原始文件名。

    签名和 2026-10-23 之前**一模一样**，所以
    `app/pages/library/routes_attachments.py` 那两个调用点一个字都没改——
    "命名模板存在哪"换了，"上传时按哪条 pattern 改名"这个问题没换。
    """
    active = active_naming_template(db, account_id=account_id)
    return NamingPatterns(active.pattern, active.other_pattern) if active else None


def add_naming_template(db, *, account_id: int, name: str, pattern: str, other_pattern: str = ""):
    """加一条。**账号的第一条直接生效。**

    不这么做的话，用户加完第一条模板之后上传附件仍然保留原始文件名，而他压根
    不知道还差一步"设为生效"（页面上那条模板看着就是配好了的）。
    和 `features/fulltext.add_proxy` 同一条。
    """
    clean = validate_naming_pattern(pattern)
    other = validate_naming_pattern(other_pattern) if other_pattern.strip() else ""
    first = not list_naming_templates(db, account_id=account_id)
    return create_naming_template(
        db, account_id=account_id, name=name, pattern=clean, other_pattern=other, is_active=first
    )


def edit_naming_template(db, *, template_id: int, name: str, pattern: str, other_pattern: str = ""):
    """改名字 + 改 pattern。`is_active` 不在这里（它有自己的按钮，§39.G2）。"""
    return _update_naming_template(
        db, template_id, name=name, pattern=validate_naming_pattern(pattern),
        other_pattern=validate_naming_pattern(other_pattern) if other_pattern.strip() else ""
    )


def upload_file(
    db,
    *,
    library_id: int,
    work_id: int,
    filename: str,
    content: bytes | BinaryIO,
    blob_store,
    role: str = DEFAULT_ROLE,
    rel_path: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allowed_media_types: frozenset[str] | set[str] | None = None,
    on_conflict: str = DEFAULT_ON_CONFLICT,
    naming_template: str | None = None,
    skip_same_content: bool = False,
) -> AttachmentDTO:
    """上传一个文件，挂到 `work_id` 名下。

    `naming_template` 不给时保留原始文件名；给了就用 `caps/template` 的
    方括号语法重命名（后缀保留原始文件名的后缀）。渲染结果（或原始文件名）
    如果和这篇文献已有的某个附件撞名，按 `on_conflict` 处理：

    - `"ask"`：抛 `FilenameConflict`，本模块不替用户决定，回 UI 问人。
    - `"overwrite"`：新文件存好之后再删旧的那条附件记录（顺序很重要，
      见下方实现里的注释），旧 blob 变孤儿才真的删字节。
    - `"rename"`（默认）：追加 `" (1)"`/`" (2)"`... 直到不撞名。

    `skip_same_content`：这篇文献已经有内容一样的附件就直接返回那一条，不再建（重复导入用）。
    """
    if on_conflict not in ON_CONFLICT_POLICIES:
        raise ValueError(f"on_conflict 必须是 {sorted(ON_CONFLICT_POLICIES)} 之一，收到 {on_conflict!r}")

    work = _check_work_scope(db, library_id=library_id, work_id=work_id)

    try:
        probe = check_upload(content, max_bytes=max_bytes, allowed_media_types=allowed_media_types)
    except FileProbeError as exc:
        raise UploadRejected(str(exc)) from exc
    _reset(content)

    existing = list_attachments_for_work(db, work_id)
    is_main = role == "main" or (_main_id(existing) is None and filename.lower().endswith(".pdf"))
    final_filename = _resolve_filename(
        work=work, original_filename=filename, naming_template=naming_template, is_main=is_main)
    existing_names = {a.filename for a in existing}
    conflicting = next((a for a in existing if a.filename == final_filename), None)
    if conflicting is not None:
        if on_conflict == "ask":
            raise FilenameConflict(f"附件 {final_filename!r} 已存在")
        if on_conflict == "rename":
            final_filename = _dedupe_filename(final_filename, existing_names)
            conflicting = None

    put_result = blob_store.put(content)
    if skip_same_content and (same := next((a for a in existing if a.digest == put_result.digest), None)):
        return same
    attachment = create_attachment(
        db,
        library_id=library_id,
        work_id=work_id,
        filename=final_filename,
        #: ★ `final_filename` 已经是模板渲染过的结果了。用户上传时那个名字只在
        #: 这一刻还握在手里，不在这里存下来就永久丢了——而丢了就再也按新模板
        #: 重整不回去（重整必须从原名重算，理由见迁移 a7d4e1b93c08）。
        original_filename=filename,
        digest=put_result.digest,
        size=put_result.blob.size,
        role=role,
        rel_path=rel_path,
        content_type=probe.media_type,
    )

    if conflicting is not None:  # on_conflict == "overwrite"：新行已经落地，这才轮到删旧行
        orphaned = delete_attachment(db, conflicting.id)
        if orphaned:
            blob_store.delete(conflicting.digest)

    return attachment


def upload_batch(
    db,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    files: Sequence[UploadInput],
    blob_store,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allowed_media_types: frozenset[str] | set[str] | None = None,
    on_conflict: str = DEFAULT_ON_CONFLICT,
    naming_template: str | None = None,
) -> BatchUploadResult:
    """整目录/多文件批量上传。每个文件独立成败（一个坏文件不影响其它文件
    继续处理），用一个父 job 追踪整体进度，只有失败的文件才建子 job——
    详见本模块 README 对"瞬时批量 vs 长流程批量"这条规则的取舍说明。
    """
    _check_work_scope(db, library_id=library_id, work_id=work_id)

    total = len(files)
    job = create_job(
        db, account_id=account_id, kind=JOB_KIND, library_id=library_id,
        counts={"total": total, "created": 0, "failed": 0},
    )
    job = transition(db, job.id, "running", allowed=_PARENT_TRANSITIONS)

    outcomes: list[UploadOutcome] = []
    created = 0
    failed = 0
    for item in files:
        try:
            attachment = upload_file(
                db,
                library_id=library_id,
                work_id=work_id,
                filename=item.filename,
                content=item.content,
                blob_store=blob_store,
                role=item.role,
                rel_path=item.rel_path,
                max_bytes=max_bytes,
                allowed_media_types=allowed_media_types,
                on_conflict=on_conflict,
                naming_template=naming_template,
            )
        except (UploadRejected, FilenameConflict) as exc:
            failed += 1
            child = create_job(
                db, account_id=account_id, kind=JOB_KIND_ITEM, library_id=library_id, parent_job_id=job.id
            )
            transition(db, child.id, "failed", reason=str(exc), allowed=_CHILD_TRANSITIONS)
            outcomes.append(UploadOutcome(filename=item.filename, status="failed", reason=str(exc)))
        else:
            created += 1
            outcomes.append(
                UploadOutcome(filename=item.filename, status="created", attachment_id=attachment.id)
            )
        update_counts(db, job.id, {"total": total, "created": created, "failed": failed})

    final_status = "failed" if failed else "succeeded"
    job = transition(db, job.id, final_status, allowed=_PARENT_TRANSITIONS)
    return BatchUploadResult(job=job, outcomes=tuple(outcomes))


# ── 按模板重整已有附件的名字 ─────────────────────────────────────────────
#
# 用户 2026-10-27：「我们需要在模板那个地方加一个更新的按钮，如果我选择了新模板，
# 要对所有已经存在的文件进行改名。背景里面做，局部刷新，显示成功时间。」


def _rename_targets_for_work(
    attachments: Sequence[AttachmentDTO], *, work: WorkDTO, naming_template: str | None
) -> dict[int, str]:
    """这一篇里每个附件**应该**叫什么，撞名的已经加过 `(2)`。

    ★ 整篇一起算，不是一个个算。一个个算的话，撞名要和"还没轮到、名字还是旧的"
    那些附件比，于是结果取决于处理顺序——同一批跑两次可能得到两套名字。整篇
    一起算之后，最终那组名字只由模板和这篇文献的元数据决定。

    `naming_template is None`（用户把生效那条清掉了）时每个附件退回自己的原名
    ——**这就是撤销**：重整只动文字，原名一直在 `original_filename` 里存着。
    """
    used: set[str] = set()
    targets: dict[int, str] = {}
    main_id = _main_id(attachments)
    for attachment in attachments:
        wanted = _resolve_filename(
            work=work,
            original_filename=attachment.original_filename,
            naming_template=naming_template,
            is_main=attachment.id == main_id,
        )
        final = _dedupe_filename(wanted, used)
        used.add(final)
        targets[attachment.id] = final
    return targets


def rename_attachment_to_template(
    db, attachment_id: int | None, *, account_id: int
) -> AttachmentDTO | None:
    """把**一个已经存在的**附件改成当前生效模板算出来的名字。没配模板就原样不动。

    ★ `attachment_id` 收 `None` 并原样返回 `None`：调用方手里都是"这次可能
    没挂上附件"的结果（`FulltextOutcome.attachment_id`、`record_upload` 的返回
    值）。让每个调用方自己先写一遍 `if ... is not None`，就是把同一个判断分成
    三份；而三份里漏掉一份的症状是**那条路静悄悄不改名**，没有任何一步会报错。

    ★ 这是个**后置**入口：附件先由别人（`features/fulltext` 取全文落盘、
    或者将来任何一条新的入库路径）按它自己的默认名建好，再由 **app 层**调这里
    改名。为什么这么分：

      - 那些模块**不该认识命名模板**。让 `features/fulltext` 去读它，就得跨
        feature import（lint 规则 4 禁止），而跨 feature 的组合本来就是 app
        的职责（§25.4）。2026-10-27 一度为此开过一个 lint 例外，当天撤了
        ——后置这条路根本不需要例外。
      - 「这个附件该叫什么名字」仍然只有一个住处：本模块的 `_resolve_filename`。
        它和上传那条路、和批量重整那条路用的是同一份实现。

    ★ 从 `original_filename` 重算，不是从当前名字——和批量重整同一条规矩
    （理由见迁移 a7d4e1b93c08）。所以反复调它是安全的。

    撞名的处理**和上传时一模一样**（`_dedupe_filename`，对比同一篇里其它附件
    **当前**的名字）：两条路的编号方式必须一致，不然同一个库里会出现两套命名
    习惯。
    """
    if attachment_id is None:
        return None
    naming_template = resolve_naming_template(db, account_id=account_id)
    if naming_template is None:
        #: 没配模板 = 保留原始文件名，而它现在就叫原始文件名——什么都不用做。
        #: 这里**不**顺手把它改回 `original_filename`：那是「批量重整」那个按钮
        #: 的职责，一个"落盘后改名"的钩子不该顺带撤销用户之前做过的重整。
        return get_attachment(db, attachment_id)

    attachment = get_attachment(db, attachment_id)
    wanted = _resolve_filename(
        work=get_work(db, attachment.work_id),
        original_filename=attachment.original_filename,
        naming_template=naming_template,
        is_main=attachment.id == _main_id(list_attachments_for_work(db, attachment.work_id)),
    )
    siblings = {
        other.filename
        for other in list_attachments_for_work(db, attachment.work_id)
        if other.id != attachment_id
    }
    final = _dedupe_filename(wanted, siblings)
    if final == attachment.filename:
        return attachment
    return rename_attachment(db, attachment_id, filename=final)


def _payload_of(patterns: NamingPatterns | None) -> dict | None:
    return None if patterns is None else {"main": patterns.main, "other": patterns.other}


def enqueue_rename_to_template(db, *, account_id: int) -> JobDTO:
    """把一次"全账号重整"排进队列，立刻返回那条 `queued` 的 job。

    ★ **生效的模板在这里就解析好、写进 payload**，不等 worker 跑的时候再读。
    用户点下按钮那一刻看到的是哪条模板，跑的就该是哪条；跑的时候再读的话，
    他在排队期间换了一条，结果就是一条他没点过的模板被套到了全部附件上。
    （和 `features/ai_enrichment.enqueue_bulk_review` 把 connection_id 写进
    payload 同一条理由：worker 要能原样重建这次调用。）

    `None` 是**合法**的 payload 值，不是"没填"：它的意思是「一条模板都没生效」，
    跑出来是把所有附件恢复成上传时的原名。这是撤销路径，不是错误，所以这里
    不拦。
    """
    job = create_job(
        db,
        account_id=account_id,
        kind=JOB_KIND_RENAME,
        counts={"total": 0, "renamed": 0, "unchanged": 0, "failed": 0},
        payload={"naming_template": _payload_of(resolve_naming_template(db, account_id=account_id))},
    )
    db.commit()
    wake_worker()
    return job


def run_rename_job(db, job: JobDTO) -> JobDTO:
    """worker 的 handler：把这个账号所有库里的附件按 payload 里那条模板重整一遍。

    进来时 `job` 已经是 `running`（`claim_next_job` 抢的时候就改了）。

    ★ **它自己把 job 收到终态**，和 `run_bulk_review_job` 一样：有失败项时是
    `failed`，而 worker 的兜底只会写 `succeeded`——交给兜底的话，"有 3 个没改成"
    这件事在界面上会显示成一次完全成功。

    counts 四个键**永远都在**（`total/renamed/unchanged/failed`），不随结果变
    形状：界面读固定形状比读"有时候有这个键"的 dict 省心。
    """
    naming_template = job.payload.get("naming_template")
    total = renamed = unchanged = failed = 0

    #: ★ 只动**我自己的**库。别人分享给我的库是别人的，我的命名模板不该越过去
    #: 改他的文件名（用户 2026-10-27）。从那边拿东西**导进我的库**时会按我的
    #: 模板改名，那条路在 `app/pages/library/routes_import.py` 上。
    for library in list_libraries_for_account(db, job.account_id, role="owner"):
        bind_library(db, library.id)                # 分库时每个文库是单独的库
        attachments = list_attachments_for_library(db, library_id=library.id)
        #: 清单按 work_id 聚簇（`list_attachments_for_library` 的排序保证），
        #: 所以攒一篇、算一篇、扔一篇，不用把整库的名字全握在手里。
        by_work: dict[int, list[AttachmentDTO]] = {}
        for attachment in attachments:
            by_work.setdefault(attachment.work_id, []).append(attachment)

        for work_id, group in by_work.items():
            total += len(group)
            try:
                work = get_work(db, work_id, include_deleted=True)     # 回收站里的也照常改
            except WorkNotFound:
                #: 附件指着一篇不存在的文献。算失败而不是跳过：它意味着库里有
                #: 一条悬空的附件记录，而那是个该被看见的问题。
                failed += len(group)
                continue
            targets = _rename_targets_for_work(
                group, work=work, naming_template=naming_template
            )
            renamed_before = renamed
            for attachment in group:
                target = targets[attachment.id]
                if target == attachment.filename:
                    unchanged += 1
                    continue
                try:
                    rename_attachment(db, attachment.id, filename=target)
                except (ValueError, AppError):  # AppError：跑到一半附件被删了
                    failed += 1
                else:
                    renamed += 1
            if renamed != renamed_before:
                #: §12.2：一篇一放锁。整个账号攒成一个事务的话，附件多时 web 那边
                #: 全程写不进去。名字每次都从原始文件名重算，中途断了重跑即可。
                db.commit()

        db.commit()                                 # 换下一个文库前落盘
        update_counts(
            db, job.id,
            {"total": total, "renamed": renamed, "unchanged": unchanged, "failed": failed},
        )

    final_status = "failed" if failed else "succeeded"
    return transition(db, job.id, final_status, allowed=RENAME_TRANSITIONS)


def pending_rename_job(db, *, account_id: int) -> JobDTO | None:
    """这个账号**还没跑完**的那次重整，没有就是 `None`。

    页面靠它决定要不要显示"正在重整"那一行、以及要不要继续轮询。
    """
    pending = [
        job
        for status in ("queued", "running")
        for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_RENAME, status=status)
    ]
    return min(pending, key=lambda job: job.id) if pending else None


def last_rename_job(db, *, account_id: int) -> JobDTO | None:
    """最近一次**跑成功**的重整，没有就是 `None`。

    ★ 「上次成功 10-27 09:14 · 改了 128 个」整句话都是从这条 job 算出来的
    （`finished_at` + `counts`），**没有第二个住处**。另存一个"上次成功时间"
    字段的话，它和 job 表能各说各话，而不一致的那一次没人会发现。
    """
    succeeded = list_jobs(db, account_id=account_id, kind=JOB_KIND_RENAME, status="succeeded")
    return succeeded[0] if succeeded else None   # list_jobs 按 created_at 倒序


def download_attachment(db, attachment_id: int, *, blob_store) -> tuple[AttachmentDTO, BinaryIO]:
    """取一条附件的元数据 + 打开它对应的字节流。本模块不把内容读进内存，
    流交给调用方（`app/pages`）自己决定怎么往 HTTP 响应里写。"""
    attachment = get_attachment(db, attachment_id)
    return attachment, blob_store.open(attachment.digest)


def remove_attachment(db, attachment_id: int, *, blob_store) -> None:
    """删除一条附件。`domain.attachments.delete_attachment` 只回答"这个
    digest 删完是不是孤儿"，真正调 `blob_store.delete` 是本模块的职责——
    和 `domain/attachments/README.md` 里说的分工一致。digest 必须在删行
    *之前*取到，`delete_attachment` 本身不返回它。"""
    attachment = get_attachment(db, attachment_id)
    orphaned = delete_attachment(db, attachment_id)
    if orphaned:
        blob_store.delete(attachment.digest)
