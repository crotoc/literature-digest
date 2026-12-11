"""扩展的右键附加 + 手动打标签/选文件夹（`attachments.py`）。"""

import re

PASSWORD = "correct-horse-battery-staple"
SAMPLE_RIS = "TY  - JOUR\nTI  - Sample For Attach\nPY  - 2022///\nER  -\n"
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n"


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


def test_attach_uploads_a_new_attachment(client):
    _register(client, username="extatt1", email="extatt1@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post(
        "/api/extension/attachments/attach",
        params={"work_id": work_id},
        files={"file": ("supplemental.pdf", PDF_BYTES, "application/pdf")},
        headers=_auth(token),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filename"] == "supplemental.pdf"


def test_create_and_apply_new_tag(client):
    _register(client, username="exttag1", email="exttag1@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post(
        "/api/extension/tags/create_and_apply",
        params={"work_id": work_id},
        json={"name": "手动建的标签"},
        headers=_auth(token),
    )
    assert response.status_code == 200, response.text

    tags = client.get("/api/extension/tags/list", headers=_auth(token)).json()["tags"]
    assert any(t["name"] == "手动建的标签" for t in tags)


def test_remove_tag_from_work(client):
    """摘掉的是关联（和卡片页勾选框/×同一条底层逻辑），标签本身留在标签池里。"""
    _register(client, username="exttag4", email="exttag4@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    created = client.post(
        "/api/extension/tags/create_and_apply", params={"work_id": work_id}, json={"name": "待摘掉"},
        headers=_auth(token),
    ).json()

    response = client.post(
        "/api/extension/tags/remove", params={"work_id": work_id, "tag_id": created["tag_id"]},
        headers=_auth(token),
    )
    assert response.status_code == 200, response.text

    tags = client.get("/api/extension/tags/list", headers=_auth(token)).json()["tags"]
    assert any(t["id"] == created["tag_id"] for t in tags), "标签本身应该还在标签池里"


def test_add_work_to_folder_creates_missing_path(client):
    _register(client, username="extfolder1", email="extfolder1@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post(
        "/api/extension/folders/add_work", params={"work_id": work_id},
        json={"folder_path": "炎症/APP 通路"}, headers=_auth(token),
    )
    assert response.status_code == 200, response.text

    folders = client.get("/api/extension/folders/list", headers=_auth(token)).json()["folders"]
    assert any(f["path"] == "炎症/APP 通路" for f in folders)


def test_remove_work_from_folder(client):
    _register(client, username="extfolder4", email="extfolder4@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    folder_id = client.post(
        "/api/extension/folders/add_work", params={"work_id": work_id},
        json={"folder_path": "待摘掉"}, headers=_auth(token),
    ).json()["folder_id"]

    response = client.post(
        "/api/extension/folders/remove_work",
        params={"work_id": work_id, "folder_id": folder_id}, headers=_auth(token),
    )
    assert response.status_code == 200, response.text

    for_work = client.get(
        "/api/extension/folders/for_work", params={"work_id": work_id}, headers=_auth(token)
    ).json()
    assert for_work["folders"] == []
    # 摘掉的是关联，文件夹本身还在库里——和标签同一个语义
    all_folders = client.get("/api/extension/folders/list", headers=_auth(token)).json()["folders"]
    assert any(f["id"] == folder_id for f in all_folders)
