"""内存里的最小 Microsoft Graph（OneDrive）服务器，供 httpx.MockTransport 用。只实现适配器用到的接口：
驱动器信息、按路径取条目、内容下载（302 到另一个域名，且那里**不许带 Authorization**）、直传、上传会话、
列子项（分页）、建文件夹、删除、改名/移动（可带 conflictBehavior=fail）。
可以让下一批请求失败（`fail_next`）来测 429/401/5xx。"""

from __future__ import annotations

import itertools
import re
from datetime import UTC, datetime
from urllib.parse import quote, unquote

import httpx

GRAPH = "https://graph.microsoft.com"
DOWNLOAD_HOST = "https://dl.fake-onedrive.test"
UPLOAD_HOST = "https://up.fake-onedrive.test"


class FakeGraph:
    def __init__(self, token: str = "tok", page_size: int = 2) -> None:
        self.token = token
        self.page_size = page_size
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {""}
        self.ids: dict[str, str] = {"": "root-id"}          # 路径 → id（改名时 id 不变）
        self.sessions: dict[str, dict] = {}
        self.fail_next: list[httpx.Response] = []
        self.requests: list[tuple[str, str, bool]] = []     # (方法, 地址, 有没有 Authorization)
        self._counter = itertools.count(1)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ── 工具 ────────────────────────────────────────────────────────────

    def _id(self, path: str) -> str:
        return self.ids.setdefault(path, f"id-{next(self._counter)}")

    def _item(self, path: str) -> dict:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        name = path.rsplit("/", 1)[-1]
        base = {"id": self._id(path), "name": name, "lastModifiedDateTime": now}
        if path in self.files:
            return {**base, "size": len(self.files[path]), "file": {}}
        return {**base, "size": 0, "folder": {"childCount": 0}}

    def _mkdirs(self, path: str) -> None:
        parts = path.split("/") if path else []
        for i in range(1, len(parts) + 1):
            self.dirs.add("/".join(parts[:i]))

    def _json(self, body: dict, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=body)

    @staticmethod
    def _error(status: int, code: str, message: str = "") -> httpx.Response:
        return httpx.Response(status, json={"error": {"code": code, "message": message}})

    # ── 入口 ────────────────────────────────────────────────────────────

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append((request.method, url.split("?")[0], "authorization" in request.headers))
        if self.fail_next:
            return self.fail_next.pop(0)
        if url.startswith(DOWNLOAD_HOST):
            if "authorization" in request.headers:
                return self._error(400, "invalidAuthenticationToken", "预签名地址不该带令牌")
            return httpx.Response(200, content=self.files[unquote(request.url.path)[1:]])
        if url.startswith(UPLOAD_HOST):
            return self._upload_piece(request)
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return self._error(401, "InvalidAuthenticationToken")
        path = unquote(request.url.path)
        if path == "/v1.0/me/drive":
            return self._json({"id": "drive-1"})
        match = re.fullmatch(r"/v1\.0/me/drive/root(?::/(.*?))?(:/content|:/children|:/createUploadSession|/children|:)?", path)
        if not match:
            return self._error(400, "invalidRequest", path)
        rel, tail = (match.group(1) or ""), (match.group(2) or "").lstrip(":")
        tail = tail.lstrip("/")
        method = request.method
        if tail == "content" and method == "GET":
            return self._download(rel)
        if tail == "content" and method == "PUT":
            self.files[rel] = request.content
            self._mkdirs(rel.rsplit("/", 1)[0] if "/" in rel else "")
            return self._json(self._item(rel), 201)
        if tail == "createUploadSession" and method == "POST":
            token = f"s{next(self._counter)}"
            self.sessions[token] = {"path": rel, "data": bytearray()}
            return self._json({"uploadUrl": f"{UPLOAD_HOST}/{token}"})
        if tail == "children" and method == "GET":
            return self._children(rel, request)
        if tail == "children" and method == "POST":
            return self._create_folder(rel, request)
        if tail == "" and method == "GET":
            if rel in self.files or rel in self.dirs:
                return self._json(self._item(rel))
            return self._error(404, "itemNotFound")
        if tail == "" and method == "DELETE":
            if rel in self.files:
                del self.files[rel]
                return httpx.Response(204)
            return self._error(404, "itemNotFound")
        if tail == "" and method == "PATCH":
            return self._patch(rel, request)
        return self._error(405, "methodNotAllowed")

    # ── 各接口 ──────────────────────────────────────────────────────────

    def _download(self, rel: str) -> httpx.Response:
        if rel not in self.files:
            return self._error(404, "itemNotFound")
        return httpx.Response(302, headers={"Location": f"{DOWNLOAD_HOST}/{quote(rel)}"})

    def _children(self, rel: str, request: httpx.Request) -> httpx.Response:
        if rel not in self.dirs:
            return self._error(404, "itemNotFound")
        prefix = rel + "/" if rel else ""
        names = {p for p in list(self.files) + list(self.dirs) if p.startswith(prefix) and p != rel
                 and "/" not in p[len(prefix):]}
        entries = [self._item(p) for p in sorted(names)]
        skip = int(request.url.params.get("$skiptoken", 0))
        page = entries[skip:skip + self.page_size]
        body: dict = {"value": page}
        if skip + self.page_size < len(entries):
            body["@odata.nextLink"] = (f"{GRAPH}{request.url.path}?$skiptoken={skip + self.page_size}")
        return self._json(body)

    def _create_folder(self, rel: str, request: httpx.Request) -> httpx.Response:
        import json
        name = json.loads(request.content)["name"]
        path = f"{rel}/{name}" if rel else name
        if rel not in self.dirs:
            return self._error(404, "itemNotFound")
        if path in self.dirs or path in self.files:
            return self._error(409, "nameAlreadyExists")
        self.dirs.add(path)
        return self._json(self._item(path), 201)

    def _patch(self, rel: str, request: httpx.Request) -> httpx.Response:
        import json
        body = json.loads(request.content)
        if rel not in self.files:
            return self._error(404, "itemNotFound")
        parent_path = next((p for p, i in self.ids.items() if i == body["parentReference"]["id"]), None)
        if parent_path is None:
            return self._error(404, "itemNotFound")
        target = f"{parent_path}/{body['name']}" if parent_path else body["name"]
        if target in self.files or target in self.dirs:
            return self._error(409, "nameAlreadyExists")
        self.files[target] = self.files.pop(rel)
        self.ids[target] = self.ids.pop(rel, self._id(target))
        return self._json(self._item(target))

    def _upload_piece(self, request: httpx.Request) -> httpx.Response:
        if "authorization" in request.headers:
            return self._error(400, "invalidAuthenticationToken", "上传会话地址不该带令牌")
        session = self.sessions.get(request.url.path[1:])
        if session is None:
            return self._error(404, "itemNotFound")
        if request.method == "DELETE":
            del self.sessions[request.url.path[1:]]
            return httpx.Response(204)
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", request.headers["content-range"])
        start, end, total = (int(x) for x in match.groups())
        if start != len(session["data"]) or (start % 327_680 and start):
            return self._error(416, "invalidRange")
        if (end + 1 - start) % 327_680 and end + 1 != total:
            return self._error(400, "invalidRange", "片大小必须是 320 KiB 的整数倍")
        session["data"].extend(request.content)
        if end + 1 == total:
            self.files[session["path"]] = bytes(session["data"])
            self._mkdirs(session["path"].rsplit("/", 1)[0] if "/" in session["path"] else "")
            return self._json(self._item(session["path"]), 201)
        return self._json({"nextExpectedRanges": [f"{end + 1}-"]}, 202)


class FakeMicrosoft:
    """登录服务 + Graph 合在一个传输里（按主机名分流）。`approve()` 模拟用户在微软页面上点了同意。"""

    def __init__(self, client_id: str, graph: FakeGraph | None = None) -> None:
        self.client_id = client_id
        self.graph = graph or FakeGraph()
        self.approved = False
        self.denied = False
        self.refresh_tokens = {"refresh-1"}        # 当前有效的刷新令牌
        self.rotate = True                         # 每次续期换发新的刷新令牌
        self.revoked = False
        self.log: list[str] = []
        self.codes: dict[str, str] = {"good-code": ""}   # 有效的授权码 → 它绑定的 PKCE challenge（"" = 不核对）
        self.redirect_uris: set[str] = set()              # 应用里登记过的回调地址；空 = 都接受
        self.last_form: dict[str, str] = {}
        self._n = itertools.count(2)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def approve(self) -> None:
        self.approved = True

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "login.microsoftonline.com":
            return self.graph.handle(request)
        form = dict(pair.split("=", 1) for pair in request.content.decode().split("&"))
        form = {k: unquote(v.replace("+", " ")) for k, v in form.items()}
        self.log.append(request.url.path.rsplit("/", 1)[-1] + ":" + form.get("grant_type", ""))
        if form.get("client_id") != self.client_id:
            return httpx.Response(400, json={"error": "invalid_client", "error_description": "AADSTS700016"})
        if request.url.path.endswith("/devicecode"):
            return httpx.Response(200, json={
                "device_code": "dev-code", "user_code": "ABCD-1234", "expires_in": 900, "interval": 5,
                "verification_uri": "https://microsoft.com/devicelogin"})
        self.last_form = form
        if form["grant_type"] == "authorization_code":
            if self.redirect_uris and form.get("redirect_uri") not in self.redirect_uris:
                return httpx.Response(400, json={"error": "invalid_request", "error_description": "AADSTS50011 reply url"})
            if form.get("code") not in self.codes or not form.get("code_verifier"):
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "AADSTS70000"})
            self.codes.pop(form["code"])
            return httpx.Response(200, json={"access_token": self.graph.token, "refresh_token": "refresh-1",
                                             "expires_in": 3600})
        if form["grant_type"].endswith("device_code"):
            if self.denied:
                return httpx.Response(400, json={"error": "authorization_declined"})
            if not self.approved:
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": self.graph.token, "refresh_token": "refresh-1",
                                             "expires_in": 3600})
        if self.revoked or form.get("refresh_token") not in self.refresh_tokens:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "AADSTS70008"})
        refresh = f"refresh-{next(self._n)}" if self.rotate else form["refresh_token"]
        self.refresh_tokens = {refresh}
        return httpx.Response(200, json={"access_token": self.graph.token, "refresh_token": refresh,
                                         "expires_in": 3600})
