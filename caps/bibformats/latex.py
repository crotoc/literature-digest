r"""BibTeX 字段值里的 LaTeX 写法 ↔ 普通文本。

BibTeX 的字段值是一小段 LaTeX：`&` 要写成 `\&`，`<` 写成 `{\textless}`，非 UTF-8 导出的
`ü` 写成 `{\"u}`。不还原的话这些字符会原样进标题、进引用、进文件名；写出去不转义的话，
别的软件读到一个没配对的花括号，后面整个文件都错位。

只认 Zotero 会写的那些，加上常见的重音；不认识的命令**去掉花括号、命令名留着**，不猜。
"""

from __future__ import annotations

import re
import unicodedata

_COMBINING = {
    '"': "\u0308", "`": "\u0300", "'": "\u0301", "^": "\u0302", "~": "\u0303", "=": "\u0304",
    ".": "\u0307", "u": "\u0306", "v": "\u030c", "H": "\u030b", "c": "\u0327", "k": "\u0328",
    "r": "\u030a", "d": "\u0323", "b": "\u0331",
}
_SYMBOLS = {
    "textbar": "|", "textless": "<", "textgreater": ">", "textasciitilde": "~",
    "textasciicircum": "^", "textbackslash": "\\", "textendash": "–", "textemdash": "—",
    "textquoteleft": "‘", "textquoteright": "’", "textquotedblleft": "“", "textquotedblright": "”",
    "textregistered": "®", "texttrademark": "™", "textdegree": "°", "ss": "ß", "ae": "æ", "AE": "Æ",
    "oe": "œ", "OE": "Œ", "o": "ø", "O": "Ø", "aa": "å", "AA": "Å", "l": "ł", "L": "Ł", "i": "ı", "j": "ȷ",
}
#: 只管排版、去掉命令留下内容的
_WRAPPERS = "textit|textbf|textsc|emph|textrm|textsuperscript|textsubscript|mathrm|text"

#: Zotero 为了让花括号成对，给单个花括号配的隐形搭档
_PHANTOM_OPEN, _PHANTOM_CLOSE = r"\{\vphantom{\}}", r"\vphantom{\{}\}"

# 重音：`{\"u}` / `\"{u}` / `\"u` / `\c{c}` / `\v s`。字母命令后面必须有花括号或空格，
# 不然 `\cite` 会被当成「c 加 cedilla」。
_ACCENT_RE = re.compile(
    r"""\{\\(?:(["`'^~=.])\s*\{?(\\?[A-Za-z])\}?|([uvHckrdb])(?:\s*\{(\\?[A-Za-z])\}|\s+(\\?[A-Za-z])))\}"""
    r"""|\\(?:(["`'^~=.])\s*(?:\{(\\?[A-Za-z])\}|(\\?[A-Za-z]))|([uvHckrdb])\{(\\?[A-Za-z])\})""")
_SYMBOL_RE = re.compile(r"\{\\([A-Za-z]+)\s*\}|\\([A-Za-z]+)(?:\{\}|\s+|(?![A-Za-z]))")
_WRAPPER_RE = re.compile(rf"\\(?:{_WRAPPERS})\s*(?=\{{)")
_ESCAPED_RE = re.compile(r"\\([&%$#_{}])")

# 还原期间代替真花括号的占位（私用区字符），免得被当成分组去掉
_OPEN, _CLOSE = "\ue000", "\ue001"


def _accent(match: re.Match[str]) -> str:
    groups = [g for g in match.groups() if g is not None]
    mark, letter = groups[0], groups[1].lstrip("\\")
    return unicodedata.normalize("NFC", letter + _COMBINING[mark])


def _symbol(match: re.Match[str]) -> str:
    name = match.group(1) or match.group(2)
    return _SYMBOLS.get(name, match.group(0))


def decode_commands(text: str) -> str:
    """还原命令和转义，**分组花括号留着**（作者名要靠它认机构作者）。"""
    if "\\" not in text:
        return text
    text = text.replace(_PHANTOM_OPEN, _OPEN).replace(_PHANTOM_CLOSE, _CLOSE)
    text = text.replace(r"\{", _OPEN).replace(r"\}", _CLOSE)
    text = re.sub(r"\\([~^])\{\}", r"\1", text)
    text = _WRAPPER_RE.sub("", text)
    text = _ACCENT_RE.sub(_accent, text)
    text = _SYMBOL_RE.sub(_symbol, text)
    return _ESCAPED_RE.sub(r"\1", text)


def finish(text: str) -> str:
    """去掉分组花括号，再把真花括号放回来。和 `decode_commands` 配套用。"""
    return text.replace("{", "").replace("}", "").replace(_OPEN, "{").replace(_CLOSE, "}")


def to_text(text: str | None) -> str | None:
    return None if text is None else finish(decode_commands(text)).strip()


def _braces_balanced(text: str) -> bool:
    depth = 0
    for ch in text:
        depth += (ch == "{") - (ch == "}")
        if depth < 0:
            return False
    return depth == 0


#: ★ `<` `>` `|` 原样写，不写 `{\\textless}`：Zotero 自己导出时这么写，**导入时却不认**，标题里会
#: 留下 `\\textless`（2026-12-15 用 Zotero 10 实测）。`~` `^` 用 `\\~{}` 这种写法，LaTeX 和 Zotero 都认。
_OUT = {
    "\\": r"{\textbackslash}", "~": r"\~{}", "^": r"\^{}",
    "#": r"\#", "$": r"\$", "%": r"\%", "&": r"\&", "_": r"\_",
}


def from_text(text: str) -> str:
    """普通文本写成 BibTeX 字段值。`to_text` 的逆，而且花括号一定成对。"""
    pair = (r"\{", r"\}") if _braces_balanced(text) else (_PHANTOM_OPEN, _PHANTOM_CLOSE)
    table = {**_OUT, "{": pair[0], "}": pair[1]}
    return "".join(table.get(ch, ch) for ch in text)
