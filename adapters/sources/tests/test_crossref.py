import httpx
import pytest

from adapters.sources.crossref import CrossrefError, check, lookup_by_doi, search
from caps.bibformats import Person

# api.crossref.org 真实指向公网 IP，但单测不该依赖真实 DNS 查询——用一个固定
# IP 字面量当 resolve() 的返回值，和 caps/httpfetch 自己的测试用同一招。
_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _transport(status_code: int, body: dict | bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, dict):
            return httpx.Response(status_code, json=body)
        return httpx.Response(status_code, content=body)

    return httpx.MockTransport(handler)


CROSSREF_MESSAGE = {
    "DOI": "10.1038/s41586-019-1234-5",
    "type": "journal-article",
    "title": ["Attention Is All You Need Revisited"],
    "author": [
        {"family": "Vaswani", "given": "Ashish"},
        {"family": "Shazeer", "given": "Noam"},
    ],
    "container-title": ["Nature"],
    "volume": "573",
    "issue": "7774",
    "page": "100-110",
    "publisher": "Nature Publishing Group",
    "ISSN": ["0028-0836", "1476-4687"],
    "URL": "https://doi.org/10.1038/s41586-019-1234-5",
    "published-print": {"date-parts": [[2019, 9, 12]]},
    "abstract": "<jats:p>We propose a new architecture.</jats:p>",
}


def test_lookup_by_doi_parses_full_record():
    transport = _transport(200, {"status": "ok", "message": CROSSREF_MESSAGE})
    record = lookup_by_doi(
        "10.1038/s41586-019-1234-5", transport=transport, resolve=_FAKE_RESOLVE
    )

    assert record is not None
    assert record.item_type == "journal_article"
    assert record.title == "Attention Is All You Need Revisited"
    assert record.authors == (
        Person(family="Vaswani", given="Ashish"),
        Person(family="Shazeer", given="Noam"),
    )
    assert record.year == 2019
    assert record.month == 9
    assert record.day == 12
    assert record.container_title == "Nature"
    assert record.volume == "573"
    assert record.issue == "7774"
    assert record.pages == "100-110"
    assert record.publisher == "Nature Publishing Group"
    assert record.doi == "10.1038/s41586-019-1234-5"
    assert record.issn == "0028-0836"
    assert record.abstract == "We propose a new architecture."


def test_lookup_by_doi_returns_none_on_404():
    transport = _transport(404, b"not found")
    record = lookup_by_doi("10.9999/does-not-exist", transport=transport, resolve=_FAKE_RESOLVE)
    assert record is None


def test_lookup_by_doi_raises_on_server_error():
    transport = _transport(500, b"internal error")
    with pytest.raises(CrossrefError):
        lookup_by_doi("10.1038/whatever", transport=transport, resolve=_FAKE_RESOLVE)


def test_lookup_by_doi_institutional_author_without_family_given():
    message = {**CROSSREF_MESSAGE, "author": [{"name": "The Collaboration Group"}]}
    transport = _transport(200, {"status": "ok", "message": message})
    record = lookup_by_doi("10.1038/collab", transport=transport, resolve=_FAKE_RESOLVE)
    assert record.authors[0].literal == "The Collaboration Group"
    assert record.authors[0].family is None


def test_lookup_by_doi_url_encodes_doi():
    seen_paths = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # `.path` 是 httpx 解码后给人看的属性，验证"有没有被编码"要看
        # `.raw_path`（原始字节，保留 %2F，不会被解码回 "/"）。
        seen_paths["raw_path"] = bytes(request.url.raw_path)
        return httpx.Response(200, json={"status": "ok", "message": CROSSREF_MESSAGE})

    # DOI 本身含 "/"，必须被编码成 %2F，不能被当成多段路径
    lookup_by_doi(
        "10.1038/s41586-019-1234-5",
        transport=httpx.MockTransport(handler),
        resolve=_FAKE_RESOLVE,
    )
    assert b"%2F" in seen_paths["raw_path"]


def test_check_fails_on_server_error():
    transport = _transport(500, b"internal error")
    result = check(None, transport=transport, resolve=_FAKE_RESOLVE)
    assert result.ok is False


# ── search ───────────────────────────────────────────────────────────────


def _search_payload(items: list[dict]) -> dict:
    return {"status": "ok", "message": {"items": items, "total-results": len(items)}}


def test_search_returns_doi_record_pairs():
    transport = _transport(200, _search_payload([CROSSREF_MESSAGE]))
    results = search("attention is all you need", transport=transport, resolve=_FAKE_RESOLVE)

    assert len(results) == 1
    doi, record = results[0]
    assert doi == "10.1038/s41586-019-1234-5"
    assert record.title == "Attention Is All You Need Revisited"


def test_search_skips_items_without_doi():
    item_without_doi = {k: v for k, v in CROSSREF_MESSAGE.items() if k != "DOI"}
    transport = _transport(200, _search_payload([item_without_doi]))
    results = search("query", transport=transport, resolve=_FAKE_RESOLVE)
    assert results == []


def test_jats_abstract_becomes_readable_text():
    """★ 真实事故：Crossref 摘要是 JATS——旧版只剥标签，库里留下「Abstract」开头、
    小节标题和正文粘在缩进换行里、`&amp;`/`&lt;` 原样显示的"摘要"。"""
    from adapters.sources.crossref import _strip_jats, clean_text, tidy_stored_abstract

    raw = (
        "<jats:title>Abstract</jats:title>\n <jats:sec>\n <jats:title>Background</jats:title>\n"
        "  <jats:p>Fine-mapping &amp; H&amp;E <jats:italic>APOE</jats:italic> AUC &lt; 0.7.</jats:p>"
        "</jats:sec><jats:sec><jats:title>Methods</jats:title><jats:p>We did.</jats:p></jats:sec>"
    )
    assert _strip_jats(raw) == "Background: Fine-mapping & H&E APOE AUC < 0.7.\n\nMethods: We did."
    assert _strip_jats("<jats:p>We propose.</jats:p>") == "We propose."
    assert clean_text("Atlas of\n  <i>APOE-ε4</i>\n carriers &amp; more") == "Atlas of APOE-ε4 carriers & more"

    stored = "Abstract\n     \n     Background\n     Fine-mapping is key.\n     Methods\n     We did &lt; 3."
    assert tidy_stored_abstract(stored) == "Background: Fine-mapping is key.\n\nMethods: We did < 3."
    clean = "Background: Fine-mapping.\n\nMethods: We did."
    assert tidy_stored_abstract(clean) == clean
    assert tidy_stored_abstract("One plain sentence.") == "One plain sentence."


def test_stored_abstract_repair_handles_inline_breaks_and_double_escapes():
    """行内斜体/上标把一句话折成几行（`( \n n \n = 24)`）要接回去，不能当成新段落；
    出版商双重转义的 `&amp;lt;` 要还原成 `<`。"""
    from adapters.sources.crossref import tidy_stored_abstract

    stored = (
        "Methods\n   We had controls (\n   n\n   = 24), and P &amp;lt; .001.\n"
        "Results\n   It worked."
    )
    assert tidy_stored_abstract(stored) == "Methods: We had controls ( n = 24), and P < .001.\n\nResults: It worked."
