"""把 PDF 字节抽成**有序的文本块**，给下游做本地索引/检索用。

设计要点（和 `caps/fileprobe` 一个套路）：
  - **只认字节，不看文件名**。入口统一归一成可 seek 的二进制流，所以
    bytes / 路径 / 文件对象三种入口行为完全一致。
  - **内容坏了不崩，是答案不是异常**。扫描件（无文本层）、空口令加密、空 PDF、
    结构损坏——这些都是"这篇抽不出正文"的正常结果，返回**空块列表 + `has_text_layer=False`**，
    而不是抛异常。只有把非 PDF 字节硬塞进来（调用方的 bug，多半忘了先 `sniff`）才抛 `NotPdf`。
  - **按页 + 字符窗口切块**。每块落在**单独一页**内，`char_start/char_end` 是**该页文本**里的
    偏移（`page_text[char_start:char_end] == chunk.text`），所以页码永远诚实、坐标永远自洽。
    跨页语义切分、section 切分留到以后（见 README「刻意裁剪」）。
  - **策略当参数传**。块大小、重叠由调用方给（带默认值），cap 里不内置业务规则。
  - **hash 可复现**。对 `页|起|止|文本` 做 sha256，既稳定（不含时间戳/随机）又能区分
    正文里重复出现的同一段文字——两块文字相同但位置不同，hash 不撞。
"""

import hashlib
import io
import os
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
    for page_index, page in enumerate(pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except (PyPdfError, OSError, ValueError, KeyError):
            page_text = ""
        chunks.extend(_chunk_page(page_text, page_index, chunk_size, overlap))

    return PdfText(
        chunks=tuple(chunks),
        page_count=len(pages),
        has_text_layer=bool(chunks),
    )


def _chunk_page(page_text: str, page: int, chunk_size: int, overlap: int) -> list[Chunk]:
    """把一页文本按字符窗口+重叠切块。全空白的窗口跳过，不产出空块。

    坐标落在**本页文本**里：strip 掉窗口两端空白后，把 char_start/char_end 收到
    去掉空白后的实际位置，所以 `page_text[char_start:char_end] == chunk.text` 恒成立。
    """
    step = chunk_size - overlap
    out: list[Chunk] = []
    start = 0
    n = len(page_text)
    while start < n:
        window = page_text[start : start + chunk_size]
        stripped = window.strip()
        if stripped:
            lead = len(window) - len(window.lstrip())
            char_start = start + lead
            char_end = char_start + len(stripped)
            out.append(
                Chunk(
                    text=stripped,
                    page=page,
                    char_start=char_start,
                    char_end=char_end,
                    hash=_hash(page, char_start, char_end, stripped),
                )
            )
        start += step
    return out


def _hash(page: int, char_start: int, char_end: int, text: str) -> str:
    key = f"{page}|{char_start}|{char_end}|{text}".encode()
    return hashlib.sha256(key).hexdigest()
