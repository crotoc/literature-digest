"""caps/bibformats 聚合层。实际逻辑在 record.py（共享模型）和 parsers/{ris,bibtex,csljson}.py
（各格式实现）——这个文件只做聚合 + 按格式名分发，不自己处理任何字段映射。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from caps.bibformats import latex
from caps.bibformats.parsers.bibtex import (
    format_file_field,
    parse_bibtex,
    parse_file_field,
    serialize_bibtex,
)
from caps.bibformats.parsers.csljson import parse_csljson, serialize_csljson
from caps.bibformats.parsers.ris import parse_ris, serialize_ris
from caps.bibformats.record import (
    ITEM_TYPES,
    BibFormatsError,
    FileRef,
    ParseError,
    Person,
    Record,
    UnsupportedFormat,
    authors_search_text,
    first_author_sort_key,
)

# 这个模块本身不用 ITEM_TYPES/BibFormatsError/ParseError/Person——它们是从 record.py
# 转手再出给 contract.py 的（聚合层的工作就是把 record.py + parsers/* 的东西收到一处）。
# __all__ 显式声明，这样 ruff 的"未使用 import"检查知道这是有意的再导出，不会被
# --fix 悄悄删掉导致 contract.py 的 import 炸掉。
__all__ = [
    "authors_search_text",
    "first_author_sort_key",
    "FORMAT_FOR_EXTENSION",
    "ITEM_TYPES",
    "SUPPORTED_FORMATS",
    "BibFormatsError",
    "FileRef",
    "ParseError",
    "Person",
    "Record",
    "UnsupportedFormat",
    "parse",
    "parse_file_field",
    "parse_bibtex",
    "parse_csljson",
    "parse_ris",
    "serialize",
    "serialize_bibtex",
    "serialize_csljson",
    "serialize_ris",
    "format_file_field",
    "format_for_filename",
    "file_refs_of",
    "keywords_of",
    "with_file_refs",
    "with_keywords",
    "with_note_item",
]

SUPPORTED_FORMATS = frozenset({"ris", "bibtex", "csljson"})

#: 文件后缀 → 该按哪种格式解析。用户选了一个 `.bib` 文件，不该再让他在下拉里
#: 挑一次「这是 bibtex」。
#:
#: ★ 它和 `features/exporting.FORMAT_EXTENSIONS`（格式 → 下载文件叫什么后缀）
#: **不是同一个问题的两面**：那边一种格式只给一个后缀，这边要认**别名**
#: （`.bib` 和 `.bibtex` 都是 bibtex）。两边必须对得上这件事由
#: `features/exporting/tests` 钉着——caps 不许向上依赖，钉不到这边来。
FORMAT_FOR_EXTENSION = {
    "ris": "ris",
    "bib": "bibtex",
    "bibtex": "bibtex",
    "json": "csljson",
}


def format_for_filename(filename: str) -> str | None:
    """按文件名后缀判断该用哪种格式解析；认不出来回 `None`。

    ★ 回 `None` 而不是抛：一批文件里混进一个 `.txt`，该是**这一个**文件失败
    并说清原因，不是整批炸掉（失败隔离，和 `features/importing` 对单条记录的
    处理同一条规矩）。

    没有后缀的文件名一律回 `None`——不然一个叫 `bib` 的无后缀文件会被当成
    BibTeX。
    """
    _, dot, ext = filename.rpartition(".")
    if not dot:
        return None
    return FORMAT_FOR_EXTENSION.get(ext.strip().lower())


_PARSERS = {"ris": parse_ris, "bibtex": parse_bibtex, "csljson": parse_csljson}
_SERIALIZERS = {"ris": serialize_ris, "bibtex": serialize_bibtex, "csljson": serialize_csljson}


def parse(fmt: str, text: str) -> list[Record]:
    """按格式名分发到对应的解析器。`fmt` 是 `"ris"` / `"bibtex"` / `"csljson"` 之一。"""
    try:
        parser = _PARSERS[fmt]
    except KeyError:
        raise UnsupportedFormat(
            f"不支持的格式: {fmt!r}（支持: {sorted(SUPPORTED_FORMATS)}）"
        ) from None
    return parser(text)


def serialize(fmt: str, records: Sequence[Record]) -> str:
    """按格式名分发到对应的序列化器。"""
    try:
        serializer = _SERIALIZERS[fmt]
    except KeyError:
        raise UnsupportedFormat(
            f"不支持的格式: {fmt!r}（支持: {sorted(SUPPORTED_FORMATS)}）"
        ) from None
    return serializer(records)


# ── 文件命名用的占位词表 ───────────────────────────────────────────────────
#
# 给 `caps/template` 的方括号渲染器喂值用（`[firstauthor]_[year]_[title:40]`）。
#
# **这张表是唯一住处**：`features/uploading`（上传时重命名）、
# `features/exporting`（导出 ZIP 里的附件名）、设置页的 `?` 气泡（念给用户听）
# 三处都读它。原来前两处各有一份一字不差的拷贝——features 之间禁止互相 import
# （架构规则 4），所以同一段策略只能降到 caps 这一层才可能只有一份。
#
# 选键的原则：**`Record` 上拿得到、而且拼进文件名有意义**。所以没有
# `abstract`（几百字）、没有 `note`（用户自己写的）、没有 `month`/`day`
# （单独一个数字在文件名里没有意义，要日期就自己写 `[year]`）。

#: 哪种格式把「记录随身带的文件」写在哪个 `extra` 键里，以及怎么写。
#:
#:   - BibTeX：`file = {标题:包内路径:MIME}`，多个用 `;` 隔开（Zotero 的
#:     「Export Files」就是这个形状，编解码见 `parse_file_field`）；
#:   - RIS：`L1`，一个附件一行，**只有路径**，没有标题和 MIME；
#:   - CSL-JSON：**没有这个约定**，所以不在这张表里。Zotero 导 CSL JSON 时
#:     根本不带附件，这边也不编一个字段出来——编一个只有本项目认得的键，
#:     别的软件读到的是噪音，而我们自己也不会因此多认出一个附件。
_FILE_FIELD_FOR_FORMAT = {
    "bibtex": ("file", format_file_field),
    "ris": ("L1", lambda refs: [ref.path for ref in refs]),
}


#: RIS 放附件的标签：Zotero 把 PDF 写 `L1`、网页快照写 `L2`、其余写 `L4`，别的软件用 `L3`。
_RIS_FILE_TAGS = ("L1", "L2", "L3", "L4")
_NOT_A_FILE_RE = re.compile(r"(?:[a-z][a-z0-9+.-]+://|doi:|10\.\d{4,}/)", re.IGNORECASE)


def file_refs_of(record: Record) -> tuple[FileRef, ...]:
    """这条记录随身带的文件，按路径去重、按出现顺序。

    ★ 和 `keywords_of` 同一个理由：两种格式两个键名两种容器，而消费方
    （`app/pages/importing` 配对 zip 里的附件）手里只有一个 `Record`，
    未必知道它从哪种格式来。所以**一次读全部键**，答案只有这一个住处。

    RIS 的 `L1` 只给路径，所以那几条的 `title` / `media_type` 是空串——
    不编造：标题留空的后果是附件用原文件名，编错的后果是用户看到一个
    对不上的名字。
    """
    refs: list[FileRef] = []
    seen: set[str] = set()

    for ref in parse_file_field(record.extra.get("file") or ""):
        if ref.path not in seen:
            seen.add(ref.path)
            refs.append(ref)

    chunks: list[object] = []
    for tag in _RIS_FILE_TAGS:
        raw = record.extra.get(tag)
        chunks += raw if isinstance(raw, list | tuple) else [raw]
    for chunk in chunks:
        if not isinstance(chunk, str):
            continue
        path = chunk.strip()
        # 这几个标签也会放网页链接、`doi:`、EndNote 的 `internal-pdf://`，都不是能配对的文件
        if _NOT_A_FILE_RE.match(path):
            continue
        if path and path not in seen:
            seen.add(path)
            refs.append(FileRef(path=path))
    return tuple(refs)


def with_file_refs(record: Record, refs: Sequence[FileRef], fmt: str) -> Record:
    """返回一份把 `refs` 按 `fmt` 的约定写进 `extra` 的记录。

    `fmt` 没有附件约定（CSL-JSON）或者 `refs` 是空的 → **原样返回**。
    """
    field = _FILE_FIELD_FOR_FORMAT.get(fmt)
    if field is None or not refs:
        return record
    key, encode = field
    return replace(record, extra={**record.extra, key: encode(tuple(refs))})


#: 三个格式各自把关键词写在哪个 `extra` 键里：BibTeX 的 `keywords = {a, b}`、
#: RIS 的 `KW  - a`（可以重复，所以解出来是个 list）、CSL-JSON 的
#: `"keyword": "a, b"`。
#:
#: ★ 为什么是**读一个函数**而不是给 `Record` 加一个 `keywords` 字段：
#: `extra` 的契约就是「没认出来的字段按原名原样留着」，而三个格式的关键词
#: 今天**都能正常往返**（解进来、写回去、再解一遍，三份都一字不差）。把它
#: 从 `extra` 里挪出来等于要重写三条序列化路径，拿一个正在正常工作的往返去
#: 冒险，换来的只是同一个答案换个地方放。
#:
#: 真正要治的病是「这条记录的关键词有哪些」这个**答案**原来没有住处——
#: 消费方（`features/importing` 把 Zotero 的 keywords 变成标签）得自己认识
#: 三种键名和两种容器。现在它只问这一个函数。
_KEYWORD_EXTRA_KEYS = ("keywords", "KW", "keyword")

#: 一个键里塞多个关键词时的分隔符。Zotero 写 `, `，有些工具写 `; `，
#: 两种都认——猜错的代价是把 `a; b` 当成一个标签，而那个标签谁也搜不到。
_KEYWORD_SEPARATORS = ",;"


def keywords_of(record: Record) -> tuple[str, ...]:
    """这条记录的关键词，去重后按出现顺序。

    三种格式的键名和容器都不一样（见 `_KEYWORD_EXTRA_KEYS`），所以**一次读
    全部三个键**：调用方手里只有一个 `Record`，未必知道它是从哪种格式来的
    （合并过的、zip 里的都是）。三个键在同一条记录上同时出现不会打架——
    同名的在去重那一步并成一个。

    空白、空串一律丢掉；不做大小写归一化（那是"算不算同一个标签"的问题，
    答案在 `domain/tags.canonical_tag_key`，不在这儿）。
    """
    out: list[str] = []
    seen: set[str] = set()
    for key in _KEYWORD_EXTRA_KEYS:
        # 只有 BibTeX 的 `keywords` 是 LaTeX 写法；`extra` 按约定留着原样，所以在这里还原
        decode = latex.to_text if key == "keywords" else str
        raw = record.extra.get(key)
        if raw is None:
            continue
        chunks = list(raw) if isinstance(raw, list | tuple) else [raw]
        for chunk in chunks:
            if not isinstance(chunk, str):
                continue
            piece = chunk
            for separator in _KEYWORD_SEPARATORS[1:]:
                piece = piece.replace(separator, _KEYWORD_SEPARATORS[0])
            for name in piece.split(_KEYWORD_SEPARATORS[0]):
                name = decode(name).strip()
                if name and name not in seen:
                    seen.add(name)
                    out.append(name)
    return tuple(out)


#: 哪种格式把关键词写在哪个键、怎么写。
_KEYWORD_FIELD_FOR_FORMAT = {
    "bibtex": ("keywords", lambda names: ", ".join(latex.from_text(n) for n in names)),
    "ris": ("KW", list),
    "csljson": ("keyword", ", ".join),
}


def with_keywords(record: Record, names: Sequence[str], fmt: str) -> Record:
    """`keywords_of` 的逆：把标签按 `fmt` 的约定写进 `extra`。

    名字里的逗号分号在 BibTeX/CSL 里是分隔符，没有转义写法，换成空格——不换的话一个标签
    到对面会裂成两个。
    """
    if not names:
        return record
    key, encode = _KEYWORD_FIELD_FOR_FORMAT[fmt]
    if fmt != "ris":
        names = [" ".join(re.sub(r"[,;]", " ", n).split()) for n in names]
    return replace(record, extra={**record.extra, key: encode(names)})


def with_note_item(record: Record, text: str | None) -> Record:
    """用户单独写的笔记，BibTeX 里写成 `annote`——Zotero 会把它导成一条笔记（`note` 则进「其他」栏）。"""
    if not text or not text.strip():
        return record
    return replace(record, extra={**record.extra, "annote": latex.from_text(text.strip())})


#: 占位名 → 一句人话。**顺序就是设置页上列出来的顺序**，所以按"最常用的在前"排。
NAMING_KEY_HINTS = {
    "firstauthor": "第一作者的姓",
    "year": "年份",
    "title": "标题",
    "journal": "期刊/书名的短名（没有短名就用全称）",
    "journalfull": "期刊/书名的全称（没有全称就用短名）",
    "authors": "全部作者的姓，`[authors:3]` 是前三个",
    "lastauthor": "末位作者的姓",
    "volume": "卷",
    "issue": "期",
    "pages": "页码",
    "publisher": "出版方",
    "itemtype": "条目类型（journal_article / book …）",
}

#: 允许出现在命名模板里的占位名。`caps/template.validate_bracket_template`
#: 拿它做白名单——用户填错字段名时**在保存那一刻**就拒绝，而不是等到几天后
#: 上传附件时才发现名字不对。
NAMING_KEYS = tuple(NAMING_KEY_HINTS)


def _person_name(person: Person | None) -> str | None:
    """一个人在文件名里用什么写法：姓，没有姓就用整串（机构作者 / 解析器拆不开的）。

    和 `first_author_sort_key` 的取值降级**刻意一致**（那边是排序键、这边是
    文件名，但"这个人身上最像姓的东西是什么"只该有一个答案）。
    """
    if person is None:
        return None
    name = person.family or person.literal or person.given or None
    return _strip_initials(name) if name else None


#: 姓后面跟的名字缩写（PubMed esummary 的 `Chen K`、`Smith JA` 那种）。
_TRAILING_INITIALS = re.compile(r"^(.+?)\s+[A-Z]{1,3}$")


def _strip_initials(name: str) -> str:
    """`Chen K` → `Chen`。文件名只要姓；缩写是旧数据（esummary 那条路）或解析器
    没拆开的残留。整串全大写的机构缩写（`WHO`）没有空格前缀，不会被误伤。"""
    match = _TRAILING_INITIALS.match(name.strip())
    return match.group(1) if match else name


def naming_values(record: Record) -> dict[str, object]:
    """把一条记录摊成 `NAMING_KEYS` 那张表的值，喂给方括号渲染器。

    **取不到的值一律给 `None`**，让 `render_bracket(..., on_missing="empty")`
    渲染成空——不在这里编 `unknown`/`nd`/`untitled` 这类占位词。理由：
    12 个键里大半（卷、期、页码、出版方）压根没有合适的占位词，而"有几个键会
    被编出假值、剩下的渲染成空"是没人猜得到的规则。整条渲染结果为空怎么办是
    **调用方**的事（`features/uploading` 退回用原始文件名）。

    `authors` 给的是元组，`caps/template` 会按 `:N` 取前 N 个再用分隔符连起来。
    """
    authors = tuple(name for name in (_person_name(p) for p in record.authors) if name)
    return {
        "firstauthor": authors[0] if authors else None,
        "lastauthor": authors[-1] if authors else None,
        "authors": authors or None,
        "year": record.year,
        "title": record.title,
        # 短名/全称各自可以退回用另一个，和两种引用样式的规矩一致（§29.1）：
        # Vancouver 要缩写、APA 要全称，同一条记录两种都得能出。
        "journal": record.container_title or record.container_title_full,
        "journalfull": record.container_title_full or record.container_title,
        "volume": record.volume,
        "issue": record.issue,
        "pages": record.pages,
        "publisher": record.publisher,
        "itemtype": record.item_type,
    }
