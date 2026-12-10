import io
import json
import re
import zipfile
from urllib.parse import unquote

import httpx

from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency
from app.shell.deps import metadata_lookup_transport as metadata_lookup_transport_dependency

PASSWORD = "correct-horse-battery-staple"

SAMPLE_RIS = """TY  - JOUR
TI  - A Sample Paper
PY  - 2020///
ER  -
"""


def _import_url(client) -> str:
    """`POST {这个库}/import` 的地址。

    2026-10-27 导入从 `/import` 搬到了文库底下（`/l/<slug>-<id>/import`）：
    导到哪个库由 **URL** 回答，不再有 `library_id` 表单字段。`/library` 会
    303 到 `/l/<slug>-<id>/`（带尾斜杠），所以直接接上 `import`。
    """
    response = client.get("/library")
    return str(response.url).replace("http://testserver", "") + "import"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _library_id_from_url(url) -> int:
    tail = str(url).rstrip("/").rpartition("-")[2]
    return int(tail)


def _import_sample(client) -> int:
    r = client.post(_import_url(client), data={"format": "ris", "raw_text": SAMPLE_RIS})
    match = re.search(r"work_id=(\d+)", r.text)
    assert match is not None, r.text
    return int(match.group(1))


def _import_with_title(client, *, title, year) -> int:
    raw_text = f"TY  - JOUR\nTI  - {title}\nPY  - {year}///\nER  -\n"
    r = client.post(_import_url(client), data={"format": "ris", "raw_text": raw_text})
    match = re.search(r"work_id=(\d+)", r.text)
    assert match is not None, r.text
    return int(match.group(1))


def _add_tag(client, library_url, work_id, name) -> int:
    """卡片本身不再带 ×移除/打标签表单（新布局把这个入口收进了工具栏的
    标签▾，见 E7 的布局重构）——`tags/{work_id}/tags/(\\d+)/remove` 这条
    URL 片段已经不会出现在页面上了。改成从侧栏"标签"分组的筛选链接
    （`?view=all&tag_ids={id}`）里抓 tag_id：侧栏每个标签一行，紧跟着
    就是标签名本身，同一个库内标签名唯一，用这个锚点足够。
    """
    response = client.post(
        f"{library_url}works/{work_id}/tags/add",
        data={"name": name},
    )
    text = response.text
    tag_id_match = re.search(
        rf'tag_ids=(\d+)">\s*<span><span class="sidebar-tag-dot[^"]*"[^>]*></span>{re.escape(name)}</span>',
        text,
    )
    if tag_id_match is not None:
        return int(tag_id_match.group(1))
    raise AssertionError(f"没找到 {name} 对应的侧栏标签筛选链接：{text}")


# ── 删除 / 恢复 ──────────────────────────────────────────────────────────


def test_delete_moves_work_to_trash_and_restore_brings_it_back(client):
    _register(client, username="ruth", email="ruth@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    delete_response = client.post(
        f"{library_url}works/{work_id}/delete"
    )
    assert delete_response.status_code == 200  # 跟随了 303 回到 all 视图
    assert "共 0 篇" in delete_response.text

    trash_response = client.get(library_url, params={"view": "trash"})
    assert "共 1 篇" in trash_response.text
    assert "A Sample Paper" in trash_response.text

    restore_response = client.post(
        f"{library_url}works/{work_id}/restore",
        data={"state_view": "trash"},
    )
    assert restore_response.status_code == 200
    assert "共 0 篇" in restore_response.text  # 回收站空了

    all_response = client.get(library_url, params={"view": "all"})
    assert "共 1 篇" in all_response.text
    assert "A Sample Paper" in all_response.text


# ── 打标签 / 去标签 ──────────────────────────────────────────────────────


def test_add_tag_then_remove_tag(client):
    _register(client, username="tina", email="tina@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    add_response = client.post(
        f"{library_url}works/{work_id}/tags/add",
        data={
            "name": "machine-learning"
        },
    )
    assert add_response.status_code == 200
    assert "machine-learning" in add_response.text

    # 卡片本身不再带 remove 表单（新布局把这个入口收进了工具栏的标签▾），
    # 从侧栏"标签"分组的筛选链接（`?view=all&tag_ids={id}`）里抓 tag_id。
    tag_id_match = re.search(
        r'tag_ids=(\d+)">\s*<span><span class="sidebar-tag-dot[^"]*"[^>]*></span>machine-learning</span>',
        add_response.text,
    )
    assert tag_id_match is not None, add_response.text
    tag_id = int(tag_id_match.group(1))

    remove_response = client.post(
        f"{library_url}works/{work_id}/tags/{tag_id}/remove"
    )
    assert remove_response.status_code == 200
    # 标签本身还在库里的标签池中（remove 只摘掉这篇文献和它的关联，不删
    # 标签本身），侧栏"标签"分组会继续显示它——这个测试真正要测的是这篇
    # 文献的卡片上不再带这个标签的徽标。卡片上的名字现在是个链接
    # （`tag_filter_link`），侧栏那边不是同一种标签形状，不会假阳性。
    assert ">machine-learning</a>" not in remove_response.text


# ── 侧栏筛选 ─────────────────────────────────────────────────────────────


def _create_folder(client, slug_and_id, name, parent_folder_id: int | None = None) -> int:
    """建一个文件夹，并从**侧栏那一行自己的 `···` 菜单**里读回它的 id。

    2026-10-26 之前是去 `/l/{slug}/folders/` 那个独立管理页读的；那个页已经
    删了——真实 Paperpile 没有"管理文件夹的地方"，建/改名/移动/删除全在侧栏
    行上的 `···` 里。
    """
    payload = {"name": name}
    if parent_folder_id is not None:
        payload["parent_folder_id"] = str(parent_folder_id)
    client.post(f"/l/{slug_and_id}/folders/create", data=payload)
    page = client.get(f"/l/{slug_and_id}/").text
    name_idx = page.find(f"<span>{name}</span>")
    assert name_idx != -1, page
    folder_id_match = re.search(r"folders/(\d+)/rename", page[name_idx:])
    assert folder_id_match is not None, page[name_idx:]
    return int(folder_id_match.group(1))


def test_filter_by_multiple_tag_ids_is_and_semantics(client):
    _register(client, username="wade", email="wade@example.org")
    both_id = _import_with_title(client, title="Has Both Tags", year=2021)
    only_one_id = _import_with_title(client, title="Has Only One Tag", year=2022)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    tag_a = _add_tag(client, library_url, both_id, "tag-a")
    tag_b = _add_tag(client, library_url, both_id, "tag-b")
    _add_tag(client, library_url, only_one_id, "tag-a")

    response = client.get(library_url, params={"tag_ids": [tag_a, tag_b]})

    assert "Has Both Tags" in response.text
    assert "Has Only One Tag" not in response.text


# ── 笔记 ─────────────────────────────────────────────────────────────────


def test_save_note_then_update_it(client):
    _register(client, username="vince", email="vince@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    save_response = client.post(
        f"{library_url}works/{work_id}/note",
        data={
            "content": "第一版笔记"
        },
    )
    assert save_response.status_code == 200
    assert "第一版笔记" in save_response.text
    assert "笔记（已有）" in save_response.text

    update_response = client.post(
        f"{library_url}works/{work_id}/note",
        data={
            "content": "改过的笔记"
        },
    )
    assert "改过的笔记" in update_response.text
    assert "第一版笔记" not in update_response.text


# ── 编辑元数据 ───────────────────────────────────────────────────────────


def test_edit_metadata_updates_title_year_container_and_abstract(client):
    _register(client, username="abel", email="abel@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/edit",
        data={
            "title": "A Renamed Paper",
            "year": "1999",
            "container_title": "Journal of Testing",
            "abstract": "一段新的摘要"
        },
    )

    assert response.status_code == 200
    assert "A Renamed Paper" in response.text
    assert "1999" in response.text
    assert "Journal of Testing" in response.text
    assert "一段新的摘要" in response.text
    assert '<p class="muted">一段新的摘要</p>' in response.text
    assert "A Sample Paper" not in response.text


def _crossref_transport(status_code: int = 200, *, container_title: str = "Nature"):
    """和 `features/metadata_lookup/tests/test_service.py` 的
    `_crossref_transport` 同一种构造方式——这里不复用那份（`features`之间/
    `app` 对`features`测试互不 import，也没必要为一个 fixture 破例），
    只取够这条页面路由测试用的最小字段子集。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if status_code == 404:
            return httpx.Response(404, content=b"not found")
        if status_code != 200:
            return httpx.Response(status_code, content=b"error")
        message = {
            "DOI": "10.1000/xyz123",
            "type": "journal-article",
            "title": ["Paper With Identifiers"],
            "container-title": [container_title],
            "abstract": "A freshly looked-up abstract.",
        }
        return httpx.Response(200, json={"status": "ok", "message": message})

    return httpx.MockTransport(handler)


def _import_with_doi(client, *, title: str, doi: str) -> int:
    raw_text = f"TY  - JOUR\nTI  - {title}\nPY  - 2021///\nDO  - {doi}\nER  -\n"
    r = client.post(_import_url(client), data={"format": "ris", "raw_text": raw_text})
    match = re.search(r"work_id=(\d+)", r.text)
    assert match is not None, r.text
    return int(match.group(1))


def test_refresh_metadata_fills_missing_fields_from_crossref(client):
    _register(client, username="finn", email="finn@example.org")
    work_id = _import_with_doi(client, title="Paper With Identifiers", doi="10.1000/xyz123")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.app.dependency_overrides[metadata_lookup_transport_dependency] = lambda: _crossref_transport()

    response = client.post(
        f"{library_url}works/{work_id}/refresh-metadata",
        data={"source": "crossref"},
    )

    assert response.status_code == 200  # 跟随了 303 回列表页
    assert "Nature" in response.text
    assert "A freshly looked-up abstract." in response.text


# ── 导出整库 ─────────────────────────────────────────────────────────────


def test_export_ris_contains_the_imported_work(client):
    _register(client, username="finn", email="finn@example.org")
    _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.get(f"{library_url}export", params={"format": "ris"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-research-info-systems")
    assert "attachment" in response.headers["content-disposition"]
    assert "A Sample Paper" in response.text


def test_export_with_attachments_returns_zip_with_bibliography_and_file(client):
    _register(client, username="greta2", email="greta2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"hello attachment", "text/plain")},
    )

    response = client.get(
        f"{library_url}export", params={"format": "ris", "with_attachments": "true"}
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "library.zip" in response.headers["content-disposition"]

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        assert "bibliography.ris" in names
        assert any(name.startswith("attachments/") for name in names)
        assert "A Sample Paper" in archive.read("bibliography.ris").decode("utf-8")


def test_export_excludes_trashed_work(client):
    _register(client, username="iris", email="iris@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.post(f"{library_url}works/{work_id}/delete")

    response = client.get(f"{library_url}export", params={"format": "ris"})
    assert "A Sample Paper" not in response.text


# ── 单条引用 ─────────────────────────────────────────────────────────────


def test_cite_work_downloads_single_record_in_each_format(client):
    _register(client, username="liam2", email="liam2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    for fmt in ("ris", "bibtex", "csljson"):
        response = client.get(f"{library_url}works/{work_id}/cite", params={"format": fmt})
        assert response.status_code == 200, (fmt, response.text)
        assert "A Sample Paper" in response.text


# ── 文件夹 ───────────────────────────────────────────────────────────────


def test_add_work_to_folder_then_remove_it(client):
    _register(client, username="quinn2", email="quinn2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    create_response = client.post(
        f"{library_url}folders/create", data={"name": "Methods4", "parent_folder_id": ""}
    )
    folder_id_match = re.search(r"folders/(\d+)/rename", create_response.text)
    assert folder_id_match is not None, create_response.text
    folder_id = int(folder_id_match.group(1))

    add_response = client.post(
        f"{library_url}works/{work_id}/folders/add",
        data={
            "folder_id": str(folder_id)
        },
    )
    assert add_response.status_code == 200
    assert "Methods4" in add_response.text

    remove_response = client.post(
        f"{library_url}works/{work_id}/folders/{folder_id}/remove"
    )
    assert remove_response.status_code == 200
    # "Methods4" 本身还会出现在"加入文件夹……"下拉里（文件夹没被删，只是这篇
    # 文献不再挂在它下面）——真正要确认的是这张卡片的文件夹 chip（带移出表单）
    # 消失了，不是整页再也不出现这个名字。
    assert f"folders/{folder_id}/remove" not in remove_response.text


# ── 附件 ─────────────────────────────────────────────────────────────────


def test_upload_attachment_then_download_then_delete(client):
    _register(client, username="vance4", email="vance4@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    upload_response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"hello attachment", "text/plain")},
    )
    assert upload_response.status_code == 200
    assert "notes.txt" in upload_response.text

    attachment_id_match = re.search(r"attachments/(\d+)/download", upload_response.text)
    assert attachment_id_match is not None, upload_response.text
    attachment_id = int(attachment_id_match.group(1))

    download_response = client.get(f"{library_url}works/{work_id}/attachments/{attachment_id}/download")
    assert download_response.status_code == 200
    assert download_response.content == b"hello attachment"

    delete_response = client.post(
        f"{library_url}works/{work_id}/attachments/{attachment_id}/delete"
    )
    assert delete_response.status_code == 200
    assert "notes.txt" not in delete_response.text


def test_upload_attachment_applies_account_naming_template(client):
    """设置页里**生效那一条**命名模板要真的被 `upload_attachment_route` 读到并
    传给 `upload_file`——这条测试锚定的是那根接线，不是 `features/uploading`
    自己已经测过的渲染逻辑。

    `_import_sample` 的 work 标题 "A Sample Paper"、年份 2020、**没有作者**
    （`SAMPLE_RIS` 没有 `AU` 字段），所以 `[firstauthor]` 渲染成空、留下的
    `_` 被 `caps.template.tidy_separators` 收掉，结果是 `2020.txt`。

    2026-10-23 之前这里是 `unknown_2020.txt`——老那份 `_naming_values` 给缺值
    填了 `unknown`/`nd`/`untitled` 三个假词。**改掉是故意的**：文件名里不该出现
    用户没写过的词。
    """
    _register(client, username="ursula4", email="ursula4@example.org")
    client.post(
        "/settings/naming-templates",
        data={"name": "按作者年份", "pattern": "[firstauthor]_[year]", "other_pattern": "[firstauthor]_[year]"},
    )
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    upload_response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"hello attachment", "text/plain")},
    )

    assert upload_response.status_code == 200
    assert "2020.txt" in upload_response.text
    assert "notes.txt" not in upload_response.text


def test_a_filename_with_a_newline_cannot_inject_a_response_header(client):
    """★ 文件名是**用户数据**，而 `Content-Disposition` 是一个 HTTP 头。

    一个标题里带换行的文献完全可能存在（.bib / RIS / Crossref 导进来的字段里
    出现 `\r\n` 不稀奇），经 `[title]` 渲染进文件名之后，拼进响应头就是一次
    响应头注入——而附件在**公开分享页**上是发给第三方的。闸在
    `app/shell/files.py` 的 `_CONTROL_CHARS`。
    """
    _register(client, username="ursula5", email="ursula5@example.org")
    client.post(
        "/settings/naming-templates", data={"name": "按标题", "pattern": "[title]"}
    )
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    # 直接给这篇换一个带换行的标题（走页面自己的编辑表单，和用户导进来一条
    # 脏数据等价）
    client.post(
        f"{library_url}works/{work_id}/edit",
        data={"title": "Bad\r\nX-Injected: yes", "item_type": "journal_article"},
    )
    upload_response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"hello attachment", "text/plain")},
    )
    assert upload_response.status_code == 200
    attachment_id = re.search(r"attachments/(\d+)/download", upload_response.text).group(1)

    download = client.get(f"{library_url}works/{work_id}/attachments/{attachment_id}/download")

    assert download.status_code == 200
    assert "x-injected" not in {name.lower() for name in download.headers}
    disposition = download.headers["content-disposition"]
    assert "\r" not in disposition and "\n" not in disposition


# ── 设为 Main PDF / 在线查看 ─────────────────────────────────────────────


def test_upload_defaults_to_other_role_then_set_main_promotes_and_demotes(client):
    _register(client, username="bianca5", email="bianca5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    first = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("first.txt", b"first", "text/plain")},
    )
    first_id = int(re.search(r"attachments/(\d+)/download\">\s*first\.txt", first.text).group(1))
    # 默认 role 是 "other"，列表里不该出现"主"标记，应该有"设为主"按钮。
    assert "设为主" in first.text

    second = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("second.txt", b"second", "text/plain")},
    )
    second_id = int(re.search(r"attachments/(\d+)/download\">\s*second\.txt", second.text).group(1))

    set_main_response = client.post(f"{library_url}works/{work_id}/attachments/{second_id}/set-main")
    assert set_main_response.status_code == 200
    # second 升级成 main 之后不再有"设为主"按钮；first 仍然是 other、按钮还在。
    second_row = re.search(rf"attachments/{second_id}/download.*?</li>", set_main_response.text, re.S)
    first_row = re.search(rf"attachments/{first_id}/download.*?</li>", set_main_response.text, re.S)
    assert "设为主" not in second_row.group(0)
    assert "设为主" in first_row.group(0)


def test_view_attachment_renders_pdf_inline(client):
    _register(client, username="felix5", email="felix5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    pdf_bytes = b"%PDF-1.4 fake pdf content for test"
    upload_response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("paper.pdf", pdf_bytes, "application/pdf")},
    )
    assert "在线查看" in upload_response.text
    attachment_id = int(re.search(r"attachments/(\d+)/download", upload_response.text).group(1))

    view_response = client.get(f"{library_url}works/{work_id}/attachments/{attachment_id}/view")
    assert view_response.status_code == 200
    assert view_response.content == pdf_bytes
    assert "inline" in view_response.headers["content-disposition"]


def test_view_attachment_rejects_non_viewable_content_type(client):
    _register(client, username="grace5", email="grace5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    upload_response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"plain text", "text/plain")},
    )
    assert "在线查看" not in upload_response.text
    attachment_id = int(re.search(r"attachments/(\d+)/download", upload_response.text).group(1))

    view_response = client.get(f"{library_url}works/{work_id}/attachments/{attachment_id}/view")
    assert view_response.status_code == 415


# ── 批量操作 ─────────────────────────────────────────────────────────────


def _batch_post(client, library_url, *, action, work_ids, **extra):
    data = {
        "action": action,
        "work_ids": [str(w) for w in work_ids]
    }
    data.update(extra)
    return client.post(f"{library_url}batch", data=data)


def _batch_post_all_filtered(client, library_url, *, action, view="all", tag_ids=(), folder_id="", **extra):
    data = {
        "action": action,
        "selection_mode": "all_filtered",
        "state_tag_ids": [str(t) for t in tag_ids],
        "state_folder_id": str(folder_id),
        "state_view": view
    }
    data.update(extra)
    return client.post(f"{library_url}batch", data=data)


def test_batch_add_tag_then_remove_tag_applies_to_both_selected_works(client):
    _register(client, username="batch1", email="batch1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_a = _import_with_title(client, title="Batch Tag A", year=2021)
    work_b = _import_with_title(client, title="Batch Tag B", year=2022)
    tag_id = _add_tag(client, library_url, work_a, "batch-tag")

    add_response = _batch_post(
        client, library_url, action="add_tag", work_ids=[work_a, work_b], target_tag_id=str(tag_id)
    )
    assert add_response.status_code == 200
    # 卡片不再带 remove 链接（新布局把这个入口收进了工具栏的标签▾），
    # 断言改成两张卡片上都出现了这个标签的徽标。名字现在是个链接
    # （`tag_filter_link`），数的是 `>batch-tag</a>` 不是裸文字。
    assert add_response.text.count(">batch-tag</a>") == 2

    remove_response = _batch_post(
        client, library_url, action="remove_tag", work_ids=[work_a, work_b], target_tag_id=str(tag_id)
    )
    assert remove_response.status_code == 200
    assert ">batch-tag</a>" not in remove_response.text


def test_batch_soft_delete_then_restore(client):
    _register(client, username="batch3", email="batch3@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_a = _import_with_title(client, title="Batch Delete A", year=2021)
    work_b = _import_with_title(client, title="Batch Delete B", year=2022)

    delete_response = _batch_post(client, library_url, action="delete", work_ids=[work_a, work_b])
    assert delete_response.status_code == 200
    all_response = client.get(library_url, params={"view": "all"})
    assert "共 0 篇" in all_response.text
    trash_response = client.get(library_url, params={"view": "trash"})
    assert "共 2 篇" in trash_response.text

    restore_response = _batch_post(client, library_url, action="restore", work_ids=[work_a, work_b])
    assert restore_response.status_code == 200
    all_response_again = client.get(library_url, params={"view": "all"})
    assert "共 2 篇" in all_response_again.text


def test_batch_purge_requires_confirm_checkbox(client):
    _register(client, username="batch4", email="batch4@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch Purge Unconfirmed", year=2021)
    _batch_post(client, library_url, action="delete", work_ids=[work_id])

    response = _batch_post(client, library_url, action="purge", work_ids=[work_id])

    assert response.status_code == 200
    assert "确认" in response.text
    trash_response = client.get(library_url, params={"view": "trash"})
    assert "Batch Purge Unconfirmed" in trash_response.text


def test_batch_purge_with_confirm_permanently_removes_trashed_work(client):
    _register(client, username="batch5", email="batch5@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch Purge Confirmed", year=2021)
    _batch_post(client, library_url, action="delete", work_ids=[work_id])

    response = _batch_post(
        client, library_url, action="purge", work_ids=[work_id], confirm_purge="true"
    )

    assert response.status_code == 200
    trash_response = client.get(library_url, params={"view": "trash"})
    assert "共 0 篇" in trash_response.text


def test_batch_purge_on_non_trashed_work_reports_failure_but_does_not_raise(client):
    _register(client, username="batch6", email="batch6@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch Purge Not In Trash", year=2021)

    response = _batch_post(
        client, library_url, action="purge", work_ids=[work_id], confirm_purge="true"
    )

    assert response.status_code == 200
    assert "失败" in response.text
    all_response = client.get(library_url, params={"view": "all"})
    assert "Batch Purge Not In Trash" in all_response.text


def _attach_pdf(client, library_url, work_id, name="paper.pdf"):
    """挂一个最小的真 PDF。`features/fulltext` 的去重看的是
    `content_type == "application/pdf"`，而上传路由会校验魔术字节，所以这里
    必须是真的 `%PDF-` 开头、`%%EOF` 结尾，不能随便给几个字节。
    """
    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": (name, b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n", "application/pdf")},
    )
    assert response.status_code == 200, response.text


def test_the_search_box_understands_field_qualifiers_and_exclusions(client):
    """搜索框从"只匹配标题"变成了一条小查询语言（§31）。"""
    _register(client, username="adv1", email="adv1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _import_with_title(client, title="Spatial Omics Atlas", year=2026)
    _import_with_title(client, title="Spatial Omics Review", year=2019)

    only_atlas = client.get(library_url, params={"query": "spatial -review"})
    assert "Spatial Omics Atlas" in only_atlas.text
    assert "Spatial Omics Review" not in only_atlas.text

    by_year = client.get(library_url, params={"query": "year:2019"})
    assert "Spatial Omics Review" in by_year.text
    assert "Spatial Omics Atlas" not in by_year.text

    by_field = client.get(library_url, params={"query": 'title:"omics atlas"'})
    assert "Spatial Omics Atlas" in by_field.text
    assert "Spatial Omics Review" not in by_field.text


def test_the_permalink_renders_the_library_narrowed_to_one_work(client):
    """`/l/<库>/w/<id>` —— 卡片 ⋯ 菜单「复制链接」复制的那条。

    它渲染的**就是文献库页**（侧栏、工具栏、卡片都在），只是被筛成了这一篇——
    照真实 Paperpile 核对来的形态，不是另一个详情页模板。
    """
    _register(client, username="perma1", email="perma1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    slug_and_id = library_url.strip("/").split("/")[-1]
    kept = _import_with_title(client, title="Permalink Kept Work", year=2024)
    _import_with_title(client, title="Permalink Other Work", year=2024)

    response = client.get(f"/l/{slug_and_id}/w/{kept}")

    assert response.status_code == 200
    assert "共 1 篇" in response.text
    assert "Permalink Kept Work" in response.text
    assert "Permalink Other Work" not in response.text
    # 还是那一页：侧栏和工具栏都在
    assert "library-sidebar" in response.text or "sidebar-link" in response.text
    # 退出口
    assert "只看这一篇" in response.text


#: ★ 这里原来有两条测试（`test_batch_reports_skipped_separately_from_success` /
#: `test_batch_counts_success_skipped_and_failed_in_one_line`），钉的是批量提示条
#: 里「N 篇跳过」那一档。两条都是用 `action=fulltext` 驱动的——因为
#: `features/fulltext` 是全仓库**唯一**产出 `status="skipped"` 的地方。
#:
#: 2026-10-30 批量取全文进了 worker（只排队、早返回），于是那一档在这条尾巴上
#: **没有生产者了**，`routes_batch` 里数 skipped 的那几行一起删掉了。这两条测试
#: 没法再诚实地写出来：没有任何同步 action 能造出一条 skipped outcome。
#:
#: 判断本身没丢，换了住处——`features/fulltext` 的 counts 里 skipped 和 done 分开
#: 记（`test_bulk_counts_skipped_separately`），每张卡片的取件状态走
#: `/fulltext/states`。哪天又有一条同步批量会产出 skipped，这两条要连着那几行
#: 一起加回来。


def test_batch_action_with_no_work_ids_shows_error(client):
    _register(client, username="batch7", email="batch7@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = _batch_post(client, library_url, action="delete", work_ids=[])

    assert response.status_code == 200
    assert "没有选中" in response.text


# ── 整目录批量上传 ───────────────────────────────────────────────────────


def test_upload_batch_directory_preserves_relative_paths_and_uploads_all_files(client):
    _register(client, username="dir1", email="dir1@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload-batch",
        files=[
            ("files", ("a.pdf", b"%PDF-1.4 file a", "application/pdf")),
            ("files", ("b.pdf", b"%PDF-1.4 file b", "application/pdf")),
        ],
        data={
            "rel_paths": ["mydir/a.pdf", "mydir/sub/b.pdf"]
        },
    )

    assert response.status_code == 200
    assert "a.pdf" in response.text
    assert "b.pdf" in response.text
    assert response.text.count("attachments/") >= 2


# ── 批量操作：全选所有筛选结果 ────────────────────────────────────────────


def test_batch_all_filtered_with_tag_filter_applies_to_every_matching_work_not_just_checked_ones(client):
    _register(client, username="allf1", email="allf1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    tagged_a = _import_with_title(client, title="AllFiltered Tagged A", year=2021)
    tagged_b = _import_with_title(client, title="AllFiltered Tagged B", year=2022)
    _import_with_title(client, title="AllFiltered Untagged", year=2023)
    tag_id = _add_tag(client, library_url, tagged_a, "allf-tag")
    _add_tag(client, library_url, tagged_b, "allf-tag")

    # 不传任何 work_ids（模拟"一个都没勾"，纯靠 all_filtered 展开）。
    response = _batch_post_all_filtered(
        client, library_url, action="delete", tag_ids=[tag_id],
    )

    assert response.status_code == 200
    trash_response = client.get(library_url, params={"view": "trash"})
    assert "AllFiltered Tagged A" in trash_response.text
    assert "AllFiltered Tagged B" in trash_response.text
    all_response = client.get(library_url, params={"view": "all"})
    assert "AllFiltered Untagged" in all_response.text


# ── 批量导出选中项 / 批量引用复制 ───────────────────────────────────────


def _export_selection_post(client, library_url, *, work_ids=(), selection_mode="explicit", **extra):
    data = {
        "work_ids": [str(w) for w in work_ids],
        "selection_mode": selection_mode,
        "format": "ris"
    }
    data.update(extra)
    return client.post(f"{library_url}export-selection", data=data)


def _cite_selection_post(client, library_url, *, work_ids=(), selection_mode="explicit", **extra):
    data = {
        "work_ids": [str(w) for w in work_ids],
        "selection_mode": selection_mode,
        "cite_format": "keys"
    }
    data.update(extra)
    return client.post(f"{library_url}cite-selection", data=data)


def test_export_selection_explicit_only_includes_checked_work_ids(client):
    _register(client, username="sel1", email="sel1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    kept_id = _import_with_title(client, title="Selection Keep", year=2021)
    _import_with_title(client, title="Selection Skip", year=2022)

    response = _export_selection_post(client, library_url, work_ids=[kept_id])

    assert response.status_code == 200
    assert "Selection Keep" in response.text
    assert "Selection Skip" not in response.text


def test_cite_selection_latex_wraps_keys_in_cite_command(client):
    _register(client, username="sel7", email="sel7@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Cite Latex", year=2021)

    response = _cite_selection_post(
        client, library_url, work_ids=[work_id], cite_format="latex", latex_command="citep"
    )

    assert response.status_code == 200
    assert "\\citep{" in response.text


# ── ★ 引用样式第一次有了真实消费方（2026-10-23）──────────────────────────
#
# 在这之前「引用样式」那个设置**什么都不做**：读它的只有
# `features/exporting.cite_formatted`，而那个函数全仓零调用方（只被自己的测试
# 调）。设置页能选、能存，而输出一个字节都不会变——"后端在、UI 入口缺"。
# `cite_format=citation` 就是接上它的那个消费方。


def test_cite_selection_citation_follows_the_account_default_style(client):
    """★★ 这一轮的核心：改设置页那个样式，复制出来的东西要跟着变。

    这条测试在 2026-10-23 之前**压根写不出来**——那时候没有任何路径读那个值，
    所以"改了设置之后输出不一样"是个无法观察的命题。
    """
    _register(client, username="cite39b", email="cite39b@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Style Follows Setting", year=2021)

    client.post("/settings/citation-style", data={"style": "apa"})
    as_apa = _cite_selection_post(
        client, library_url, work_ids=[work_id], cite_format="citation"
    ).text

    client.post("/settings/citation-style", data={"style": "vancouver"})
    as_vancouver = _cite_selection_post(
        client, library_url, work_ids=[work_id], cite_format="citation"
    ).text

    assert as_apa != as_vancouver, "换了样式但复制出来的引用没变——那个设置又成摆设了"


# ── 侧栏标签排序 ─────────────────────────────────────────────────────────


def _move_tag_post(client, library_url, tag_id, direction):
    return client.post(
        f"{library_url}tags/{tag_id}/move",
        data={"direction": direction},
    )


def test_move_tag_up_swaps_with_previous_tag(client):
    _register(client, username="move1", email="move1@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _add_tag(client, library_url, work_id, "move-first")
    second_id = _add_tag(client, library_url, work_id, "move-second")

    response = _move_tag_post(client, library_url, second_id, "up")

    assert response.status_code == 200
    assert response.text.index("move-second") < response.text.index("move-first")


# ── 标签合并 / AI 分组提案 / AI 点评 ─────────────────────────────────────


def _create_ai_profile(
    client, *, name="ai1", provider="openai_compat", model="gpt-4o-mini", api_key="sk-test"
):
    return client.post(
        "/settings/ai-profiles/create",
        data={"provider": provider, "name": name, "model": model, "api_key": api_key, "base_url": ""},
    )


def _review_transport(body="测试点评。", tags=None):
    """按请求里出现的 `key=tN` 各回一段。

    这样测试**不用先知道模板 id**：模板是经设置页建出来的，id 要再抓一次页面
    才知道，而这个 helper 只关心"每个模板各回一段"。
    """
    import re

    def handler(request: httpx.Request) -> httpx.Response:
        keys = re.findall(r"key=(t\d+)", request.content.decode())
        payload = {
            "sections": [{"key": key, "body": body} for key in keys],
            "tags": list(tags or []),
        }
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(payload)}}]}
        )

    return httpx.MockTransport(handler)


def _create_review_templates(client, *names):
    """经设置页建几个点评模板。

    借另一个页面的 UI 布置前置条件——和这个文件里别处（AI 连接、附件命名模板、
    标签颜色）一样的做法。2026-10-21 之前不需要这一步：模板是服务端在第一次
    点评时自己 seed 的，那套已经删了。
    """
    for name in names:
        client.post(
            "/settings/ai-review-templates",
            data={"name": name, "instruction": f"写一段关于{name}的点评"},
        )


def _section_ids(text: str) -> list[int]:
    import re

    return [int(n) for n in re.findall(r"/ai-sections/(\d+)/save", text)]


def test_ai_review_writes_one_section_per_template_and_applies_tags(client):
    """★ 一次请求写出多段，按 section 放到卡片的 🤖 里（用户 2026-10-20 要的）。
    一行 = 一个模板，一个模板写一段（2026-10-21 纠正的语义）。"""
    _register(client, username="assess1", email="assess1@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡", "方法学审稿")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        tags=["topic-x"]
    )

    response = client.post(f"{library_url}works/{work_id}/ai-assess")

    assert response.status_code == 200
    for heading in ("速读卡", "方法学审稿"):
        assert heading in response.text
    assert response.text.count("测试点评。") == 2
    assert "topic-x" in response.text
    # 每一段都是一个可以单独保存的小表单
    assert len(_section_ids(response.text)) == 2


def test_a_section_can_be_edited_and_saved(client):
    """★ 用户要的"这些总结可以手动修改保存"。"""
    _register(client, username="assess6", email="assess6@example.org")
    _create_review_templates(client, "甲段", "乙段")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport()
    first = client.post(f"{library_url}works/{work_id}/ai-assess")
    section_id = _section_ids(first.text)[0]

    response = client.post(
        f"{library_url}works/{work_id}/ai-sections/{section_id}/save",
        data={"body": "我自己写的那一句"},
    )

    assert response.status_code == 200
    assert "我自己写的那一句" in response.text
    assert "手动改过" in response.text


def test_rereviewing_does_not_silently_overwrite_what_the_user_wrote(client):
    """改了半天的字被下一次点评悄悄盖掉是最糟的默认值——要覆盖得自己勾那个框。"""
    _register(client, username="assess7", email="assess7@example.org")
    _create_review_templates(client, "甲段", "乙段")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport()
    first = client.post(f"{library_url}works/{work_id}/ai-assess")
    section_id = _section_ids(first.text)[0]
    client.post(
        f"{library_url}works/{work_id}/ai-sections/{section_id}/save", data={"body": "别动我"}
    )

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        body="模型重写的"
    )
    kept = client.post(f"{library_url}works/{work_id}/ai-assess")

    assert "别动我" in kept.text
    assert "跳过手动改过的" in kept.text

    overwritten = client.post(
        f"{library_url}works/{work_id}/ai-assess", data={"overwrite_edited": "true"}
    )

    assert "别动我" not in overwritten.text
    assert overwritten.text.count("模型重写的") >= 1


def test_ai_review_without_ai_profile_shows_error(client):
    _register(client, username="assess2", email="assess2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(f"{library_url}works/{work_id}/ai-assess")

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


# ── AI 标签（单篇，⑧.4）────────────────────────────────────────────────────
#
# "AI 标签"是和"AI 点评"**平级的独立按钮**（用户 2026-11-10 点名要的形状，
# 不是把 🤖 图标改成下拉菜单），走 `features/ai_enrichment.tag_work`：一次
# 请求综合全部启用的标签模板、只出一份合并后的标签列表，没有"小节"概念。


def _create_tag_templates(client, *names):
    for name in names:
        client.post(
            "/settings/ai-tag-templates",
            data={"name": name, "instruction": f"按{name}这个角度打标签"},
        )


def _tag_transport(tags=None):
    payload = {"tags": list(tags or [])}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(payload)}}]}
        )

    return httpx.MockTransport(handler)


def test_ai_tag_route_writes_tags_and_shows_a_notice(client):
    _register(client, username="tagwork1", email="tagwork1@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    _create_tag_templates(client, "主题")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _tag_transport(
        tags=["deep-learning"]
    )

    response = client.post(f"{library_url}works/{work_id}/ai-tag", follow_redirects=True)

    assert response.status_code == 200
    assert "打完标签" in response.text
    assert "deep-learning" in response.text


def test_batch_ai_review_queues_the_work_and_returns_right_away(client):
    """★★ 2026-10-24：批量点评**只排队**，由 `app/worker/` 在后台跑。

    改之前这一条断言的是"响应里已经有 4 段点评"——那意味着用户点一下要等 4 次
    LLM 调用跑完（§10.2 那条"一切同步"）。现在那段话换成了"排队了几篇"。

    这里刻意**不**去跑那条 job（那是 `features/ai_enrichment` 和 `app/worker`
    自己的测试在管）。这条只盯页面层的三件事：
      ① 立刻回来、② 说清排了几篇、③ 一篇点评都还没生成。
    """
    _register(client, username="batchai1", email="batchai1@example.org")
    _create_review_templates(client, "甲段", "乙段")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_a = _import_with_title(client, title="Batch AI One", year=2021)
    work_b = _import_with_title(client, title="Batch AI Two", year=2022)
    _create_ai_profile(client)

    # ★ 真排队的话这个 transport 一次都不该被用到
    called = []

    def _transport():
        called.append(1)
        return _review_transport(body="批量点评。", tags=["batch-topic"])

    client.app.dependency_overrides[ai_llm_transport_dependency] = _transport

    response = _batch_post(client, library_url, action="ai_assess", work_ids=[work_a, work_b])

    assert response.status_code == 200
    assert "已排队：2 篇" in response.text
    assert "批量点评。" not in response.text   # 一篇都还没跑


def test_batch_refresh_metadata_only_queues_and_looks_nothing_up(client):
    """★ 2026-10-29：批量补元数据从"在请求里逐篇查完"改成"只排队"。

    这条路**原来一条测试都没有**（单篇那个 🔄 有七条，批量这个口零覆盖），所以
    那次改动没有任何东西挡着。两句承重的断言：

      ① 页面说的是「已排队：N 篇」；
      ② 页面上**没有**「N 篇成功」。

    ② 挡的是一种具体的退化：排完队之后掉进下面那段"按 `result.outcomes` 数成败"
    的尾巴——那会儿一篇都还没跑，outcomes 必然是空的，于是页面报「0 篇成功」。

    ★ **这里刻意不写「那个 transport 一次都没被用到」。** 这条路由已经不再
    `Depends(metadata_lookup_transport)` 了（那段 I/O 在 worker 里），所以注进去
    的假 transport 根本不会被这个请求碰到——`called == []` 会是一条**永远不可能
    失败**的断言（§39.J17）。「注入的 transport 真的被用上了」那条判据住在
    `features/metadata_lookup/tests`（`run_bulk_refresh_job` 那几条），那里才量
    得到它。
    """
    _register(client, username="batchref1", email="batchref1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_a = _import_with_doi(client, title="Batch Refresh One", doi="10.1000/br1")
    work_b = _import_with_doi(client, title="Batch Refresh Two", doi="10.1000/br2")

    response = _batch_post(
        client, library_url, action="refresh_metadata",
        work_ids=[work_a, work_b], refresh_source="crossref",
    )

    assert response.status_code == 200
    assert "已排队：2 篇" in response.text
    assert "篇成功" not in response.text


# ★ 这里原来有一个 `_ai_progress_box()` 助手和五条测试，钉的是列表区顶上那条
#   「后台正在 AI 点评」横幅 + `/l/{slug}/ai-review/progress` 那个接口。
#   2026-10-30 两样都没了：横幅搬到了导航栏（离开这一页也看得见自己排的任务），
#   接口被不认 kind 的 `/activity` 替掉（原来那个只认批量点评这一种 kind，
#   于是每迁一条同步 I/O 进 worker 就欠一个新轮询接口）。
#
#   五条测试的判据**跟着搬到了 `app/pages/activity/tests`**，没有一条被丢掉：
#     - 「什么都没排队的时候是安静的」→ test_a_quiet_account_gets_an_empty_answer…
#     - 「排了队就报出来」           → test_a_queued_job_shows_up_with_a_human_label
#     - 「接口回的队列是对的」       → 同上 + test_the_fingerprint_moves_when_the_counts_move
#     - 「未登录回 401 不回 HTML」   → test_it_wants_a_login_and_says_so_without_any_html
#     - 「不能看别人库里的任务」     → test_one_account_cannot_see_another_accounts_work
#       （形状变了：`/activity` 不收任何标识符，所以没有"换个 id"那种洞可堵，
#         改成钉"B 登录之后看到的是空"。）
#   留在这一层的话它们量不到任何东西了——这一页已经不渲染那条横幅（§76.6：
#   判据要跟着它量得到的那一层走）。


# ── 筛选分面：点一下就筛（计划 §23）──────────────────────────────────────────


def test_facet_rows_are_links_and_clicking_one_filters_the_list(client):
    _register(client, username="facetuser", email="facet@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    _import_with_title(client, title="Plain paper", year=2020)
    tagged = _import_with_title(client, title="Tagged paper", year=2021)
    _add_tag(client, library_url, tagged, "genomics")

    # 面板上那一行现在是个链接，而且带着计数。
    page = client.get(library_url).text
    assert "facet=has_label" in page, "Has label 那一行应该是条可点的链接"

    filtered = client.get(f"{library_url}?facet=has_label").text
    assert "Tagged paper" in filtered
    assert "Plain paper" not in filtered

    # 取反的那一行是另一半。
    other = client.get(f"{library_url}?facet=no_label").text
    assert "Plain paper" in other
    assert "Tagged paper" not in other


def test_select_all_filtered_only_touches_the_facet_matches(client):
    """「全选所有筛选结果」在分面下的作用域。

    批量表单里不带 facet 的话，用户看到"共 1 篇"却把另一篇也删进了回收站。
    """
    _register(client, username="facetbatch", email="facetbatch@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    _import_with_title(client, title="Untagged paper", year=2020)
    tagged = _import_with_title(client, title="Tagged paper", year=2021)
    _add_tag(client, library_url, tagged, "genomics")

    client.post(
        f"{library_url}batch",
        data={
            "action": "delete",
            "selection_mode": "all_filtered",
            "state_facet": "has_label"
        },
    )
    trash = client.get(f"{library_url}?view=trash").text
    assert "Tagged paper" in trash
    assert "Untagged paper" not in trash, "没带 facet 的话另一篇也会被删"


def test_an_action_returns_to_the_same_filtered_screen(client):
    """做完一次操作要回到**原来那一屏**，不是未筛选的全库。

    这条钉的是 `ListState`：以前每条 POST 路由各自只收
    `view`/`sort_by`/`sort_dir`/`page` 四个字段，筛选条件压根没收，于是按
    「No label」筛出 1 篇、删掉一篇，回来是全库。现在这些字段打包成一个
    依赖，重定向的 Location 里应该把它们原样带回来。

    **加一个筛选维度就在这里加一行**——这条是那一处唯一的闸。
    """
    _register(client, username="backfilter", email="backfilter@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    library_id = _library_id_from_url(library_url)
    work_id = _import_with_title(client, title="Filtered Paper", year=2020)
    tag_id = _add_tag(client, library_url, work_id, "keepme")
    group_id = _make_group(client, library_id, "回得来的组")
    _put_in_group(client, library_id, tag_id, group_id)

    response = client.post(
        f"{library_url}batch",
        data={
            "action": "add_tag",
            "work_ids": [str(work_id)],
            "target_tag_id": str(tag_id),
            "state_sort_by": "year",
            "state_sort_dir": "asc",
            "state_facet": "has_label",
            "state_item_type": "journal_article",
            "state_query": "Filtered",
            "state_tag_ids": [str(tag_id)],
            "state_group_id": str(group_id),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    for fragment in (
        "view=all", "sort_by=year", "sort_dir=asc", "page=1",
        "facet=has_label", "item_type=journal_article", "query=Filtered",
        f"tag_ids={tag_id}", f"group_id={group_id}",
    ):
        assert fragment in location, f"{fragment} 丢了：{location}"


def test_a_routes_own_field_is_not_mistaken_for_a_filter(client):
    """路由自己的字段和筛选条件同名时不能互相串。

    `/works/{id}/folders/add` 的 `folder_id` 是"加到哪个文件夹"，和侧栏按
    文件夹筛选的 `folder_id` 完全是两件事。表单里的筛选条件一律带 `state_`
    前缀就是为了这个——没有前缀的话 FastAPI 会把同一个 id 同时当成"加到这个
    文件夹"和"按这个文件夹筛选"。

    而且**形参名本身也得带前缀**，不能只靠 `alias=`：FastAPI 是按形参名认路径
    参数的，`/works/{work_id}/folders/{folder_id}/remove` 这条路由上一个叫
    `folder_id` 的依赖形参会在启动时就报
    `AssertionError: Cannot use Form for path param`。
    """
    _register(client, username="nocollide", email="nocollide@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    work_id = _import_sample(client)
    create_response = client.post(
        f"{library_url}folders/create", data={"name": "Collide", "parent_folder_id": ""}
    )
    folder_id = int(re.search(r"folders/(\d+)/rename", create_response.text).group(1))

    response = client.post(
        f"{library_url}works/{work_id}/folders/add",
        data={"folder_id": str(folder_id)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "folder_id=" not in response.headers["location"], response.headers["location"]


# ── 收藏 ───────────────────────────────────────────────────────────────────


def test_star_a_work_then_filter_the_sidebar_entry(client):
    """卡片上点星 → 侧栏 ★已收藏 计数 +1 → 点进去只剩这一篇。

    收藏走的是 `facet=starred`（不是第三种 view），所以这条顺带钉住：侧栏那个
    入口和分面面板里的"已收藏"是同一个东西。
    """
    _register(client, username="starry", email="starry@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    loved = _import_with_title(client, title="Loved Paper", year=2021)
    _import_with_title(client, title="Plain Paper", year=2022)

    page = client.get(library_url).text
    assert "★ 已收藏" in page
    assert f'id="star-{loved}"' in page, "每张卡片要有自己那个收藏表单"

    response = client.post(f"{library_url}works/{loved}/star", data={"starred": "true"})
    assert response.status_code == 200

    starred_page = client.get(f"{library_url}?facet=starred").text
    assert "Loved Paper" in starred_page
    assert "Plain Paper" not in starred_page


# ── 复制一份 ───────────────────────────────────────────────────────────────


def test_duplicate_a_work_copies_tags_and_folders_but_not_identifiers(client):
    """卡片 ⋯ 菜单里的「复制一份」。

    横向组合（标签/文件夹跟着复制）在页面层——`domain.works.duplicate_work`
    只管 `works` 这一张表。标识符刻意不复制：同一个库里一个 DOI 只能属于一条
    记录。
    """
    _register(client, username="copycat", email="copycat@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    work_id = _import_with_title(client, title="Copy Me", year=2021)
    tag_id = _add_tag(client, library_url, work_id, "to-be-copied")

    page = client.get(library_url).text
    assert f'id="dup-{work_id}"' in page
    assert "即将推出：Make a copy" not in page, "占位应该已经换成真按钮了"

    response = client.post(f"{library_url}works/{work_id}/duplicate")

    assert response.status_code == 200
    assert "已复制一份" in response.text
    assert response.text.count("Copy Me") >= 2, "原件和副本都要在列表里"
    # 副本也挂着那个标签：按标签筛出来是 2 篇
    tagged = client.get(f"{library_url}?tag_ids={tag_id}").text
    assert tagged.count("Copy Me") >= 2


# ── 批量操作的局部刷新 ───────────────────────────────────────────────────
#
# 页面上的 JS 多带一个 `fragment=true`，服务端就只把列表区和侧栏两块渲染好
# 回来（`app/pages/library/fragments.py`）。下面第二条钉住**没有 JS 的那条路
# 一个字都没改**——它是渐进增强，不是替换。


def test_a_batch_action_can_return_just_the_two_regions(client):
    _register(client, username="fragone", email="fragone@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Fragment One", year=2024)

    response = client.post(
        f"{library_url}batch",
        data={
            "action": "add_tag", "selection_mode": "explicit", "work_ids": [work_id],
            "target_tag_name": "frag-tag", "fragment": "true",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert sorted(payload["html"]) == ["library-sidebar", "list-region"]
    # 不是整页：两块各自只带自己那个根元素
    assert payload["html"]["list-region"].lstrip().startswith('<div id="list-region">')
    assert payload["html"]["library-sidebar"].lstrip().startswith("<aside id=\"library-sidebar\"")
    assert "<html" not in payload["html"]["list-region"]
    # 新标签同时出现在卡片上和侧栏的计数里——这正是"为什么要换两块"
    assert "frag-tag" in payload["html"]["list-region"]
    assert "frag-tag" in payload["html"]["library-sidebar"]


# ── 标签是谁贴的：卡片上的 ✨ + 批量撤掉 ─────────────────────────────────


def test_unchecking_an_orphaned_ai_tag_deletes_it_from_the_pool(client):
    """★ 端到端：取消勾选一个 AI 贴的、全库再没别的文献在用的标签，这个标签
    要从标签池里彻底消失（不只是摘掉这篇的关联）——2026-11-18 新规则，走的是
    卡片上那颗勾选框实际提交的同一条路由（`tags/{tag_id}/remove`）。
    """
    _register(client, username="origin4", email="origin4@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        tags=["orphan-after-uncheck"]
    )
    client.post(f"{library_url}works/{work_id}/ai-assess")
    page = client.get(library_url).text
    tag_id = int(
        re.search(
            r'tag_ids=(\d+)">\s*<span><span class="sidebar-tag-dot[^"]*"[^>]*></span>'
            r"orphan-after-uncheck</span>",
            page,
        ).group(1)
    )

    client.post(f"{library_url}works/{work_id}/tags/{tag_id}/remove")

    after = client.get(library_url).text
    assert "orphan-after-uncheck" not in after  # 标签池里也没了，不止是卡片上没了


def test_removing_ai_tags_in_bulk_needs_the_confirm_box(client):
    """★ §10.4「可撤销的不拦，不可撤销的拦」：摘掉关联没有回收站可以兜，而且
    配上「全选所有筛选结果」能一下打到整库。"""
    _register(client, username="origin3", email="origin3@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        tags=["by-the-ai"]
    )
    client.post(f"{library_url}works/{work_id}/ai-assess")

    marked_pill = 'aria-label="保留标签 by-the-ai（AI 贴的）"'

    unconfirmed = _batch_post(client, library_url, action="remove_ai_tags", work_ids=[work_id])
    assert "无法撤销" in unconfirmed.text
    assert marked_pill in client.get(library_url).text  # 真的没摘掉

    _batch_post(
        client, library_url, action="remove_ai_tags", work_ids=[work_id],
        confirm_remove_ai_tags="true",
    )

    after = client.get(library_url).text
    # 断言的是**卡片上那个 pill** 不见了，不是"页面里没有这个名字"——摘掉的是
    # 关联，标签本身留在标签池里，所以侧栏那一行还在（下面这条就是钉它的）。
    assert marked_pill not in after
    assert "by-the-ai" in after


# ── 侧栏按标签分组分堆（2026-10-21）────────────────────────────────────────
#
# 分组在设置页建、在这儿显示。这几条测试借设置页的 UI 布置前置条件——和这个
# 文件里别处借它配 AI 连接 / 附件命名模板 / 标签颜色一样的做法。


def _sidebar(html):
    return html[html.index('id="library-sidebar"') : html.index("其他文库")]


def _tag_section(html):
    """侧栏里"标签"那一段（到下一个一级小标题为止）。"""
    bar = _sidebar(html)
    return bar[bar.index(">标签<") :]


def _make_group(client, library_id, name) -> int:
    client.post("/settings/tag-groups", data={"library_id": library_id, "name": name})
    page = client.get("/settings", params={"tab": "tags", "library_id": library_id}).text
    card = page[page.index('id="tag-groups"') :]
    idx = card.index(f'fw-bold">{name}</span>')
    return int(re.search(r"/settings/tag-groups/(\d+)", card[idx:]).group(1))


def _put_in_group(client, library_id, tag_id, group_id):
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )


# ── 按组筛选（点侧栏上那个组标题） ──────────────────────────────────────────


def test_filtering_by_a_group_takes_anything_any_of_its_tags_touched(client):
    """★ 组内 OR。两篇各被同组的一个标签标过 → 点这一组得到两篇；而勾这两个
    标签（AND）是零篇。这个对比就是这个功能存在的理由。"""
    _register(client, username="grpf2", email="grpf2@example.org")
    mouse_work = _import_sample(client)
    rat_work = _import_with_title(client, title="All about rats", year=2021)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, mouse_work, "mouse")
    rat = _add_tag(client, library_url, rat_work, "rat")
    species = _make_group(client, library_id, "物种")
    _put_in_group(client, library_id, mouse, species)
    _put_in_group(client, library_id, rat, species)

    by_group = client.get(f"{library_url}?view=all&group_id={species}").text
    assert "共 2 篇" in by_group
    # 当前筛着哪一组要看得见（面板是浮层，关掉就看不见了），而且有退出口
    assert "（分组：物种）" in by_group
    assert "✕ 不按分组筛" in by_group
    # 侧栏上那一行是选中态
    assert 'class="library-sidebar-subtitle active"' in _tag_section(by_group)

    by_both_tags = client.get(f"{library_url}?view=all&tag_ids={mouse}&tag_ids={rat}").text
    assert "共 0 篇" in by_both_tags


def test_turning_the_page_keeps_the_filters(client):
    """★ 这条钉的是一个**改之前就有**的 bug：分页那两条链接只带 view/排序/page，
    于是在任何筛选下点「下一页」都会落到未筛选的全库第二页。按组筛选会立刻撞上
    它（一个组里的文献多过一页就会看到），所以一起修了。

    这里用 `query`（和 `group_id` 走同一个 `filter_qs()` 宏）来逼出第二页——
    一次导入 55 条比逐条打标签便宜得多。
    """
    _register(client, username="grpf5", email="grpf5@example.org")
    raw_text = "".join(
        f"TY  - JOUR\nTI  - Paged W{i}\nPY  - 2020///\nER  -\n\n" for i in range(55)
    )
    client.post(_import_url(client), data={"format": "ris", "raw_text": raw_text})
    library_url = str(client.get("/library").url)

    html = client.get(f"{library_url}?view=all&query=Paged").text
    assert "共 55 篇" in html
    assert "下一页" in html
    pager = html[html.index('class="pagination'):]
    assert "query=Paged" in pager[: pager.index("</nav>")]


# == 停用的标签在这一页上彻底看不见（2026-10-22，§46.9②）=================
#
# 用户的话：「停用就不能打这个 tag 了啊」「你都从那个 tag 菜单隐藏了，我自然
# 就没法打了」。**隐藏本身就是那个机制**——不需要为"不能打"另造一套东西。


def _library_url(client) -> str:
    """这个文件里别处都是现场从 `/library` 的落地 URL 取（`str(resp.url)` 去掉
    host）。这里收成一个辅助——新加的几条测试要用三次。"""
    return str(client.get("/library").url).replace("http://testserver", "")


def _disable_tag(client, library_url, tag_id):
    """经设置页把一个标签停用（这一页没有这个入口，刻意的）。"""
    library_id = _library_id_from_url(library_url)
    return client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "0"}
    )


def test_reordering_the_sidebar_keeps_disabled_tags_in_the_order(client):
    """★★ `reorder_tags` 要的是该库**全部**标签 id 的完整顺序。

    排序路由漏了 `include_disabled=True` 的话，停用的那几个会被**从
    `sort_order` 里挤出去**——启用回来之后位置全乱了，而且没有任何报错。
    这是这一轮最容易漏、也最难事后发现的一处。
    """
    _register(client, username="dis02", email="dis02@example.org")
    work_id = _import_sample(client)
    library_url = _library_url(client)
    first = _add_tag(client, library_url, work_id, "aaa")
    middle = _add_tag(client, library_url, work_id, "bbb")
    last = _add_tag(client, library_url, work_id, "ccc")
    library_id = _library_id_from_url(library_url)

    client.post(
        f"/settings/tags/{middle}/toggle", data={"library_id": library_id, "enabled": "0"}
    )
    # 侧栏上现在只有 aaa / ccc；把 ccc 往上挪一位
    _move_tag_post(client, library_url, last, "up")
    client.post(
        f"/settings/tags/{middle}/toggle", data={"library_id": library_id, "enabled": "1"}
    )

    section = _tag_section(client.get(library_url).text)
    assert all(name in section for name in ("aaa", "bbb", "ccc"))
    # ★ 按它们在那段 HTML 里的**位置**排，不是按我自己写死的顺序遍历
    order = sorted(("aaa", "bbb", "ccc"), key=section.index)

    # 停用期间 ccc 往上挪了一位，而它上面那一位是**停用着的 bbb**——所以
    # 启用回来之后 ccc 排在 bbb 前面。这正是"停用的标签没被挤出 sort_order"
    # 的可观测后果：要是排序路由只拿启用着的那两个去重排，bbb 的位置就没了。
    assert order == ["aaa", "ccc", "bbb"]
    assert first > 0


def test_batch_adding_a_disabled_tag_is_an_error_not_a_500(client):
    """★ `TagDisabled` 继承 `AppError` 不是 `ValueError`。

    `routes_batch` 原来的 catch 元组只有 `ValueError`，不写进去就是 500。
    走到这儿的是一屏停用之前渲染的 HTML（标签▾ 里还列着它）。
    """
    _register(client, username="dis04", email="dis04@example.org")
    work_id = _import_sample(client)
    library_url = _library_url(client)
    tag_id = _add_tag(client, library_url, work_id, "停掉我")
    _disable_tag(client, library_url, tag_id)

    response = _batch_post(
        client, library_url, action="add_tag", work_ids=[work_id], target_tag_id=str(tag_id)
    )

    # 关键是"不是 500"：`TagDisabled` 继承 `AppError`，没写进 catch 元组就是 500
    assert response.status_code == 200          # 跟随重定向之后落在列表页上
    assert "error=" in str(response.url)


# ── 侧栏文件夹行上的 ···（2026-10-26）────────────────────────────────────
#
# 这一组取代了原来 `app/pages/folders` 那个独立管理页的页面层测试：那个页
# 已经删了（真实 Paperpile 没有"管理文件夹的地方"，建/改名/移动/删除全在
# 左侧栏那一行浮出来的 `···` 里）。domain 那一层的行为——级联删、环检测、
# 删文件夹不删文献——由 `domain/folders` 自己那 36 条守着，这里只钉页面层：
# 路由挂没挂上、归属校验、确认闸、以及菜单上摆出来的东西对不对。


def _folder_menu(html: str, name: str) -> str:
    """只取这个文件夹**自己那一行**的 `···` 面板。

    ★ 不能拿整页去搜名字做断言：别的文件夹的「移动到…」下拉里也列着这个名字
    （`<option>`），删除面板里也会把名字写出来——拿整页搜是恒真的
    （§39.J17 那一家的坑）。面板里没有嵌套的 `<details>`，所以切到第一个
    `</details>` 就正好是这一行的菜单。
    """
    marker = f"<span>{name}</span>"
    assert marker in html, f"侧栏上找不到文件夹「{name}」"
    start = html.index('<details class="dropdown-sidebar-more">', html.index(marker))
    return html[start : html.index("</details>", start)]


def _folder_setup(client, *, username):
    _register(client, username=username, email=f"{username}@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    return library_url, library_url.strip("/").removeprefix("l/")


def test_renaming_a_folder_from_the_sidebar_returns_to_the_same_screen(client):
    library_url, slug_and_id = _folder_setup(client, username="frename")
    folder_id = _create_folder(client, slug_and_id, "before-rename")

    response = client.post(
        f"{library_url}folders/{folder_id}/rename",
        data={"name": "after-rename", "state_sort_by": "year", "state_facet": "no_pdf"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "sort_by=year" in location and "facet=no_pdf" in location
    page = client.get(library_url).text
    assert "<span>after-rename</span>" in page
    assert "<span>before-rename</span>" not in page


def test_moving_a_folder_into_its_own_descendant_is_rejected_with_a_banner(client):
    """★ 菜单里不给这个选项，但过期的那一屏/手写表单照样能发上来。
    `FolderCycle` 要翻成一条横幅——**不是 500**。"""
    library_url, slug_and_id = _folder_setup(client, username="fcycle")
    parent_id = _create_folder(client, slug_and_id, "cy-parent")
    child_id = _create_folder(client, slug_and_id, "cy-child", parent_folder_id=parent_id)

    response = client.post(
        f"{library_url}folders/{parent_id}/move",
        data={"new_parent_folder_id": str(child_id)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    # 还在原地（父节点仍然是根级：它的「移动到…」里"根目录"仍然是选中的）
    menu = _folder_menu(client.get(library_url).text, "cy-parent")
    assert '<option value="" selected>（根目录）</option>' in menu


def test_deleting_a_folder_needs_the_confirm_box(client):
    """★★ §10.4：可撤销的不拦，不可撤销的拦。删文件夹会连整棵子树和所有
    归属一起没，没有回收站兜着，所以必须勾了才真的删。"""
    library_url, slug_and_id = _folder_setup(client, username="fdel")
    folder_id = _create_folder(client, slug_and_id, "doomed-folder")

    refused = client.post(
        f"{library_url}folders/{folder_id}/delete", data={}, follow_redirects=False
    )

    assert refused.status_code == 303
    assert "error=" in refused.headers["location"]
    assert "<span>doomed-folder</span>" in client.get(library_url).text, "没勾确认却真的删了"

    client.post(f"{library_url}folders/{folder_id}/delete", data={"confirm": "true"})

    assert "<span>doomed-folder</span>" not in client.get(library_url).text


def test_deleting_a_folder_keeps_the_works_in_the_library(client):
    """删的是归属，不是文献——这件事在确认面板上写着，这里钉住它是真的。"""
    library_url, slug_and_id = _folder_setup(client, username="fdelwork")
    work_id = _import_with_title(client, title="Survives Folder Delete", year=2024)
    folder_id = _create_folder(client, slug_and_id, "temp-folder")
    client.post(f"{library_url}works/{work_id}/folders/add", data={"folder_id": str(folder_id)})

    client.post(f"{library_url}folders/{folder_id}/delete", data={"confirm": "true"})

    page = client.get(library_url).text
    assert "Survives Folder Delete" in page
    assert "<span>temp-folder</span>" not in page


# ── 侧栏标签行上那个 `···`（重命名 / 改颜色 / 删除）────────────────────────
#
# 分工：**行级动作在行上，池级动作在设置页**。合并到…、分组、停用·启用 刻意
# 不在这一行的菜单里（前两个要一个"目标"，挂不到单独一行上；停用之后这个标签
# 在侧栏里压根不渲染，"再启用回来"的按钮没法长在一个不存在的行上）。


def _tag_setup(client, *, username, tag="row-tag"):
    """注册一个干净账号，造一篇文献 + 一个挂在它上面的标签。"""
    _register(client, username=username, email=f"{username}@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    work_id = _import_with_title(client, title=f"{username} paper", year=2024)
    tag_id = _add_tag(client, library_url, work_id, tag)
    return library_url, work_id, tag_id


def test_renaming_a_tag_onto_a_name_already_in_use_says_so_instead_of_crashing(client):
    """★ `tags` 上是 `UNIQUE(library_id, name)`，撞名要给一句人话 + 303。

    而且那句话要指出下一步在哪（想把两个并成一个 → 设置页的「标签库」），
    不然用户只看到"改不动"。
    """
    library_url, work_id, tag_id = _tag_setup(client, username="tdup", tag="keeper")
    _add_tag(client, library_url, work_id, "taken-name")

    response = client.post(
        f"{library_url}tags/{tag_id}/rename",
        data={"name": "taken-name"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = unquote(response.headers["location"])
    assert "error=" in location
    assert "taken-name" in location and "设置页" in location
    # 两个标签都还在，名字都没变
    page = client.get(library_url).text
    assert "keeper" in page and "taken-name" in page


def test_deleting_a_tag_from_the_sidebar_needs_the_confirm_box(client):
    """★★ 删标签没有撤销（关联一起没了），所以要勾确认——§10.4。"""
    library_url, _work_id, tag_id = _tag_setup(client, username="tnoconf", tag="still-here")

    response = client.post(
        f"{library_url}tags/{tag_id}/delete", data={}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "error=" in unquote(response.headers["location"])
    # ★ 库里那个标签真的还在（光看页面不够：要确认没删掉，不是"没显示"）
    assert "still-here" in client.get(library_url).text
    assert f"/tags/{tag_id}/rename" in client.get(library_url).text


def test_deleting_a_tag_detaches_it_but_keeps_the_works(client):
    library_url, _work_id, tag_id = _tag_setup(client, username="tdel", tag="goodbye-tag")

    response = client.post(
        f"{library_url}tags/{tag_id}/delete",
        data={"confirm": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    notice = unquote(response.headers["location"])
    assert "1 篇文献" in notice and "文献本身没删" in notice
    page = client.get(library_url).text
    assert "goodbye-tag" not in page
    assert "tdel paper" in page  # 文献还在


# ── 取件落盘之后按模板改名：接线（2026-10-27）────────────────────────────
#
# 真正改名那一段在 `features/uploading` 自己的测试里。这一组只钉**接线**：
# 取件路由拿到 attachment_id 之后，有没有去调那一步。
#
# ★ 为什么要单独钉：`features/fulltext` 不认识命名模板（规则 4 不许它 import
#   uploading），改名是 app 层后置的一次组合。取件有三个入口，**漏掉任何一个
#   都没有任何一步会报错**——症状只是"这条路取回来的 PDF 不按模板命名"。
#
# ★ 为什么打桩取件函数而不是真跑一次下载：路由没有可注入的 transport
#   （`app/shell/deps.py` 里有 ai_llm_transport，没有 fulltext 的），所以页面
#   测试驱动不出一次成功取件。打桩打的是"取件返回了一个 attachment_id"这一
#   刻，接线正是从这一刻开始的。


def _attachment_id_of(client, library_url, work_id):
    page = client.get(library_url, params={"view": "all"}).text
    match = re.search(r"attachments/(\d+)/download", page)
    assert match is not None, "页面上没有附件下载链接"
    return int(match.group(1))


def _set_naming_template(client, pattern):
    response = client.post(
        "/settings/naming-templates", data={"name": "测试模板", "pattern": pattern}
    )
    assert response.status_code == 200, response.text


def test_fetching_a_pdf_renames_it_to_the_users_template(client, monkeypatch):
    from app.pages.library import routes_fulltext
    from features.fulltext import FulltextOutcome

    _register(client, username="ftname1", email="ftname1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Fetch Rename One", year=2021)
    _attach_pdf(client, library_url, work_id, name="2021-fetched.pdf")
    attachment_id = _attachment_id_of(client, library_url, work_id)
    #: 占位的**大小写就是输出的大小写**：`[title]` → `fetch`，`[Title]` → `Fetch`，
    #: `[TITLE]` → `FETCH`（实跑验过）。这里用 `[Title]`，断言里那个名字才成立。
    _set_naming_template(client, "[year]_[Title:5]")

    monkeypatch.setattr(
        routes_fulltext, "initiate_fulltext_download",
        lambda *a, **k: FulltextOutcome(
            work_id=work_id, status="succeeded", job_id=1,
            stage="stored", attachment_id=attachment_id,
        ),
    )
    client.post(f"{library_url}works/{work_id}/fulltext/initiate", data={})

    page = client.get(library_url, params={"view": "all"}).text
    assert "2021_Fetch.pdf" in page
    assert "2021-fetched.pdf" not in page


#: ⛔ **`test_single_item_fetch_escalates_only_when_the_account_has_a_token` 删了**
#: （2026-11-05，⑥.b）。它用间谍记路由传给 `initiate_fulltext_download` 的
#: `escalate_to_extension`，而那个形参已经不存在了——「这个账号装了扩展吗」现在
#: 只有一个住处（`domain/accounts.has_browser_extension`），由 feature 自己问。
#: **判据跟着实现一起搬走了**，不是丢了：
#: `features/fulltext/tests/test_fulltext.py` 里那一对
#: `test_bulk_with_an_extension_hands_the_wall_to_the_browser` /
#: `test_a_single_fetch_without_an_extension_fails_instead_of_parking`
#: 量的就是同一件事，而且量的是**结局**（park 还是 failed）而不是中间那个布尔值。


# ── 入口：`/` 和 `/library`（⑥.a，2026-11-02）─────────────────────────────────
#
# ★ **⑥.a 把这两条路由加进来的时候一条测试都没有。** 这两条测试是 ⑥.d 补的——
#   「首页没了、`/` 去默认库」是 ⑥ 这件事唯一能被用户直接看见的结果，而它原来
#   只有 `app/pages/home/tests/test_home.py::test_home_redirects_anonymous_to_login`
#   半条（钉的还是旧行为）。删掉首页包之后那半条也没了。


def test_both_entry_paths_land_on_the_same_default_library(client):
    """`/` 和 `/library` **同一个实现、同一个目的地**。

    ★ 判据是「两个 Location 相等」，不是「各自都像个库地址」——后者在两条路由
      各算一遍默认库的情况下也会通过，而那正是要防的（「默认库是哪个」只能有
      一个住处）。
    """
    _register(client, username="entry1", email="entry1@example.org")

    seen = {}
    for path in ("/", "/library"):
        hop = client.get(path, follow_redirects=False)
        assert hop.status_code == 303, (path, hop.status_code)
        seen[path] = hop.headers["location"]

    assert seen["/"] == seen["/library"], seen
    assert re.match(r"^/l/.+-\d+/$", seen["/"]), seen


def test_batch_fetching_splits_a_multi_select_into_batches(client, monkeypatch):
    """★★ 多选自动分批（2026-11-02，用户定：「改一下 download 的逻辑，多选的情况下
    自动分批」）。

    **这道门以前完全没有闸**：篇数上限住在 `app/api/v1` 的 `MAX_FULLTEXT` 里，网页
    批量这条从来不校验，所以选 482 篇就排成一条 job——然后在第 3600 秒被 worker 自己
    的扫租约标成 `worker_lost`（②那套机器），跑到一半的那批显示成"失败"而不是"没跑
    完"。现在切批住在 `features.fulltext.FULLTEXT_BATCH_SIZE`，两道门同一个行为。

    ★ 判据是页面上那句「分 N 批」，而那个 N 就是 `enqueue_bulk_fulltext` 回来的那串
      的长度——所以这条测试量得到切批本身，不是只量了一句文案。每批几篇、一篇不丢
      那些由 `features/fulltext/tests` 那几条钉（那一层能直接读 payload）。

    ★ monkeypatch 打在 `features.fulltext.service` 上：切批读的是**它自己模块的**
      全局量，打在 `routes_batch` 上什么都量不到。
    """
    from features.fulltext import service as fulltext_service

    _register(client, username="ftbatch", email="ftbatch@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_ids = [
        _import_with_title(client, title=f"Batch Split {n}", year=2020 + n)
        for n in range(3)
    ]
    monkeypatch.setattr(fulltext_service, "FULLTEXT_BATCH_SIZE", 2)

    response = _batch_post(client, library_url, action="fulltext", work_ids=work_ids)

    assert response.status_code == 200
    assert "已排队：3 篇" in response.text
    #: 3 篇、一批装 2 篇 → 2 批（20 → 2、21 → 2 这种 off-by-one 会在这里现形）
    assert "分 2 批" in response.text, response.text[:400]


# ── 越权：拿别人库里的 id ────────────────────────────────────────────────


def test_ids_from_another_accounts_library_are_refused(client):
    """账号 B 在**自己的库地址**下塞账号 A 的 work/attachment/tag/folder id，一律打不通。

    不少 feature 层函数只认 id、不核对库归属，所以这道闸在页面层。分库模式下两个
    账号的 id 各自从 1 起编，因此 A 的每一样都建两份、拿第二份来打——B 那边没有
    同号的东西，两种模式下断言是同一套。
    """
    _register(client, username="victim", email="victim@example.org")
    victim_url, victim_slug = _library_url(client), _library_url(client).strip("/").removeprefix("l/")
    _import_with_title(client, title="Victim Filler", year=2000)
    work = _import_sample(client)
    _attach_pdf(client, victim_url, work, "filler.pdf")
    client.post(
        f"{victim_url}works/{work}/attachments/upload",
        files={"file": ("secret.pdf", b"%PDF-1.4 secret", "application/pdf")},
    )
    page = client.get(victim_url).text
    attachment = max(int(i) for i in re.findall(r"attachments/(\d+)/download", page))
    _add_tag(client, victim_url, work, "filler-tag")
    tag = _add_tag(client, victim_url, work, "victim-tag")
    _create_folder(client, victim_slug, "filler-folder")
    folder = _create_folder(client, victim_slug, "victim-folder")
    client.post("/logout")

    _register(client, username="intruder", email="intruder@example.org")
    mine = _library_url(client)
    own = _import_with_title(client, title="Intruder Own", year=2024)

    pdf = [("files", ("a.pdf", b"%PDF-1.4", "application/pdf"))]
    attempts = [
        ("GET", f"{victim_url}", {}),
        ("GET", f"{mine}w/{work}", {}),
        ("GET", f"{mine}works/{work}/cite", {"params": {"format": "ris"}}),
        ("POST", f"{mine}works/{work}/note", {"data": {"content": "越权写入"}}),
        ("POST", f"{mine}works/{work}/edit", {"data": {"title": "越权改写"}}),
        ("POST", f"{mine}works/{work}/refresh-metadata", {"data": {"source": "crossref"}}),
        ("POST", f"{mine}works/{work}/star", {"data": {"starred": "true"}}),
        ("POST", f"{mine}works/{work}/duplicate", {}),
        ("POST", f"{mine}works/{work}/folders/add", {"data": {"folder_id": str(folder)}}),
        ("POST", f"{mine}works/{work}/attachments/upload-batch", {"files": pdf}),
        ("GET", f"{mine}works/{own}/attachments/{attachment}/download", {}),
        ("GET", f"{mine}works/{own}/attachments/{attachment}/view", {}),
        ("POST", f"{mine}works/{own}/attachments/{attachment}/set-main", {}),
        ("POST", f"{mine}works/{own}/attachments/{attachment}/delete", {}),
        ("POST", f"{mine}tags/{tag}/rename", {"data": {"name": "hijacked"}}),
        ("POST", f"{mine}tags/{tag}/color", {"data": {"color": "bg-red-lt"}}),
        ("POST", f"{mine}tags/{tag}/delete", {"data": {"confirm": "true"}}),
        ("POST", f"{mine}folders/{folder}/rename", {"data": {"name": "hijacked"}}),
        ("POST", f"{mine}folders/{folder}/move", {"data": {"new_parent_folder_id": ""}}),
        ("POST", f"{mine}folders/{folder}/delete", {"data": {"confirm": "true"}}),
        ("POST", f"{mine}folders/create", {"data": {"name": "x", "parent_folder_id": str(folder)}}),
    ]
    for method, url, kwargs in attempts:
        response = client.request(method, url, follow_redirects=False, **kwargs)
        assert response.status_code == 404, (method, url, response.status_code)

    assert _move_tag_post(client, mine, tag, "up").status_code == 404
    assert client.get(mine, params={"tag_ids": tag}).status_code in (400, 404)

    # 批量/引用类不整条 404：别人的那一项被丢掉或记失败
    cited = _cite_selection_post(client, mine, work_ids=[own, work], cite_format="keys")
    assert len(cited.text.strip().splitlines()) == 1
    _batch_post(client, mine, action="delete", work_ids=[work])
    _batch_post_all_filtered(client, mine, action="delete", tag_ids=[tag])

    client.post("/logout")
    client.post("/login", data={"username_or_email": "victim", "password": PASSWORD})
    after = client.get(victim_url).text
    for kept in ("A Sample Paper", "victim-tag", "victim-folder", f"attachments/{attachment}/download"):
        assert kept in after, kept
    for leaked in ("越权写入", "越权改写", "hijacked", "Intruder Own"):
        assert leaked not in after, leaked


def test_batch_add_tag_rejects_tag_id_from_another_library(client):
    _register(client, username="batch9", email="batch9@example.org")
    batch9_lib_response = client.get("/library")
    batch9_library_url = str(batch9_lib_response.url).replace("http://testserver", "")
    batch9_work_id = _import_with_title(client, title="Batch9 Paper", year=2021)
    other_tag_id = _add_tag(client, batch9_library_url, batch9_work_id, "batch9-tag")
    client.post("/logout")

    _register(client, username="batch10", email="batch10@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch10 Paper", year=2021)

    response = _batch_post(
        client, library_url, action="add_tag", work_ids=[work_id], target_tag_id=str(other_tag_id)
    )

    if response.status_code == 404:        # 分库：别人库里的东西在这个库里查不到
        return
    if "标签不存在" in response.text:
        return
    assert response.status_code == 200
    assert "不属于这个库" in response.text


def test_a_section_id_from_another_work_is_a_404(client):
    """`section_id` 是从页面上来的、不可信。只查"这篇是不是你的"不够——改一个
    别人的 section_id 就能把字写进别人的文献里。"""
    _register(client, username="assess9", email="assess9@example.org")
    _create_review_templates(client, "甲段", "乙段")
    work_a = _import_with_title(client, title="Section Owner A", year=2021)
    work_b = _import_with_title(client, title="Section Owner B", year=2022)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport()
    client.post(f"{library_url}works/{work_a}/ai-assess")
    page = client.get(library_url)
    import re

    owned = re.findall(rf"works/{work_a}/ai-sections/(\d+)/save", page.text)
    assert owned, "work_a 该有小节"

    response = client.post(
        f"{library_url}works/{work_b}/ai-sections/{owned[0]}/save", data={"body": "偷偷写"}
    )

    assert response.status_code == 404


def test_ai_review_rejects_work_id_from_another_library(client):
    _register(client, username="assess3", email="assess3@example.org")
    assess3_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="assess4", email="assess4@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _create_ai_profile(client)

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport()

    response = client.post(f"{library_url}works/{assess3_work_id}/ai-assess")

    if response.status_code == 404:        # 分库：别人库里的东西在这个库里查不到
        return
    if "标签不存在" in response.text:
        return
    assert response.status_code == 200
    assert "不属于这个库" in response.text


def test_ai_tag_route_rejects_work_id_from_another_library(client):
    _register(client, username="tagwork4", email="tagwork4@example.org")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="tagwork5", email="tagwork5@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    _create_tag_templates(client, "主题")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _tag_transport()

    response = client.post(
        f"{library_url}works/{other_work_id}/ai-tag", follow_redirects=True
    )

    if response.status_code == 404:        # 分库：别人库里的东西在这个库里查不到
        return
    if "标签不存在" in response.text:
        return
    assert response.status_code == 200
    assert "不属于这个库" in response.text


def test_sidebar_draws_fifty_tags_and_finds_the_rest_by_search():
    from types import SimpleNamespace as NS

    from app.pages.library.context import sidebar_view

    tags = [NS(id=i, name=f"tag{i:03d}") for i in range(1, 121)]
    side = {"all_tags": tags, "tag_groups": [], "tags_by_group": {}, "ungrouped_tags": tags,
            "folders": [NS(id=1, name="Aging", parent_folder_id=None), NS(id=2, name="Brain", parent_folder_id=1)]}

    first = sidebar_view(side, tag_ids=[110])
    drawn = [t.id for _g, members in first["sidebar_tag_sections"] for t in members]
    assert len(drawn) == 51 and drawn[0] == 110 and first["sidebar_tags_hidden"] == 70      # 选中的也画出来
    found = sidebar_view(side, q="TAG11")
    assert [t.id for _g, members in found["sidebar_tag_sections"] for t in members] == list(range(110, 120))
    assert [f.name for f in sidebar_view(side, q="bra")["sidebar_folders"]] == ["Brain"]    # 子文件夹也搜得到
    assert [f.name for f in first["sidebar_folders"]] == ["Aging"]



def test_download_when_server_copy_is_gone_and_no_drive_says_why(client):
    """服务器上的字节没了、又没有可取回的网盘：给一句人话的 404，不是 500。"""
    from app.shell.deps import blob_store
    from caps.blobstore import key_for

    _register(client, username="gone6", email="gone6@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    upload = client.post(f"{library_url}works/{work_id}/attachments/upload",
                         files={"file": ("notes.txt", b"hello attachment", "text/plain")})
    attachment_id = re.search(r"attachments/(\d+)/download", upload.text).group(1)
    store = client.app.dependency_overrides.get(blob_store, blob_store)()
    store._backend.delete(key_for(__import__("hashlib").sha256(b"hello attachment").hexdigest()))

    response = client.get(f"{library_url}works/{work_id}/attachments/{attachment_id}/download")

    assert response.status_code == 404
    assert "网盘" in response.text


def _upload_pdf(client, library_url, work_id, data):
    upload = client.post(f"{library_url}works/{work_id}/attachments/upload",
                         files={"file": ("paper.pdf", data, "application/pdf")})
    return re.search(r"attachments/(\d+)/download", upload.text).group(1)


def test_annotate_opens_the_viewer_and_saving_replaces_the_content(client):
    import hashlib
    from urllib.parse import parse_qs, urlparse

    _register(client, username="note7", email="note7@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    original = b"%PDF-1.4\n%original\n%%EOF"
    attachment_id = _upload_pdf(client, library_url, work_id, original)
    base = f"{library_url}works/{work_id}/attachments/{attachment_id}"

    opened = client.get(f"{base}/annotate", follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"].startswith("/static/pdfjs/web/viewer.html?")
    query = parse_qs(urlparse(opened.headers["location"]).query)
    assert query["saveUrl"] == [f"{base}/annotated"] and query["base"] == [hashlib.sha256(original).hexdigest()]

    annotated = original + b"\n%highlight"
    saved = client.post(f"{base}/annotated", files={"file": ("a.pdf", annotated, "application/pdf")},
                        data={"base_digest": query["base"][0]})
    assert saved.status_code == 200 and saved.json()["changed"] is True
    assert saved.json()["digest"] == hashlib.sha256(annotated).hexdigest()
    assert client.get(f"{base}/download").content == annotated

    stale = client.post(f"{base}/annotated", files={"file": ("a.pdf", annotated + b"x", "application/pdf")},
                        data={"base_digest": query["base"][0]})
    assert stale.status_code == 409 and "已经变了" in stale.json()["detail"]
    junk = client.post(f"{base}/annotated", files={"file": ("a.pdf", b"not a pdf", "application/pdf")},
                       data={"base_digest": saved.json()["digest"]})
    assert junk.status_code == 415


def test_annotate_is_pdf_only_and_needs_login(client):
    assert client.post("/l/x-1/works/1/attachments/1/annotated", files={"file": ("a.pdf", b"x")},
                       data={"base_digest": ""}).status_code in (401, 303)
    _register(client, username="note8", email="note8@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    upload = client.post(f"{library_url}works/{work_id}/attachments/upload",
                         files={"file": ("n.txt", b"hello", "text/plain")})
    attachment_id = re.search(r"attachments/(\d+)/download", upload.text).group(1)
    assert client.get(f"{library_url}works/{work_id}/attachments/{attachment_id}/annotate",
                      follow_redirects=False).status_code == 415
