"""给一条记录里写的附件路径，在一堆现有文件里找出它是哪一个。只比较路径，不碰文件。

**挂错比不挂糟**：不挂用户在报告里看得见，挂错要等他哪天点开才发现是别人的 PDF。所以只有
「路径对得上」才算数，光文件名一样只当提示，有两个一样好的候选就一个都不选。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

EXACT = "exact"            # 整条相对路径一致
SUFFIX = "suffix"          # 尾部至少两段一致，且只有一个
NAME = "name"              # 只有文件名一致：要用户点头
AMBIGUOUS = "ambiguous"    # 好几个一样像：不选
MISSING = "missing"

#: 这两种不用问用户
AUTOMATIC = frozenset({EXACT, SUFFIX})

_DRIVE_RE = re.compile(r"^[A-Za-z]:(?=/)")
_ZOTERO_KEY_RE = re.compile(r"(?:^|/)storage/([23456789A-NP-Z]{8})/[^/]+$")


@dataclass(frozen=True)
class Match:
    level: str
    path: str | None = None      # 选中的现有文件（原样的路径）；没选中是 None


def _clean(path: str) -> str:
    path = path.strip().replace("\\", "/")
    if path.lower().startswith("file://"):
        path = "/" + path[7:].lstrip("/")
    return path


def _segments(path: str) -> tuple[str, ...]:
    """比较用的写法。Mac 的文件名是 NFD（`ü` 拆成两个字符），所以统一 NFC；花括号 Zotero 写
    BibTeX 时会换成空格，两边都这么换。"""
    path = unicodedata.normalize("NFC", _DRIVE_RE.sub("", _clean(path)))
    path = re.sub(r"\s*[{}]+\s*", " ", path)
    return tuple(" ".join(seg.split()).casefold() for seg in path.split("/") if seg.strip() not in ("", "."))


def is_absolute(path: str) -> bool:
    cleaned = _clean(path)
    return cleaned.startswith("/") or bool(_DRIVE_RE.match(cleaned))


def basename(path: str) -> str:
    return _clean(path).rpartition("/")[2]


def zotero_key(path: str) -> str | None:
    """`…/storage/ABCD1234/x.pdf` 里那 8 位编号；Zotero 的 WebDAV 上这个附件就叫 `ABCD1234.zip`。"""
    match = _ZOTERO_KEY_RE.search(_clean(path))
    return match.group(1) if match else None


class FileIndex:
    """一批现有文件。建一次，查很多次。"""

    def __init__(self, paths: Iterable[str]) -> None:
        self._by_name: dict[str, list[tuple[tuple[str, ...], str]]] = {}
        for path in paths:
            segments = _segments(path)
            if segments:
                self._by_name.setdefault(segments[-1], []).append((segments, path))

    def match(self, wanted: str) -> Match:
        target = _segments(wanted)
        candidates = self._by_name.get(target[-1], []) if target else []
        if not candidates:
            return Match(MISSING)
        scored = [(_common_tail(target, segments), segments, path) for segments, path in candidates]
        best = max(score for score, _, _ in scored)
        winners = [(segments, path) for score, segments, path in scored if score == best]
        if len(winners) > 1:
            # 一条正好等于要找的、别的只是更深一层的同名目录：选正好相等的
            winners = [w for w in winners if w[0] == target] or winners
        if len(winners) > 1:
            return Match(AMBIGUOUS)
        path = winners[0][1]
        if not is_absolute(wanted) and best == len(target) and best > 1:
            return Match(EXACT, path)
        return Match(SUFFIX if best >= 2 else NAME, path)


def _common_tail(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    count = 0
    for x, y in zip(reversed(a), reversed(b), strict=False):
        if x != y:
            break
        count += 1
    return count
