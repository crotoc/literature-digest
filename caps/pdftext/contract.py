"""caps/pdftext 的对外表面。外部只许 import 这里的东西。

一个入口 `extract_chunks`，把 PDF 字节抽成有序文本块。无表、无网络、无 models.py。
"""

from caps.pdftext.service import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_OVERLAP,
    Chunk,
    NotPdf,
    PdfText,
    PdfTextError,
    extract_chunks,
)

__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_OVERLAP",
    "Chunk",
    "NotPdf",
    "PdfText",
    "PdfTextError",
    "extract_chunks",
]
