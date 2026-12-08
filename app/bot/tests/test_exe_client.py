"""机器人调网页接口：网页服务重启时要等它回来。"""

from __future__ import annotations

import httpx

from app.bot import exe_client


def test_connection_refused_is_retried_until_the_server_is_back(monkeypatch):
    monkeypatch.setattr(exe_client, "CONNECT_RETRY_DELAYS", (0, 0, 0))
    attempts = []

    def handler(request):
        attempts.append(request.url.path)
        if len(attempts) < 3:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"cmd": "dirs", "ok": True, "result": {}})

    client = exe_client.ExeClient("http://web", "token", transport=httpx.MockTransport(handler))
    assert client.call("dirs")["ok"] is True
    assert len(attempts) == 3
