"""内存里的最小 Google Drive v3 服务器，供 httpx.MockTransport 用。按 **id** 存文件/文件夹，允许同名重复
（Drive 的真实行为）。只实现适配器用到的接口：about、files.list（q 子集/分页/orderBy=createdTime）、
files.create（文件夹）、files.get（元数据/alt=media）、files.update（改名/移动）、files.delete、
multipart 上传、可续传上传（会话地址在另一个域名，且**不许带 Authorization**）。
可以让下一批请求失败（`fail_next`）来测 401/403/429/5xx。"""

from __future__ import annotations

import itertools
import json
import re
from datetime import UTC, datetime

import httpx

API_HOST = "https://www.googleapis.com"
UPLOAD_HOST = "https://up.fake-gdrive.test"
FOLDER = "application/vnd.google-apps.folder"
_LITERAL = r"'((?:[^'\\]|\\.)*)'"


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


class FakeDrive:
    def __init__(self, token: str = "tok", page_size: int = 1000) -> None:
        self.token = token
        self.page_size = page_size                           # 每页最多返回几条（和请求的 pageSize 取小）
        self.nodes: dict[str, dict] = {
            "root": {"id": "root", "name": "My Drive", "mimeType": FOLDER, "parents": [], "created": 0}}
        self.data: dict[str, bytes] = {}
        self.sessions: dict[str, dict] = {}
        self.fail_next: list[httpx.Response] = []
        self.requests: list[tuple[str, str, bool]] = []      # (方法, 地址, 有没有 Authorization)
        self.queries: list[str] = []                         # files.list 收到的 q
        self._counter = itertools.count(1)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ── 测试用的直接操作 ────────────────────────────────────────────────

    def add(self, name: str, parent: str = "root", data: bytes | None = None) -> str:
        """直接建一个条目（data=None 是文件夹）。同名重复也行。返回 id。"""
        node_id = f"id-{next(self._counter)}"
        self.nodes[node_id] = {
            "id": node_id, "name": name, "mimeType": FOLDER if data is None else "application/octet-stream",
            "parents": [parent], "created": next(self._counter)}
        if data is not None:
            self.data[node_id] = data
        return node_id

    def remove(self, node_id: str) -> None:
        """直接删掉条目（文件夹连同里面的一起删）。"""
        for child in [n["id"] for n in self.nodes.values() if node_id in n["parents"]]:
            self.remove(child)
        self.nodes.pop(node_id, None)
        self.data.pop(node_id, None)

    def path_of(self, node_id: str) -> str:
        node = self.nodes[node_id]
        parent = node["parents"][0] if node["parents"] else "root"
        head = "" if parent == "root" else self.path_of(parent) + "/"
        return head + node["name"]

    def files(self) -> dict[str, bytes]:
        """所有文件：{路径: 内容}（同名重复时后者覆盖前者，测重复时请直接看 nodes/data）。"""
        return {self.path_of(i): d for i, d in self.data.items()}

    def dirs(self) -> set[str]:
        return {self.path_of(i) for i, n in self.nodes.items() if n["mimeType"] == FOLDER and i != "root"}

    # ── 工具 ────────────────────────────────────────────────────────────

    def _meta(self, node: dict) -> dict:
        body = {"id": node["id"], "name": node["name"], "mimeType": node["mimeType"],
                "parents": list(node["parents"]),
                "modifiedTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
        if node["id"] in self.data:
            body["size"] = str(len(self.data[node["id"]]))          # 真实 Drive 的 size 是字符串
        return body

    @staticmethod
    def _error(status: int, reason: str, message: str = "") -> httpx.Response:
        return httpx.Response(status, json={"error": {
            "code": status, "message": message or reason, "errors": [{"reason": reason}]}})

    def _not_found(self) -> httpx.Response:
        return self._error(404, "notFound", "File not found")

    # ── 入口 ────────────────────────────────────────────────────────────

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append((request.method, url.split("?")[0], "authorization" in request.headers))
        if self.fail_next:
            return self.fail_next.pop(0)
        if url.startswith(UPLOAD_HOST):
            return self._upload_piece(request)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return self._error(401, "authError", "Invalid Credentials")
        path, method = request.url.path, request.method
        if path == "/drive/v3/about" and method == "GET":
            return httpx.Response(200, json={"user": {"displayName": "测试用户"}})
        if path == "/drive/v3/files" and method == "GET":
            return self._list(request)
        if path == "/drive/v3/files" and method == "POST":
            return self._create_folder(request)
        if path == "/upload/drive/v3/files" and method == "POST":
            return self._upload_start(request, None)
        match = re.fullmatch(r"/(upload/)?drive/v3/files/([^/]+)", path)
        if not match:
            return self._error(400, "invalid", path)
        is_upload, node_id = bool(match.group(1)), match.group(2)
        if is_upload and method == "PATCH":
            return self._upload_start(request, node_id)
        if node_id not in self.nodes or node_id == "root":
            return self._not_found()
        if method == "GET":
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=self.data[node_id])
            return httpx.Response(200, json=self._meta(self.nodes[node_id]))
        if method == "DELETE":
            self.remove(node_id)
            return httpx.Response(204)
        if method == "PATCH":
            return self._update(request, node_id)
        return self._error(405, "methodNotAllowed")

    # ── 各接口 ──────────────────────────────────────────────────────────

    def _list(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        q = params.get("q", "")
        self.queries.append(q)
        match = re.search(rf"{_LITERAL} in parents", q)
        parent = _unescape(match.group(1)) if match else None
        if parent is not None and parent not in self.nodes:
            return self._not_found()
        name = re.search(rf"name={_LITERAL}", q)
        mime = re.search(rf"mimeType(!?=){_LITERAL}", q)
        entries = sorted(self.nodes.values(), key=lambda n: n["created"])
        entries = [n for n in entries if n["id"] != "root"
                   and (parent is None or parent in n["parents"])
                   and (not name or n["name"] == _unescape(name.group(1)))
                   and (not mime or (n["mimeType"] == _unescape(mime.group(2))) == (mime.group(1) == "="))]
        size = min(int(params.get("pageSize", 100)), self.page_size)
        skip = int(params.get("pageToken", 0))
        body: dict = {"files": [self._meta(n) for n in entries[skip:skip + size]]}
        if skip + size < len(entries):
            body["nextPageToken"] = str(skip + size)
        return httpx.Response(200, json=body)

    def _create_folder(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        parent = body.get("parents", ["root"])[0]
        if parent not in self.nodes:
            return self._not_found()
        node_id = self.add(body["name"], parent)
        return httpx.Response(200, json=self._meta(self.nodes[node_id]))

    def _update(self, request: httpx.Request, node_id: str) -> httpx.Response:
        params, body = request.url.params, json.loads(request.content or b"{}")
        node = self.nodes[node_id]
        if "addParents" in params and params["addParents"] not in self.nodes:
            return self._not_found()
        if "removeParents" in params:
            node["parents"] = [p for p in node["parents"] if p != params["removeParents"]]
        if "addParents" in params:
            node["parents"].append(params["addParents"])
        if "name" in body:
            node["name"] = body["name"]
        return httpx.Response(200, json=self._meta(node))

    def _store(self, node_id: str | None, metadata: dict, data: bytes) -> dict:
        if node_id is None:
            parent = metadata.get("parents", ["root"])[0]
            node_id = self.add(metadata["name"], parent, data)
        else:
            self.data[node_id] = data
        return self._meta(self.nodes[node_id])

    def _upload_start(self, request: httpx.Request, node_id: str | None) -> httpx.Response:
        kind = request.url.params.get("uploadType")
        if node_id is not None and node_id not in self.nodes:
            return self._not_found()
        if kind == "multipart":
            boundary = re.search(r"boundary=(\S+)", request.headers["content-type"]).group(1).encode()
            parts = request.content.split(b"--" + boundary)
            _head1, _, meta = parts[1].partition(b"\r\n\r\n")
            _head2, _, data = parts[2].partition(b"\r\n\r\n")
            metadata = json.loads(meta.rstrip(b"\r\n"))
            return httpx.Response(200, json=self._store(node_id, metadata, data[:-2]))
        if kind == "resumable":
            token = f"s{next(self._counter)}"
            self.sessions[token] = {"id": node_id, "metadata": json.loads(request.content or b"{}"),
                                    "data": bytearray()}
            return httpx.Response(200, headers={"Location": f"{UPLOAD_HOST}/{token}"})
        return self._error(400, "invalid", "uploadType")

    def _upload_piece(self, request: httpx.Request) -> httpx.Response:
        if "authorization" in request.headers:
            return self._error(400, "authError", "上传会话地址不该带令牌")
        token = request.url.path[1:]
        session = self.sessions.get(token)
        if session is None:
            return self._not_found()
        if request.method == "DELETE":
            del self.sessions[token]
            return httpx.Response(499)
        start, end, total = (int(x) for x in re.fullmatch(
            r"bytes (\d+)-(\d+)/(\d+)", request.headers["content-range"]).groups())
        if start != len(session["data"]):
            return self._error(400, "invalid", "片的起点不对")
        if (end + 1 - start) % 262_144 and end + 1 != total:
            return self._error(400, "invalid", "片大小必须是 256 KiB 的整数倍")
        session["data"].extend(request.content)
        if end + 1 < total:
            return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
        del self.sessions[token]
        return httpx.Response(200, json=self._store(session["id"], session["metadata"], bytes(session["data"])))
