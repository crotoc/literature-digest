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
from dataclasses import replace

from caps.archive import entry, next_entry_name, write_zip_to
from caps.bibformats import FileRef, Record, naming_values, serialize, with_file_refs
from caps.citation import generate_bibtex_key, latex_cite, list_styles, render_citation
from caps.template import ON_MISSING_EMPTY, render_bracket, tidy_separators
from domain.attachments import list_attachments_for_work
from domain.settings import resolve_setting, set_account_setting
from domain.works import WorkDTO, get_work, list_identifiers, list_works

DEFAULT_CITATION_STYLE = "apa"
DEFAULT_FILENAME_TEMPLATE = "[firstauthor:1]_[year]_[title:60]"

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
    db, *, library_id: int, work_ids, format: str, include_notes: bool = True
) -> str:
    """把给定的条目导出成一份纯参考文献文本（RIS/BibTeX/CSL-JSON 之一），
    不含附件。

    `include_notes=False` 时不写**记录自带的备注**（`works.note`，RIS 里的
    `N1`）。这一项是给公开分享页用的：那边有一个"一起分享笔记"开关，关着
    的时候页面上不显示笔记，导出文件里当然也不能有——用户在编辑表单里能
    往这一栏打字，它不是纯粹的书目字段。
    （用户**自己写的**笔记在 `domain/notes` 另一张表上，本模块从来不碰。）
    """
    works = list_works(db, library_id=library_id, work_ids=list(work_ids))
    records = [_work_to_record(db, work, include_notes=include_notes) for work in works]
    return serialize(format, _with_citekeys(records))


def export_with_attachments_zip(
    db,
    *,
    library_id: int,
    work_ids,
    format: str,
    blob_store,
    filename_template: str = DEFAULT_FILENAME_TEMPLATE,
    include_notes: bool = True,
) -> bytes:
    """同上，但把每条条目的附件一起打进一个 ZIP：根目录一份参考文献文件 +
    `attachments/` 下按 `filename_template` 命名的各个附件原文件（后缀保留
    原始文件名的后缀）。

    ★ 2026-10-26：书目文件里会**写上每个附件在包里的相对路径**（BibTeX 的
    `file=`、RIS 的 `L1`，由 `caps/bibformats.with_file_refs` 按格式决定），
    所以这个包**导回来还是这个样子**——附件会自动挂回对应的文献上
    （`app/pages/importing` 那条 zip 路径）。原来那条裁剪「`caps/bibformats`
    目前没有对应的字段约定」作废了：约定现在有了。

    CSL-JSON 不写（它没有这个约定，见 `_FILE_FIELD_FOR_FORMAT` 的说明），
    所以 CSL-JSON 的包导回来只有元数据，附件会被报成"没有被任何一条记录
    引用"——那是实话，不是 bug。

    ★ 顺序上有一处要紧的事：**必须先定下所有附件在包里的最终名字，再序列化
    书目文本**。`next_entry_name` 在撞名时会改名（`a.pdf` → `a (2).pdf`），
    而写进 `file=` 的必须是改名**之后**那个——否则路径指向一个包里不存在的
    条目，导回来附件就配不上，而**没有任何一步会报错**。所以这里拿
    `caps/archive` 自己那个函数逐个定名字（不是自己再实现一遍净化+去重），
    最后 `write_zip_to` 用 `on_duplicate="raise"`：名字已经是唯一的，真要是
    它还能撞上，说明两边不一致，宁可当场炸。
    """
    works = list_works(db, library_id=library_id, work_ids=list(work_ids))
    records = [_work_to_record(db, work, include_notes=include_notes) for work in works]

    used: set[str] = set()
    bib_name = next_entry_name(f"bibliography.{FORMAT_EXTENSIONS[format]}", used)

    attachment_entries = []
    records_with_files: list[Record] = []
    # 一篇文献算一次名字（原来是每个附件各算一次，同一篇的结果必然一样）。
    # 占位的词表来自 `caps/bibformats.naming_values`，和上传改名用的是同一份
    # ——它原来在这里和 `features/uploading` 各有一份逐字相同的拷贝。
    for work, record in zip(works, records, strict=True):
        rendered = tidy_separators(
            render_bracket(filename_template, naming_values(record), on_missing=ON_MISSING_EMPTY)
        )
        refs: list[FileRef] = []
        for attachment in list_attachments_for_work(db, work.id):
            # 整条渲染结果为空（模板里的占位一个都取不到值）时退回用原始
            # 文件名：不然这个附件在 ZIP 里会叫 `.pdf`，解出来认不出是什么。
            ext = os.path.splitext(attachment.filename)[1]
            name = f"{rendered}{ext}" if rendered else attachment.filename
            final = next_entry_name(f"attachments/{name}", used, on_duplicate="rename")
            attachment_entries.append(entry(final, blob_store.open(attachment.digest)))
            # `title` 用**原始文件名**而不是改过名的那个：导回去时它是附件
            # 的显示名，用户认得的是自己当初上传那个名字。
            refs.append(
                FileRef(title=attachment.filename, path=final, media_type=attachment.content_type or "")
            )
        records_with_files.append(with_file_refs(record, refs, format))

    bibliography_text = serialize(format, records_with_files)
    entries = [entry(bib_name, bibliography_text.encode("utf-8")), *attachment_entries]

    buffer = io.BytesIO()
    write_zip_to(buffer, entries, on_duplicate="raise")
    return buffer.getvalue()


def export_attachments_zip(db, *, work_id: int, blob_store) -> bytes:
    """单篇文献的所有附件原文件打成一个 ZIP，不带书目/备注——给"喂给别的工具
    分析"这种只要原文件的场景用，和面向参考文献管理格式的
    `export_with_attachments_zip` 用途不一样，不合并。"""
    used: set[str] = set()
    entries = []
    for attachment in list_attachments_for_work(db, work_id):
        name = next_entry_name(attachment.filename, used, on_duplicate="rename")
        entries.append(entry(name, blob_store.open(attachment.digest)))
    buffer = io.BytesIO()
    write_zip_to(buffer, entries, on_duplicate="raise")
    return buffer.getvalue()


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
