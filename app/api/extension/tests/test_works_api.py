"""扩展的"加入文献库 + 查重"。

查重顺序是标题+年份 → DOI → PMID（见 `works.py` 文件头）：构造一篇"DOI 抓错
但标题年份对得上"的场景，确认标题优先命中——这是这次相对 v1（只查 DOI）的
真正行为变化，必须有测试盯着，不然退回"只查 DOI"不会有任何测试变红。
"""


import re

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


def test_a_work_from_another_account_is_404_on_every_extension_endpoint(client):
    """扩展接口都收裸 `work_id`——换一个账号的令牌，每一个都得 404。"""
    _register(client, username="ext_owner", email="ext_owner@example.org")
    added = client.post(
        "/api/extension/library/add",
        json={"item_type": "journalArticle", "title": "Not Yours", "year": 2023},
        headers=_auth(_api_token(client)),
    )
    work_id = added.json()["work_id"]
    client.post("/logout")

    _register(client, username="ext_intruder", email="ext_intruder@example.org")
    headers = _auth(_api_token(client))
    pdf = {"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}
    attempts = [
        ("POST", "ai/assess", {}),
        ("POST", "ai/tag", {}),
        ("GET", "ai/sections", {}),
        ("POST", "attachments/attach", {"files": pdf}),
        ("GET", "tags/for_work", {}),
        ("POST", "tags/create_and_apply", {"json": {"name": "x"}}),
        ("GET", "folders/for_work", {}),
        ("POST", "fulltext/start", {}),
    ]
    for method, path, kwargs in attempts:
        response = client.request(
            method, f"/api/extension/{path}", params={"work_id": work_id}, headers=headers, **kwargs
        )
        assert response.status_code == 404, (path, response.status_code, response.text)
