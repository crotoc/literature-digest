"""caps/bibformats 的共享记录模型。三种格式（RIS/BibTeX/CSL-JSON）解析出来的数据
都落到同一个 Record 上，序列化时再从同一个 Record 出发——这是三个格式解析器能
共用、而不是各写一套数据结构的前提。"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

# 三个格式解析器各自往 Record.extra 里存一个"原始类型值"（ris_type/bibtex_type/
# csl_type），用来让"解析再序列化回同一种格式"保留原文类型写法（比如 RIS 的
# CPAPER 不会被规范化成 CONF）。但这意味着一条从 RIS 解析出来的记录，它的 extra
# 里天然带着 "ris_type" 这个键——序列化成 BibTeX 时如果把 extra 剩下的内容照搬成
# 字段，就会在 .bib 文件里写出一个不存在的 "ris_type = {...}" 字段。三个序列化器
# 在把 extra 剩余内容当成"未知字段"吐出来之前，都要先排除这三个键。
FORMAT_TYPE_KEYS = frozenset({"ris_type", "bibtex_type", "csl_type"})

ITEM_TYPES = frozenset(
    {
        "journal_article",
        "preprint",
        "book",
        "book_chapter",
        "conference_paper",
        "thesis",
        "report",
        "patent",
        "dataset",
        "webpage",
        #: 2026-11-29 新增——NIH RePORTER 这类"资助项目"记录：有标题/摘要/
        #: 负责人，但不是能引用的出版物（没有 DOI/PMID，不会被任何引用
        #: 格式要求配一个作者+年份的 in-text citation）。和 `report`
        #: 刻意分开，不复用它——`report` 在 CSL 语境里指技术报告/白皮书
        #: 这类**已完成的出版物**，和"正在进行的资助项目"是不同的东西，
        #: 混在一起会让库里"按类型筛选"筛不出真正的区别。
        "grant",
    }
)


class BibFormatsError(Exception):
    """caps/bibformats 所有异常的基类。"""


class ParseError(BibFormatsError):
    """输入文本不符合该格式的语法（括号不匹配、JSON 格式错误等）。"""


class UnsupportedFormat(BibFormatsError):
    """`parse()`/`serialize()` 被传入一个不在 `SUPPORTED_FORMATS` 里的格式名。"""


@dataclass(frozen=True)
class Person:
    """一个作者/编者。`literal` 用于机构作者或解析器没法可靠拆分姓名时的兜底——
    三者不是互斥的互斥量，但正常情况下调用方应该只看 `literal is not None` 还是
    `family`/`given` 这一组。"""

    family: str | None = None
    given: str | None = None
    literal: str | None = None


@dataclass(frozen=True)
class FileRef:
    """记录**随身带的一个文件**：Zotero 导出时 `file = {...}` 里的一项。

    放在共用模型这一层（而不是某个 parser 里），是因为**读和写在两个不同的
    feature 里**：`features/importing` 要读它去 zip 里取字节，
    `features/exporting` 要写它好让导出的包能再导回来。而 features 之间
    禁止互相 import——不下沉到这儿就得抄两份，必然漂。

    各格式的编解码在各自的 parser 里（BibTeX 的 `file`、RIS 的 `L1` 形状
    完全不一样）；这里只定"一个随身文件有哪三件事"。

    `path` 是**压缩包内的相对路径**，也可能是导出那台机器上的绝对路径
    （用户没勾 Export Files 的时候 Zotero 写的就是绝对路径）——这里不判断，
    对不上就是对不上，由调用方报给用户。
    """

    title: str = ""
    path: str = ""
    media_type: str = ""


@dataclass(frozen=True)
class Record:
    """一条文献记录，三种格式的解析器和序列化器共用的中间表示。

    字段选取原则：只建模三种格式**共有且语义明确**的部分；某个格式特有、或者
    这里拿不准语义的字段，落进 `extra`（按原始格式的字段名做 key），解析器之间
    不互通，但至少不会在"解析再序列化回同一种格式"时静默丢数据。
    """

    item_type: str = "journal_article"
    citekey: str | None = None
    title: str | None = None
    authors: tuple[Person, ...] = ()
    year: int | None = None
    month: int | None = None
    day: int | None = None
    container_title: str | None = None
    #: 期刊/书名的**全称**。短名在 `container_title`。
    #: Vancouver 要缩写、APA 要全称，同一条记录两种都得能出；只有一个名字的
    #: 时候它放在 `container_title`，这里是 None（不猜缩写的展开）。
    container_title_full: str | None = None
    volume: str | None = None
    issue: str | None = None
    pages: str | None = None
    publisher: str | None = None
    doi: str | None = None
    pmid: str | None = None
    isbn: str | None = None
    issn: str | None = None
    url: str | None = None
    abstract: str | None = None
    language: str | None = None
    note: str | None = None
    #: 访问日期（"哪天看到这个网页的"）。自由文本，可能只有年或年月——
    #: 三种格式给过来的形态不统一，用户手填也可能不完整。
    accessed_date: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)


def parse_person(raw: str) -> Person:
    """把一段原始姓名文本拆成 Person。约定（RIS 和 BibTeX 的单个作者字段共用）：
    - 整体被 `{}` 包住 → 机构作者，整段进 `literal`，不拆
    - 含逗号 → "Family, Given"
    - 不含逗号但有空格 → 最后一个词当 family，前面全部当 given（常见英文名启发式，
      对 "John van der Berg" 这类多词 given name 不保证正确，这是启发式的已知局限）
    - 单个词、没有逗号没有空格 → 当成 literal（没法判断是姓是名）
    """
    raw = raw.strip()
    if raw.startswith("{") and raw.endswith("}") and len(raw) >= 2:
        return Person(literal=raw[1:-1].strip())
    if "," in raw:
        family, given = raw.split(",", 1)
        family = family.strip() or None
        given = given.strip() or None
        return Person(family=family, given=given)
    parts = raw.split()
    if len(parts) >= 2:
        return Person(given=" ".join(parts[:-1]), family=parts[-1])
    if parts:
        return Person(literal=parts[0])
    return Person(literal="")


def format_person(person: Person) -> str:
    """`parse_person` 的逆操作：统一格式化成 "Family, Given"（RIS/BibTeX 都认这个
    写法）。`literal` 优先于拆分字段——如果两者都设了（不应该发生，但防御一下），
    `literal` 更可信，因为它通常意味着"这是我们选择不拆的机构名"。"""
    if person.literal is not None:
        return person.literal
    if person.family and person.given:
        return f"{person.family}, {person.given}"
    return person.family or person.given or ""


def split_pages(pages: str | None) -> tuple[str | None, str | None]:
    """"100-110" → ("100", "110")；"100" → ("100", None)；None → (None, None)。
    给 RIS 的 SP/EP 两个独立字段用——CSL-JSON 和 BibTeX 都用一个 pages 字符串，
    只有 RIS 把起止页拆成两个 tag。"""
    if not pages:
        return None, None
    if "-" in pages:
        start, end = pages.split("-", 1)
        return start.strip() or None, end.strip() or None
    return pages.strip() or None, None


def join_pages(start: str | None, end: str | None) -> str | None:
    """`split_pages` 的逆操作。"""
    if start and end:
        return f"{start}-{end}"
    return start or end or None


def authors_search_text(authors: Sequence[Person]) -> str:
    """把作者列表压成一条可以 `ILIKE` 的可读串：`"Zhao, Qing; Wang, F"`。

    和 `first_author_sort_key` 的分工：那条给 `ORDER BY`，只取第一作者的姓，
    而且折叠过（casefold + 去变音符号）；这条给搜索，**全部作者、不折叠**。

    不折叠是刻意的：用户是照着卡片上看到的名字搜的。代价是搜 `Muller` 搜不到
    `Müller`——真要做到那一步得把查询词和这一列用同一个函数折叠，那是另一轮
    （而且会让这一列不再可读，排查问题时看不出存的是谁）。

    每个人按"能拿来找人的最像名字的东西"降级，和排序键同一套规则：
    `family, given` → `literal` → `given`。
    """
    pieces: list[str] = []
    for person in authors:
        if person.family:
            full = f"{person.family}, {person.given}".strip().rstrip(",")
            pieces.append(full if person.given else person.family)
        elif person.literal:
            pieces.append(person.literal)
        elif person.given:
            pieces.append(person.given)
    return "; ".join(pieces)


def first_author_sort_key(authors: Sequence[Person]) -> str:
    """把作者列表压成一条可以直接 `ORDER BY` 的字符串：**第一作者的姓**。

    这是"按作者排序"的全部定义（用户 2026-10-19 定的规则）。放在 caps 这一层
    是因为它是关于 `Person` 的纯计算，不涉及任何存储——`domain/works` 只负责在
    写入时把结果存进派生列。

    取哪个字段，按"这个人能拿来排序的最像姓的东西"降级：

    1. `family`——正常解析出来的姓。
    2. `literal`——机构作者（"World Health Organization"）或者解析器拆不开的
       整串名字。这时候整串就是排序依据，没有更好的选择。
    3. `given`——只有名没有姓的（少见，但 RIS 里真的有）。用它总比把这条记录
       甩到列表尽头好。

    归一化做两件事，都是为了**让顺序不依赖数据库的 collation**（SQLite 默认
    对非 ASCII 是逐字节比较，Postgres 看 locale，不归一化的话同一个库换个
    后端顺序就变了）：

    - `casefold()`：大小写不敏感。
    - 去掉变音符号（NFKD 之后丢掉组合字符）：`Ångström` 排在 A 里而不是 Z
      后面，`Müller` 和 `Muller` 挨着。这是图书馆目录的惯例排法。

    没有作者就返回空串——空串在升序里排最前面。这是诚实的位置（"不知道作者"
    确实不该假装排在某个字母里），而且用户点一下方向箭头就能把它们甩到末尾。
    """
    if not authors:
        return ""
    person = authors[0]
    raw = person.family or person.literal or person.given or ""
    return _fold_for_sort(raw)


def _fold_for_sort(raw: str) -> str:
    decomposed = unicodedata.normalize("NFKD", raw.strip())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold()
