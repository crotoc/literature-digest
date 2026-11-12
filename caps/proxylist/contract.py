"""caps/proxylist 的对外表面。外部只许 import 这里的东西。"""

from caps.proxylist.service import (
    DEFAULT_LIMIT,
    PLACEHOLDER,
    Institution,
    institution_count,
    search_institutions,
)

__all__ = [
    "DEFAULT_LIMIT",
    "PLACEHOLDER",
    "Institution",
    "institution_count",
    "search_institutions",
]
