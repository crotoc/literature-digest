"""caps/proxylist 的包入口。这里维护**自己独立的一份**显式再导出清单——
漏掉一个符号会在服务启动时报 ImportError（这个坑踩过，见计划 §8.4）。"""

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
