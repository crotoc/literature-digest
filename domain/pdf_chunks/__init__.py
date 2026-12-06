"""domain/pdf_chunks。详见 contract.py。"""

from domain.pdf_chunks.contract import (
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
