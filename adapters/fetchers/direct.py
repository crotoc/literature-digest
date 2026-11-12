"""无身份同步 PDF 下载器：直接取公开 PDF，无 SSO/proxy。

只走 caps/httpfetch（SSRF 防护、重试、429 退避）。
返回 Done(bytes) 或 Failed(reason)，永不返回 Dispatched（异步不适用这里）。
"""

from dataclasses import dataclass
from typing import Union

from caps.fileprobe import FileProbeError, UnsupportedMediaType, check_upload
from caps.httpfetch import HttpFetchError, fetch


@dataclass
class Done:
    bytes: bytes


@dataclass
class Failed:
    reason: str


FetchResult = Union[Done, Failed]


def fetch_pdf(
    candidate_url: str,
    max_bytes: int = 50_000_000,
    allowed_media_types: list[str] | None = None,
    transport_mock=None,
) -> FetchResult:
    """
    尝试从 candidate_url 同步下载 PDF。

    流程：
    1. 用 caps/httpfetch 取字节（带 SSRF 防护、429 退避）
    2. 用 caps/fileprobe 校验 PDF magic + 大小 + 类型
    3. 返回 Done(bytes) 或 Failed(reason)

    无身份访问，仅适用于 OA 链接和公开 PDF。
    """
    if allowed_media_types is None:
        allowed_media_types = ["application/pdf"]

    try:
        # 1. 抓字节
        if transport_mock:
            result = fetch(candidate_url, transport=transport_mock, timeout=30)
        else:
            result = fetch(candidate_url, timeout=30)

        # 2. 校验（magic number + 大小 + MIME）
        try:
            check_upload(
                result.content,
                max_bytes=max_bytes,
                allowed_media_types=allowed_media_types,
                reject_damaged=True,
            )
        except UnsupportedMediaType as e:
            # ★ 说实话，别说一句只有写代码的人看得懂的话。
            #   `caps/fileprobe` 那句「类型 text/plain 不在允许集合 ['application/pdf']」
            #   在它自己那一层是对的（它是个通用 cap），但在诊断里会把人引到
            #   「是不是白名单太窄了」上去——2026-11-03 我自己就被引错过一轮，还据此
            #   往计划里写了「要搬上游的 allowed_mime_types」（已撤回，见计划 3.5）。
            #   真相是：`media_type` 是**按字节魔数**认的（`sniff` 明写「文件名不参与
            #   判定」），认成 text/plain 就是说**取回来的字节本来就是文本**——
            #   这个地址给的是网页，不是 PDF。library 3 里 128 条都是这一类。
            #   机器读的前缀 `probe_failed:` 保持不变，别动已有的判断。
            return Failed(
                reason=f"probe_failed: 这个地址取回来的不是 PDF，是 {e.media_type}"
                       "（多半是文章页、付费墙页或错误页）"
            )
        except FileProbeError as e:
            return Failed(reason=f"probe_failed: {str(e)}")

        return Done(bytes=result.content)

    except HttpFetchError as e:
        return Failed(reason=f"fetch_failed: {str(e)}")
    except Exception as e:
        return Failed(reason=f"unexpected_error: {str(e)}")
