"""caps/searchquery：把搜索框里那一行字解析成结构化的查询。

纯函数，无状态、无 IO、无表，也**不认识任何数据库列**——它只负责"这一行字
里有哪些词、哪些是短语、哪些要排除、哪些限定了字段"，字段名到列的映射是
`domain/works` 的事。这条边界是刻意的：解析规则（用户打什么字）和存储
结构（有哪些列）是两件会各自变化的事。

语法照真实 Paperpile 的高级搜索面板（2026-10-20 核对）：

| 写法 | 意思 |
|---|---|
| `foo bar` | 两个词都要命中（AND） |
| `"foo bar"` | 作为一个整体命中（精确短语） |
| `-foo` / `-"foo bar"` | 不许命中 |
| `title:foo` / `title:"foo bar"` | 只在这个字段里找 |
| `-title:foo` | 这个字段里不许有 |

Paperpile 面板上还有 `@`（快速查找标签/文件夹/作者/期刊）和 `+`（在线检索），
那两个不是查询语法而是两种交互入口，不归本模块。

**没有 OR、没有括号**，刻意的：Paperpile 的面板上也没有。全 AND 的心智模型
("再加一个词就更窄")是搜索框的常识，引入优先级和括号就必须同时给用户一个
解释它们的地方，而那是另一种产品（高级查询构造器）。真要加，解析器这一层
扩起来不难——难的是 UI 和它带来的"为什么没搜到"问答。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: 认识的字段名。**本模块只认名字，不认识它们对应哪一列**——那是 domain 的事。
#: 两个刻意不在这里的名字，理由一样——**认了它只会让用户以为搜得到**：
#: · `pdf`：这个项目没有从 PDF 抽出来的全文（`features/pdf_reading` 只是查看器）；
#: · `note`：用户自己写的笔记在 `domain/notes` 的另一张表上，而"命中标题**或**
#:   笔记"是个跨 domain 的 OR，本页的筛选机制（候选集合取交集）表达不了。
#:   记录自带的备注（RIS 的 N1，存在 `works.note` 列）包含在不限定字段的搜索里。
FIELDS = ("title", "author", "year", "journal", "abstract")

#: 一行字最多拆出多少个条件。防的是有人粘进来一整段摘要——每个词都会变成一条
#: LIKE，几百条 AND 会让查询慢到不可用。超出的部分直接丢掉，不报错：搜索框
#: 不该因为输入太长就罢工。
MAX_TERMS = 24

_TOKEN = re.compile(
    r"""
    (?P<neg>-)?                      # 排除
    (?:(?P<field>[a-zA-Z]+):)?       # 字段限定
    (?:"(?P<phrase>[^"]*)"|(?P<word>\S+))
    """,
    re.VERBOSE,
)


@dataclass(frozen=True)
class Term:
    """一个条件。

    `field` 是 `FIELDS` 里的名字，或者 `None`（= 不限定字段，由调用方决定
    "不限定"覆盖哪些列）。`phrase=True` 表示它来自 `"..."`，调用方可以据此
    决定要不要按整体匹配——**本模块不做匹配，只告诉你用户是怎么写的**。
    """

    text: str
    field: str | None = None
    negated: bool = False
    phrase: bool = False


@dataclass(frozen=True)
class SearchQuery:
    """解析结果。`is_empty` 为真时调用方应该当"没有搜索条件"处理。"""

    terms: tuple[Term, ...] = field(default_factory=tuple)
    #: 解析时被忽略的东西，给页面提示用（比如 `pdf:` 这种认不出的字段名）。
    #: **不抛异常**：用户打错一个字段名时把整次搜索判成错误，比把它当普通词
    #: 搜一遍更糟——他会以为搜索坏了。
    ignored_fields: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_empty(self) -> bool:
        return not self.terms

    @property
    def positive(self) -> tuple[Term, ...]:
        return tuple(t for t in self.terms if not t.negated)

    @property
    def negative(self) -> tuple[Term, ...]:
        return tuple(t for t in self.terms if t.negated)


def parse_query(raw: str) -> SearchQuery:
    """把搜索框里那一行字解析成 `SearchQuery`。

    **任何输入都不抛异常。** 搜索框是用户一边想一边打的地方，半截的引号、
    孤零零一个减号、认不出的字段名都是正常中间状态，不是错误：

    - `"` 没配对 → 剩下那半截当普通词；
    - 光一个 `-` 或 `title:` 后面没东西 → 丢掉；
    - `foo:bar` 里 `foo` 不在 `FIELDS` 里 → **整个 `foo:bar` 当成一个普通词搜**，
      并把 `foo` 记进 `ignored_fields` 让页面能提一句。原样搜是对的：用户打的
      可能本来就是 `10.1038/nature:xxx` 这种带冒号的字符串。
    """
    terms: list[Term] = []
    ignored: list[str] = []
    for match in _TOKEN.finditer(raw or ""):
        if len(terms) >= MAX_TERMS:
            break
        negated = bool(match.group("neg"))
        name = (match.group("field") or "").lower() or None
        phrase = match.group("phrase")
        text = phrase if phrase is not None else (match.group("word") or "")
        text = text.strip()

        if name is not None and name not in FIELDS:
            # 认不出的字段名：把 `name:text` 整个当普通词，别把冒号吃掉。
            if name not in ignored:
                ignored.append(name)
            text = f"{name}:{text}" if text else name
            name = None
        if not text or set(text) <= {"-"}:
            # 光一个减号：正则回溯之后它会落进 word 组，不拦住的话会变成一条
            # 搜 "-" 的条件。用户打到一半（刚敲完减号）是常态。
            continue
        if text.endswith(":") and text[:-1].isalpha():
            # `title:` 后面还没打东西。搜字面量 "title:" 永远是 0 条，丢掉更像
            # 用户的本意。注意只丢**纯字母**前缀的，`10.1038/nature:` 这种不动。
            continue
        terms.append(Term(text=text, field=name, negated=negated, phrase=phrase is not None))
    return SearchQuery(terms=tuple(terms), ignored_fields=tuple(ignored))


def describe(query: SearchQuery) -> str:
    """一句人话，给页面显示"现在搜的是什么"。空查询返回空串。"""
    if query.is_empty:
        return ""
    parts = []
    for term in query.terms:
        piece = f'"{term.text}"' if term.phrase else term.text
        if term.field:
            piece = f"{term.field}={piece}"
        parts.append(("不含 " if term.negated else "") + piece)
    return " 且 ".join(parts)
