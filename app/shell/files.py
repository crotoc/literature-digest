"""把 blobstore 的字节流变成 HTTP 响应：定长分块 + Content-Length + Range。

**不要把 `blob_store.open(...)` 返回的文件对象直接丢给 `StreamingResponse`。**
Starlette 收到一个同步可迭代对象时会逐项 `next()` 并各发一条 ASGI 消息，而
二进制文件对象的迭代粒度是**行**。实测一个 30 MB 的 PDF 有 142006 个换行，
于是变成 14 万次线程池切换 + 14 万条 ASGI 消息：同一台机器上取完要 58 秒，
而按 64 KB 读完整个文件只要 7 毫秒。用户那边看到的就是"点查看卡住、点下载
报错"——附件本身是好的，是这一层把它喂得太碎。

顺带补上两件浏览器要的事：

- **Content-Length**：附件表里本来就存着 `size`。没有它响应只能走
  `transfer-encoding: chunked`，下载进度条没有总量，Chrome 的 PDF 内嵌阅读器
  也更容易卡住。
- **Range**：Chrome 的 PDF 阅读器默认按 Range 分段取（先取尾部的 xref 再按需
  取页）。服务端不认 Range 就只能整本拉完才渲染，大文件体验和"卡住"没区别。
  这里支持单段 Range（`bytes=a-b` / `bytes=a-` / `bytes=-n`），多段 Range 不
  支持——浏览器取 PDF 不会用多段，真收到了就当整文件返回，不是错误。
"""

import re
from collections.abc import Iterator
from typing import BinaryIO
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import StreamingResponse

CHUNK_SIZE = 64 * 1024

#: ★ 文件名里的控制字符必须从响应头里剔掉，**CR/LF 是重点**。
#:
#: `Content-Disposition` 是一个 HTTP 头，而附件的文件名是**用户数据**：它可能
#: 是上传时的原始名字，也可能是按命名模板从文献标题渲染出来的（`[title]`）。
#: 一个标题里带换行的文献完全可能存在——.bib / RIS / Crossref 导进来的字段里
#: 出现 `\r\n` 不稀奇。换行是 ASCII，所以 `encode("ascii", "replace")` 会把它
#: 原样留下来，拼进头里就是一次响应头注入；而附件在**公开分享页**上是发给
#: 第三方的（`app/pages/shared`），所以这不只是自己库里的事。
#:
#: 这里连同所有 C0 控制字符和 DEL 一起换成 `_`——它们在文件名里本来也没有
#: 意义。`filename*=UTF-8''…` 那一半走 `quote()`，本来就是安全的。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """解析单段 Range，返回闭区间 `(start, end)`；解析不了就返回 None
    （按整文件 200 返回，这是 RFC 允许的——Range 是请求，不是命令）。
    """
    if not header or size <= 0:
        return None
    header = header.strip()
    if not header.startswith("bytes=") or "," in header:
        return None
    spec = header[len("bytes=") :].strip()
    start_text, _, end_text = spec.partition("-")
    try:
        if not start_text:  # bytes=-N：最后 N 字节
            suffix = int(end_text)
            if suffix <= 0:
                return None
            return max(0, size - suffix), size - 1
        start = int(start_text)
        end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or end < start:
        return None
    return start, min(end, size - 1)


def _iter_blob(stream: BinaryIO, *, start: int, length: int) -> Iterator[bytes]:
    """从 `start` 读 `length` 个字节，按 `CHUNK_SIZE` 吐。

    seek 不动的流（某些后端的 open 可能是不可 seek 的管道）就读掉前面丢弃，
    代价是多读一遍，但正确性不依赖后端是不是文件。
    """
    try:
        if start:
            if stream.seekable():
                stream.seek(start)
            else:
                remaining = start
                while remaining > 0:
                    skipped = stream.read(min(CHUNK_SIZE, remaining))
                    if not skipped:
                        return
                    remaining -= len(skipped)
        remaining = length
        while remaining > 0:
            chunk = stream.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                return
            remaining -= len(chunk)
            yield chunk
    finally:
        stream.close()


def blob_response(
    request: Request,
    stream: BinaryIO,
    *,
    size: int | None,
    filename: str,
    content_type: str | None,
    inline: bool,
) -> StreamingResponse:
    """把一条附件的字节流做成响应。`inline=True` 是在线查看，False 是下载。

    `size` 来自附件表（`domain/attachments` 入库时记的字节数）。拿不到就退回
    chunked——仍然是分块读，只是没有总量，也不接 Range。
    """
    disposition = "inline" if inline else "attachment"
    # filename* 是给现代浏览器的（UTF-8 文件名），filename= 是纯 ASCII 兜底：
    # 标题里有中文/标点时，只给 filename= 会被各家浏览器各自猜编码。
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace('"', "'")
    # 见 _CONTROL_CHARS 上面那段：这一步是响应头注入的闸，不是美化。
    ascii_name = _CONTROL_CHARS.sub("_", ascii_name).strip() or "file"
    headers = {
        "Content-Disposition": (
            f'{disposition}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'
        )
    }
    media_type = content_type or "application/octet-stream"

    if size is None:
        return StreamingResponse(
            _iter_blob(stream, start=0, length=1 << 62), media_type=media_type, headers=headers
        )

    headers["Accept-Ranges"] = "bytes"
    requested = _parse_range(request.headers.get("range"), size)
    if requested is None:
        headers["Content-Length"] = str(size)
        return StreamingResponse(
            _iter_blob(stream, start=0, length=size), media_type=media_type, headers=headers
        )

    start, end = requested
    length = end - start + 1
    headers["Content-Length"] = str(length)
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        _iter_blob(stream, start=start, length=length),
        status_code=206,
        media_type=media_type,
        headers=headers,
    )


__all__ = ["CHUNK_SIZE", "blob_response"]
