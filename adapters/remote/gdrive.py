"""Google Drive 作 `RemoteStore`，走 Drive API v3，权限范围 `drive.file`。

不 import domain/features（lint 规则 2）。登录令牌从哪来不是这里的知识：调用方传一个
`token_provider(force_refresh: bool) -> str`，遇到 401 时带 `force_refresh=True` 再试一次。

实现要点：
  - Drive 按 **id** 寻址，不是按路径。`drive.file` 只看得到应用自己建的文件，所以根文件夹由我们在 My Drive 的
    `root` 下逐级建出来；`_folder_id` 逐级解析路径并缓存 {路径: id}，任何 404 都清缓存重来一次。
  - 同一个文件夹下允许同名重复（Drive 的真实行为）：一律取最早创建的那个。
  - ≤ 5 MB 用 multipart 一次传；更大的走可续传会话，每片 8 MiB（必须是 256 KiB 的整数倍）。会话地址自带授权，
    **不能再带 Authorization**。
  - 403 要看 reason：限流类当 429 重试，配额满报「空间不足」，其它才是没权限。
  - 限流（429）和暂时性 5xx 按 `Retry-After` 等一等再试，最多几次；仍不行抛 `RemoteUnavailable`。
  - 异常消息不含令牌。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any, BinaryIO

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

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
TIMEOUT_SECONDS = 60
SIMPLE_UPLOAD_LIMIT = 5 * 1024 * 1024    # 文档：multipart 适合 ≤ 5 MB
UPLOAD_PIECE = 32 * 262_144              # 8 MiB，256 KiB 的整数倍
MAX_ATTEMPTS = 4
MAX_WAIT_SECONDS = 60
_FIELDS = "id,name,mimeType,size,modifiedTime,parents"
_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"}
_BOUNDARY = "scholarmind-multipart-boundary"

TokenProvider = Callable[[bool], str]


def _parse_time(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _quote(value: str) -> str:
    """放进 files.list 的 q 里的字符串字面量：反斜杠和单引号要转义。"""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _reason(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["errors"][0]["reason"])
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return ""


def _is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 429 or (response.status_code == 403 and _reason(response) in _RATE_REASONS)


def _pieces(source: BinaryIO, total: int) -> Iterator[tuple[int, bytes]]:
    sent = 0
    while sent < total:
        chunk = source.read(min(UPLOAD_PIECE, total - sent))
        if not chunk:
            raise RemoteStoreError("要上传的文件读到一半断了")
        yield sent, chunk
        sent += len(chunk)


def _multipart(metadata: dict, data: bytes) -> bytes:
    head = (f"--{_BOUNDARY}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
            f"--{_BOUNDARY}\r\nContent-Type: application/octet-stream\r\n\r\n")
    return head.encode() + data + f"\r\n--{_BOUNDARY}--".encode()


def _object(path: str, item: dict) -> RemoteObject:
    return RemoteObject(path, int(item.get("size") or 0), _parse_time(item.get("modifiedTime")))


class GoogleDriveStore:
    def __init__(
        self, token_provider: TokenProvider, *, root: str = "",
        transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = token_provider
        self._root_parts = [p for p in root.strip("/").split("/") if p]
        self._client = httpx.Client(timeout=TIMEOUT_SECONDS, transport=transport)
        self._sleep = sleep
        self._folders: dict[str, str] = {}       # 完整路径（含 root 前缀）→ 文件夹 id

    # ── 请求 ────────────────────────────────────────────────────────────

    def _send(
        self, method: str, url: str, *, authorized: bool = True, retry: bool = True, **kwargs: Any,
    ) -> httpx.Response:
        """发请求：401 换新令牌重试一次；限流/暂时性 5xx 按 Retry-After 等一等再试。"""
        extra = dict(kwargs.pop("headers", {}) or {})
        refreshed = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = dict(extra)
            if authorized:
                headers["Authorization"] = "Bearer " + self._token(refreshed)
            try:
                response = self._client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                if attempt < MAX_ATTEMPTS and retry:
                    self._sleep(min(2 ** attempt, MAX_WAIT_SECONDS))
                    continue
                raise RemoteUnavailable(f"连不上 Google Drive：{type(exc).__name__}") from exc
            if response.status_code == 401 and authorized and not refreshed:
                refreshed = True
                continue
            if (_is_rate_limited(response) or response.status_code in (500, 502, 503, 504)) \
                    and attempt < MAX_ATTEMPTS and retry:
                wait = response.headers.get("Retry-After", "")
                self._sleep(min(float(wait) if wait.replace(".", "", 1).isdigit() else 2 ** attempt, MAX_WAIT_SECONDS))
                continue
            return response
        raise RemoteUnavailable("Google Drive 暂时不可用")   # 不会走到

    @staticmethod
    def _message(response: httpx.Response) -> str:
        try:
            error = response.json().get("error", {})
            return f"{_reason(response)}: {error.get('message', '')}"[:200]
        except (ValueError, AttributeError):
            return ""

    def _raise_for(self, response: httpx.Response, what: str) -> None:
        code = response.status_code
        if code == 401:
            raise RemoteAuthError("Google Drive 的登录已失效，请到设置里重新连接")
        if code == 403:
            reason = _reason(response)
            if reason in _RATE_REASONS:
                raise RemoteUnavailable("Google Drive 暂时限流（403）")
            if reason == "storageQuotaExceeded":
                raise RemoteStoreError("Google Drive 空间不足")
            raise RemoteAuthError("Google Drive 拒绝了这个操作（没有权限）")
        if code == 404:
            raise RemoteNotFound(what)
        if code == 429 or code >= 500:
            raise RemoteUnavailable(f"Google Drive 暂时不可用（{code}）")
        raise RemoteStoreError(f"Google Drive {what} 失败（{code}）{self._message(response)}")

    def _retrying(self, fn: Callable[[], Any]) -> Any:
        """文件夹缓存可能过期（别处删了/挪了）：遇到 404 清缓存重来一次。"""
        try:
            return fn()
        except RemoteNotFound:
            self._folders.clear()
            return fn()

    # ── 按 id 寻址 ──────────────────────────────────────────────────────

    def _find(self, parent_id: str, name: str, folder: bool | None = None) -> dict | None:
        """`parent_id` 下叫 `name` 的条目；有重复取最早创建的。folder：True 只找文件夹，False 只找文件。"""
        q = f"'{_quote(parent_id)}' in parents and name='{_quote(name)}' and trashed=false"
        if folder is True:
            q += f" and mimeType='{FOLDER_MIME}'"
        elif folder is False:
            q += f" and mimeType!='{FOLDER_MIME}'"
        response = self._send("GET", f"{API}/files", params={
            "q": q, "fields": f"files({_FIELDS})", "orderBy": "createdTime", "pageSize": 10})
        if response.status_code != 200:
            self._raise_for(response, name)
        files = response.json().get("files", [])
        return files[0] if files else None

    def _create_folder(self, parent_id: str, name: str) -> str:
        response = self._send("POST", f"{API}/files", params={"fields": "id"}, json={
            "name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]})
        if response.status_code not in (200, 201):
            self._raise_for(response, f"建文件夹 {name}")
        return response.json()["id"]

    def _folder_id(self, path: str, create: bool) -> str | None:
        """相对 root 的文件夹路径 → id；空 = root 本身。没有且不许建就返回 None。"""
        parts = self._root_parts + [p for p in path.split("/") if p]
        current, walked = "root", ""
        for part in parts:
            walked = f"{walked}/{part}" if walked else part
            cached = self._folders.get(walked)
            if cached is not None:
                current = cached
                continue
            item = self._find(current, part, folder=True)
            if item is not None:
                current = item["id"]
            elif create:
                current = self._create_folder(current, part)
            else:
                return None
            self._folders[walked] = current
        return current

    def _locate(self, path: str) -> dict | None:
        parent, _, name = path.rpartition("/")
        parent_id = self._folder_id(parent, create=False)
        if parent_id is None:
            return None
        return self._find(parent_id, name, folder=False)

    # ── RemoteStore ─────────────────────────────────────────────────────

    def check(self) -> None:
        response = self._send("GET", f"{API}/about", params={"fields": "user"})
        if response.status_code != 200:
            self._raise_for(response, "访问 Google Drive")
        self._retrying(lambda: self._folder_id("", create=True))

    def put(self, path: str, source: BinaryIO) -> RemoteObject:
        validate_path(path)
        size = source_size(source)
        start = source.tell()

        def attempt() -> RemoteObject:
            source.seek(start)
            parent, _, name = path.rpartition("/")
            parent_id = self._folder_id(parent, create=True)
            existing = self._find(parent_id, name, folder=False)
            if size <= SIMPLE_UPLOAD_LIMIT:
                return self._put_small(path, name, parent_id, existing, source.read())
            return self._put_large(path, name, parent_id, existing, source, size)

        return self._retrying(attempt)

    def _put_small(self, path: str, name: str, parent_id: str, existing: dict | None, data: bytes) -> RemoteObject:
        if existing is None:
            method, url, metadata = "POST", UPLOAD, {"name": name, "parents": [parent_id]}
        else:
            method, url, metadata = "PATCH", f"{UPLOAD}/{existing['id']}", {}
        response = self._send(
            method, url, params={"uploadType": "multipart", "fields": _FIELDS},
            content=_multipart(metadata, data),
            headers={"Content-Type": f"multipart/related; boundary={_BOUNDARY}"})
        if response.status_code not in (200, 201):
            self._raise_for(response, f"上传 {path}")
        return _object(path, response.json())

    def _put_large(
        self, path: str, name: str, parent_id: str, existing: dict | None, source: BinaryIO, size: int,
    ) -> RemoteObject:
        if existing is None:
            method, url, metadata = "POST", UPLOAD, {"name": name, "parents": [parent_id]}
        else:
            method, url, metadata = "PATCH", f"{UPLOAD}/{existing['id']}", {}
        session = self._send(
            method, url, params={"uploadType": "resumable", "fields": _FIELDS}, json=metadata,
            headers={"X-Upload-Content-Length": str(size)})
        if session.status_code != 200:
            self._raise_for(session, f"开始上传 {path}")
        upload_url = session.headers.get("Location")
        if not upload_url:
            raise RemoteStoreError("Google Drive 没有给出上传地址")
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
                elif response.status_code != 308:
                    self._raise_for(response, f"上传 {path}")
        except RemoteStoreError:
            try:                                              # 放弃这次会话
                self._send("DELETE", upload_url, authorized=False, retry=False)
            except RemoteStoreError:
                pass
            raise
        if done is None:
            raise RemoteStoreError(f"Google Drive 没有确认 {path} 上传完成")
        return _object(path, done)

    def get(self, path: str) -> Iterator[bytes]:
        validate_path(path)
        item = self._retrying(lambda: self._locate(path))
        if item is None:
            raise RemoteNotFound(path)
        refreshed = False
        while True:
            try:
                with self._client.stream(
                    "GET", f"{API}/files/{item['id']}", params={"alt": "media"},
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
        item = self._retrying(lambda: self._locate(path))
        return None if item is None else _object(path, item)

    def list(self, prefix: str = "") -> list[RemoteObject]:
        prefix = prefix.strip("/")
        if prefix:
            validate_path(prefix)
        return self._retrying(lambda: self._list(prefix))

    def _list(self, prefix: str) -> list[RemoteObject]:
        root_id = self._folder_id(prefix, create=False)
        if root_id is None:
            return []
        found: dict[str, RemoteObject] = {}
        pending = [(prefix, root_id)]
        while pending:
            current, folder_id = pending.pop()
            seen_folders: set[str] = set()
            token: str | None = None
            while True:
                params: dict[str, Any] = {
                    "q": f"'{_quote(folder_id)}' in parents and trashed=false",
                    "fields": f"nextPageToken,files({_FIELDS})", "orderBy": "createdTime", "pageSize": 1000}
                if token:
                    params["pageToken"] = token
                response = self._send("GET", f"{API}/files", params=params)
                if response.status_code != 200:
                    self._raise_for(response, f"列目录 {current or '/'}")
                body = response.json()
                for entry in body.get("files", []):
                    rel = f"{current}/{entry['name']}" if current else entry["name"]
                    if entry.get("mimeType") == FOLDER_MIME:
                        if entry["name"] not in seen_folders:      # 重名文件夹只认最早的，和路径解析一致
                            seen_folders.add(entry["name"])
                            pending.append((rel, entry["id"]))
                    elif rel not in found:                          # 重名文件只认最早的
                        found[rel] = _object(rel, entry)
                token = body.get("nextPageToken")
                if not token:
                    break
        return [found[p] for p in sorted(found)]

    def delete(self, path: str) -> bool:
        validate_path(path)
        item = self._retrying(lambda: self._locate(path))
        if item is None:
            return False
        response = self._send("DELETE", f"{API}/files/{item['id']}")
        if response.status_code == 404:
            return False
        if response.status_code not in (200, 204):
            self._raise_for(response, f"删除 {path}")
        return True

    def move(self, source: str, target: str) -> None:
        validate_path(source)
        validate_path(target)
        self._retrying(lambda: self._move(source, target))

    def _move(self, source: str, target: str) -> None:
        item = self._locate(source)
        if item is None:
            raise RemoteNotFound(source)
        if self._locate(target) is not None:
            raise RemoteExists(target)
        parent, _, name = target.rpartition("/")
        new_parent = self._folder_id(parent, create=True)
        old_parent = (item.get("parents") or [None])[0]
        params: dict[str, Any] = {"fields": "id"}
        if new_parent != old_parent:
            params["addParents"] = new_parent
            if old_parent:
                params["removeParents"] = old_parent
        response = self._send("PATCH", f"{API}/files/{item['id']}", params=params, json={"name": name})
        if response.status_code != 200:
            self._raise_for(response, f"移动 {source}")
