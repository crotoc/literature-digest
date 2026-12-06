"""adapters/resolvers/generic_html 单测：meta 标签、link 标签、链接文本。"""

import pytest
from httpx import MockTransport, Response

from adapters.resolvers.generic_html import resolve


@pytest.fixture
def mock_transport():
    """模拟 HTTP 响应的 MockTransport。"""
    def handler(request):
        url = request.url.path
        
        if "/citation_pdf" in url:
            html = '''<html><meta name="citation_pdf_url" content="https://example.com/paper.pdf"></html>'''
        elif "/og_pdf" in url:
            html = '''<html><meta property="og:pdf" content="https://example.com/full.pdf"></html>'''
        elif "/link_rel" in url:
            html = '''<html><link rel="alternate" type="application/pdf" href="https://example.com/pdf"></html>'''
        elif "/a_tags" in url:
            html = '''<html><a href="https://example.com/download.pdf">Download</a><a href="/pdf/file.pdf">PDF</a></html>'''
        else:
            html = '<html></html>'
        
        return Response(200, content=html.encode())
    
    return MockTransport(handler)


def test_resolve_citation_pdf_url(mock_transport):
    """识别 citation_pdf_url meta 标签。"""
    candidates = resolve("https://example.com/citation_pdf", transport_mock=mock_transport)
    assert len(candidates) == 1
    assert candidates[0].url == "https://example.com/paper.pdf"
    assert candidates[0].source == "citation_pdf_url"
    assert candidates[0].priority == 1


def test_resolve_og_pdf(mock_transport):
    """识别 og:pdf meta 标签。"""
    candidates = resolve("https://example.com/og_pdf", transport_mock=mock_transport)
    assert len(candidates) == 1
    assert candidates[0].url == "https://example.com/full.pdf"
    assert candidates[0].source == "og:pdf"
    assert candidates[0].priority == 2


def test_resolve_link_rel_alternate(mock_transport):
    """识别 rel="alternate" type="application/pdf" link 标签。"""
    candidates = resolve("https://example.com/link_rel", transport_mock=mock_transport)
    assert len(candidates) == 1
    assert candidates[0].url == "https://example.com/pdf"
    assert candidates[0].source == "rel_alternate_pdf"


def test_resolve_a_tags(mock_transport):
    """识别页面中的 PDF 链接（/pdf、.pdf 文件）。"""
    candidates = resolve("https://example.com/a_tags", transport_mock=mock_transport)
    # 两个 <a> 标签都应被识别
    assert len(candidates) >= 2
    urls = {c.url for c in candidates}
    assert "https://example.com/download.pdf" in urls
    assert "https://example.com/pdf/file.pdf" in urls


def test_resolve_empty_page(mock_transport):
    """空 HTML 页面返回空候选列表。"""
    candidates = resolve("https://example.com/notfound", transport_mock=mock_transport)
    assert candidates == []


# ── 补充材料不该被当成正文（真实撞到的 bug）────────────────────────────────


def _html_transport(html: str):
    from httpx import MockTransport, Response

    return MockTransport(lambda request: Response(200, content=html.encode()))


def test_a_supplemental_pdf_by_filename_is_excluded():
    """Elsevier 的补充材料固定叫 `mmc1.pdf`/`mmc2.pdf`——href 看得出来，
    不靠链接文字。"""
    html = (
        '<html><a href="https://example.com/article.pdf">Download PDF</a>'
        '<a href="https://example.com/mmc1.pdf">Download</a></html>'
    )
    candidates = resolve("https://example.com/paper", transport_mock=_html_transport(html))
    urls = {c.url for c in candidates}
    assert "https://example.com/article.pdf" in urls
    assert "https://example.com/mmc1.pdf" not in urls


def test_a_supplemental_pdf_by_link_text_is_excluded():
    """有些期刊补充材料的 href 是纯数字 id，看不出名堂——只能靠链接文字
    "Supporting Information" 认出来。"""
    html = (
        '<html><a href="https://example.com/download.pdf">Download</a>'
        '<a href="https://example.com/files/48213">Supporting Information (PDF)</a></html>'
    )
    candidates = resolve("https://example.com/paper", transport_mock=_html_transport(html))
    urls = {c.url for c in candidates}
    assert "https://example.com/download.pdf" in urls
    assert "https://example.com/files/48213" not in urls


def test_a_bmc_additional_file_is_excluded():
    """BMC/Springer 常见措辞："Additional file 1.pdf"。"""
    html = (
        '<html><a href="https://example.com/article.pdf">Full text PDF</a>'
        '<a href="https://example.com/additional_file_1.pdf">Additional file 1</a></html>'
    )
    candidates = resolve("https://example.com/paper", transport_mock=_html_transport(html))
    urls = {c.url for c in candidates}
    assert "https://example.com/article.pdf" in urls
    assert "https://example.com/additional_file_1.pdf" not in urls


def test_a_nature_moesm_supplement_is_excluded():
    """★ 真实撞到的 bug（用户报的 Bhaduri 那篇 Nature 文章，DOI
    10.1038/s41586-020-1962-0）：补充材料的 `<a>` 标签**没有任何文字**（只有
    下载图标），描述文字在旁边的 `<div>` 里摸不到，只能靠 href 里固定带的
    `MOESM<编号>_ESM` 认出来——而真实文件名是 `..._MOESM2_ESM.pdf`，前后都
    挨着下划线，`\\bmoesm\\b` 这种加了词边界的写法会因为下划线也算"词字符"
    而悄悄失效（这条测试就是照着这个真实 URL 写的，不是凭空编的）。"""
    html = (
        '<html><a href="https://www.nature.com/articles/s41586-020-1962-0.pdf">'
        '<svg></svg></a>'
        '<a href="https://static-content.springer.com/esm/art%3A10.1038%2F'
        's41586-020-1962-0/MediaObjects/41586_2020_1962_MOESM2_ESM.pdf">'
        '<svg></svg></a></html>'
    )
    candidates = resolve(
        "https://www.nature.com/articles/s41586-020-1962-0",
        transport_mock=_html_transport(html),
    )
    urls = {c.url for c in candidates}
    assert "https://www.nature.com/articles/s41586-020-1962-0.pdf" in urls
    assert not any("MOESM" in u for u in urls)


def test_a_supplemental_citation_pdf_url_is_not_trusted_either():
    """就算补充材料的链接恰好被当成 `citation_pdf_url`（页面元数据写错了），
    也不该因为它是最高优先级就豁免——四种来源共用同一道过滤。"""
    html = '<html><meta name="citation_pdf_url" content="https://example.com/mmc1.pdf"></html>'
    candidates = resolve("https://example.com/paper", transport_mock=_html_transport(html))
    assert candidates == []


# ── 正文里提到的无关第三方 PDF、重定向后的相对链接（真实撞到的 bug）──────────


def test_a_tag_on_unrelated_third_party_domain_is_excluded():
    """真实撞到的 bug：Nature 综述正文讨论了某个药物，文中引用的药监局产品
    说明书 PDF（跟别的出版商财报 PDF 一样）单看"以 `.pdf` 结尾"完全合法，
    但跟这篇文章毫无关系，文件名上也看不出"补充材料"这类信号——只有域名
    跟文章自己的域名对不上这一条能拦住它。"""
    html = (
        '<html><a href="https://www.nature.com/articles/nrd.2018.168.pdf">Download PDF</a>'
        '<a href="https://www.ema.europa.eu/documents/product-information/'
        'ketoconazole-hra-epar-product-information_en.pdf">product label</a></html>'
    )
    candidates = resolve(
        "https://www.nature.com/articles/nrd.2018.168",
        transport_mock=_html_transport(html),
    )
    urls = {c.url for c in candidates}
    assert "https://www.nature.com/articles/nrd.2018.168.pdf" in urls
    assert not any("ema.europa.eu" in u for u in urls)


def test_relative_link_resolves_against_landed_url_not_original_doi_url():
    """真实撞到的 bug（eurekaselect.com）：传进来的 `article_url` 是一条
    `doi.org/10.xxxx/...` 链接，真正落地页在出版商自己的域名上；页面里的
    `<a href="/images/pdf/Media-Pack-2024.pdf">` 是相对路径——如果拿
    `article_url`（doi.org）当 base 去拼，会拼出一个 doi.org 上根本不存在
    的路径。必须拿**重定向之后真正落地的地址**当 base。"""
    from httpx import MockTransport, Response

    def handler(request):
        if request.url.host == "doi.org":
            return Response(302, headers={"Location": "https://www.eurekaselect.com/article/104449"})
        return Response(
            200,
            content=(
                b'<html><a href="/images/pdf/Media-Pack-2024.pdf">catalog</a></html>'
            ),
        )

    candidates = resolve(
        "https://doi.org/10.2174/1567205017666200212155234",
        transport_mock=MockTransport(handler),
    )
    urls = {c.url for c in candidates}
    assert "https://www.eurekaselect.com/images/pdf/Media-Pack-2024.pdf" in urls
    assert not any(u.startswith("https://doi.org/images") for u in urls)
