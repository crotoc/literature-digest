"""features/pdf_index 的对外表面。外部只许 import 这里的东西。"""

from features.pdf_index.service import (
    BULK_INDEX_TRANSITIONS,
    INDEXABLE_CONTENT_TYPES,
    JOB_KIND_BULK_INDEX,
    JOB_KIND_INDEX_ITEM,
    BulkIndexOutcome,
    BulkIndexResult,
    IndexResult,
    enqueue_bulk_index,
    find_main_pdf_for_index,
    index_attachment,
    index_is_stale,
    run_bulk_index_job,
    search_work,
)

__all__ = [
    "BULK_INDEX_TRANSITIONS",
    "INDEXABLE_CONTENT_TYPES",
    "JOB_KIND_BULK_INDEX",
    "JOB_KIND_INDEX_ITEM",
    "BulkIndexOutcome",
    "BulkIndexResult",
    "IndexResult",
    "enqueue_bulk_index",
    "find_main_pdf_for_index",
    "index_attachment",
    "index_is_stale",
    "run_bulk_index_job",
    "search_work",
]
