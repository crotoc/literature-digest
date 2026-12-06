"""扩展的 AI 总结第二入口（`POST /api/extension/ai/assess`）。

设置（AI 连接、点评模板、LLM 响应桩）全部借用
`app/pages/library/tests/test_library.py` 已经验证过的那套 helper 形状——
同一份点评逻辑，这里只验证"扩展这条入口接得对"，不重新验证
`features/ai_enrichment` 本身（那边自己的测试覆盖了）。
"""

import json
import re

import httpx

from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency

PASSWORD = "correct-horse-battery-staple"
SAMPLE_RIS = "TY  - JOUR\nTI  - Sample For AI Assess\nPY  - 2022///\nER  -\n"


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


def _import_sample(client):
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    response = client.post(f"{library_url}import", data={"format": "ris", "raw_text": SAMPLE_RIS})
    return int(re.search(r"work_id=(\d+)", response.text).group(1))


def _create_ai_profile(client, *, name="ai1"):
    return client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": name, "model": "gpt-4o-mini", "api_key": "sk-test", "base_url": ""},
    )


def _create_review_templates(client, *names):
    for name in names:
        client.post("/settings/ai-review-templates", data={"name": name, "instruction": f"写一段关于{name}的点评"})


def _create_tag_templates(client, *names):
    for name in names:
        client.post(
            "/settings/ai-tag-templates", data={"name": name, "instruction": f"按{name}这个角度打标签"}
        )


def _review_transport(body="测试点评。", tags=None):
    def handler(request: httpx.Request) -> httpx.Response:
        keys = re.findall(r"key=(t\d+)", request.content.decode())
        payload = {"sections": [{"key": key, "body": body} for key in keys], "tags": list(tags or [])}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    return httpx.MockTransport(handler)


def _tag_transport(tags=None):
    payload = {"tags": list(tags or [])}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    return httpx.MockTransport(handler)


def test_assess_writes_sections_and_tags(client):
    _register(client, username="extai1", email="extai1@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        body="这是一段点评。", tags=["topic-x"]
    )
    try:
        response = client.post(
            "/api/extension/ai/assess", params={"work_id": work_id}, headers=_auth(token)
        )
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["work_id"] == work_id
    assert len(body["tags"]) == 1
    assert body["tags"][0]["name"] == "topic-x"
    assert body["tags"][0]["ai"] is True
    assert isinstance(body["tags"][0]["id"], int)
    assert body["sections"][0]["body"] == "这是一段点评。"
    assert body["sections"][0]["heading"] == "速读卡"


def test_assess_without_ai_profile_returns_400(client):
    _register(client, username="extai2", email="extai2@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post("/api/extension/ai/assess", params={"work_id": work_id}, headers=_auth(token))

    assert response.status_code == 400
    assert "AI 模型连接" in response.json()["detail"]


def test_assess_rejects_work_from_another_account(client):
    _register(client, username="extai3", email="extai3@example.org")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="extai4", email="extai4@example.org")
    token = _api_token(client)
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")

    response = client.post(
        "/api/extension/ai/assess", params={"work_id": other_work_id}, headers=_auth(token)
    )

    assert response.status_code == 404


def test_tag_only_writes_tags_no_sections(client):
    """`/ai/tag` 是"只打标签、不点评"的独立路径——和 `/ai/assess` 不是同一个
    动作，不需要点评模板，只需要标签模板。"""
    _register(client, username="extai5", email="extai5@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    _create_ai_profile(client)
    _create_tag_templates(client, "主题")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _tag_transport(
        tags=["tag-from-ai-tag"]
    )
    try:
        response = client.post(
            "/api/extension/ai/tag", params={"work_id": work_id}, headers=_auth(token)
        )
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["work_id"] == work_id
    assert "sections" not in body
    assert len(body["tags"]) == 1
    assert body["tags"][0]["name"] == "tag-from-ai-tag"
    assert body["tags"][0]["ai"] is True


def test_tag_without_ai_profile_returns_400(client):
    _register(client, username="extai6", email="extai6@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post("/api/extension/ai/tag", params={"work_id": work_id}, headers=_auth(token))

    assert response.status_code == 400


def test_tag_rejects_work_from_another_account(client):
    _register(client, username="extai7", email="extai7@example.org")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="extai8", email="extai8@example.org")
    token = _api_token(client)
    _create_ai_profile(client)
    _create_tag_templates(client, "主题")

    response = client.post("/api/extension/ai/tag", params={"work_id": other_work_id}, headers=_auth(token))

    assert response.status_code == 404


def test_get_sections_returns_current_sections_without_re_assessing(client):
    """popup 里"已经点评过，点一下就直接看结果"那条路——只读，不重新打 LLM。"""
    _register(client, username="extai9", email="extai9@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        body="点评内容。"
    )
    try:
        client.post("/api/extension/ai/assess", params={"work_id": work_id}, headers=_auth(token))
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)

    response = client.get("/api/extension/ai/sections", params={"work_id": work_id}, headers=_auth(token))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["work_id"] == work_id
    assert len(body["sections"]) == 1
    assert body["sections"][0]["heading"] == "速读卡"
    assert body["sections"][0]["body"] == "点评内容。"
    assert isinstance(body["sections"][0]["id"], int)


def test_save_section_persists_the_edit(client):
    _register(client, username="extai10", email="extai10@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        body="原文。"
    )
    try:
        client.post("/api/extension/ai/assess", params={"work_id": work_id}, headers=_auth(token))
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)
    section_id = client.get(
        "/api/extension/ai/sections", params={"work_id": work_id}, headers=_auth(token)
    ).json()["sections"][0]["id"]

    response = client.post(
        f"/api/extension/ai/sections/{section_id}/save",
        params={"work_id": work_id}, json={"body": "改过的内容。"}, headers=_auth(token),
    )
    assert response.status_code == 200, response.text

    sections = client.get(
        "/api/extension/ai/sections", params={"work_id": work_id}, headers=_auth(token)
    ).json()["sections"]
    assert sections[0]["body"] == "改过的内容。"


def test_save_section_rejects_section_from_another_work(client):
    """`section_id` 从客户端来，不可信——两道归属校验，不是只查 work 一道。"""
    _register(client, username="extai11", email="extai11@example.org")
    work_id = _import_sample(client)
    other_work_id = _import_sample(client)
    token = _api_token(client)
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        body="原文。"
    )
    try:
        client.post("/api/extension/ai/assess", params={"work_id": work_id}, headers=_auth(token))
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)
    section_id = client.get(
        "/api/extension/ai/sections", params={"work_id": work_id}, headers=_auth(token)
    ).json()["sections"][0]["id"]

    response = client.post(
        f"/api/extension/ai/sections/{section_id}/save",
        params={"work_id": other_work_id}, json={"body": "偷改的内容。"}, headers=_auth(token),
    )

    assert response.status_code == 404
