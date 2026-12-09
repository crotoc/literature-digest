"""内存里的最小 WebDAV 服务器（httpx.MockTransport 的处理函数），只够契约测试用：
PUT（父目录不存在回 409）、GET、DELETE、MOVE、MKCOL、PROPFIND Depth 0/1，可选 Basic 认证。"""

from __future__ import annotations

import base64
from email.utils import formatdate
from urllib.parse import quote, unquote, urlsplit

import httpx


class FakeWebDav:
    def __init__(self, mount: str = "/dav", credentials: tuple[str, str] | None = None) -> None:
        self.mount = mount.rstrip("/")
        self.credentials = credentials
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {""}
        self.requests: list[tuple[str, str]] = []

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _authorized(self, request: httpx.Request) -> bool:
        if self.credentials is None:
            return True
        want = "Basic " + base64.b64encode(":".join(self.credentials).encode()).decode()
        return request.headers.get("authorization") == want

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if not self._authorized(request):
            return httpx.Response(401)
        raw = unquote(request.url.path)
        rel = raw[len(self.mount):].strip("/") if raw.startswith(self.mount) else None
        if rel is None:
            return httpx.Response(404)
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        method = request.method
        if method == "PUT":
            if parent not in self.dirs:
                return httpx.Response(409)
            existed = rel in self.files
            self.files[rel] = request.read()
            return httpx.Response(204 if existed else 201)
        if method == "GET":
            return httpx.Response(200, content=self.files[rel]) if rel in self.files else httpx.Response(404)
        if method == "DELETE":
            return httpx.Response(204) if self.files.pop(rel, None) is not None else httpx.Response(404)
        if method == "MOVE":
            if rel not in self.files:
                return httpx.Response(404)
            dest = unquote(urlsplit(request.headers["destination"]).path)
            to = dest[len(self.mount):].strip("/")
            if to in self.files:
                return httpx.Response(412)
            if (to.rsplit("/", 1)[0] if "/" in to else "") not in self.dirs:
                return httpx.Response(409)
            self.files[to] = self.files.pop(rel)
            return httpx.Response(201)
        if method == "MKCOL":
            if rel in self.dirs:
                return httpx.Response(405)
            if parent not in self.dirs:
                return httpx.Response(409)
            self.dirs.add(rel)
            return httpx.Response(201)
        if method == "PROPFIND":
            return self._propfind(rel, request.headers.get("depth", "1"))
        return httpx.Response(405)

    def _entry(self, rel: str, *, is_dir: bool) -> str:
        href = quote(self.mount + ("/" + rel if rel else "") + ("/" if is_dir else ""))
        props = ("<D:resourcetype><D:collection/></D:resourcetype>" if is_dir else
                 f"<D:resourcetype/><D:getcontentlength>{len(self.files[rel])}</D:getcontentlength>"
                 f"<D:getlastmodified>{formatdate(0, usegmt=True)}</D:getlastmodified>")
        return f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>{props}</D:prop></D:propstat></D:response>"

    def _propfind(self, rel: str, depth: str) -> httpx.Response:
        if rel in self.files:
            body = self._entry(rel, is_dir=False)
        elif rel in self.dirs:
            parts = [self._entry(rel, is_dir=True)]
            if depth != "0":
                base = rel + "/" if rel else ""
                for d in sorted(self.dirs):
                    if d and d.startswith(base) and "/" not in d[len(base):]:
                        parts.append(self._entry(d, is_dir=True))
                for f in sorted(self.files):
                    if f.startswith(base) and "/" not in f[len(base):]:
                        parts.append(self._entry(f, is_dir=False))
            body = "".join(parts)
        else:
            return httpx.Response(404)
        xml = f'<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">{body}</D:multistatus>'
        return httpx.Response(207, content=xml.encode(), headers={"content-type": "application/xml"})
