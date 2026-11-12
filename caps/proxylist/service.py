"""caps/proxylist：机构代理地址的静态清单 + 搜索。

**无表、无网络、不碰数据库**：一份随代码发布的 JSON 清单（`institutions.json`，
1002 条）加一个纯函数的模糊搜索。清单的来历、边界和维护办法写在 README.md 里。

这个 cap 只回答一个问题：「叫这个名字的学校，代理地址模板长什么样」。
**它不知道用户选了哪条**——那是 `domain/connections` 上 `kind="download_proxy"`
的一行（`features/fulltext` 负责挑哪条生效）。
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

#: 模板里代表「文章地址填这儿」的占位符。和 `features/fulltext.PROXY_PLACEHOLDER`
#: 是同一个约定（照 Paperpile 抄的），但两边刻意不互相 import：caps 不认识 features。
PLACEHOLDER = "$@"

DEFAULT_LIMIT = 30

_DATA_FILE = Path(__file__).with_name("institutions.json")


@dataclass(frozen=True)
class Institution:
    """清单里的一条。`alt` 是缩写/别名，很多条目没有，那就是空串。"""

    name: str
    alt: str
    template: str


@lru_cache(maxsize=1)
def _rows() -> tuple[Institution, ...]:
    raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    return tuple(Institution(name=name, alt=alt, template=tpl) for name, alt, tpl in raw)


def institution_count() -> int:
    """清单里一共多少条。设置页那张卡片拿它写「在 N 所学校里搜」。"""
    return len(_rows())


def _fold(text: str) -> str:
    """搜索用的归一化：大小写和变音符号都不该影响匹配。

    搜 `munchen` 要能找到 `München`、搜 `aland` 要能找到 `Åland`。和
    `caps/bibformats.first_author_sort_key` 是同一套做法（NFKD 之后丢掉组合字符）。
    """
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def search_institutions(query: str, *, limit: int = DEFAULT_LIMIT) -> list[Institution]:
    """按名字/缩写做子串匹配，最多回 `limit` 条。

    空 query = 回字母序的前 `limit` 条，当「随便翻翻」用（不是回空列表——
    一个点开就空白的选择框看不出它是个能搜的东西）。

    **名字开头命中的排在前面**：搜 `cal` 时「California ...」比
    「Technical University of Catalonia」更可能是你要的那个。
    """
    if limit <= 0:
        return []
    needle = _fold(query.strip())
    rows = _rows()
    if not needle:
        return list(rows[:limit])

    starts: list[Institution] = []
    contains: list[Institution] = []
    for row in rows:
        name = _fold(row.name)
        alt = _fold(row.alt)
        if name.startswith(needle) or (alt and alt.startswith(needle)):
            starts.append(row)
            if len(starts) >= limit:
                break
        elif needle in name or (alt and needle in alt):
            contains.append(row)
    return (starts + contains)[:limit]
