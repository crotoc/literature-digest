"""OneDrive（个人和工作/学校账号）作 `RemoteStore`，走 Microsoft Graph v1.0。

不 import domain/features（lint 规则 2）。登录令牌从哪来、怎么续期不是这里的知识：调用方传一个
`token_provider(force_refresh: bool) -> str`，适配器只在需要时调用它（遇到 401 时带 `force_refresh=True`
再试一次）。

实现要点：
  - 按路径寻址：`/me/drive/root:/a/b.pdf`。中间文件夹：小文件直传时 Graph 会自动建；移动要先建好目标文件夹。
  - 小文件（≤ 4 MB）一次 PUT；更大的走「上传会话」，每片 10 MiB（必须是 320 KiB 的整数倍）。上传会话的
    地址自带授权，**不能再带 Authorization**（带了会被拒）。
  - 下载是 302 到预签名地址：只让 httpx 跟随跳转，跨域跳转时它会自动去掉 Authorization。
  - 限流（429）和暂时性 5xx 按 `Retry-After` 等一等再试，最多几次；仍不行抛 `RemoteUnavailable`。
  - 异常消息不含令牌。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, BinaryIO
from urllib.parse import quote

import httpx

from caps.remotestore import (
    CHUNK_SIZE,
    InvalidRemotePath,
    RemoteAuthError,
    RemoteExists,
    RemoteNotFound,
    RemoteObject,
    RemoteStoreError,
    RemoteUnavailable,
    source_size,
    validate_path,
)

GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT_SECONDS = 60
SIMPLE_UPLOAD_LIMIT = 4_000_000          # Graph 文档：直传上限 4 MB
UPLOAD_PIECE = 32 * 327_680              # 10 MiB，320 KiB 的整数倍
MAX_ATTEMPTS = 4
MAX_WAIT_SECONDS = 60
_BAD_NAME_CHARS = set('"*:<>?|\\')
_SELECT = "id,name,size,lastModifiedDateTime,file,folder"

TokenProvider = Callable[[bool], str]


def _check_names(path: str) -> None:
    """OneDrive 不收的文件名：提前说清楚，别等它回一个含糊的 400。"""
    for part in path.split("/"):
        if _BAD_NAME_CHARS & set(part):
            raise InvalidRemotePath('OneDrive 的文件名不能含 " * : < > ? | \\ 这些字符：' + part)
        if part != part.strip() or part.endswith("."):
            raise InvalidRemotePath("OneDrive 的文件名不能以空格或句号结尾，也不能以空格开头：" + part)


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _pieces(source: BinaryIO, total: int) -> Iterator[tuple[int, bytes]]:
    sent = 0
    while sent < total:
        chunk = source.read(min(UPLOAD_PIECE, total - sent))
        if not chunk:
            raise RemoteStoreError("要上传的文件读到一半断了")
        yield sent, chunk
        sent += len(chunk)


class OneDriveStore:
    def __init__(
        self, token_provider: TokenProvider, *, root: str = "",
        transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = token_provider
        self._root = "/".join(p for p in root.strip("/").split("/") if p)
        if self._root:
            _check_names(self._root)
        self._client = httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport)
        self._sleep = sleep

    # ── 内部 ────────────────────────────────────────────────────────────

    def _rel(self, path: str) -> str:
        return "/".join(p for p in (self._root, path) if p)

    def _item(self, path: str) -> str:
        rel = self._rel(path)
        return f"{GRAPH}/me/drive/root:/{quote(rel, safe='/')}" if rel else f"{GRAPH}/me/drive/root"

    def _children(self, path: str) -> str:
        item = self._item(path)
        return item + (":/children" if self._rel(path) else "/children")

    def _send(
        self, method: str, url: str, *, authorized: bool = True, retry: bool = True, **kwargs: Any,
    ) -> httpx.Response:
        """发请求：401 换新令牌重试一次；429/5xx 按 Retry-After 等一等再试。"""
        refreshed = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = dict(kwargs.pop("headers", {}) or {})
            if authorized:
                headers["Authorization"] = "Bearer " + self._token(refreshed)
            try:
                response = self._client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                if attempt < MAX_ATTEMPTS and retry:
                    self._sleep(min(2 ** attempt, MAX_WAIT_SECONDS))
                    kwargs["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
                    self._rewind(kwargs)
                    continue
                raise RemoteUnavailable(f"连不上 OneDrive：{type(exc).__name__}") from exc
            kwargs["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
            if response.status_code == 401 and authorized and not refreshed:
                refreshed = True
                self._rewind(kwargs)
                continue
            if response.status_code in (429, 500, 502, 503, 504) and attempt < MAX_ATTEMPTS and retry:
                wait = response.headers.get("Retry-After", "")
                self._sleep(min(float(wait) if wait.replace(".", "", 1).isdigit() else 2 ** attempt, MAX_WAIT_SECONDS))
                self._rewind(kwargs)
                continue
            return response
        raise RemoteUnavailable("OneDrive 暂时不可用")   # 不会走到

    @staticmethod
    def _rewind(kwargs: dict[str, Any]) -> None:
        content = kwargs.get("content")
        if hasattr(content, "seek"):
            content.seek(0)

    @staticmethod
    def _message(response: httpx.Response) -> str:
        try:
            error = response.json().get("error", {})
            return f"{error.get('code', '')}: {error.get('message', '')}"[:200]
        except (ValueError, AttributeError):
            return ""

    def _raise_for(self, response: httpx.Response, what: str) -> None:
        code = response.status_code
        if code == 401:
            raise RemoteAuthError("OneDrive 的登录已失效，请到设置里重新连接")
        if code == 403:
            raise RemoteAuthError("OneDrive 拒绝了这个操作（没有权限）")
        if code == 404:
            raise RemoteNotFound(what)
        if code == 507:
            raise RemoteStoreError("OneDrive 空间不足")
        if code in (423, 429) or code >= 500:
            raise RemoteUnavailable(f"OneDrive 暂时不可用（{code}）")
        raise RemoteStoreError(f"OneDrive {what} 失败（{code}）{self._message(response)}")

    def _get_item(self, path: str) -> dict | None:
        response = self._send("GET", self._item(path), params={"$select": _SELECT})
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._raise_for(response, path)
        return response.json()

    def _ensure_folder(self, rel: str) -> str:
        """逐级确认文件夹存在，返回最后一级的 id。`rel` 是相对 root 的路径，空 = root 本身。"""
        if not rel:
            return self._ensure_root()
        item = self._get_item(rel)
        if item is not None:
            if "folder" not in item:
                raise RemoteStoreError(f"OneDrive 里「{rel}」是个文件，不是文件夹")
            return item["id"]
        parent, _, leaf = rel.rpartition("/")
        self._ensure_folder(parent)
        response = self._send("POST", self._children(parent), json={
            "name": leaf, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"})
        if response.status_code == 409:                      # 别人刚建好
            item = self._get_item(rel)
            if item is not None:
                return item["id"]
        if response.status_code not in (200, 201):
            self._raise_for(response, f"建文件夹 {rel}")
        return response.json()["id"]

    def _ensure_root(self) -> str:
        if not self._root:
            item = self._get_item("")
            if item is None:
                raise RemoteStoreError("OneDrive 里没有这个盘")
            return item["id"]
        parts = self._root.split("/")
        current = ""
        for part in parts:                                    # root 自己要先逐级建出来
            nxt = f"{current}/{part}" if current else part
            if self._get_item_abs(nxt) is None:
                parent_url = (f"{GRAPH}/me/drive/root:/{quote(current, safe='/')}:/children"
                              if current else f"{GRAPH}/me/drive/root/children")
                response = self._send("POST", parent_url, json={
                    "name": part, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"})
                if response.status_code not in (200, 201, 409):
                    self._raise_for(response, f"建文件夹 {nxt}")
            current = nxt
        return self._get_item_abs(current)["id"]

    def _get_item_abs(self, rel: str) -> dict | None:
        response = self._send("GET", f"{GRAPH}/me/drive/root:/{quote(rel, safe='/')}", params={"$select": _SELECT})
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            self._raise_for(response, rel)
        return response.json()

    # ── RemoteStore ─────────────────────────────────────────────────────

    def check(self) -> None:
        response = self._send("GET", f"{GRAPH}/me/drive", params={"$select": "id"})
        if response.status_code != 200:
            self._raise_for(response, "访问 OneDrive")
        self._ensure_root()

    def put(self, path: str, source: BinaryIO) -> RemoteObject:
        validate_path(path)
        _check_names(path)
        size = source_size(source)
        if size <= SIMPLE_UPLOAD_LIMIT:
            response = self._send("PUT", self._item(path) + ":/content", content=source.read(),
                                  headers={"Content-Type": "application/octet-stream"})
            if response.status_code not in (200, 201):
                self._raise_for(response, f"上传 {path}")
            return RemoteObject(path, size, _parse_time(response.json().get("lastModifiedDateTime")))
        return self._put_large(path, source, size)

    def _put_large(self, path: str, source: BinaryIO, size: int) -> RemoteObject:
        session = self._send("POST", self._item(path) + ":/createUploadSession",
                             json={"item": {"@microsoft.graph.conflictBehavior": "replace"}})
        if session.status_code != 200:
            self._raise_for(session, f"开始上传 {path}")
        upload_url = session.json()["uploadUrl"]
        done = None
        try:
            for start, piece in _pieces(source, size):
                end = start + len(piece) - 1
                response = self._send(
                    "PUT", upload_url, authorized=False, content=piece,
                    headers={"Content-Range": f"bytes {start}-{end}/{size}"},
                    timeout=httpx.Timeout(TIMEOUT_SECONDS, read=300))
                if response.status_code in (200, 201):
                    done = response.json()
                elif response.status_code != 202:
                    self._raise_for(response, f"上传 {path}")
        except RemoteStoreError:
            try:                                              # 放弃这次会话，免得网盘上留下半截文件
                self._send("DELETE", upload_url, authorized=False, retry=False)
            except RemoteStoreError:
                pass
            raise
        if done is None:
            raise RemoteStoreError(f"OneDrive 没有确认 {path} 上传完成")
        return RemoteObject(path, size, _parse_time(done.get("lastModifiedDateTime")))

    def get(self, path: str) -> Iterator[bytes]:
        validate_path(path)
        _check_names(path)
        refreshed = False
        while True:
            try:
                with self._client.stream(
                    "GET", self._item(path) + ":/content", follow_redirects=True,
                    headers={"Authorization": "Bearer " + self._token(refreshed)},
                ) as response:
                    if response.status_code == 401 and not refreshed:
                        refreshed = True
                        continue
                    if response.status_code != 200:
                        response.read()
                        self._raise_for(response, path)
                    yield from response.iter_bytes(CHUNK_SIZE)
                    return
            except httpx.HTTPError as exc:
                raise RemoteUnavailable(f"下载中断：{type(exc).__name__}") from exc

    def stat(self, path: str) -> RemoteObject | None:
        validate_path(path)
        _check_names(path)
        item = self._get_item(path)
        if item is None or "folder" in item:
            return None
        return RemoteObject(path, int(item.get("size", 0)), _parse_time(item.get("lastModifiedDateTime")))

    def list(self, prefix: str = "") -> list[RemoteObject]:
        if prefix:
            validate_path(prefix)
        found: list[RemoteObject] = []
        pending = [prefix.strip("/")]
        while pending:
            current = pending.pop()
            url: str | None = self._children(current)
            params: dict[str, Any] | None = {"$select": _SELECT, "$top": 200}
            while url:
                response = self._send("GET", url, params=params)
                if response.status_code == 404:
                    break
                if response.status_code != 200:
                    self._raise_for(response, f"列目录 {current or '/'}")
                body = response.json()
                for entry in body.get("value", []):
                    rel = f"{current}/{entry['name']}" if current else entry["name"]
                    if "folder" in entry:
                        pending.append(rel)
                    else:
                        found.append(RemoteObject(rel, int(entry.get("size", 0)),
                                                  _parse_time(entry.get("lastModifiedDateTime"))))
                url, params = body.get("@odata.nextLink"), None    # nextLink 已带全部参数
        return sorted(found, key=lambda o: o.path)

    def delete(self, path: str) -> bool:
        validate_path(path)
        _check_names(path)
        response = self._send("DELETE", self._item(path))
        if response.status_code == 404:
            return False
        if response.status_code not in (200, 202, 204):
            self._raise_for(response, f"删除 {path}")
        return True

    def move(self, source: str, target: str) -> None:
        validate_path(source)
        validate_path(target)
        _check_names(source)
        _check_names(target)
        if self.stat(source) is None:
            raise RemoteNotFound(source)
        if self.stat(target) is not None or self._get_item(target) is not None:
            raise RemoteExists(target)
        parent, _, name = target.rpartition("/")
        parent_id = self._ensure_folder(parent)
        response = self._send("PATCH", self._item(source), json={
            "parentReference": {"id": parent_id}, "name": name,
            "@microsoft.graph.conflictBehavior": "fail"})
        if response.status_code == 409:
            raise RemoteExists(target)
        if response.status_code == 404:
            raise RemoteNotFound(source)
        if response.status_code != 200:
            self._raise_for(response, f"移动 {source}")
