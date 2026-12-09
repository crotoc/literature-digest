"""WebDAV 作 `RemoteStore`。坚果云、Nextcloud/ownCloud、群晖、alist/openlist、clouddrive2 都说这个协议
——115、百度网盘等没有稳定公开 API 的网盘，可以经 openlist/clouddrive2 暴露成 WebDAV 后接进来，
本项目不维护任何非官方网盘接口。

不 import domain/features（lint 规则 2）。只认一份配置，凭据怎么解密不是这里的知识。

实现要点：
  - PUT 用已知的 Content-Length 流式上传（很多服务器不收分块传输）。
  - 中间目录不存在时（409）逐级 MKCOL 再重试。
  - 目录用 PROPFIND Depth:1 逐层走（不依赖大多数服务器禁用的 Depth:infinity）。
  - 异常消息不含密码；URL 里不带凭据。
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from email.utils import parsedate_to_datetime
from typing import Any, BinaryIO
from urllib.parse import quote, unquote, urlsplit

import httpx

from caps.remotestore import (
    CHUNK_SIZE,
    RemoteAuthError,
    RemoteExists,
    RemoteNotFound,
    RemoteObject,
    RemoteStoreError,
    RemoteUnavailable,
    source_size,
    validate_path,
)

TIMEOUT_SECONDS = 60
#: 传完大文件后等回应的时间：openlist 这类网关要把文件转给后面的网盘才回话
UPLOAD_REPLY_SECONDS = 900
_DAV = "{DAV:}"


def _upload_chunks(source: BinaryIO) -> Iterator[bytes]:
    while chunk := source.read(CHUNK_SIZE):
        yield chunk


class WebDavStore:
    def __init__(
        self, url: str, username: str = "", password: str = "", *, root: str = "",
        verify: bool = True, transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not url.startswith(("http://", "https://")):
            raise RemoteStoreError("WebDAV 地址要以 http:// 或 https:// 开头")
        self._base = url.rstrip("/")
        self._base_path = urlsplit(self._base).path.rstrip("/")
        self._root = "/".join(p for p in root.strip("/").split("/") if p)
        auth = (username, password) if username else None
        self._client = httpx.Client(auth=auth, timeout=TIMEOUT_SECONDS, verify=verify, transport=transport)

    @classmethod
    def from_config(cls, config: Mapping[str, Any], **kwargs: Any) -> WebDavStore:
        return cls(str(config.get("url") or ""), str(config.get("username") or ""),
                   str(config.get("password") or ""), root=str(config.get("root") or ""),
                   verify=bool(config.get("verify_tls", True)), **kwargs)

    # ── 内部 ────────────────────────────────────────────────────────────

    def _rel(self, path: str) -> str:
        return "/".join(p for p in (self._root, path) if p)

    def _url(self, path: str = "") -> str:
        rel = self._rel(path)
        return self._base + ("/" + quote(rel) if rel else "") + ("/" if not path and rel else "")

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise RemoteUnavailable(f"连不上 WebDAV 服务器：{type(exc).__name__}") from exc

    @staticmethod
    def _raise_for(response: httpx.Response, what: str) -> None:
        code = response.status_code
        if code in (401, 403):
            raise RemoteAuthError(f"WebDAV 拒绝访问（{code}）：检查用户名/密码或权限")
        if code == 404:
            raise RemoteNotFound(what)
        if code >= 500 or code in (408, 423, 429):
            raise RemoteUnavailable(f"WebDAV 服务器暂时不可用（{code}）")
        raise RemoteStoreError(f"WebDAV {what} 失败（{code}）")

    def _mkcol(self, rel: str) -> None:
        response = self._request("MKCOL", self._base + "/" + quote(rel) + "/")
        if response.status_code not in (200, 201, 204, 405):     # 405 = 已存在
            self._raise_for(response, f"建目录 {rel}")

    def _ensure_dirs(self, path: str) -> None:
        parts = [p for p in self._rel(path).split("/")[:-1] if p]
        for i in range(1, len(parts) + 1):
            self._mkcol("/".join(parts[:i]))

    def _propfind(self, url: str, depth: int) -> list[RemoteObject | tuple[str, bool]]:
        response = self._request("PROPFIND", url, headers={"Depth": str(depth), "Content-Type": "application/xml"})
        if response.status_code == 404:
            raise RemoteNotFound(url)
        if response.status_code != 207:
            self._raise_for(response, "列目录")
        try:
            tree = ET.fromstring(response.content)
        except ET.ParseError as exc:
            raise RemoteStoreError("WebDAV 返回了看不懂的目录信息") from exc
        entries: list = []
        for node in tree.iter(_DAV + "response"):
            href = unquote(urlsplit(node.findtext(_DAV + "href") or "").path)
            is_dir = node.find(f".//{_DAV}resourcetype/{_DAV}collection") is not None
            size_text = node.findtext(f".//{_DAV}getcontentlength")
            modified_text = node.findtext(f".//{_DAV}getlastmodified")
            modified = None
            if modified_text:
                try:
                    modified = parsedate_to_datetime(modified_text).replace(tzinfo=None)
                except (TypeError, ValueError):
                    modified = None
            entries.append((href, is_dir, int(size_text) if size_text and size_text.isdigit() else 0, modified))
        return entries

    def _path_of(self, href: str) -> str:
        """服务器给的 href（绝对路径）→ 相对 root 的路径。"""
        rel = href[len(self._base_path):] if href.startswith(self._base_path) else href
        rel = rel.strip("/")
        if self._root:
            rel = rel[len(self._root):].strip("/") if rel.startswith(self._root) else rel
        return rel

    # ── RemoteStore ─────────────────────────────────────────────────────

    def check(self) -> None:
        url = self._url()
        response = self._request("PROPFIND", url, headers={"Depth": "0"})
        if response.status_code == 404 and self._root:
            self._mkcol(self._root)
            return
        if response.status_code not in (200, 207):
            self._raise_for(response, "访问根目录")

    def put(self, path: str, source: BinaryIO) -> RemoteObject:
        validate_path(path)
        size = source_size(source)
        start = source.tell()
        headers = {"Content-Length": str(size), "Content-Type": "application/octet-stream"}
        for attempt in (1, 2):
            source.seek(start)
            response = self._request("PUT", self._url(path), content=_upload_chunks(source), headers=headers,
                                     timeout=httpx.Timeout(TIMEOUT_SECONDS, read=UPLOAD_REPLY_SECONDS))
            if response.status_code == 409 and attempt == 1:      # 上级目录还不存在
                self._ensure_dirs(path)
                continue
            break
        if response.status_code not in (200, 201, 204):
            self._raise_for(response, f"上传 {path}")
        return RemoteObject(path, size)

    def get(self, path: str) -> Iterator[bytes]:
        validate_path(path)
        try:
            with self._client.stream("GET", self._url(path)) as response:
                if response.status_code != 200:
                    response.read()
                    self._raise_for(response, path)
                yield from response.iter_bytes(CHUNK_SIZE)
        except httpx.HTTPError as exc:
            raise RemoteUnavailable(f"下载中断：{type(exc).__name__}") from exc

    def stat(self, path: str) -> RemoteObject | None:
        validate_path(path)
        try:
            entries = self._propfind(self._url(path), 0)
        except RemoteNotFound:
            return None
        for _href, is_dir, size, modified in entries[:1]:
            return None if is_dir else RemoteObject(path, size, modified)
        return None

    def list(self, prefix: str = "") -> list[RemoteObject]:
        if prefix:
            validate_path(prefix)
        found: list[RemoteObject] = []
        pending = [prefix.strip("/")]
        while pending:
            current = pending.pop()
            try:
                entries = self._propfind(self._url(current) + ("/" if current else ""), 1)
            except RemoteNotFound:
                continue
            for href, is_dir, size, modified in entries:
                rel = self._path_of(href)
                if rel == current or not rel:
                    continue                              # 目录自己
                if is_dir:
                    pending.append(rel)
                else:
                    found.append(RemoteObject(rel, size, modified))
        return sorted(found, key=lambda o: o.path)

    def delete(self, path: str) -> bool:
        validate_path(path)
        response = self._request("DELETE", self._url(path))
        if response.status_code == 404:
            return False
        if response.status_code not in (200, 202, 204):
            self._raise_for(response, f"删除 {path}")
        return True



    def move(self, source: str, target: str) -> None:
        validate_path(source)
        validate_path(target)
        headers = {"Destination": self._url(target), "Overwrite": "F"}
        for attempt in (1, 2):
            response = self._request("MOVE", self._url(source), headers=headers)
            if response.status_code in (403, 404, 409) and self.stat(source) is None:
                raise RemoteNotFound(source)                       # 有的服务器源不存在也回 403
            if response.status_code in (403, 409) and attempt == 1:   # 上级目录还不存在（SFTPGo 回 403，标准是 409）
                self._ensure_dirs(target)
                continue
            break
        if response.status_code in (201, 204):
            return
        if response.status_code == 412:
            raise RemoteExists(target)
        self._raise_for(response, f"移动 {source}")
