"""导入：把 RIS / BibTeX / CSL-JSON 搬进这个文库，带附件的 zip 也行。

★ 2026-10-27：「导入」不再是一张单独的页面（用户：「导入的单独页面不要了,
放到文献库页面的+号里面,popup」）。表单住在工具栏 ＋Add 那个弹层里，提交走
`fetch`，这条路由回的是**一个片段**，直接渲染回弹层——所以本文件**没有 GET
路由**，也不注册导航项。

★ 导到哪个库由 **URL** 回答（`/l/<slug>-<id>/import`），和这一页其它每条
路由（export / batch / share）一样，不再有 `library_id` 表单字段。原来那个
选库下拉是为了给一张没有文库上下文的独立页面补上这个答案；现在你本来就
站在某个文库里，再问一遍就是同一个问题有两个住处。要导到别的库，去那个库。

三个入口，**同一个表单**：选文件（可多选，格式按后缀自动判断）、选一个
`.zip`（书目 + 附件，Zotero 的「BibTeX + Export Files」打包就是这个形状）、
粘贴文本（格式自己在下拉里选）。几样都填了就**都导**——"有文件就忽略文本框"
那种悄悄的优先级，用户看不出来自己粘的那段去哪了。

**一个来源 = 一批**（一个父 job + 每条记录一个子 job）。多选三个文件就是三批，
结果页按来源分段列：`features/importing.import_records` 的粒度本来就是"一次
调用一批"，硬把三个文件压成一批只会让 counts 说不清是哪个文件出的问题。
一个 zip 里有几个书目文件就是几批，同理。单个来源失败（后缀认不出、不是
UTF-8、解析不了）**不影响别的来源**——和 features/importing 对单条记录的
失败隔离同一条规矩。

★ zip 的编排为什么在 app 层：要同时用 `features/importing`（解析落库）和
`features/uploading`（附件入库），而 features 之间禁止互相 import，app 是唯一
允许横向组合的层（§25.4）。所以这里只做"把谁交给谁"，不含任何业务判断。

★ 附件配对**只认记录自己写的路径**（BibTeX 的 `file=`、RIS 的 `L1`），
**不按文件名猜**：挂错比不挂糟得多——
不挂用户看得见（结果页写「附件 2/3」和原因），挂错要等他哪天点开一篇文献
发现是别人的 PDF 才知道，而那时已经没有线索了。配不上的、包里没人引用的、
名字不安全被跳过的，三类都原样报给用户。

★ 附件失败不回滚已导入的文献：元数据本身是好的，为了一个挂不上的 PDF 把
一整批重来，用户得把文件再挑一遍。

2026-10-26 作废的两条 v1 裁剪：
  - 「导入目标库固定是账号的第一个库」——当时的理由是"等有多库场景的真实
    需求时再补"，而多库早就有了（文献库页侧栏的「其他文库」）。2026-10-26
    补成了选库下拉，2026-10-27 搬进弹层后改由 URL 回答（见上）。
  - 「文件上传不在本增量，文本粘贴已经覆盖核心需求」——只能粘文本意味着
    .bib 文件要先打开再全选复制，而 Zotero 导出的就是文件。

★ Zotero 的 `keywords=`（RIS 的 `KW`、CSL-JSON 的 `keyword`）会变成这个库里的
标签，默认开，表单上一个复选框可以关掉。关键词本身由
`caps/bibformats.keywords_of` 读（三种格式一个答案），"算不算同一个标签"由
`domain/tags.canonical_tag_key` 判，接起来的那段策略在
`features/importing._apply_keywords`——这一层只负责把那个复选框翻译成一个 bool。
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import BinaryIO

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse

from app.pages.library.guards import _require_library
from app.shell.deps import blob_store, current_account, db
from app.shell.templating import templates
from caps.archive import ArchiveError, SafeZip, open_zip
from caps.bibformats import SUPPORTED_FORMATS, file_refs_of, format_for_filename
from domain.accounts import AccountDTO
from features.importing import ImportResult, import_records
from features.uploading import UploadInput, resolve_naming_template, upload_batch
from infra.errors import AppError

router = APIRouter()

#: 单个书目来源的文本上限。导入是**同步**跑的（这个项目的批量路径一直如此），
#: 一个几百 MB 的 .bib 会在解析那一步就把内存吃光，而用户只会看到请求挂住。
#: 10 MB 已经是几万条记录——真有那么大的库，拆开导反而看得清哪一批出了问题。
MAX_SOURCE_BYTES = 10 * 1024 * 1024

#: 压缩包的上限，比上面那条宽得多：里头主要是 PDF，几十篇就上百 MB 了。
#: 这个数**不会**变成内存占用——`open_zip` 吃的是可 seek 的流，而 FastAPI 的
#: `UploadFile.file` 超过阈值自己就落盘了（见 `_archive_source`）。
MAX_ARCHIVE_BYTES = 200 * 1024 * 1024

#: 认得的书目文件后缀。
BIBLIOGRAPHY_EXTENSIONS = ".ris,.bib,.bibtex,.json"

#: 文件选择器的 `accept`。只是**提示**，不是校验——用户照样能选别的，所以
#: 真正说话的是 `format_for_filename`（认不出来 → 这一个文件失败）。
#:
#: 和上面差一个 `.zip`：表单收 zip，但**包里套一个 zip 不再往下拆**——没见过
#: 这种导出，而且往下拆就得回答"套几层算够"，那个问题没有答案。
ACCEPT_EXTENSIONS = BIBLIOGRAPHY_EXTENSIONS + ",.zip"


@dataclass(frozen=True)
class _Source:
    """一个待导入的来源。

    三种形态互斥：`text` 有值是一段书目文本；`archive` 有值是一个待拆的
    压缩包；`error` 有值是"这一个还没开始导就已经不行了"。
    """

    label: str
    format: str | None = None
    text: str | None = None
    error: str | None = None
    archive: BinaryIO | None = None


def _decode(raw: bytes) -> str:
    """★ 解不出来就**报错**，不做编码兜底。

    悄悄退回 latin-1 得到的是乱码：标题、作者、摘要全是 `è¿\\x99` 这种东西，
    它们会一路进库、进引用、进文件名，而**没有任何一步会报错**。与其让用户
    事后发现一库乱码，不如当场说清楚（§32.9-1 那次乱码就查了一轮才定位到是
    发送端的编码问题，不是应用的）。
    """
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("这个文件不是 UTF-8 编码——用编辑器另存为 UTF-8 再试") from exc


def _archive_source(upload: UploadFile) -> _Source:
    """★ zip **不读进内存**，只量个大小就把流交出去。

    `UploadFile.file` 是可 seek 的（Starlette 用 `SpooledTemporaryFile`，超过
    阈值自动落盘），而 `caps.archive.open_zip` 直接吃 `BinaryIO`。一个带几十个
    PDF 的 Zotero 包不该整个躺在内存里——这台机器很小。
    """
    handle = upload.file
    handle.seek(0, io.SEEK_END)
    size = handle.tell()
    handle.seek(0)
    if size > MAX_ARCHIVE_BYTES:
        return _Source(
            label=upload.filename,
            error=f"压缩包太大了（上限 {MAX_ARCHIVE_BYTES // 1024 // 1024} MB）",
        )
    return _Source(label=upload.filename, archive=handle)


def _sources_from(files: list[UploadFile], raw_text: str, format: str) -> list[_Source]:
    """把这次提交拆成若干个来源。顺序是：文件按选择顺序，粘贴的文本排最后。"""
    sources: list[_Source] = []
    for upload in files:
        if not upload.filename:
            continue
        if upload.filename.strip().lower().endswith(".zip"):
            sources.append(_archive_source(upload))
            continue
        fmt = format_for_filename(upload.filename)
        if fmt is None:
            sources.append(
                _Source(
                    label=upload.filename,
                    error=f"认不出这个后缀该怎么解析（认得的是 {ACCEPT_EXTENSIONS}）",
                )
            )
            continue
        raw = upload.file.read(MAX_SOURCE_BYTES + 1)
        if len(raw) > MAX_SOURCE_BYTES:
            sources.append(
                _Source(
                    label=upload.filename,
                    error=f"文件太大了（上限 {MAX_SOURCE_BYTES // 1024 // 1024} MB）",
                )
            )
            continue
        try:
            text = _decode(raw)
        except ValueError as exc:
            sources.append(_Source(label=upload.filename, error=str(exc)))
            continue
        sources.append(_Source(label=upload.filename, format=fmt, text=text))

    if raw_text.strip():
        sources.append(_Source(label="粘贴的文本", format=format, text=raw_text))
    return sources


# ── zip：书目 + 附件 ───────────────────────────────────────────────────────

def _entry_in_zip(safe: SafeZip, bib_name: str, path: str) -> str | None:
    """把 `file=` 里的一个路径对到压缩包里的条目名，对不上返回 None。

    试两种写法，**两种都是格式本身定义的，不是猜**：
      1. 原样（Zotero 写的就是相对导出目录的路径，`files/42/x.pdf`）；
      2. 相对那个 `.bib` 自己所在的目录——用户把整个导出文件夹打成包时，
         包里会多一层 `My Collection/`，而 `file=` 里是不带这一层的。

    不试"同名文件在包里的别处"之类的兜底：那就变成按文件名猜了，而挂错比
    不挂糟得多（见模块说明）。
    """
    cleaned = path.replace("\\", "/").lstrip("/")
    if not cleaned:
        return None
    if safe.has(cleaned):
        return cleaned
    prefix = bib_name.rpartition("/")[0]
    if prefix and safe.has(f"{prefix}/{cleaned}"):
        return f"{prefix}/{cleaned}"
    return None


def _attach_from_zip(
    session,
    *,
    account_id: int,
    library_id: int,
    safe: SafeZip,
    bib_name: str,
    result: ImportResult,
    store,
    used: set[str],
    naming_template: str | None,
) -> dict:
    """把这一批每条记录 `file=` 写的附件从包里挂到对应的 work 上。

    返回 `{"ok": 挂上几个, "total": 一共写了几个, "problems": [(谁, 为什么), ...]}`。
    `used` 是**出参**：被认领的条目名加进去，调用方拿它算"包里没人引用的文件"。

    ★ `strict=True` 不是装饰：`ImportResult.records` 和 `.outcomes` 下标一一
    对应是 `import_records` 构造出来的性质，这里把它**当场验一遍**——真要是
    哪天那个循环改成跳过某些记录，附件会静悄悄挂到错的文献上，而那是查不
    出来的那种错。宁可当场炸。
    """
    ok = 0
    total = 0
    problems: list[tuple[str, str]] = []
    for record, outcome in zip(result.records, result.outcomes, strict=True):
        # `file_refs_of` 一次读全部格式的键（BibTeX 的 `file=`、RIS 的 `L1`），
        # 所以这一层不必知道这条记录是从哪种格式来的——zip 里可以是 .ris。
        refs = file_refs_of(record)
        if not refs:
            continue
        total += len(refs)
        who = record.title or "(无标题)"
        if outcome.work_id is None:
            problems.append((who, f"这条记录本身没进库（{outcome.status}），附件也就无处可挂"))
            continue
        items: list[UploadInput] = []
        for ref in refs:
            name = _entry_in_zip(safe, bib_name, ref.path)
            if name is None:
                problems.append((f"{who} › {ref.path}", "压缩包里没有这个文件"))
                continue
            used.add(name)
            items.append(
                UploadInput(filename=name.rpartition("/")[2], content=safe.read(name), rel_path=name)
            )
        if not items:
            continue
        try:
            uploaded = upload_batch(
                session,
                account_id=account_id,
                library_id=library_id,
                work_id=outcome.work_id,
                files=items,
                blob_store=store,
                #: ★ 和手动上传**同一个设置**（`app/pages/library/routes_attachments.py`
                #: 那两处也传它）。2026-10-26 写 zip 导入时漏了这一个参数，于是
                #: 「附件命名模板」配了之后：手动拖进去的按模板改名，从 zip 导进来
                #: 的保留包内文件名——同一个设置两种行为，而用户看不出是为什么。
                naming_template=naming_template,
            )
        except AppError as error:
            problems.append((who, error.message))
            continue
        for item in uploaded.outcomes:
            if item.status == "created":
                ok += 1
            else:
                problems.append((f"{who} › {item.filename}", item.reason or "上传失败"))
    return {"ok": ok, "total": total, "problems": problems}


def _batches_in_zip(
    session,
    *,
    account_id: int,
    library_id: int,
    label: str,
    safe: SafeZip,
    store,
    apply_keywords: bool,
    naming_template: str | None,
) -> tuple[list[dict], dict]:
    """拆一个已经打开的压缩包。返回 `(批次们, 这个包本身的说明)`。

    ★ 为什么分开返回：「这一批导了什么」和「这个包里有什么没用上」是两个
    问题，各有一个住处。把包级别的信息塞进"最后那个批次"是个说不出理由的
    选择，而说不出理由的结构下一个人就会改歪。
    """
    bib_names = tuple(name for name in safe.names if format_for_filename(name))
    note = {"label": label, "skipped": safe.skipped, "unused": ()}
    if not bib_names:
        return (
            [{"label": label, "error": f"压缩包里没找到书目文件（认得的后缀是 {BIBLIOGRAPHY_EXTENSIONS}）"}],
            note,
        )

    sizes = {entry.name: entry.size for entry in safe.entries}
    used: set[str] = set(bib_names)
    batches: list[dict] = []
    for bib_name in bib_names:
        batch: dict = {"label": f"{label} › {bib_name}"}
        batches.append(batch)
        if sizes[bib_name] > MAX_SOURCE_BYTES:
            batch["error"] = f"书目文件太大了（上限 {MAX_SOURCE_BYTES // 1024 // 1024} MB）"
            continue
        try:
            text = _decode(safe.read(bib_name))
        except ValueError as exc:
            batch["error"] = str(exc)
            continue
        try:
            result = import_records(
                session,
                account_id=account_id,
                library_id=library_id,
                format=format_for_filename(bib_name),
                raw_text=text,
                apply_keywords=apply_keywords,
            )
        except AppError as error:
            batch["error"] = error.message
            continue
        batch["job"] = result.job
        batch["outcomes"] = result.outcomes
        batch["attach"] = _attach_from_zip(
            session,
            account_id=account_id,
            library_id=library_id,
            safe=safe,
            bib_name=bib_name,
            result=result,
            store=store,
            used=used,
            naming_template=naming_template,
        )

    note["unused"] = tuple(name for name in safe.names if name not in used)
    return batches, note


def _zip_batches(
    session,
    *,
    account_id: int,
    library_id: int,
    source: _Source,
    store,
    apply_keywords: bool,
    naming_template: str | None,
):
    """打开一个 zip 来源并拆成批次。打不开/不安全就是一个失败的批次，不抛。"""
    try:
        with open_zip(source.archive) as safe:
            return _batches_in_zip(
                session,
                account_id=account_id,
                library_id=library_id,
                label=source.label,
                safe=safe,
                store=store,
                apply_keywords=apply_keywords,
                naming_template=naming_template,
            )
    except ArchiveError as exc:
        # 只认 caps/archive 自己的异常族（`BadArchive` / `UnsafeArchive`）——
        # 这一层不该知道底下是 `zipfile`。
        return [{"label": source.label, "error": str(exc)}], None


def import_panel_context() -> dict:
    """工具栏 ＋Add 弹层要的那几个值，给 `context.py` 拌进列表页上下文。

    放在这里而不是 `context.py`：它们是**导入这件事的参数**（认得哪些后缀、
    包的上限多大），和导入的实现同住一处，改上限时不会只改一边。
    """
    return {
        "import_formats": sorted(SUPPORTED_FORMATS),
        "import_accept": ACCEPT_EXTENSIONS,
        "import_max_archive_mb": MAX_ARCHIVE_BYTES // 1024 // 1024,
        "import_max_source_mb": MAX_SOURCE_BYTES // 1024 // 1024,
    }


def _fragment(request, *, batches, notes, error=None, status_code=200):
    """导入结果**片段**。整页那张结果页 2026-10-27 删了（见模块说明）。"""
    return templates.TemplateResponse(
        request,
        "library/_import_result.html",
        {"batches": batches, "notes": notes, "import_error": error},
        status_code=status_code,
    )


@router.post("/l/{slug_and_id}/import", response_class=HTMLResponse)
def import_submit(
    request: Request,
    slug_and_id: str,
    format: str = Form("bibtex"),
    raw_text: str = Form(""),
    #: ★ 一定是 `Form("")`（字段不在 = 关），**不能**写成 `bool = Form(True)`。
    #: HTML 的复选框没勾上时**什么都不发**，所以给默认值 `True` 的话这个框
    #: 根本关不掉——勾掉它和没勾它在请求里长得一模一样，而 FastAPI 会拿默认
    #: 值 `True` 顶上。"默认开"这件事由模板里那个 `checked` 负责，不是由这里
    #: 的默认值负责。
    apply_keywords: str = Form(""),
    files: list[UploadFile] = [],  # noqa: B006 — FastAPI 的多文件字段就是这个写法
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
):
    # 未登录回 **401 + 一句话**，不是登录页的 HTML——后者会被原样塞进弹层里
    # （和 `/activity`、`/settings/logs/fragment` 同一条，§33.6）。
    if account is None:
        raise HTTPException(status_code=401, detail="请先登录")

    # 库归属只在这儿查一次。`_require_library` 是这一页每条路由的同一道闸：
    # 库不存在和"不是你的"报同一个 404。下面每个来源还会各自经 import_records
    # 再查一次，那是 feature 自己的闸，不是重复实现。
    library_id = _require_library(session, account.id, slug_and_id)

    wants_keywords = bool(apply_keywords)
    # 账号级的「附件命名模板」。在这儿查**一次**，再往下传——zip 里几十条记录
    # 各查一遍是白跑同一条查询。没配就是 None，`upload_file` 那边的含义是
    # 「保留原始文件名」。
    naming_template = resolve_naming_template(session, account_id=account.id)

    sources = _sources_from(files, raw_text, format)
    if not sources:
        return _fragment(
            request, batches=[], notes=[], error="选一个文件，或者粘一段文本", status_code=400
        )

    batches: list[dict] = []
    notes: list[dict] = []
    for source in sources:
        if source.error is not None:
            batches.append({"label": source.label, "error": source.error})
            continue
        if source.archive is not None:
            zip_batches, note = _zip_batches(
                session,
                account_id=account.id,
                library_id=library_id,
                source=source,
                store=store,
                apply_keywords=wants_keywords,
                naming_template=naming_template,
            )
            batches.extend(zip_batches)
            if note is not None and (note["skipped"] or note["unused"]):
                notes.append(note)
            continue
        try:
            result = import_records(
                session,
                account_id=account.id,
                library_id=library_id,
                format=source.format,
                raw_text=source.text,
                apply_keywords=wants_keywords,
            )
        except AppError as error:
            # 一个来源解析失败不该把别的来源一起拖垮——整批重来的话用户得把
            # 已经导进去的那几个文件再挑一遍。
            batches.append({"label": source.label, "error": error.message})
        else:
            batches.append({"label": source.label, "job": result.job, "outcomes": result.outcomes})

    # ★ 一个批次都没导成 = 这次请求什么都没干成，状态码得说实话（422），
    # 哪怕页面长得和成功那次一样。只要有一个成功就是 200——部分成功是
    # 成功，用户确实有东西进库了。
    all_failed = all("error" in batch for batch in batches)
    return _fragment(request, batches=batches, notes=notes, status_code=422 if all_failed else 200)
