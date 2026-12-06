"""把 PDF 字节抽成**有序的文本块**，给下游做本地索引/检索用。

设计要点（和 `caps/fileprobe` 一个套路）：
  - **只认字节，不看文件名**。入口统一归一成可 seek 的二进制流，所以
    bytes / 路径 / 文件对象三种入口行为完全一致。
  - **内容坏了不崩，是答案不是异常**。扫描件（无文本层）、空口令加密、空 PDF、
    结构损坏——这些都是"这篇抽不出正文"的正常结果，返回**空块列表 + `has_text_layer=False`**，
    而不是抛异常。只有把非 PDF 字节硬塞进来（调用方的 bug，多半忘了先 `sniff`）才抛 `NotPdf`。
  - **按页 + 字符窗口切块**。每块落在**单独一页**内，`char_start/char_end` 是**该页文本**里的
    偏移（`page_text[char_start:char_end] == chunk.text`），所以页码永远诚实、坐标永远自洽。
    跨页语义切分留到以后（见 README「刻意裁剪」）；章节切分见下一条。
  - **章节标签是启发式的，认不出就是 `None`，不是硬切分**（2026-11-17，v1 的"不做 section"
    决定被推翻——纯关键词检索漏信息的风险被认为比"标题识别偶尔认错"更不可接受，
    见项目 handoff 的计划外记录）。按**整行**匹配常见 IMRaD 标题词（Abstract/
    Introduction/Methods/Results/Discussion/…），不靠字号——`pypdf.extract_text()`
    本来就不给字号信息，这里也没必要换库/加依赖去拿它（README 的"不为它引新库"
    仍然成立）。**宁可漏（标题没识别出来，块的 section 是 `None`）不可错**（把正文
    一句话误判成标题，后续按章节过滤会把真正相关的内容滤掉）——和模块一直强调的
    "内容坏了不崩，是答案不是异常"同一个脾气。
  - **策略当参数传**。块大小、重叠由调用方给（带默认值），cap 里不内置业务规则。
  - **hash 可复现**。对 `页|起|止|文本` 做 sha256，既稳定（不含时间戳/随机）又能区分
    正文里重复出现的同一段文字——两块文字相同但位置不同，hash 不撞。
"""

import hashlib
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from pypdf import PdfReader
from pypdf.errors import PyPdfError

# ── 默认切块策略（调用方可覆盖；cap 不内置业务规则，这里只是缺省值）──────────────

DEFAULT_CHUNK_SIZE = 1000
"""每块的目标字符数。对关键词检索来说，一千字上下的块够长能带上下文、又短到片段精准。"""

DEFAULT_OVERLAP = 200
"""相邻块的重叠字符数，避免正好切断一个短语导致两边都搜不到。必须 < chunk_size。"""

# ── 章节标题识别（启发式，见模块 docstring）──────────────────────────────────

#: 认得出的 canonical 章节名——给检索按章节过滤用，不是给人看的展示文案
#: （展示文案是调用方的事）。顺序有讲究：`results_and_discussion`（有些论文
#: 把这两节合并）必须排在单独的 `results?$`/`discussion$` 前面，否则"Results
#: and Discussion"会先被 `results?$` 那条正则吃掉一半（它要求整行匹配，
#: 其实不会被吃掉——但把合并写法单独列出来是更诚实的标签，不该假装它是纯
#: Results）。
_SECTION_HEADING_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"^abstract$", re.I), "abstract"),
    (re.compile(r"^(introduction|background)$", re.I), "introduction"),
    (re.compile(r"^results?\s+and\s+discussion$", re.I), "results_and_discussion"),
    (
        re.compile(
            r"^(materials?\s+and\s+methods|methods?|methodology"
            r"|experimental\s+(section|procedures?))$",
            re.I,
        ),
        "methods",
    ),
    (re.compile(r"^results?$", re.I), "results"),
    (re.compile(r"^discussions?$", re.I), "discussion"),
    (re.compile(r"^conclusions?$", re.I), "conclusion"),
    (re.compile(r"^(references|bibliography)$", re.I), "references"),
    (re.compile(r"^acknowledge?ments?$", re.I), "acknowledgements"),
    (re.compile(r"^supplementary(\s+(materials?|information|data))?$", re.I), "supplementary"),
)

#: 标题前常见的编号前缀——"1.", "2)", "III.", "3.1" 这类。先剥掉再去匹配上面
#: 那张表，不然"2. Methods"永远匹配不上`methods?$`。数字/罗马数字组后面跟
#: 的括号和点都是可选的、也可能都没有，三种写法（"2."/"2)"/"(2)"）都要接住。
_HEADING_NUMBERING_RE = re.compile(r"^\s*\(?(\d+(\.\d+)*|[ivxIVX]+)\)?\.?\s+")


def _canonical_section(line: str) -> str | None:
    """这一行是不是一个认得出的标题行？整行（去掉编号前缀后）和某个 canonical
    名字的词表完全匹配才算认得出——**不是子串匹配**，"This section discusses
    the Methods used" 这种句子不会被误判成标题行。认不出返回 `None`。
    """
    candidate = line.strip()
    if not candidate:
        return None
    stripped_numbering = _HEADING_NUMBERING_RE.sub("", candidate)
    for pattern, name in _SECTION_HEADING_PATTERNS:
        if pattern.match(stripped_numbering):
            return name
    return None


def _section_transitions(page_text: str) -> list[tuple[int, str]]:
    """扫一遍这页每一行，找出认得出的标题行，记下它在**本页文本**里的字符
    偏移（和标题行本身的 canonical 名字）。按偏移升序排列——切块时拿"最后一个
    偏移 <= 块起点"的那条当这块的 section（`_chunk_page` 用双指针推进，靠的
    就是这里保证的升序）。
    """
    transitions: list[tuple[int, str]] = []
    offset = 0
    for line in page_text.split("\n"):
        section = _canonical_section(line)
        if section is not None:
            transitions.append((offset, section))
        offset += len(line) + 1  # +1 补回 split 吃掉的那个 "\n"
    return transitions


# ── 对外 DTO ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Chunk:
    """一页正文里的一段连续文本。坐标自洽：`page_text[char_start:char_end] == text`。"""

    text: str
    """块内文本。已 strip 两端空白，但保留内部换行/空格。"""

    page: int
    """1 起的页码。块不跨页，所以这个页码是精确的。"""

    char_start: int
    """块首在**该页**抽出文本里的字符偏移（含）。"""

    char_end: int
    """块尾在该页文本里的字符偏移（不含）。"""

    hash: str
    """`sha256(f"{page}|{char_start}|{char_end}|{text}")` 的十六进制。稳定、且按位置唯一。"""

    section: str | None
    """这块所在的章节——`abstract`/`introduction`/`methods`/`results`/
    `results_and_discussion`/`discussion`/`conclusion`/`references`/
    `acknowledgements`/`supplementary` 之一，或者 `None`。**`None` 不是"这篇
    没有章节结构"，是"标题识别这个启发式没把握"**——没认出任何标题行的论文、
    排版奇怪认错的论文、这块之前压根没出现过标题行，都会落到 `None`，三种
    情况在这里分不开，调用方按章节过滤时得把 `None` 当"未知"处理，不是
    "确实不属于任何章节"。"""


@dataclass(frozen=True)
class PdfText:
    """一篇 PDF 的抽取结果。抽不出正文时 `chunks` 为空、`has_text_layer` 为 False——不崩。"""

    chunks: tuple[Chunk, ...]
    """按页码、再按页内偏移排好序的块。无文本层时为空元组。"""

    page_count: int | None
    """页数；结构坏到读不出来时为 None（区别于"读得出但 0 页"）。"""

    has_text_layer: bool
    """是否至少有一页抽出了非空白文本。False = 扫描件 / 空 / 读不出——复用 fileprobe 同一个信号。"""


class PdfTextError(Exception):
    """本模块所有异常的基类。"""


class NotPdf(PdfTextError):
    """塞进来的字节头部不是 `%PDF-`。这是调用方的 bug（多半忘了先 sniff），不是内容问题。"""

    def __init__(self) -> None:
        super().__init__("内容不是 PDF（头部没有 %PDF-）；请先 caps.fileprobe.sniff 确认再抽文本")


# ── 输入归一（和 fileprobe 同款，不跨 cap import，自己留一份）────────────────────

def _as_stream(source: bytes | bytearray | str | os.PathLike | BinaryIO) -> tuple[BinaryIO, bool]:
    """把三种入口归一成可 seek 的二进制流。

    Returns:
        (流, 是否由本函数打开——需要调用方关闭)
    """
    if isinstance(source, bytes | bytearray):
        return io.BytesIO(bytes(source)), True
    if isinstance(source, str | os.PathLike):
        return Path(source).open("rb"), True
    if not (hasattr(source, "read") and hasattr(source, "seek")):
        raise TypeError("source 必须是 bytes、路径，或可 seek 的二进制流")
    if not source.seekable():
        raise ValueError("流不可 seek；请先缓冲到 bytes 或落盘后再传进来")
    return source, False


# ── 对外入口 ───────────────────────────────────────────────────────────────

def extract_chunks(
    source: bytes | bytearray | str | os.PathLike | BinaryIO,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_OVERLAP,
) -> PdfText:
    """把 PDF 抽成有序文本块。

    Args:
        source: PDF 的 bytes、文件路径，或可 seek 的二进制流。**文件名不参与判定。**
        chunk_size: 每块目标字符数（> 0）。
        overlap: 相邻块重叠字符数（>= 0 且 < chunk_size）。

    Returns:
        PdfText。扫描件 / 加密读不出 / 空 / 结构损坏都返回**空块 + has_text_layer=False**，
        不抛异常。

    Raises:
        NotPdf: 字节头部不是 PDF。
        TypeError / ValueError: source 类型不对，或 chunk_size/overlap 非法。
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须为正")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap 必须 >= 0 且 < chunk_size")

    stream, owned = _as_stream(source)
    try:
        stream.seek(0)
        if not stream.read(5).startswith(b"%PDF-"):
            raise NotPdf
        stream.seek(0)
        return _extract(stream, chunk_size, overlap)
    finally:
        if owned:
            stream.close()


# ── 内部实现 ───────────────────────────────────────────────────────────────

_EMPTY = PdfText(chunks=(), page_count=None, has_text_layer=False)


def _extract(stream: BinaryIO, chunk_size: int, overlap: int) -> PdfText:
    """已确认头部是 PDF；读不下去就退回空结果，不往上抛。"""
    try:
        reader = PdfReader(stream)
    except (PyPdfError, OSError, ValueError):
        return _EMPTY

    if reader.is_encrypted:
        # 空口令加密很常见（只为限制打印），试一下就能继续读；试不开当作没有正文
        try:
            reader.decrypt("")
        except (PyPdfError, NotImplementedError, ValueError):
            return _EMPTY

    try:
        pages = list(reader.pages)
    except (PyPdfError, OSError, ValueError, KeyError):
        return _EMPTY

    chunks: list[Chunk] = []
    current_section: str | None = None
    for page_index, page in enumerate(pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except (PyPdfError, OSError, ValueError, KeyError):
            page_text = ""
        page_chunks, current_section = _chunk_page(
            page_text, page_index, chunk_size, overlap, current_section
        )
        chunks.extend(page_chunks)

    return PdfText(
        chunks=tuple(chunks),
        page_count=len(pages),
        has_text_layer=bool(chunks),
    )


def _chunk_page(
    page_text: str, page: int, chunk_size: int, overlap: int, current_section: str | None
) -> tuple[list[Chunk], str | None]:
    """把一页文本按字符窗口+重叠切块。全空白的窗口跳过，不产出空块。

    坐标落在**本页文本**里：strip 掉窗口两端空白后，把 char_start/char_end 收到
    去掉空白后的实际位置，所以 `page_text[char_start:char_end] == chunk.text` 恒成立。

    `current_section` 是**进入这页之前**的章节（上一页最后一个标题行定的，
    可能是 `None`）——章节是跨页存续的状态，一篇论文的 Methods 常常跨好几页，
    中间那几页没有任何标题行，但块仍然属于 Methods，不能因为"这页没标题"就
    退回 `None`。返回值的第二项是**离开这页时**的章节，喂给下一页当
    `current_section`。

    每个块的 section 用双指针推进：`transitions` 按偏移升序（`_section_transitions`
    保证），块的 `char_start` 也随 `start` 单调不减，所以不需要每块都从头扫一遍
    `transitions`——指针只会前进，不会回退。
    """
    transitions = _section_transitions(page_text)
    step = chunk_size - overlap
    out: list[Chunk] = []
    start = 0
    n = len(page_text)
    section = current_section
    transition_index = 0
    while start < n:
        window = page_text[start : start + chunk_size]
        stripped = window.strip()
        if stripped:
            lead = len(window) - len(window.lstrip())
            char_start = start + lead
            char_end = char_start + len(stripped)
            while transition_index < len(transitions) and transitions[transition_index][0] <= char_start:
                section = transitions[transition_index][1]
                transition_index += 1
            out.append(
                Chunk(
                    text=stripped,
                    page=page,
                    char_start=char_start,
                    char_end=char_end,
                    hash=_hash(page, char_start, char_end, stripped),
                    section=section,
                )
            )
        start += step
    return out, section


def _hash(page: int, char_start: int, char_end: int, text: str) -> str:
    key = f"{page}|{char_start}|{char_end}|{text}".encode()
    return hashlib.sha256(key).hexdigest()
