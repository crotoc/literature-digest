"""扩展的发消息第二入口（`telegram.py` + 新补的 `features/chat_delivery`）。

没有对应的网页设置分区，配置入口直接开在这条扩展 API 上（见 `telegram.py`
文件头），所以这里既测配置（`/telegram/destinations`）又测发送
（`/telegram/send`）。
"""

import re

PASSWORD = "correct-horse-battery-staple"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _api_token(client):
    response = client.post("/settings/extension/tokens/create", data={"name": "测试"})
    match = re.search(r'<code class="user-select-all[^"]*"[^>]*>([^<]+)</code>', response.text)
    return match.group(1).strip()


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_add_destination_and_list(client):
    _register(client, username="exttg1", email="exttg1@example.org")
    token = _api_token(client)

    created = client.post(
        "/api/extension/telegram/destinations",
        json={"name": "实验室频道", "chat_id": "-100123", "bot_token": "123:ABC"},
        headers=_auth(token),
    )
    assert created.status_code == 200, created.text
    assert created.json()["is_default"] is True

    listed = client.get("/api/extension/telegram/destinations", headers=_auth(token)).json()
    assert len(listed) == 1
    assert listed[0]["chat_id"] == "-100123"


def test_send_without_destination_returns_failed_status(client):
    """没配目的地时返回 `{"status": "failed", ...}`，不是一个 500——这是
    `TelegramNotConfigured` 被 `telegram.py` 显式接住翻译的那条路径。"""
    _register(client, username="exttg2", email="exttg2@example.org")
    token = _api_token(client)

    response = client.post(
        "/api/extension/telegram/send", json={"text": "hello"}, headers=_auth(token)
    )

    assert response.status_code == 200
    assert response.json()["status"] == "failed"


def test_send_success_uses_real_bot_api_call_shape(client, monkeypatch):
    """不打真实网络——打桩 `features.chat_delivery.service._telegram_send`
    （`send_telegram_message` 内部直接调用的那个名字），只验证这条扩展 API
    把结果原样传回。真正的"按配置拼 Bot API 请求"由
    `features/chat_delivery/tests/test_service.py` 用 `httpx.MockTransport`
    验证过，这里不重复。"""
    _register(client, username="exttg3", email="exttg3@example.org")
    token = _api_token(client)
    client.post(
        "/api/extension/telegram/destinations",
        json={"chat_id": "-100999", "bot_token": "123:ABC"},
        headers=_auth(token),
    )

    from features.chat_delivery import service as chat_delivery_service

    monkeypatch.setattr(
        chat_delivery_service, "_telegram_send", lambda *a, **k: {"message_id": 7}
    )

    response = client.post(
        "/api/extension/telegram/send", json={"text": "新文献推送"}, headers=_auth(token)
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "success", "message_id": 7}
