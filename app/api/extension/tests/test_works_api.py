"""扩展的"加入文献库 + 查重"。

查重顺序是标题+年份 → DOI → PMID（见 `works.py` 文件头）：构造一篇"DOI 抓错
但标题年份对得上"的场景，确认标题优先命中——这是这次相对 v1（只查 DOI）的
真正行为变化，必须有测试盯着，不然退回"只查 DOI"不会有任何测试变红。
"""


import json
import re

import httpx

from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency
from app.shell.deps import db as db_dependency
from domain.attachments import create_attachment
from infra.db import bind_test_tenant

PASSWORD = "correct-horse-battery-staple"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _api_token(client):
    response = client.post("/settings/extension/tokens/create", data={"name": "测试"})
    assert response.status_code == 200, response.text
    match = re.search(r'<code class="user-select-all[^"]*"[^>]*>([^<]+)</code>', response.text)
    assert match is not None, "页面上没有明文令牌"
    return match.group(1).strip()


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_add_creates_a_new_work(client):
    _register(client, username="works1", email="works1@example.org")
    token = _api_token(client)

    response = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "A Convex Approach", "authors": ["Zhang Wei"], "year": 2020, "doi": "10.1/abc"},
        headers=_auth(token),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True
    work_id = body["work_id"]

    # 再加一次同一篇（同一个 DOI）——幂等，不建第二条。
    again = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "A Convex Approach", "year": 2020, "doi": "10.1/abc"},
        headers=_auth(token),
    )
    assert again.json()["work_id"] == work_id
    assert again.json()["created"] is False


def test_state_matches_by_title_year_when_doi_is_wrong(client):
    """页面抓到的 DOI 是错的（比如正则抓到页面上另一个 DOI），但标题+年份对得上
    ——按标题+年份这一层应该先命中，不能因为 DOI 对不上就判定"没入库"。"""
    _register(client, username="works2", email="works2@example.org")
    token = _api_token(client)

    added = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "Shared And Distinct Genetic Components", "year": 2021, "doi": "10.9999/correct"},
        headers=_auth(token),
    )
    work_id = added.json()["work_id"]

    state = client.get(
        "/api/extension/library/state",
        params={"title": "Shared And Distinct Genetic Components", "year": 2021, "doi": "10.9999/WRONG-DOI-FROM-PAGE"},
        headers=_auth(token),
    )
    assert state.status_code == 200, state.text
    body = state.json()
    assert body["in_library"] is True
    assert body["work"]["work_id"] == work_id


def test_state_falls_back_to_doi_when_title_does_not_match(client):
    _register(client, username="works3", email="works3@example.org")
    token = _api_token(client)
    added = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "Original Title", "year": 2019, "doi": "10.5555/same"},
        headers=_auth(token),
    )
    work_id = added.json()["work_id"]

    # 标题完全不一样（比如页面标题和导入时不同的翻译/截断），但 DOI 对得上。
    state = client.get(
        "/api/extension/library/state",
        params={"title": "A Totally Different Rendering Of The Title", "year": 2019, "doi": "10.5555/same"},
        headers=_auth(token),
    )
    body = state.json()
    assert body["in_library"] is True
    assert body["work"]["work_id"] == work_id
    assert body["work"]["title"] == "Original Title"
    assert body["work"]["chat_url"] == f"/l/works3-的文库-1/works/{work_id}/chat"
    assert body["work"]["library_url"] == f"/l/works3-的文库-1/?work_id={work_id}"


def test_state_not_in_library(client):
    _register(client, username="works4", email="works4@example.org")
    token = _api_token(client)
    state = client.get(
        "/api/extension/library/state",
        params={"title": "Never Seen Before", "year": 2024},
        headers=_auth(token),
    )
    assert state.json() == {"in_library": False, "work": None}


def test_requires_authentication(client):
    response = client.get("/api/extension/library/state", params={"title": "x"})
    assert response.status_code == 401


def test_state_defaults_has_main_pdf_and_has_ai_review_to_false(client):
    _register(client, username="works5", email="works5@example.org")
    token = _api_token(client)
    added = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "No Attachments Yet", "year": 2022},
        headers=_auth(token),
    )

    state = client.get(
        "/api/extension/library/state", params={"title": "No Attachments Yet", "year": 2022},
        headers=_auth(token),
    )
    body = state.json()["work"]
    assert body["has_main_pdf"] is False
    assert body["has_ai_review"] is False
    assert body["main_pdf_view_url"] is None
    assert added.json()["work_id"] == body["work_id"]


def test_state_reports_main_pdf_view_url_once_a_main_attachment_exists(client):
    _register(client, username="works6", email="works6@example.org")
    token = _api_token(client)
    added = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "Has A Main PDF", "year": 2023},
        headers=_auth(token),
    )
    work_id = added.json()["work_id"]
    library_url = str(client.get("/library").url).rstrip("/")
    library_id = int(library_url.rpartition("-")[2])

    gen = client.app.dependency_overrides[db_dependency]()
    session = next(gen)
    bind_test_tenant(session)
    create_attachment(
        session, library_id=library_id, work_id=work_id, filename="paper.pdf",
        digest="deadbeef", size=123, role="main", content_type="application/pdf",
    )
    session.commit()

    state = client.get(
        "/api/extension/library/state", params={"title": "Has A Main PDF", "year": 2023},
        headers=_auth(token),
    )
    body = state.json()["work"]
    assert body["has_main_pdf"] is True
    base = body["library_url"].split("?")[0]
    assert body["main_pdf_view_url"].startswith(f"{base}works/{work_id}/attachments/")
    assert body["main_pdf_view_url"].endswith("/view")


def test_state_reports_has_ai_review_once_assessed(client):
    _register(client, username="works7", email="works7@example.org")
    token = _api_token(client)
    client.post("/settings/ai-profiles/create", data={
        "provider": "openai_compat", "name": "p", "model": "gpt-4o-mini",
        "api_key": "sk-test", "base_url": "",
    })
    client.post("/settings/ai-review-templates", data={"name": "速读卡", "instruction": "写一段点评"})
    added = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "Gets Reviewed", "year": 2024},
        headers=_auth(token),
    )
    work_id = added.json()["work_id"]

    def handler(request: httpx.Request) -> httpx.Response:
        keys = re.findall(r"key=(t\d+)", request.content.decode())
        payload = {"sections": [{"key": k, "body": "内容"} for k in keys], "tags": []}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(payload)}}]})

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: httpx.MockTransport(handler)
    try:
        client.post("/api/extension/ai/assess", params={"work_id": work_id}, headers=_auth(token))
    finally:
        client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)

    state = client.get(
        "/api/extension/library/state", params={"title": "Gets Reviewed", "year": 2024},
        headers=_auth(token),
    )
    assert state.json()["work"]["has_ai_review"] is True
