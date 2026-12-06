"""通用 HTML 层 resolver：从页面 meta 标签和 DOM 元素推导 PDF 候选。

不登录、不读 cookie、不下载——只从 HTML 解析推导候选 URL。
"""

import re
from dataclasses import dataclass
from html.parser import HTMLParser

from caps.httpfetch import fetch

#: 补充材料常见的命名方式——href 或链接文字里出现这些词，就不当正文 PDF
#: 候选。真实撞到的 bug（用户报的 Bhaduri 那篇 Nature 文章，DOI
#: 10.1038/s41586-020-1962-0）：补充材料的 `<a>` 标签里**没有任何文字**
#: （只有个下载图标），描述文字"Supplementary Discussion..."在旁边的
#: `<div>` 里，`<a>` 自己摸不到；只能靠 href 本身——Nature/Springer 的
#: 补充材料文件路径里固定带 `MOESM<编号>_ESM.pdf`（`MediaObjects/
#: ..._MOESM2_ESM.pdf`），`mmc` 是 Elsevier 的同类前缀（`mmc1.pdf`）。
#: 两家都不是猜的，是各自出版商公开的命名约定。
_SUPPLEMENTAL_RE = re.compile(
    # `re.search` 是子串匹配，"suppl" 已经覆盖 supplement(ary/al) 的全部变形，
    # 不需要再列每一种后缀。
    # ★ `mmc`/`moesm` **不加 `\b`**：真实文件名长这样——
    # `..._1962_MOESM2_ESM.pdf`——前后挨着的都是下划线，而正则的 `\w` 本来
    # 就包含下划线，`_` 和字母/数字之间根本没有词边界，`\b` 永远匹配不上，
    # 第一版就是这样悄悄失效的（单独测正则字符串能过，真实 URL 测不出来，
    # 两者的差别就是下划线分隔）。纯子串匹配换来的假阳性风险远小于"该拦住
    # 的真实命名约定拦不住"。
    r"suppl|supporting[\s_-]?information|appendix|additional[\s_-]?file"
    r"|mmc\d|moesm\d",
    re.IGNORECASE,
)


def _looks_supplemental(href: str, text: str = "") -> bool:
    """这个候选像不像补充材料，不是正文 PDF——href 和链接文字都要看：
    有的期刊页面文件名本身看不出来（纯数字 id），只有链接文字写着
    "Supporting Information"；反过来也有文件名里带 `mmc1` 但链接文字
    只写"Download"的情况。两处都没有才放行。"""
    return bool(_SUPPLEMENTAL_RE.search(href) or _SUPPLEMENTAL_RE.search(text))


@dataclass
class Candidate:
    url: str
    kind: str  # "direct_pdf", "article_page", "metadata"
    source: str  # "citation_pdf_url", "og:pdf", "pdf_link_text"
    priority: int  # 1=highest


def resolve(article_url: str, transport_mock=None) -> list[Candidate]:
    """
    尝试从文章 URL 提取 PDF 候选链接。
    
    策略（优先级从高到低）：
    1. <meta name="citation_pdf_url" content="..." />
    2. <meta name="og:pdf" content="..." />
    3. <link rel="alternate" type="application/pdf" href="..." />
    4. 页面中所有 href 匹配 /pdf 或 /fulltext.pdf 的 <a> 标签

    四种来源都会先过一遍 `_looks_supplemental`：href 或链接文字像补充材料
    （Supporting Information / Additional file / Elsevier 的 `mmc*.pdf`
    这类命名）的候选直接不收——`features/fulltext` 按 priority 顺序试到
    第一个下载成功就存成正文附件，分不出"这篇 PDF 其实是附件"，所以要在
    产出候选这一步就筛掉，不是下载完再判断（下载下来的就是一份合法 PDF，
    `caps/fileprobe` 的 magic/大小校验看不出"这是不是正文"）。

    第 4 种来源（纯靠正文里 `<a href>` 扫出来的）额外再过一道同域名检查——
    真实撞到的 bug：Nature 综述正文里讨论的药物引了欧盟药监局的产品说明书
    PDF、一份 Pfizer 年报 PDF，这两条链接单看"以 `.pdf` 结尾"完全合法，但
    跟这篇文章毫无关系，比补充材料更难靠文件名规则认出来——**唯一靠得住的
    信号是域名跟文章自己的域名对不上**。前三种来源（meta/link 标签）是出版商
    自己写的，哪怕跨域（比如 Nature 的补充材料存在 `static-content.
    springer.com`）也还是在说"这是我这篇文章的资源"，不做同域名限制。

    返回去重后的候选列表，按 priority 排序。
    """
    candidates = []

    try:
        # 使用 caps/httpfetch 抓页面（带 UA、SSRF 防护、重试等）
        if transport_mock:
            # 测试用 mock
            result = fetch(article_url, transport=transport_mock)
        else:
            result = fetch(article_url)

        html = result.content.decode("utf-8", errors="ignore")
        # ★ 解析相对链接要用**落地后**的地址当 base，不是传进来的 `article_url`
        #   （常见是一条 DOI 链接）——真实撞到的 bug：eurekaselect.com 的页面
        #   里 `<a href="/images/pdf/Media-Pack-2024.pdf">` 是相对路径，照
        #   `article_url`（`https://doi.org/10.2174/...`）拼出来变成
        #   `https://doi.org/images/pdf/Media-Pack-2024.pdf`——doi.org 上根本
        #   没有这个路径，取回来是重定向页/404，但 URL 本身"看起来合法"，
        #   没有任何报错能提前拦住它。
        base_url = result.url

        # 解析 meta 标签和 link 元素
        parser = _PDFMetaParser()
        parser.feed(html)

        # citation_pdf_url（最高优先级）
        if parser.citation_pdf_url:
            candidates.append(Candidate(
                url=_resolve_url(parser.citation_pdf_url, base_url),
                kind="direct_pdf",
                source="citation_pdf_url",
                priority=1,
            ))

        # og:pdf
        if parser.og_pdf:
            candidates.append(Candidate(
                url=_resolve_url(parser.og_pdf, base_url),
                kind="direct_pdf",
                source="og:pdf",
                priority=2,
            ))

        # rel="alternate" type="application/pdf"
        if parser.pdf_link_rel:
            candidates.append(Candidate(
                url=_resolve_url(parser.pdf_link_rel, base_url),
                kind="direct_pdf",
                source="rel_alternate_pdf",
                priority=3,
            ))

        # <a> 标签匹配 /pdf——正文里提到的无关第三方 PDF 链接靠域名挡住，
        # 见上面函数说明。
        article_host = _hostname(base_url)
        for link in parser.pdf_like_hrefs:
            resolved = _resolve_url(link, base_url)
            if article_host and _hostname(resolved) != article_host:
                continue
            candidates.append(Candidate(
                url=resolved,
                kind="article_page",
                source="pdf_link_text",
                priority=4,
            ))
    
    except Exception:
        # 网络错误或解析失败时返回空列表
        # features/fulltext 会在 reason 里记录错误
        pass
    
    # 去重（按 URL）
    seen = set()
    unique = []
    for c in candidates:
        if c.url not in seen:
            seen.add(c.url)
            unique.append(c)
    
    # 按优先级排序
    return sorted(unique, key=lambda c: c.priority)


class _PDFMetaParser(HTMLParser):
    """提取 meta 和 link 标签中的 PDF 信息。

    `<a>` 标签还要**累积标签内的文字**（`handle_data`，到对应
    `handle_endtag` 才算数）——补充材料的链接文字（"Supporting
    Information"）往往比 href 本身更能说明"这不是正文"，纯看 href 漏网
    的情况很常见（有的期刊补充材料用纯数字文件 id，看不出名堂）。
    """

    def __init__(self):
        super().__init__()
        self.citation_pdf_url = None
        self.og_pdf = None
        self.pdf_link_rel = None
        self.pdf_like_hrefs = []
        self._current_a_href = None
        self._current_a_text = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)

        if tag == "meta":
            name = attrs_dict.get("name", "").lower()
            property_ = attrs_dict.get("property", "").lower()
            content = attrs_dict.get("content", "")

            if name == "citation_pdf_url" and content and not _looks_supplemental(content):
                self.citation_pdf_url = content
            elif property_ == "og:pdf" and content and not _looks_supplemental(content):
                self.og_pdf = content

        elif tag == "link":
            rel = attrs_dict.get("rel", "").lower()
            type_ = attrs_dict.get("type", "").lower()
            href = attrs_dict.get("href", "")

            if "alternate" in rel and "application/pdf" in type_ and href and not _looks_supplemental(href):
                self.pdf_link_rel = href

        elif tag == "a":
            href = attrs_dict.get("href", "")
            if href and re.search(r"(\.pdf|/pdf|fulltext)", href, re.IGNORECASE):
                self._current_a_href = href
                self._current_a_text = []
            else:
                self._current_a_href = None

    def handle_data(self, data):
        if self._current_a_href is not None:
            self._current_a_text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._current_a_href is not None:
            text = "".join(self._current_a_text)
            if not _looks_supplemental(self._current_a_href, text):
                self.pdf_like_hrefs.append(self._current_a_href)
            self._current_a_href = None
            self._current_a_text = []


def _resolve_url(relative_or_absolute: str, base_url: str) -> str:
    """相对 URL 转绝对 URL（相对于 base_url）。"""
    from urllib.parse import urljoin
    return urljoin(base_url, relative_or_absolute)


def _hostname(url: str) -> str:
    """只取域名，不比较大小写（出版商页面里混用大小写的情况见过）。拿不到
    域名（空字符串、解析失败）时回空串——调用方对空串两边都不相等，相当于
    "认不出域名就不放行"，比默默当成"同域名"更安全。"""
    from urllib.parse import urlsplit
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
