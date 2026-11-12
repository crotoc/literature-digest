"""caps/searchquery 的对外表面。外部只许 import 这里的东西。

纯解析，无状态、无 IO、无表。
"""

from caps.searchquery.service import FIELDS, MAX_TERMS, SearchQuery, Term, describe, parse_query

__all__ = ["FIELDS", "MAX_TERMS", "SearchQuery", "Term", "describe", "parse_query"]
