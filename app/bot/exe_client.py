"""调 `/api/v1/exe` 的最小 HTTP 客户端。**bot 的全部业务能力都从这里过**——bot 自己
不 import domain/features 去做文献操作，所以「能做什么」永远等于命令表。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

#: 同步 AI 命令（chat/chatend）要等 LLM，给得宽一些。
TIMEOUT_SECONDS = 180


class ExeError(Exception):
    """命令没跑成。`detail` 是服务端给的原话（422 时是参数错误列表的 JSON），
    原样喂回规划器让它自己改。"""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


def _param_value(value: Any):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return [_param_value(v) for v in value]
    return str(value)


class ExeClient:
    def __init__(
        self, base_url: str, token: str, *, transport=None, client: httpx.Client | None = None
    ) -> None:
        """`client`：测试里直接塞 FastAPI 的 `TestClient`（它就是个 `httpx.Client`），
        于是 bot 打的是真路由，不是对着假响应写的断言。"""
        self._headers = {"X-Api-Key": token}
        self._client = client or httpx.Client(
            base_url=base_url.rstrip("/"), timeout=TIMEOUT_SECONDS, transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def commands(self) -> list[dict]:
        """当天的命令表（`GET /api/v1/exe`）——命令清单唯一的出口。"""
        body = self._raise(self._client.get("/api/v1/exe", headers=self._headers))
        return body["result"]["commands"]

    def call(self, cmd: str, params: dict[str, Any] | None = None) -> dict:
        """跑一条命令，回信封 `{cmd, ok, result, job_id}`。参数值 None 的丢掉。"""
        query = {"cmd": cmd}
        for key, value in (params or {}).items():
            if value is not None:
                query[key] = _param_value(value)
        return self._raise(self._client.post("/api/v1/exe", params=query, headers=self._headers))

    @staticmethod
    def _raise(response: httpx.Response) -> dict:
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            if not isinstance(detail, str):
                detail = json.dumps(detail, ensure_ascii=False)
            raise ExeError(response.status_code, detail)
        return response.json()
