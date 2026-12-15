"""BibTeX 格式的解析与序列化。

只实现"解析/写出一个条目的字段"这个子集：不支持 `@string` 宏展开、`@preamble`、
`@comment`、字符串拼接运算符 `#`、交叉引用（`crossref` 字段）。这些都是 BibTeX
完整语法里真实存在但 v1 用不到的部分——遇到 `@string`/`@preamble`/`@comment`
条目会被跳过而不是报错，因为它们在很多真实 .bib 文件里出现，跳过比直接拒绝
整个文件更有用。
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from caps.bibformats import latex
from caps.bibformats.record import (
    FORMAT_TYPE_KEYS,
    FileRef,
    ParseError,
    Person,
    Record,
    format_person,
    parse_person,
)

_ENTRY_START_RE = re.compile(r"@(\w+)\s*\{", re.IGNORECASE)

_BIBTEX_TYPE_TO_ITEM_TYPE = {
    "article": "journal_article",
    "book": "book",
    "inbook": "book_chapter",
    "incollection": "book_chapter",
    "inproceedings": "conference_paper",
    "conference": "conference_paper",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "techreport": "report",
    "unpublished": "preprint",
    "patent": "patent",
    "dataset": "dataset",
    "misc": "webpage",
    # BibLaTeX 的写法
    "online": "webpage",
    "thesis": "thesis",
    "report": "report",
}
_ITEM_TYPE_TO_BIBTEX_TYPE = {
    "journal_article": "article",
    "book": "book",
    "book_chapter": "incollection",
    "conference_paper": "inproceedings",
    "thesis": "phdthesis",
    "report": "techreport",
    "preprint": "unpublished",
    "patent": "patent",
    "dataset": "misc",
    "webpage": "misc",
}
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_CONSUMED_FIELDS = frozenset(
    {
        "author", "title", "year", "month", "pages", "publisher", "school", "institution",
        "journal", "booktitle", "volume", "number", "doi", "pmid", "isbn", "issn", "url",
        "urldate",
        "abstract", "language", "note",
        "date", "journaltitle", "issue", "annote", "annotation",
    }
)


def parse_bibtex(text: str) -> list[Record]:
    if not text.strip():
        return []

    records: list[Record] = []
    pos = 0
    length = len(text)

    while True:
        match = _ENTRY_START_RE.search(text, pos)
        if match is None:
            break
        entry_type = match.group(1).lower()
        body_start = match.end()

        depth = 1
        i = body_start
        while i < length and depth > 0:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        if depth != 0:
            raise ParseError(f"@{entry_type}{{...}} 条目括号不匹配，从偏移 {match.start()} 开始")

        body = text[body_start : i - 1]
        pos = i

        if entry_type in ("string", "preamble", "comment"):
            continue

        records.append(_record_from_entry(entry_type, body))

    return records


def _split_top_level(s: str, sep: str = ",") -> list[str]:
    """按 `sep` 切分，但不切开 `{}` 嵌套或 `"..."` 引号内的部分。"""
    parts: list[str] = []
    depth = 0
    in_quotes = False
    current: list[str] = []
    for ch in s:
        if ch == '"' and depth == 0:
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == "{":
            depth += 1
            current.append(ch)
        elif ch == "}":
            depth -= 1
            current.append(ch)
        elif ch == sep and depth == 0 and not in_quotes:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    if current or parts:
        parts.append("".join(current))
    return parts


def _unwrap_value(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == "{" and raw[-1] == "}":
        return raw[1:-1].strip()
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        return raw[1:-1].strip()
    return raw


def _split_authors(raw: str) -> list[str]:
    """按 ` and ` 切作者，不切开花括号里的（`{Barnes and Noble}` 是一个机构）。"""
    names, depth, start = [], 0, 0
    for match in re.finditer(r"[{}]|\s+and\s+", raw):
        token = match.group(0)
        if token == "{":
            depth += 1
        elif token == "}":
            depth -= 1
        elif depth == 0:
            names.append(raw[start:match.start()])
            start = match.end()
    names.append(raw[start:])
    return [name.strip() for name in names if name.strip()]


def _wrapped_in_one_group(text: str) -> bool:
    """整段被**同一对**花括号包着。`{A} x {B}` 首尾也是花括号，但不算。"""
    if not (text.startswith("{") and text.endswith("}")):
        return False
    depth = 0
    for i, ch in enumerate(text):
        depth += (ch == "{") - (ch == "}")
        if depth == 0:
            return i == len(text) - 1
    return False


def _person(raw: str) -> Person:
    """先还原重音（`M{\\"u}ller`），再交给 `parse_person`——它靠外层花括号认机构作者。"""
    text = latex.decode_commands(raw).strip()
    if not _wrapped_in_one_group(text):
        text = text.replace("{", "").replace("}", "")
    person = parse_person(text)
    return Person(*(None if part is None else latex.finish(part)
                    for part in (person.family, person.given, person.literal)))


def _parse_date(raw: str | None) -> tuple[int | None, int | None, int | None]:
    """BibLaTeX 的 `date`：`2021`、`2021-03`、`2021-03-04`，区间取开头。"""
    match = re.match(r"\s*(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?", raw or "")
    if match is None:
        return None, None, None
    year, month, day = (int(g) if g else None for g in match.groups())
    return year, month, day


#: Zotero 没有 PMID 字段，用户（和它的 PubMed 抓取器）写在「其他」里，导出时落进 `note`。
_PMID_IN_NOTE_RE = re.compile(r"\bPMID:\s*(\d{1,9})\b", re.IGNORECASE)


def _unescape_plain(text: str | None) -> str | None:
    """DOI / 网址里只可能有 `\\_` `\\%` 这类转义；别的一个字符都不动。"""
    return None if text is None else re.sub(r"\\([&%$#_])", r"\1", text)


def _record_from_entry(entry_type: str, body: str) -> Record:
    parts = _split_top_level(body)
    citekey = parts[0].strip() if parts else None
    citekey = citekey or None

    raw_fields: dict[str, str] = {}
    annotations: list[str] = []          # 一条文献有几条笔记 Zotero 就写几个 annote
    for part in parts[1:]:
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key = key.strip().lower()
        raw_fields[key] = _unwrap_value(value)
        if key in ("annote", "annotation"):
            annotations.append(raw_fields[key])

    item_type = _BIBTEX_TYPE_TO_ITEM_TYPE.get(entry_type, "journal_article")

    authors = ()
    if "author" in raw_fields:
        authors = tuple(_person(n) for n in _split_authors(raw_fields["author"]))

    title = latex.to_text(raw_fields.get("title"))
    year = int(raw_fields["year"]) if raw_fields.get("year", "").strip().isdigit() else None
    month = _parse_month(raw_fields.get("month"))
    date_year, date_month, day = _parse_date(raw_fields.get("date"))
    year, month = year or date_year, month or date_month
    pages = raw_fields["pages"].replace("--", "-") if "pages" in raw_fields else None

    publisher = raw_fields.get("publisher")
    if publisher is None:
        publisher = raw_fields.get("school") or raw_fields.get("institution")
    publisher = latex.to_text(publisher)

    extra = {"bibtex_type": entry_type}
    extra.update({k: v for k, v in raw_fields.items() if k not in _CONSUMED_FIELDS})

    container_title = latex.to_text(
        raw_fields.get("journal") or raw_fields.get("journaltitle") or raw_fields.get("booktitle"))
    # BibTeX 不分全称/缩写，所以 journal 只进短名这一个字段——不猜它是哪种。
    accessed_date = raw_fields.get("urldate")

    note = "\n\n".join(filter(None, (latex.to_text(t) for t in [raw_fields.get("note"), *annotations]))) or None
    pmid = raw_fields.get("pmid")
    if pmid is None and note and (found := _PMID_IN_NOTE_RE.search(note)):
        pmid = found.group(1)

    return Record(
        item_type=item_type,
        citekey=citekey,
        title=title,
        authors=authors,
        year=year,
        month=month,
        day=day,
        container_title=container_title,
        accessed_date=accessed_date,
        volume=raw_fields.get("volume"),
        issue=raw_fields.get("number") or raw_fields.get("issue"),
        pages=pages,
        publisher=publisher,
        doi=_unescape_plain(raw_fields.get("doi")),
        pmid=pmid,
        isbn=raw_fields.get("isbn"),
        issn=raw_fields.get("issn"),
        url=_unescape_plain(raw_fields.get("url")),
        abstract=latex.to_text(raw_fields.get("abstract")),
        language=raw_fields.get("language"),
        note=note,
        extra=extra,
    )


def _parse_month(raw: str | None) -> int | None:
    if not raw:
        return None
    raw = raw.strip().lower()
    if raw in _MONTHS:
        return _MONTHS[raw]
    if raw[:3] in _MONTHS:
        return _MONTHS[raw[:3]]
    try:
        return int(raw)
    except ValueError:
        return None


def serialize_bibtex(records: Sequence[Record]) -> str:
    return "\n".join(_serialize_one(r) for r in records)


def _author_out(person: Person) -> str:
    """机构作者要包一层花括号，不然 `World Health Organization` 会被读成一个姓 Organization 的人。"""
    if person.literal is not None:
        return "{" + latex.from_text(person.literal) + "}"
    return format_person(Person(*(None if part is None else latex.from_text(part)
                                  for part in (person.family, person.given))))


def _serialize_one(record: Record) -> str:
    extra = dict(record.extra)
    entry_type = extra.pop("bibtex_type", None) or _ITEM_TYPE_TO_BIBTEX_TYPE.get(
        record.item_type, "article"
    )
    for key in FORMAT_TYPE_KEYS:
        extra.pop(key, None)  # 别家格式的记号，不是真实的 BibTeX 字段
    citekey = record.citekey or "unknown"

    fields: list[tuple[str, str]] = []
    if record.authors:
        fields.append(("author", " and ".join(_author_out(a) for a in record.authors)))
    if record.title:
        fields.append(("title", latex.from_text(record.title)))

    is_conference_or_chapter = record.item_type in ("conference_paper", "book_chapter")
    # 写出时全称优先：BibTeX 的 journal 字段会被 bst 原样排版，而大多数样式
    # 期望的是拼全的刊名。
    container_out = record.container_title_full or record.container_title
    if container_out:
        key = "booktitle" if is_conference_or_chapter else "journal"
        fields.append((key, latex.from_text(container_out)))

    if record.year is not None:
        fields.append(("year", str(record.year)))
    if record.month is not None:
        fields.append(("month", str(record.month)))
    if record.volume:
        fields.append(("volume", record.volume))
    if record.issue:
        fields.append(("number", record.issue))
    if record.pages:
        pages = record.pages
        if "-" in pages and "--" not in pages:
            pages = pages.replace("-", "--")
        fields.append(("pages", pages))
    if record.publisher:
        fields.append(("publisher", latex.from_text(record.publisher)))
    if record.doi:
        fields.append(("doi", record.doi))
    if record.pmid:
        fields.append(("pmid", record.pmid))
    if record.isbn:
        fields.append(("isbn", record.isbn))
    if record.issn:
        fields.append(("issn", record.issn))
    if record.url:
        fields.append(("url", record.url))
    if record.accessed_date:
        fields.append(("urldate", record.accessed_date))
    if record.abstract:
        fields.append(("abstract", latex.from_text(record.abstract)))
    if record.language:
        fields.append(("language", record.language))
    if record.note:
        fields.append(("note", latex.from_text(record.note)))

    for key, value in extra.items():
        fields.append((key, str(value)))

    body = ",\n".join(f"  {key} = {{{value}}}" for key, value in fields)
    return f"@{entry_type}{{{citekey},\n{body}\n}}\n"


#: Zotero 的 `file = {...}` 用 `;` 分条、每条 `标题:路径:MIME`，
#: 三个分隔符（`\\` `:` `;`）在内容里出现时用反斜杠转义。
_FILE_FIELD_SEPARATORS = ";:"


def _split_escaped(text: str, separator: str) -> list[str]:
    """按 `separator` 切，跳过被反斜杠转义的那些分隔符。

    ★ **保留转义序列原样，不在这里解**。`file` 字段是**两层**分隔
    （先 `;` 分条、再 `:` 分段），第一层就把 `\\:` 解成 `:` 的话，第二层
    会拿着一个已经没有转义信息的字符串去切——`a\\:b:路径:MIME` 会裂成
    `a` / `b` / `路径`，标题和路径全错位，而且**没有任何一步会报错**
    （2026-10-26 实测踩到）。解转义统一放在最后一层。
    """
    out: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            buf.append(ch)
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == separator:
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return out


def _unescape(text: str) -> str:
    """解掉反斜杠转义。切完所有层之后才调（见 `_split_escaped`）。"""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def parse_file_field(value: str) -> tuple[FileRef, ...]:
    """解 Zotero 写的 `file` 字段。认不出形状的那一条**跳过**，不抛。

    ★ 为什么宽容：这个字段的值完全由别人的软件决定，而它只是"顺带能不能
    把附件也挂上"。一条畸形的记录不该让整个 `.bib` 导不进来——元数据本身
    是好的（失败隔离，和 `features/importing` 对单条记录同一条规矩）。

    只有**两段**（`路径:MIME`，某些版本的 Zotero 会省掉标题）也认；
    路径为空的那条丢掉——没有路径就无从去压缩包里找。
    """
    refs: list[FileRef] = []
    for chunk in _split_escaped(value, ";"):
        if not chunk.strip():
            continue
        parts = _split_escaped(chunk, ":")
        if len(parts) == 4 and re.fullmatch(r"\s*[A-Za-z]", parts[1]):
            # 老版本 Zotero 不转义盘符：`标题:E:\dir\x.pdf:MIME`，这里反斜杠也是原样的
            refs.append(FileRef(title=_unescape(parts[0]).strip(), path=f"{parts[1].strip()}:{parts[2]}",
                                media_type=_unescape(parts[3]).strip()))
            continue
        if len(parts) >= 3:
            title, path, media_type = parts[0], parts[1], parts[2]
        elif len(parts) == 2:
            title, path, media_type = "", parts[0], parts[1]
        else:
            continue
        path = _unescape(path).strip()
        if not path:
            continue
        refs.append(
            FileRef(
                title=_unescape(title).strip(),
                path=path,
                media_type=_unescape(media_type).strip(),
            )
        )
    return tuple(refs)


def format_file_field(refs) -> str:
    """`parse_file_field` 的逆。三个分隔符原样转义回去。"""

    def esc(text: str) -> str:
        out = text.replace("\\", "\\\\")
        for ch in _FILE_FIELD_SEPARATORS:
            out = out.replace(ch, "\\" + ch)
        return out

    return ";".join(f"{esc(r.title)}:{esc(r.path)}:{esc(r.media_type)}" for r in refs)
