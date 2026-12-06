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


def test_attach_accepts_non_pdf_files(client):
    """右键能附加的不只是 PDF——Paperpile 的 `PP_ATTACH_FILE` 同时挂在
    `link` 和 `image` 两种上下文上，supplemental 数据也常是图片/表格，
    所以 `upload_file` 这里**没有**传 `allowed_media_types` 限制成只收 PDF。"""
    _register(client, username="extatt2", email="extatt2@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post(
        "/api/extension/attachments/attach",
        params={"work_id": work_id},
        files={"file": ("figure-s1.png", b"\x89PNG\r\n\x1a\nnot really a png but any bytes", "image/png")},
        headers=_auth(token),
    )

    assert response.status_code == 200, response.text
    assert response.json()["filename"] == "figure-s1.png"


def test_attach_rejects_work_from_another_account(client):
    _register(client, username="extatt3", email="extatt3@example.org")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="extatt4", email="extatt4@example.org")
    token = _api_token(client)

    response = client.post(
        "/api/extension/attachments/attach",
        params={"work_id": other_work_id},
        files={"file": ("supplemental.pdf", PDF_BYTES, "application/pdf")},
        headers=_auth(token),
    )

    assert response.status_code == 404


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


def test_apply_existing_tag(client):
    _register(client, username="exttag2", email="exttag2@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    created = client.post(
        "/api/extension/tags/create_and_apply", params={"work_id": work_id}, json={"name": "已有标签"},
        headers=_auth(token),
    ).json()

    # 新文献，从已有标签池里选刚才那条，不新建。
    other_work_id = _import_sample(client)
    response = client.post(
        "/api/extension/tags/create_and_apply", params={"work_id": other_work_id},
        json={"tag_id": created["tag_id"]}, headers=_auth(token),
    )
    assert response.status_code == 200, response.text
    assert response.json()["tag_id"] == created["tag_id"]

    tags = client.get("/api/extension/tags/list", headers=_auth(token)).json()["tags"]
    assert len([t for t in tags if t["name"] == "已有标签"]) == 1


def test_create_and_apply_tag_requires_tag_id_or_name(client):
    _register(client, username="exttag3", email="exttag3@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)

    response = client.post(
        "/api/extension/tags/create_and_apply", params={"work_id": work_id}, json={}, headers=_auth(token)
    )
    assert response.status_code == 400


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


def test_remove_tag_rejects_work_from_another_account(client):
    _register(client, username="exttag5", email="exttag5@example.org")
    other_work_id = _import_sample(client)
    other_token = _api_token(client)
    created = client.post(
        "/api/extension/tags/create_and_apply", params={"work_id": other_work_id},
        json={"name": "别人的标签关联"}, headers=_auth(other_token),
    ).json()
    client.post("/logout")

    _register(client, username="exttag6", email="exttag6@example.org")
    token = _api_token(client)

    response = client.post(
        "/api/extension/tags/remove", params={"work_id": other_work_id, "tag_id": created["tag_id"]},
        headers=_auth(token),
    )
    assert response.status_code == 404


def test_tags_for_work_marks_ai_origin(client):
    """`/tags/for_work` 查的是当前挂着的标签，不触发任何 AI 调用——"打标签"
    面板打开时先读这个当起始状态。"""
    _register(client, username="exttag7", email="exttag7@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    client.post(
        "/api/extension/tags/create_and_apply", params={"work_id": work_id},
        json={"name": "手动的"}, headers=_auth(token),
    )

    response = client.get(
        "/api/extension/tags/for_work", params={"work_id": work_id}, headers=_auth(token)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["work_id"] == work_id
    assert body["tags"] == [{"id": body["tags"][0]["id"], "name": "手动的", "ai": False}]


def test_tags_for_work_rejects_work_from_another_account(client):
    _register(client, username="exttag8", email="exttag8@example.org")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="exttag9", email="exttag9@example.org")
    token = _api_token(client)

    response = client.get(
        "/api/extension/tags/for_work", params={"work_id": other_work_id}, headers=_auth(token)
    )
    assert response.status_code == 404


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


def test_add_work_to_existing_folder_does_not_duplicate(client):
    _register(client, username="extfolder2", email="extfolder2@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    client.post(
        "/api/extension/folders/add_work", params={"work_id": work_id},
        json={"folder_path": "重复路径"}, headers=_auth(token),
    )

    other_work_id = _import_sample(client)
    client.post(
        "/api/extension/folders/add_work", params={"work_id": other_work_id},
        json={"folder_path": "重复路径"}, headers=_auth(token),
    )

    folders = client.get("/api/extension/folders/list", headers=_auth(token)).json()["folders"]
    assert len([f for f in folders if f["path"] == "重复路径"]) == 1


def test_folders_for_work_lists_only_this_works_folders(client):
    """一篇文献能同时在好几个文件夹里（`WorkFolder` 是多对多），popup 的
    勾选框要能看到全部，不是只认第一个。"""
    _register(client, username="extfolder3", email="extfolder3@example.org")
    work_id = _import_sample(client)
    token = _api_token(client)
    client.post(
        "/api/extension/folders/add_work", params={"work_id": work_id},
        json={"folder_path": "炎症"}, headers=_auth(token),
    )
    folder_id_2 = client.post(
        "/api/extension/folders/add_work", params={"work_id": work_id},
        json={"folder_path": "通路"}, headers=_auth(token),
    ).json()["folder_id"]

    response = client.get(
        "/api/extension/folders/for_work", params={"work_id": work_id}, headers=_auth(token)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["work_id"] == work_id
    paths = {f["path"] for f in body["folders"]}
    assert paths == {"炎症", "通路"}
    assert folder_id_2 in {f["id"] for f in body["folders"]}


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


def test_folders_for_work_rejects_work_from_another_account(client):
    _register(client, username="extfolder5", email="extfolder5@example.org")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="extfolder6", email="extfolder6@example.org")
    token = _api_token(client)

    response = client.get(
        "/api/extension/folders/for_work", params={"work_id": other_work_id}, headers=_auth(token)
    )
    assert response.status_code == 404
