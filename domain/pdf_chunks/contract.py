"""domain/pdf_chunks 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

from domain.pdf_chunks.service import (
    ChunkInput,
    PdfChunkDTO,
    RetrievalHit,
    clear_index,
    index_work,
    list_chunks_for_section,
    list_chunks_for_work,
    list_sections_for_work,
    search,
)

__all__ = [
    "ChunkInput",
    "PdfChunkDTO",
    "RetrievalHit",
    "clear_index",
    "index_work",
    "list_chunks_for_section",
    "list_chunks_for_work",
    "list_sections_for_work",
    "search",
]
