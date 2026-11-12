"""caps/searchquery：搜索框那一行字的解析器。

对外表面和 contract.py 一致——这一层维护自己独立的一份显式再导出清单
（漏掉这里会在服务启动时报 ImportError，踩过）。
"""

from caps.searchquery.service import FIELDS, MAX_TERMS, SearchQuery, Term, describe, parse_query

__all__ = ["FIELDS", "MAX_TERMS", "SearchQuery", "Term", "describe", "parse_query"]
