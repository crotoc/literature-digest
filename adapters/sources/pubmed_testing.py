"""测试用：把 esummary 形状的假数据写成 `efetch` 会回的 XML（`lookup_by_pmids` 解析的那种）。"""

from __future__ import annotations

from xml.sax.saxutils import escape

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _article(pmid: str, summary: dict) -> str:
    year, month, day = (str(summary.get("pubdate", "")).split() + ["", "", ""])[:3]
    date = (f"<Year>{year}</Year>" if year else "") + (
        f"<Month>{month}</Month>" if month in _MONTHS else "") + (f"<Day>{day}</Day>" if day else "")
    authors = ""
    for author in summary.get("authors", []):
        family, _, initials = author.get("name", "").rpartition(" ")
        authors += f"<Author><LastName>{escape(family or initials)}</LastName><Initials>{initials}</Initials></Author>"
    ids = "".join(
        f'<ArticleId IdType="{escape(i["idtype"])}">{escape(i["value"])}</ArticleId>'
        for i in summary.get("articleids", []))
    return (
        f"<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>"
        f"<Journal><JournalIssue><Volume>{escape(summary.get('volume', ''))}</Volume>"
        f"<Issue>{escape(summary.get('issue', ''))}</Issue><PubDate>{date}</PubDate></JournalIssue>"
        f"<Title>{escape(summary.get('fulljournalname', ''))}</Title></Journal>"
        f"<ArticleTitle>{escape(summary.get('title', ''))}</ArticleTitle>"
        f"<Pagination><MedlinePgn>{escape(summary.get('pages', ''))}</MedlinePgn></Pagination>"
        f"<Abstract><AbstractText>An abstract for {pmid}.</AbstractText></Abstract>"
        f"<AuthorList>{authors}</AuthorList></Article></MedlineCitation>"
        f"<PubmedData><ArticleIdList><ArticleId IdType=\"pubmed\">{pmid}</ArticleId>{ids}</ArticleIdList></PubmedData>"
        f"</PubmedArticle>"
    )


def efetch_xml(summaries: dict) -> str:
    """`summaries`: `{pmid: esummary 条目}`；带 `error` 的条目等于查不到。"""
    body = "".join(_article(pmid, s) for pmid, s in summaries.items()
                   if isinstance(s, dict) and "error" not in s)
    return f'<?xml version="1.0"?><PubmedArticleSet>{body}</PubmedArticleSet>'


__all__ = ["efetch_xml"]
