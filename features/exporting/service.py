"""features/exporting 的业务逻辑：把文库里的条目导出成参考文献文件（可带
附件打包），以及单条/多条引用的各种衍生文本（格式化引用串 / BibTeX citekey
/ LaTeX `\\cite{}` / 单条 BibTeX/CSL-JSON）。

组合 `caps/{bibformats,citation,archive,blobstore,template}` +
`domain/{works,attachments,settings}`。本模块不开表。

**没有依赖 `domain/libraries`**：导出是只读操作，且计划里"全选所有筛选
结果"的访问域校验已经在 `features/library_browse.resolve_selection` 那一步
做完——调用方把已经校验过的 `work_ids` 传进来，本模块只需要用
`library_id` + `work_ids` 的组合查询（`domain.works.list_works` 的
`work_ids` 过滤），这样任何不属于 `library_id` 的 id 会被静默排除在结果
之外（和 `library_browse` 处理跨库 id 同一个套路），不需要再单独校验一次
"这些 id 是不是真的在这个库里"。
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from dataclasses import dataclass, replace
from typing import BinaryIO

from caps.archive import entry, write_zip_to
from caps.bibformats import FileRef, Record, serialize, with_file_refs, with_keywords, with_note_item
from caps.citation import generate_bibtex_key, latex_cite, list_styles, render_citation
from domain.attachments import list_attachments_for_work
from domain.notes import list_notes_for_works
from domain.settings import resolve_setting, set_account_setting
from domain.tags import list_tags_for_work
from domain.works import WorkDTO, get_work, list_identifiers, list_works

DEFAULT_CITATION_STYLE = "apa"

_UNSAFE_IN_ZIP = re.compile(r'[\x00-\x1f<>:"|?*\\/{}]')
_NO_BRACES = str.maketrans("{}", "  ")

SETTINGS_MODULE = "exporting"
STYLE_SETTING_KEY = "default_citation_style"

#: 格式 → 文件扩展名 / HTTP content-type。
#:
#: 公开出去是因为**页面层也要用同一张表**（下载响应要写扩展名和 media
#: type）。原来 `app/pages/library/routes_export.py` 自己抄了一份一模一样的，
#: 分享页要用就是第三份——而"RIS 文件的后缀是 .ris"是一个事实，不是三个。
FORMAT_EXTENSIONS = {"ris": "ris", "bibtex": "bib", "csljson": "json"}
FORMAT_CONTENT_TYPES = {
    "ris": "application/x-research-info-systems",
    "bibtex": "text/x-bibtex",
    "csljson": "application/json",
}


def _work_to_record(db, work: WorkDTO, *, include_notes: bool = True) -> Record:
    """`WorkDTO` 和 `Record` 几乎同构（这不是巧合——`domain.works` 本来就
    直接复用了 `caps.bibformats` 的 `ITEM_TYPES`/`Person`），唯一的区别是
    标识符：`Record` 把 doi/pmid/isbn/issn 放在自己身上，`WorkDTO` 的标识符
    活在单独的 `work_identifiers` 表里，所以这里要多查一次。"""
    identifiers = {row.scheme: row.value for row in list_identifiers(db, work.id)}
    return Record(
        item_type=work.item_type,
        title=work.title,
        authors=work.authors,
        year=work.year,
        month=work.month,
        day=work.day,
        container_title=work.container_title,
        container_title_full=work.container_title_full,
        volume=work.volume,
        issue=work.issue,
        pages=work.pages,
        publisher=work.publisher,
        doi=identifiers.get("doi"),
        pmid=identifiers.get("pmid"),
        isbn=identifiers.get("isbn"),
        issn=identifiers.get("issn"),
        abstract=work.abstract,
        language=work.language,
        note=work.note if include_notes else None,
        accessed_date=work.accessed_date,
    )


def _with_citekeys(records: list[Record]) -> list[Record]:
    r"""给每条记录填上 citekey，**批内去重**。

    ★ 2026-10-29 修的一个真缺陷：`_work_to_record` 从来不设 `citekey`，而
    `caps/bibformats` 的 BibTeX 序列化器对空 citekey 的兜底是字面量
    `"unknown"`。于是导出两条以上就是**两个 `@article{unknown,`**——BibTeX/biber
    遇到重复 key 直接报错，`\cite{unknown}` 也指不到任何一条。导出一份喂给
    LaTeX 的 .bib 正是这个功能的主要用途，所以这不是"不好看"，是不能用。
    （实跑 `cmd=export` 时看见第一行是 `@article{unknown,` 才发现的。）

    修法是走**和 `cite_keys` 同一个** `caps.citation.generate_bibtex_key`，
    连去重规则（撞了加字母后缀）一起共用——「这条记录的 citekey 是什么」因此
    只有一个住处，`cmd=cite output=key` 报出来的和导出文件里的永远是同一个。

    只对有 citekey 概念的格式有意义，但这里**无条件填**：RIS/CSL-JSON 的
    序列化器根本不读这个字段，而"哪种格式认哪个键"的判断已经有住处了
    （`_FILE_FIELD_FOR_FORMAT` 那张表），不该在这儿再分一次叉。
    """
    existing: list[str] = []
    filled: list[Record] = []
    for record in records:
        key = record.citekey or generate_bibtex_key(record, existing_keys=existing)
        existing.append(key)
        filled.append(replace(record, citekey=key))
    return filled


def export_bibliography(
    db, *, library_id: int, work_ids, format: str, include_notes: bool = True, include_tags: bool = False
) -> str:
    """把给定的条目导出成一份纯参考文献文本（RIS/BibTeX/CSL-JSON 之一），
    不含附件。

    `include_notes=False` 时不写**记录自带的备注**（`works.note`，RIS 里的
    `N1`）。这一项是给公开分享页用的：那边有一个"一起分享笔记"开关，关着
    的时候页面上不显示笔记，导出文件里当然也不能有——用户在编辑表单里能
    往这一栏打字，它不是纯粹的书目字段。
    （用户**自己写的**笔记在 `domain/notes` 另一张表上，只有导出到 Zotero 时才带。）
    `include_tags` 默认关，也是为了分享页：标签是库主人自己的整理，不随分享出去。
    """
    pairs = _bundle_records(db, library_id=library_id, work_ids=work_ids, format=format, include_notes=include_notes,
                            include_tags=include_tags, work_notes=False)
    return serialize(format, [record for _, record in pairs])


def _entry_name(filename: str) -> str:
    """附件**当前的文件名**，只换掉进不了压缩包的字符；花括号会弄坏 BibTeX，也换掉。"""
    stem, ext = os.path.splitext(_UNSAFE_IN_ZIP.sub(" ", filename))
    return (" ".join(stem.split()).strip(" .") or "attachment") + ext.strip()


def export_with_attachments_zip(
    db,
    *,
    library_id: int,
    work_ids,
    format: str,
    blob_store,
    include_notes: bool = True,
    include_tags: bool = False,
) -> bytes:
    """同上，但把附件一起打进一个 ZIP。整包在内存里，只给少量文献用（分享页、API）；
    整库导出用 `write_zotero_zip`。

    书目文件里写着每个附件在包里的相对路径（BibTeX 的 `file=`、RIS 的 `L1`），所以这个包能再导
    回来。CSL-JSON 没有这个约定，附件只是放在包里。附件名就是当前的文件名（2026-12-15 改：原来
    按另一套固定格式重新起名）。
    """
    buffer = io.BytesIO()
    _write_bundle(
        db, buffer, library_id=library_id, work_ids=work_ids, format=format, include_notes=include_notes,
        include_tags=include_tags, work_notes=False, open_file=lambda a: blob_store.open(a.digest))
    return buffer.getvalue()


# ── 导出成 Zotero 能导入的格式 ──────────────────────────────────────────────

class FileUnavailable(Exception):
    """`open_file` 取不到这个附件时抛，消息给用户看：跳过它、记进结果，不让整个导出失败。"""


@dataclass(frozen=True)
class ZoteroExport:
    works: int
    files: int
    #: `(文献标题, 附件名, 为什么没带上)`
    missing: tuple[tuple[str, str, str], ...]


def _bundle_records(db, *, library_id: int, work_ids, format: str, include_notes: bool, include_tags: bool,
                    work_notes: bool) -> list[tuple[WorkDTO, Record]]:
    works = list_works(db, library_id=library_id, work_ids=list(work_ids))
    notes = list_notes_for_works(db, [w.id for w in works]) if work_notes else {}
    out = []
    for work, record in zip(
        works, _with_citekeys([_work_to_record(db, w, include_notes=include_notes) for w in works]), strict=True
    ):
        if include_tags:
            record = with_keywords(record, [t.name for t in list_tags_for_work(db, work.id)], format)
        if work.id in notes:
            record = with_note_item(record, notes[work.id].content)
        out.append((work, record))
    return out


def _write_bundle(
    db, destination: BinaryIO, *, library_id: int, work_ids, format: str, include_notes: bool, include_tags: bool,
    work_notes: bool, open_file, on_progress=lambda done, total: None,
) -> ZoteroExport:
    pairs = _bundle_records(db, library_id=library_id, work_ids=work_ids, format=format, include_notes=include_notes,
                            include_tags=include_tags, work_notes=work_notes)
    records: list[Record] = []
    missing: list[tuple[str, str, str]] = []
    files = 0

    def entries():
        nonlocal files
        for done, (work, record) in enumerate(pairs):
            on_progress(done, len(pairs))
            refs = []
            for attachment in list_attachments_for_work(db, work.id):
                try:
                    stream = open_file(attachment)
                except (FileUnavailable, KeyError, OSError) as exc:
                    missing.append((work.title or "（无标题）", attachment.filename, str(exc) or "取不到文件"))
                    continue
                # 每个附件一个编号文件夹（Zotero 自己也这么放）：两篇文献的附件同名时不用改名
                path = f"files/{attachment.id}/{_entry_name(attachment.filename)}"
                with stream:
                    yield entry(path, stream)
                files += 1
                refs.append(FileRef(title=attachment.filename, path=path, media_type=attachment.content_type or ""))
            records.append(with_file_refs(record, refs, format))
        # 书目文件最后写：到这里才知道哪些附件真的进了包，`file=` 不会指向不存在的文件
        yield entry(f"bibliography.{FORMAT_EXTENSIONS[format]}", serialize(format, records).encode("utf-8"))

    # PDF 本来就是压缩过的，再压一遍只是费时间
    write_zip_to(destination, entries(), compression=zipfile.ZIP_STORED)
    on_progress(len(pairs), len(pairs))
    return ZoteroExport(works=len(pairs), files=files, missing=tuple(missing))


def write_zotero_zip(
    db, destination: BinaryIO, *, library_id: int, work_ids, open_file, on_progress=lambda done, total: None,
) -> ZoteroExport:
    """整库打包：`bibliography.bib` + `files/<编号>/<当前文件名>`，边读边写，内存不随体积增长。

    `open_file(attachment)` 给出字节流，取不到就抛 `FileUnavailable`。
    """
    return _write_bundle(
        db, destination, library_id=library_id, work_ids=work_ids, format="bibtex", include_notes=True,
        include_tags=True, work_notes=True, open_file=open_file, on_progress=on_progress)


def local_path(root: str, relative: str) -> str:
    """用户电脑上的路径：看他填的文件夹是 Windows 写法还是 Mac/Linux 写法。"""
    root = root.strip()
    separator = "\\" if "\\" in root or re.match(r"^[A-Za-z]:", root) else "/"
    return root.rstrip("/\\") + separator + relative.replace("/", separator)


def zotero_pointers(db, *, library_id: int, work_ids, root: str) -> tuple[str, ZoteroExport]:
    """只有书目：`file=` 指向用户电脑上同步下来的网盘文件夹（`root` + 附件在网盘里的现有路径）。"""
    records, missing, files = [], [], 0
    pairs = _bundle_records(db, library_id=library_id, work_ids=work_ids, format="bibtex", include_notes=True,
                            include_tags=True, work_notes=True)
    for work, record in pairs:
        refs = []
        for attachment in list_attachments_for_work(db, work.id):
            title = work.title or "（无标题）"
            if not attachment.remote_path:
                missing.append((title, attachment.filename, "还没传到网盘"))
            elif "{" in attachment.remote_path or "}" in attachment.remote_path:
                missing.append((title, attachment.filename, "文件名里有花括号，BibTeX 写不了"))
            else:
                refs.append(FileRef(title=attachment.filename.translate(_NO_BRACES),
                                    path=local_path(root, attachment.remote_path),
                                    media_type=attachment.content_type or ""))
        files += len(refs)
        records.append(with_file_refs(record, refs, "bibtex"))
    return serialize("bibtex", records), ZoteroExport(works=len(pairs), files=files, missing=tuple(missing))


def cite_record_text(db, *, work_id: int, format: str) -> str:
    """单条条目的 BibTeX/CSL-JSON/RIS 文本——"复制单条 BibTeX/CSL-JSON"用。"""
    work = get_work(db, work_id)
    return serialize(format, [_work_to_record(db, work)])


def cite_formatted(db, *, work_id: int, style: str = DEFAULT_CITATION_STYLE) -> str:
    """一条格式化好的引用串（APA/Vancouver）。"""
    work = get_work(db, work_id)
    return render_citation(_work_to_record(db, work), style=style)


def cite_formatted_many(db, *, work_ids, style: str = DEFAULT_CITATION_STYLE) -> dict[int, str]:
    """一组条目各自的格式化引用串，键是 work_id。

    形状照 `cite_keys`：**返回 dict 而不是拼好的一段文本**，因为"用什么分隔符
    拼起来"是页面层的事（一行一条 / 编号列表 / 逗号分隔都可能），而这里只回答
    "每一条长什么样"。

    ★ **复用 `cite_formatted`，不自己再渲染一遍**：这样"一条引用怎么渲染"只有
    一个住处。换成真 CSL 引擎的那一轮只改那一个函数。

    **逐个 `get_work`**（和 `cite_keys` 一样的 N+1）。不是这一轮引入的模式，
    而且这里一次只渲染用户选中的那些；真要治得给 `domain/works` 一个批量取的
    入口，那是另一件事。

    ★★ 关于性能，给换引擎那一轮留的数字：现在 `render_citation` 是纯字符串
    拼接（每条几微秒），所以这个循环不要紧。2026-10-23 在服务器上实测过
    `citeproc-py` + 真实 CSL 样式是 **APA 29.6ms/条**（200 条 5.9 秒，而解析
    样式本身只要 4.7ms——瓶颈在渲染不在解析）。这个项目所有东西都同步跑在请求
    里、没有 worker，所以换引擎之前**必须先决定这里怎么办**（缓存？上限？
    还是先有 worker）。
    """
    out: dict[int, str] = {}
    for work_id in work_ids:
        out[work_id] = cite_formatted(db, work_id=work_id, style=style)
    return out


def cite_keys(db, *, work_ids) -> dict[int, str]:
    """给一组条目各生成一个 BibTeX citekey，互相之间去重（同一批里两条都是
    "smith2019..." 时第二条自动加字母后缀）。"""
    keys: dict[int, str] = {}
    existing: list[str] = []
    for work_id in work_ids:
        work = get_work(db, work_id)
        key = generate_bibtex_key(_work_to_record(db, work), existing_keys=existing)
        existing.append(key)
        keys[work_id] = key
    return keys


def cite_latex(db, *, work_ids, command: str = "cite") -> str:
    """拼一条 LaTeX `\\cite{...}`，覆盖给定的全部条目。"""
    keys = cite_keys(db, work_ids=work_ids)
    return latex_cite(list(keys.values()), command=command)


def resolve_citation_style(db, *, account_id: int) -> str:
    """账号 → 站点 → 代码默认值（`DEFAULT_CITATION_STYLE`）三级回退，取当前
    生效的默认引用样式。"""
    resolution = resolve_setting(
        db,
        module=SETTINGS_MODULE,
        key=STYLE_SETTING_KEY,
        account_id=account_id,
        default=DEFAULT_CITATION_STYLE,
    )
    return resolution.value


def set_default_citation_style(db, *, account_id: int, style: str) -> None:
    if style not in list_styles():
        raise ValueError(f"不认识的引用样式：{style!r}（支持：{sorted(list_styles())}）")
    set_account_setting(db, account_id=account_id, module=SETTINGS_MODULE, key=STYLE_SETTING_KEY, value=style)
