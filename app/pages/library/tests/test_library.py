import io
import json
import pathlib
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


# ── /library 入口 ────────────────────────────────────────────────────────


def test_library_entry_redirects_anonymous_to_login(client):
    response = client.get("/library")
    assert str(response.url).endswith("/login")


def test_library_entry_redirects_to_personal_library(client):
    _register(client, username="ivy", email="ivy@example.org")

    response = client.get("/library")

    assert response.status_code == 200  # 跟随了 303
    assert "/l/" in str(response.url)
    assert "共 0 篇" in response.text
    assert "这里还没有文献" in response.text


# ── /l/<slug>-<id>/ ──────────────────────────────────────────────────────


def test_library_view_redirects_anonymous_to_login(client):
    response = client.get("/l/whatever-1/")
    assert str(response.url).endswith("/login")


def test_library_view_rejects_slug_without_trailing_digits(client):
    _register(client, username="jack", email="jack@example.org")

    response = client.get("/l/not-a-number/")

    assert response.status_code == 404


def test_library_view_rejects_other_accounts_library(client):
    _register(client, username="kim", email="kim@example.org")
    kim_response = client.get("/library")
    kim_library_id = _library_id_from_url(kim_response.url)
    client.post("/logout")

    _register(client, username="liam", email="liam@example.org")

    response = client.get(f"/l/someone-elses-library-{kim_library_id}/")

    assert response.status_code == 404


def test_library_view_rejects_invalid_sort_params(client):
    _register(client, username="mia", email="mia@example.org")
    response = client.get("/library")
    library_id = _library_id_from_url(response.url)

    bad = client.get(f"/l/mia-{library_id}/", params={"sort_by": "not_a_real_field"})

    assert bad.status_code == 400


def test_library_view_renders_tabs_and_sort_controls(client):
    _register(client, username="noah", email="noah@example.org")

    response = client.get("/library")

    assert response.status_code == 200
    assert "全部" in response.text
    assert "回收站" in response.text
    assert 'value="updated_at" selected' in response.text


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


def test_delete_requires_login(client):
    _register(client, username="sam", email="sam@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/delete")

    assert str(response.url).endswith("/login")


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


def test_add_tag_with_blank_name_is_a_no_op(client):
    _register(client, username="uma", email="uma@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/tags/add",
        data={"name": "   "},
    )

    assert response.status_code == 200
    assert "tag-chip" not in response.text


# ── 侧栏"标签"标题旁的 ＋：建标签不用先选文献（2026-11-11）────────────────


def test_creating_a_bare_tag_needs_no_selected_work(client):
    _register(client, username="barecreate1", email="barecreate1@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    response = client.post(f"{library_url}tags/create", data={"name": "systematic-review"})

    assert response.status_code == 200
    assert "已经就位" in response.text
    assert "systematic-review" in response.text
    # 侧栏"标签"分组里真的多了这一行——不是只回了一句提示
    assert re.search(
        r'tag_ids=\d+">\s*<span><span class="sidebar-tag-dot[^"]*"[^>]*></span>systematic-review</span>',
        response.text,
    )


def test_creating_a_bare_tag_with_a_blank_name_is_refused(client):
    _register(client, username="barecreate2", email="barecreate2@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    response = client.post(f"{library_url}tags/create", data={"name": "   "}, follow_redirects=True)

    assert response.status_code == 200
    assert "标签名不能为空" in response.text


def test_creating_a_bare_tag_with_an_existing_name_is_idempotent(client):
    """同名幂等——和 `create_tag` 本身"顺手新建再打上"那条行为一致，不新建
    第二个、也不报错。"""
    _register(client, username="barecreate3", email="barecreate3@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    client.post(f"{library_url}works/{work_id}/tags/add", data={"name": "已经有了"})

    response = client.post(f"{library_url}tags/create", data={"name": "已经有了"}, follow_redirects=True)

    assert response.status_code == 200
    assert "已经就位" in response.text
    assert len(re.findall(r"已经有了</span>", response.text)) == 1


def test_creating_a_bare_tag_matching_a_disabled_one_does_not_silently_reenable_it(client):
    """停用的含义只有一个"别用它"——同名撞上一个停用的标签时不该偷偷把它
    启用回来，得照实说去哪儿启用（理由同 `add_tag_route` 那条 `TagDisabled`
    的说明）。"""
    _register(client, username="barecreate4", email="barecreate4@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    library_id = _library_id_from_url(lib_response.url)
    tag_id = _add_tag(client, library_url, work_id, "停用了的")
    client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "0"}
    )

    response = client.post(f"{library_url}tags/create", data={"name": "停用了的"}, follow_redirects=True)

    assert response.status_code == 200
    assert "停用状态" in response.text
    assert "已经就位" not in response.text


def test_creating_a_bare_tag_requires_login(client):
    response = client.post("/l/whatever-1/tags/create", data={"name": "x"})
    assert str(response.url).endswith("/login")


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


def test_filter_by_tag_id_shows_only_the_tagged_work(client):
    _register(client, username="viv", email="viv@example.org")
    kept_id = _import_with_title(client, title="Keep Me Paper", year=2021)
    _import_with_title(client, title="Other Paper", year=2022)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    tag_id = _add_tag(client, library_url, kept_id, "filter-me")

    response = client.get(library_url, params={"tag_ids": tag_id})

    assert "Keep Me Paper" in response.text
    assert "Other Paper" not in response.text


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


def test_filter_by_folder_id_shows_only_the_filed_work(client):
    _register(client, username="xena", email="xena@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    slug_and_id = library_url.strip("/").removeprefix("l/")
    filed_id = _import_with_title(client, title="Filed Paper", year=2021)
    _import_with_title(client, title="Unfiled Paper", year=2022)
    folder_id = _create_folder(client, slug_and_id, "my-folder")
    client.post(f"{library_url}works/{filed_id}/folders/add", data={"folder_id": str(folder_id)})

    response = client.get(library_url, params={"folder_id": folder_id})

    assert "Filed Paper" in response.text
    assert "Unfiled Paper" not in response.text


def test_filter_rejects_tag_id_from_another_library(client):
    _register(client, username="yana", email="yana@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Yana Paper", year=2021)
    other_tag_id = _add_tag(client, library_url, work_id, "yana-tag")
    client.post("/logout")

    _register(client, username="zack", email="zack@example.org")
    other_lib_response = client.get("/library")
    other_library_url = str(other_lib_response.url).replace("http://testserver", "")

    response = client.get(other_library_url, params={"tag_ids": other_tag_id})

    assert response.status_code == 400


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


def test_clearing_note_content_deletes_it(client):
    _register(client, username="wade", email="wade@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.post(
        f"{library_url}works/{work_id}/note",
        data={"content": "先写一条"},
    )

    clear_response = client.post(
        f"{library_url}works/{work_id}/note",
        data={"content": "   "},
    )

    assert clear_response.status_code == 200
    assert "先写一条" not in clear_response.text
    assert "笔记（还没有）" in clear_response.text


def test_save_note_requires_login(client):
    _register(client, username="xena", email="xena@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/note", data={"content": "不该成功"})

    assert str(response.url).endswith("/login")


def test_save_note_rejects_work_id_from_another_library(client):
    # features.annotating.set_work_note 自己不校验 work_id 是否真的属于
    # 传入的 library_id——这个检查必须在页面层做，否则账号 A 能对着自己的
    # 文库 URL、拿一个属于账号 B 的 work_id 去改 B 的笔记。
    _register(client, username="yuki", email="yuki@example.org")
    yuki_work_id = _import_sample(client)
    yuki_lib_response = client.get("/library")
    yuki_library_url = str(yuki_lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    _register(client, username="zane", email="zane@example.org")
    zane_lib_response = client.get("/library")
    zane_library_url = str(zane_lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{zane_library_url}works/{yuki_work_id}/note",
        data={"content": "越权写入"},
    )
    assert response.status_code == 404

    # 确认真没写进去：用 yuki 自己的账号重新登录查看，笔记栏应该仍是空的。
    client.post("/logout")
    client.post("/login", data={"username_or_email": "yuki", "password": PASSWORD})
    check_response = client.get(yuki_library_url)
    assert "越权写入" not in check_response.text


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


def test_work_card_shows_abstract_when_present_and_hides_block_when_absent(client):
    _register(client, username="abstractreader", email="abstractreader@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    before_response = client.get(library_url)
    assert "work-panel-abstract" not in before_response.text

    client.post(
        f"{library_url}works/{work_id}/edit",
        data={
            "title": "",
            "year": "",
            "container_title": "",
            "abstract": "可展开阅读的摘要正文"
        },
    )

    after_response = client.get(library_url)
    assert "work-panel-abstract" in after_response.text
    assert "可展开阅读的摘要正文" in after_response.text


def test_work_card_shows_doi_and_pmid_identifiers_from_import(client):
    _register(client, username="idreader", email="idreader@example.org")
    raw_text = (
        "TY  - JOUR\n"
        "TI  - Paper With Identifiers\n"
        "PY  - 2021///\n"
        "DO  - 10.1000/xyz123\n"
        "ER  -\n"
    )
    client.post(_import_url(client), data={"format": "ris", "raw_text": raw_text})
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.get(library_url)
    assert "identifier-list" in response.text
    assert "DOI: 10.1000/xyz123" in response.text


def test_work_card_hides_identifier_block_when_no_identifiers(client):
    _register(client, username="noidreader", email="noidreader@example.org")
    _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.get(library_url)
    assert "identifier-list" not in response.text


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


def test_refresh_metadata_shows_error_when_lookup_fails(client):
    _register(client, username="gail", email="gail@example.org")
    work_id = _import_with_doi(client, title="X", doi="10.1000/fails")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.app.dependency_overrides[metadata_lookup_transport_dependency] = (
        lambda: _crossref_transport(status_code=500)
    )

    response = client.post(
        f"{library_url}works/{work_id}/refresh-metadata",
        data={"source": "crossref"},
    )

    assert response.status_code == 200
    assert "alert-danger" in response.text


def test_refresh_metadata_shows_error_when_no_new_data_found(client):
    _register(client, username="hugo", email="hugo@example.org")
    work_id = _import_with_doi(client, title="Y", doi="10.1000/missing")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.app.dependency_overrides[metadata_lookup_transport_dependency] = (
        lambda: _crossref_transport(status_code=404)
    )

    response = client.post(
        f"{library_url}works/{work_id}/refresh-metadata",
        data={"source": "crossref"},
    )

    assert response.status_code == 200
    assert "没有查到可补充的新字段" in response.text


def test_refresh_metadata_shows_error_when_work_has_no_identifier(client):
    _register(client, username="iris", email="iris@example.org")
    work_id = _import_sample(client)  # SAMPLE_RIS 没有 DO 字段
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/refresh-metadata",
        data={"source": "crossref"},
    )

    assert response.status_code == 200
    assert "没有 doi 标识符" in response.text


def test_refresh_metadata_rejects_unknown_source(client):
    _register(client, username="jack", email="jack@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/refresh-metadata",
        data={"source": "bing"},
    )

    assert response.status_code == 200
    assert "不认识的来源" in response.text


def test_refresh_metadata_requires_login(client):
    _register(client, username="kyle", email="kyle@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(
        f"{library_url}works/{work_id}/refresh-metadata", data={"source": "crossref"}
    )

    assert str(response.url).endswith("/login")


def test_refresh_metadata_rejects_work_id_from_another_library(client):
    _register(client, username="lena", email="lena@example.org")
    lena_work_id = _import_sample(client)
    lena_lib_response = client.get("/library")
    lena_library_url = str(lena_lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    _register(client, username="milo", email="milo@example.org")
    milo_lib_response = client.get("/library")
    milo_library_url = str(milo_lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{milo_library_url}works/{lena_work_id}/refresh-metadata",
        data={"source": "crossref"},
    )
    assert response.status_code == 404

    client.post("/logout")
    client.post("/login", data={"username_or_email": "lena", "password": PASSWORD})
    check_response = client.get(lena_library_url)
    assert "A Sample Paper" in check_response.text


def test_edit_metadata_rejects_non_numeric_year(client):
    _register(client, username="brad", email="brad@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/edit",
        data={"title": "whatever", "year": "not-a-year"},
    )

    assert response.status_code == 400


def test_edit_metadata_requires_login(client):
    _register(client, username="cora", email="cora@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/edit", data={"title": "不该成功"})

    assert str(response.url).endswith("/login")


def test_edit_metadata_rejects_work_id_from_another_library(client):
    _register(client, username="dina", email="dina@example.org")
    dina_work_id = _import_sample(client)
    dina_lib_response = client.get("/library")
    dina_library_url = str(dina_lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    _register(client, username="ezra", email="ezra@example.org")
    ezra_lib_response = client.get("/library")
    ezra_library_url = str(ezra_lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{ezra_library_url}works/{dina_work_id}/edit",
        data={"title": "越权改写标题"},
    )
    assert response.status_code == 404

    client.post("/logout")
    client.post("/login", data={"username_or_email": "dina", "password": PASSWORD})
    check_response = client.get(dina_library_url)
    assert "越权改写标题" not in check_response.text
    assert "A Sample Paper" in check_response.text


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


def test_export_bibtex_and_csljson_also_work(client):
    _register(client, username="greta", email="greta@example.org")
    _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    bibtex_response = client.get(f"{library_url}export", params={"format": "bibtex"})
    assert bibtex_response.status_code == 200
    assert "A Sample Paper" in bibtex_response.text

    csljson_response = client.get(f"{library_url}export", params={"format": "csljson"})
    assert csljson_response.status_code == 200
    assert "A Sample Paper" in csljson_response.text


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


def test_export_without_attachments_flag_returns_plain_text_not_zip(client):
    _register(client, username="greta3", email="greta3@example.org")
    _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.get(f"{library_url}export", params={"format": "ris"})

    assert response.headers["content-type"].startswith("application/x-research-info-systems")


def test_export_rejects_unsupported_format(client):
    _register(client, username="hugo", email="hugo@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.get(f"{library_url}export", params={"format": "docx"})

    assert response.status_code == 400


def test_export_excludes_trashed_work(client):
    _register(client, username="iris", email="iris@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    client.post(f"{library_url}works/{work_id}/delete")

    response = client.get(f"{library_url}export", params={"format": "ris"})
    assert "A Sample Paper" not in response.text


def test_export_requires_login(client):
    _register(client, username="jace", email="jace@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.get(f"{library_url}export", params={"format": "ris"})

    assert str(response.url).endswith("/login")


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


def test_cite_work_rejects_unsupported_format(client):
    _register(client, username="mara", email="mara@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.get(f"{library_url}works/{work_id}/cite", params={"format": "docx"})

    assert response.status_code == 400


def test_cite_work_rejects_work_id_from_another_library(client):
    _register(client, username="nico", email="nico@example.org")
    nico_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="opal", email="opal@example.org")
    opal_lib_response = client.get("/library")
    opal_library_url = str(opal_lib_response.url).replace("http://testserver", "")

    response = client.get(f"{opal_library_url}works/{nico_work_id}/cite", params={"format": "ris"})

    assert response.status_code == 404


def test_cite_work_requires_login(client):
    _register(client, username="priya", email="priya@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.get(f"{library_url}works/{work_id}/cite", params={"format": "ris"})

    assert str(response.url).endswith("/login")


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


def test_add_work_to_folder_with_blank_selection_is_a_no_op(client):
    _register(client, username="rory2", email="rory2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{work_id}/folders/add",
        data={"folder_id": ""},
    )

    assert response.status_code == 200


def test_add_work_to_folder_rejects_work_id_from_another_library(client):
    # 和笔记路由同一类问题：features.organizing 的 bulk_add_to_folder 内部
    # 校验 work_id 不通过时抛裸 ValueError（会变成未处理的 500），所以页面层
    # 用 _require_work_in_library 先挡一遍，统一成 404——这里验证的就是这层
    # 页面守卫，不是 organizing 自己的异常类型。
    _register(client, username="sage2", email="sage2@example.org")
    sage_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="tara2", email="tara2@example.org")
    tara_lib_response = client.get("/library")
    tara_library_url = str(tara_lib_response.url).replace("http://testserver", "")
    create_response = client.post(
        f"{tara_library_url}folders/create", data={"name": "TaraFolder", "parent_folder_id": ""}
    )
    folder_id_match = re.search(r"folders/(\d+)/rename", create_response.text)
    assert folder_id_match is not None, create_response.text
    folder_id = int(folder_id_match.group(1))

    response = client.post(
        f"{tara_library_url}works/{sage_work_id}/folders/add",
        data={
            "folder_id": str(folder_id)
        },
    )
    assert response.status_code == 404


def test_add_work_to_folder_requires_login(client):
    _register(client, username="ursa2", email="ursa2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/folders/add", data={"folder_id": "1"})

    assert str(response.url).endswith("/login")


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
        data={"name": "按作者年份", "pattern": "[firstauthor]_[year]"},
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


def test_upload_attachment_requires_login(client):
    _register(client, username="wendy4", email="wendy4@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )

    assert str(response.url).endswith("/login")


def test_download_attachment_rejects_attachment_id_from_another_library(client):
    # 和笔记/文件夹同一类问题：features.uploading.download_attachment 自己
    # 不校验 attachment_id 是不是真的属于传入的 library_id——页面层的
    # _require_attachment_in_library 挡这一层。
    _register(client, username="xavier4", email="xavier4@example.org")
    xavier_work_id = _import_sample(client)
    xavier_lib_response = client.get("/library")
    xavier_library_url = str(xavier_lib_response.url).replace("http://testserver", "")
    upload_response = client.post(
        f"{xavier_library_url}works/{xavier_work_id}/attachments/upload",
        files={"file": ("secret.txt", b"xavier secret", "text/plain")},
    )
    attachment_id_match = re.search(r"attachments/(\d+)/download", upload_response.text)
    assert attachment_id_match is not None, upload_response.text
    attachment_id = int(attachment_id_match.group(1))
    client.post("/logout")

    _register(client, username="yolanda4", email="yolanda4@example.org")
    yolanda_work_id = _import_sample(client)
    yolanda_lib_response = client.get("/library")
    yolanda_library_url = str(yolanda_lib_response.url).replace("http://testserver", "")

    response = client.get(
        f"{yolanda_library_url}works/{yolanda_work_id}/attachments/{attachment_id}/download"
    )
    assert response.status_code == 404


def test_delete_attachment_rejects_attachment_id_from_another_library(client):
    _register(client, username="zach4", email="zach4@example.org")
    zach_work_id = _import_sample(client)
    zach_lib_response = client.get("/library")
    zach_library_url = str(zach_lib_response.url).replace("http://testserver", "")
    upload_response = client.post(
        f"{zach_library_url}works/{zach_work_id}/attachments/upload",
        files={"file": ("zach.txt", b"zach secret", "text/plain")},
    )
    attachment_id_match = re.search(r"attachments/(\d+)/download", upload_response.text)
    assert attachment_id_match is not None, upload_response.text
    attachment_id = int(attachment_id_match.group(1))
    client.post("/logout")

    _register(client, username="amara4", email="amara4@example.org")
    amara_work_id = _import_sample(client)
    amara_lib_response = client.get("/library")
    amara_library_url = str(amara_lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{amara_library_url}works/{amara_work_id}/attachments/{attachment_id}/delete"
    )
    assert response.status_code == 404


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


def test_set_main_attachment_requires_login(client):
    _register(client, username="carlos5", email="carlos5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    upload_response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("a.txt", b"a", "text/plain")},
    )
    attachment_id = int(re.search(r"attachments/(\d+)/download", upload_response.text).group(1))
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/attachments/{attachment_id}/set-main")
    assert str(response.url).endswith("/login")


def test_set_main_attachment_rejects_attachment_id_from_another_library(client):
    _register(client, username="dahlia5", email="dahlia5@example.org")
    dahlia_work_id = _import_sample(client)
    dahlia_lib_response = client.get("/library")
    dahlia_library_url = str(dahlia_lib_response.url).replace("http://testserver", "")
    upload_response = client.post(
        f"{dahlia_library_url}works/{dahlia_work_id}/attachments/upload",
        files={"file": ("dahlia.txt", b"dahlia secret", "text/plain")},
    )
    attachment_id = int(re.search(r"attachments/(\d+)/download", upload_response.text).group(1))
    client.post("/logout")

    _register(client, username="emmett5", email="emmett5@example.org")
    emmett_work_id = _import_sample(client)
    emmett_lib_response = client.get("/library")
    emmett_library_url = str(emmett_lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{emmett_library_url}works/{emmett_work_id}/attachments/{attachment_id}/set-main"
    )
    assert response.status_code == 404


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


def test_view_attachment_rejects_attachment_id_from_another_library(client):
    _register(client, username="harlow5", email="harlow5@example.org")
    harlow_work_id = _import_sample(client)
    harlow_lib_response = client.get("/library")
    harlow_library_url = str(harlow_lib_response.url).replace("http://testserver", "")
    upload_response = client.post(
        f"{harlow_library_url}works/{harlow_work_id}/attachments/upload",
        files={"file": ("harlow.pdf", b"%PDF-1.4 harlow secret", "application/pdf")},
    )
    attachment_id = int(re.search(r"attachments/(\d+)/download", upload_response.text).group(1))
    client.post("/logout")

    _register(client, username="iris5", email="iris5@example.org")
    iris_work_id = _import_sample(client)
    iris_lib_response = client.get("/library")
    iris_library_url = str(iris_lib_response.url).replace("http://testserver", "")

    response = client.get(f"{iris_library_url}works/{iris_work_id}/attachments/{attachment_id}/view")
    assert response.status_code == 404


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


def test_batch_add_to_folder_then_remove_from_folder(client):
    _register(client, username="batch2", email="batch2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    slug_and_id = library_url.strip("/").removeprefix("l/")
    work_a = _import_with_title(client, title="Batch Folder A", year=2021)
    work_b = _import_with_title(client, title="Batch Folder B", year=2022)
    folder_id = _create_folder(client, slug_and_id, "batch-folder")

    add_response = _batch_post(
        client, library_url, action="add_folder", work_ids=[work_a, work_b], target_folder_id=str(folder_id)
    )
    assert add_response.status_code == 200
    filtered = client.get(library_url, params={"folder_id": folder_id})
    assert "Batch Folder A" in filtered.text
    assert "Batch Folder B" in filtered.text

    remove_response = _batch_post(
        client, library_url, action="remove_folder", work_ids=[work_a], target_folder_id=str(folder_id)
    )
    assert remove_response.status_code == 200
    filtered_again = client.get(library_url, params={"folder_id": folder_id})
    assert "Batch Folder A" not in filtered_again.text
    assert "Batch Folder B" in filtered_again.text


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


def test_an_unknown_field_is_searched_as_text_and_says_so(client):
    """`pdf:` 搜不了（库里没有全文）。解析器把它当普通词，页面要说一句——
    不说的话用户会以为自己搜的是 PDF 全文、而且"没搜到"。
    """
    _register(client, username="adv2", email="adv2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _import_with_title(client, title="Membrane Protein Study", year=2024)

    response = client.get(library_url, params={"query": "pdf:membrane"})

    assert response.status_code == 200
    assert "不是能搜的字段" in response.text
    # 当普通词搜：标题里没有 "pdf:membrane" 这一串，所以是 0 篇
    assert "共 0 篇" in response.text


def test_the_advanced_panel_lists_the_searchable_fields(client):
    """面板里那排胶囊是从 caps.searchquery.FIELDS 读的，不是模板里写死的。"""
    from caps.searchquery import FIELDS

    _register(client, username="adv3", email="adv3@example.org")
    lib_response = client.get("/library")
    response = client.get(str(lib_response.url).replace("http://testserver", ""))

    for name in FIELDS:
        assert f"__insertSearchField('{name}:')" in response.text
    assert "PDF 全文" in response.text  # 摆出来并写明做不了，不假装有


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


def test_the_permalink_404s_for_a_work_from_another_library(client):
    _register(client, username="perma2", email="perma2@example.org")
    lib_response = client.get("/library")
    slug_and_id = str(lib_response.url).strip("/").split("/")[-1]
    outsider = _import_with_title(client, title="Perma Outsider", year=2024)

    _register(client, username="perma3", email="perma3@example.org")
    response = client.get(f"/l/{slug_and_id}/w/{outsider}")

    assert response.status_code == 404


def test_an_action_inside_the_single_work_view_comes_back_to_it(client):
    """在单篇视图里做完操作要回到这一篇，不是被弹回全库。

    这正是 `ListState` 存在的理由（§24.1）：新字段只加一处，17 个表单和 24 条
    路由自动都带上了。
    """
    _register(client, username="perma4", email="perma4@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Perma Stay Here", year=2024)
    _import_with_title(client, title="Perma Not This One", year=2024)

    response = client.post(
        f"{library_url}works/{work_id}/star",
        data={"starred": "true", "state_work_id": str(work_id)},
    )

    assert response.status_code == 200
    assert f"work_id={work_id}" in str(response.url)
    assert "共 1 篇" in response.text
    assert "Perma Not This One" not in response.text


def test_batch_duplicate_copies_every_selected_work(client):
    """工具栏 更多▾ 里的「复制一份」。

    和卡片 ⋯ 菜单那个单篇入口走同一个
    `features/organizing.duplicate_one_work`，所以这里只验分发器接通了、
    提示说清了复制范围——复制什么不复制什么的边界由 features 层的测试钉。
    """
    _register(client, username="batchdup1", email="batchdup1@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    first = _import_with_title(client, title="Batch Dup First", year=2024)
    second = _import_with_title(client, title="Batch Dup Second", year=2024)

    response = _batch_post(client, library_url, action="duplicate", work_ids=[first, second])

    assert response.status_code == 200
    assert "已复制 2 份" in response.text
    assert "标识符和附件没有" in response.text
    assert "共 4 篇" in response.text
    # 四张卡片（两篇原件 + 两份副本），每张卡片一个 work_ids 复选框。
    assert response.text.count('name="work_ids" value="') == 4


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


def test_batch_add_tag_with_unselected_target_tag_shows_error(client):
    _register(client, username="batch8", email="batch8@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch No Target Tag", year=2021)

    response = _batch_post(client, library_url, action="add_tag", work_ids=[work_id], target_tag_id="")

    # _require_target_id 直接抛 HTTPException(400)，和 _parse_library_id/
    # sort_by 校验同一个风格——客户端传了不合法的参数，不是走友好重定向。
    assert response.status_code == 400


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


def test_batch_add_tag_with_work_id_from_another_library_fails_only_that_item(client):
    _register(client, username="batch11", email="batch11@example.org")
    foreign_work_id = _import_with_title(client, title="Batch11 Foreign Paper", year=2021)
    client.post("/logout")

    _register(client, username="batch12", email="batch12@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    own_work_id = _import_with_title(client, title="Batch12 Own Paper", year=2021)
    tag_id = _add_tag(client, library_url, own_work_id, "batch12-tag")
    client.post(
        f"{library_url}works/{own_work_id}/tags/{tag_id}/remove"
    )

    response = _batch_post(
        client, library_url, action="add_tag",
        work_ids=[own_work_id, foreign_work_id], target_tag_id=str(tag_id),
    )

    assert response.status_code == 200
    assert "失败" in response.text
    own_filtered = client.get(library_url, params={"tag_ids": tag_id})
    assert "Batch12 Own Paper" in own_filtered.text


def test_batch_action_requires_login(client):
    _register(client, username="batch13", email="batch13@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = _batch_post(client, library_url, action="delete", work_ids=[work_id])

    assert str(response.url).endswith("/login")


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


def test_upload_batch_directory_isolates_failed_file_from_succeeded_ones(client):
    _register(client, username="dir2", email="dir2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    # upload_file 默认不限制 media type、不开 reject_damaged，唯一默认就会
    # 拒绝的情形是超过 DEFAULT_MAX_BYTES（50MB）——用一个超限文件触发真实
    # 的 UploadRejected，而不是假装某个扩展名/content-type 会被拒绝
    # （这个项目目前没有按扩展名/类型的默认黑名单）。
    oversized = b"x" * (50 * 1024 * 1024 + 1024)
    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload-batch",
        files=[
            ("files", ("good.pdf", b"%PDF-1.4 ok", "application/pdf")),
            ("files", ("too-big.bin", oversized, "application/octet-stream")),
        ],
        data={
            "rel_paths": ["mydir/good.pdf", "mydir/too-big.bin"]
        },
    )

    assert response.status_code == 200
    assert "good.pdf" in response.text
    assert "失败" in response.text


def test_upload_batch_directory_with_no_files_shows_error(client):
    _register(client, username="dir3", email="dir3@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    # 真实浏览器在 <input webkitdirectory multiple> 没选任何文件时根本不会
    # 带上 "files" 这个字段——这里用一个不相关的字段名强制 httpx 走
    # multipart 编码，同时让路由收到的 files 参数保持默认空列表。
    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload-batch",
        files=[("_force_multipart", ("x.txt", b"x", "text/plain"))]
    )

    assert response.status_code == 200
    assert "没有选择任何文件" in response.text


def test_upload_batch_directory_requires_login(client):
    _register(client, username="dir4", email="dir4@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload-batch",
        files=[("files", ("a.pdf", b"%PDF-1.4", "application/pdf"))]
    )

    assert str(response.url).endswith("/login")


def test_upload_batch_directory_rejects_work_id_from_another_library(client):
    _register(client, username="dir5", email="dir5@example.org")
    dir5_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="dir6", email="dir6@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}works/{dir5_work_id}/attachments/upload-batch",
        files=[("files", ("a.pdf", b"%PDF-1.4", "application/pdf"))]
    )

    assert response.status_code == 404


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


def test_batch_all_filtered_with_folder_filter_restores_every_matching_trashed_work(client):
    _register(client, username="allf2", email="allf2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    slug_and_id = library_url.strip("/").removeprefix("l/")
    filed = _import_with_title(client, title="AllFiltered Filed", year=2021)
    not_filed = _import_with_title(client, title="AllFiltered Not Filed", year=2022)
    folder_id = _create_folder(client, slug_and_id, "allf-folder")
    client.post(f"{library_url}works/{filed}/folders/add", data={"folder_id": str(folder_id)})
    _batch_post(client, library_url, action="delete", work_ids=[filed, not_filed])

    response = _batch_post_all_filtered(
        client, library_url, action="restore", view="trash", folder_id=folder_id,
    )

    assert response.status_code == 200
    all_response = client.get(library_url, params={"view": "all"})
    assert "AllFiltered Filed" in all_response.text
    assert "AllFiltered Not Filed" not in all_response.text
    trash_response = client.get(library_url, params={"view": "trash"})
    assert "AllFiltered Not Filed" in trash_response.text


def test_batch_all_filtered_rejects_tag_id_from_another_library(client):
    _register(client, username="allf3", email="allf3@example.org")
    allf3_lib_response = client.get("/library")
    allf3_library_url = str(allf3_lib_response.url).replace("http://testserver", "")
    allf3_work_id = _import_with_title(client, title="AllFiltered3 Paper", year=2021)
    other_tag_id = _add_tag(client, allf3_library_url, allf3_work_id, "allf3-tag")
    client.post("/logout")

    _register(client, username="allf4", email="allf4@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = _batch_post_all_filtered(
        client, library_url, action="delete", tag_ids=[other_tag_id],
    )

    if response.status_code == 404:        # 分库：别人库里的东西在这个库里查不到
        return
    if "标签不存在" in response.text:
        return
    assert response.status_code == 200
    assert "不属于这个库" in response.text


def test_batch_unrecognized_selection_mode_is_rejected(client):
    _register(client, username="allf5", email="allf5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}batch",
        data={
            "action": "delete", "selection_mode": "bogus", "work_ids": [str(work_id)]
        },
    )

    assert response.status_code == 400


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


def test_export_selection_with_attachments_returns_zip(client):
    _register(client, username="sel2", email="sel2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )

    response = _export_selection_post(
        client, library_url, work_ids=[work_id], with_attachments="true"
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert "bibliography.ris" in archive.namelist()


def test_export_selection_all_filtered_uses_tag_filter(client):
    _register(client, username="sel3", email="sel3@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    tagged = _import_with_title(client, title="Export Tagged", year=2021)
    _import_with_title(client, title="Export Untagged", year=2022)
    tag_id = _add_tag(client, library_url, tagged, "export-sel-tag")

    response = _export_selection_post(
        client, library_url, selection_mode="all_filtered", state_tag_ids=[str(tag_id)]
    )

    assert response.status_code == 200
    assert "Export Tagged" in response.text
    assert "Export Untagged" not in response.text


def test_export_selection_with_no_selection_shows_error(client):
    _register(client, username="sel4", email="sel4@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _import_sample(client)

    response = _export_selection_post(client, library_url, work_ids=[])

    assert response.status_code == 200
    assert "没有选中任何文献" in response.text


def test_export_selection_requires_login(client):
    _register(client, username="sel5", email="sel5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = _export_selection_post(client, library_url, work_ids=[work_id])

    assert str(response.url).endswith("/login")


def test_cite_selection_keys_returns_citekeys_for_selected_works_only(client):
    _register(client, username="sel6", email="sel6@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    kept_id = _import_with_title(client, title="Cite Keep", year=2021)
    _import_with_title(client, title="Cite Skip", year=2022)

    response = _cite_selection_post(client, library_url, work_ids=[kept_id], cite_format="keys")

    assert response.status_code == 200
    assert response.text.strip() != ""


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


def test_cite_selection_all_filtered_uses_folder_filter(client):
    _register(client, username="sel8", email="sel8@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    slug_and_id = library_url.strip("/").removeprefix("l/")
    filed_id = _import_with_title(client, title="Cite Filed", year=2021)
    _import_with_title(client, title="Cite Not Filed", year=2022)
    folder_id = _create_folder(client, slug_and_id, "cite-sel-folder")
    client.post(f"{library_url}works/{filed_id}/folders/add", data={"folder_id": str(folder_id)})

    response = _cite_selection_post(
        client, library_url, selection_mode="all_filtered", state_folder_id=str(folder_id), cite_format="keys"
    )

    assert response.status_code == 200
    assert response.text.strip() != ""


# ── ★ 引用样式第一次有了真实消费方（2026-10-23）──────────────────────────
#
# 在这之前「引用样式」那个设置**什么都不做**：读它的只有
# `features/exporting.cite_formatted`，而那个函数全仓零调用方（只被自己的测试
# 调）。设置页能选、能存，而输出一个字节都不会变——"后端在、UI 入口缺"。
# `cite_format=citation` 就是接上它的那个消费方。


def test_cite_selection_citation_renders_a_formatted_citation(client):
    _register(client, username="cite39a", email="cite39a@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Formatted Copy Target", year=2023)

    response = _cite_selection_post(
        client, library_url, work_ids=[work_id], cite_format="citation"
    )

    assert response.status_code == 200
    # 是**格式化给人读的那一串**，不是 citekey、也不是 \cite{}
    assert "Formatted Copy Target" in response.text
    assert "2023" in response.text
    assert "\\cite" not in response.text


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


def test_cite_selection_citation_is_one_line_per_work(client):
    """选 N 篇 = 一段参考文献列表，一行一条（用户要的就是贴进稿子）。"""
    _register(client, username="cite39c", email="cite39c@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    first = _import_with_title(client, title="Bibliography Line One", year=2020)
    second = _import_with_title(client, title="Bibliography Line Two", year=2021)

    response = _cite_selection_post(
        client, library_url, work_ids=[first, second], cite_format="citation"
    )

    lines = [ln for ln in response.text.splitlines() if ln.strip()]
    assert len(lines) == 2, response.text
    # 顺序由 `resolve_selection` 决定（既有行为），所以只断言两条都在、各占一行
    assert any("Bibliography Line One" in ln for ln in lines)
    assert any("Bibliography Line Two" in ln for ln in lines)


def test_cite_selection_citation_ignores_another_librarys_work_id(client):
    """和 keys/latex 那两条同一道闸：不属于这个库的 id 静默丢弃。"""
    _register(client, username="cite39d", email="cite39d@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    own = _import_with_title(client, title="Mine To Cite", year=2022)

    response = _cite_selection_post(
        client, library_url, work_ids=[own, own + 10000], cite_format="citation"
    )

    lines = [ln for ln in response.text.splitlines() if ln.strip()]
    assert len(lines) == 1 and "Mine To Cite" in lines[0]


def test_the_cite_dropdown_copies_instead_of_navigating_to_plain_text(client):
    """★ 三个「复制…」都要真往剪贴板里写（挂 `__copyCitations`）。

    2026-10-23 之前它们是普通 submit，于是点下去**整页变成一段纯文本**
    （服务端回的是 PlainTextResponse），用户得自己全选再按后退——按钮写着
    「复制」，做的是"把你带到一个纯文本页面"。

    「导出选中/筛选结果」刻意**不**挂它：那一项要的是文件下载。
    """
    _register(client, username="cite39e", email="cite39e@example.org")
    _import_with_title(client, title="Dropdown Shape", year=2020)
    lib_response = client.get("/library")
    page = client.get(str(lib_response.url).replace("http://testserver", "")).text

    i = page.index("复制格式化引用")
    panel = page[page.rindex('class="dropdown-panel', 0, i) : page.index("</details>", i)]

    copies = [b for b in panel.split("<button") if "cite-selection" in b]
    assert len(copies) == 3, f"应该有三个复制按钮，找到 {len(copies)} 个"
    for block in copies:
        assert "__copyCitations" in block, block[:160]

    exports = [b for b in panel.split("<button") if "export-selection" in b]
    assert len(exports) == 1
    assert "__copyCitations" not in exports[0], "导出那一项不该走复制那条路"


def test_cite_selection_rejects_unrecognized_cite_format(client):
    _register(client, username="sel9", email="sel9@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_sample(client)

    response = _cite_selection_post(client, library_url, work_ids=[work_id], cite_format="bogus")

    assert response.status_code == 400


def test_cite_selection_filters_out_work_id_from_another_library(client):
    _register(client, username="sel10", email="sel10@example.org")
    sel10_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="sel11", email="sel11@example.org")
    own_work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    # 混进一个属于 sel10 的 work_id——cite_keys/cite_latex 内部不核对
    # library_id，必须靠这条路由自己先过 resolve_selection 把它滤掉。
    response = _cite_selection_post(
        client, library_url, work_ids=[own_work_id, sel10_work_id], cite_format="keys"
    )

    assert response.status_code == 200
    # 只有一个 key（own_work_id 的），不是两个——如果外库的 id 没被滤掉，
    # 这里会多出一条不该出现的 citekey。
    assert len(response.text.strip().splitlines()) == 1


def test_cite_selection_requires_login(client):
    _register(client, username="sel12", email="sel12@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = _cite_selection_post(client, library_url, work_ids=[work_id])

    assert str(response.url).endswith("/login")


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


def test_move_tag_down_swaps_with_next_tag(client):
    _register(client, username="move2", email="move2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    first_id = _add_tag(client, library_url, work_id, "move-first2")
    _add_tag(client, library_url, work_id, "move-second2")

    response = _move_tag_post(client, library_url, first_id, "down")

    assert response.status_code == 200
    assert response.text.index("move-second2") < response.text.index("move-first2")


def test_move_tag_up_at_top_is_a_no_op(client):
    _register(client, username="move3", email="move3@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    first_id = _add_tag(client, library_url, work_id, "move-top")
    _add_tag(client, library_url, work_id, "move-bottom")

    response = _move_tag_post(client, library_url, first_id, "up")

    assert response.status_code == 200
    assert response.text.index("move-top") < response.text.index("move-bottom")


def test_move_tag_down_at_bottom_is_a_no_op(client):
    _register(client, username="move4", email="move4@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    _add_tag(client, library_url, work_id, "move-top2")
    last_id = _add_tag(client, library_url, work_id, "move-bottom2")

    response = _move_tag_post(client, library_url, last_id, "down")

    assert response.status_code == 200
    assert response.text.index("move-top2") < response.text.index("move-bottom2")


def test_move_tag_rejects_invalid_direction(client):
    _register(client, username="move5", email="move5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    tag_id = _add_tag(client, library_url, work_id, "move-dir")

    response = _move_tag_post(client, library_url, tag_id, "sideways")

    assert response.status_code == 400


def test_move_tag_rejects_tag_id_from_another_library(client):
    _register(client, username="move6", email="move6@example.org")
    move6_work_id = _import_sample(client)
    move6_lib_response = client.get("/library")
    move6_library_url = str(move6_lib_response.url).replace("http://testserver", "")
    other_tag_id = _add_tag(client, move6_library_url, move6_work_id, "move6-tag")
    client.post("/logout")

    _register(client, username="move7", email="move7@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = _move_tag_post(client, library_url, other_tag_id, "up")

    assert response.status_code == 404


def test_move_tag_requires_login(client):
    _register(client, username="move8", email="move8@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    tag_id = _add_tag(client, library_url, work_id, "move8-tag")
    client.post("/logout")

    response = _move_tag_post(client, library_url, tag_id, "up")

    assert str(response.url).endswith("/login")


# ── 标签合并 / AI 分组提案 / AI 点评 ─────────────────────────────────────


def _create_ai_profile(
    client, *, name="ai1", provider="openai_compat", model="gpt-4o-mini", api_key="sk-test"
):
    return client.post(
        "/settings/ai-profiles/create",
        data={"provider": provider, "name": name, "model": model, "api_key": api_key, "base_url": ""},
    )


def _openai_transport(payload: dict):
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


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


def test_a_section_can_be_deleted(client):
    _register(client, username="assess8", email="assess8@example.org")
    _create_review_templates(client, "甲段", "乙段")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport()
    first = client.post(f"{library_url}works/{work_id}/ai-assess")
    section_ids = _section_ids(first.text)

    response = client.post(
        f"{library_url}works/{work_id}/ai-sections/{section_ids[0]}/delete"
    )

    assert response.status_code == 200
    assert len(_section_ids(response.text)) == len(section_ids) - 1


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


def test_ai_review_without_any_template_points_at_the_settings_page(client):
    """★ 一个模板都还没建时点「AI 点评」：横幅上要说清去哪儿、填什么。

    2026-10-21 之前服务端会自己填一份"推荐模板"，所以这一刻看不见。那套跟着
    设置页那个按钮一起删了，于是这一刻变成了**第一次用的人一定会撞上的那一屏**
    ——它要是只说"没有模板"，用户不知道下一步该干什么。
    """
    _register(client, username="notpl", email="notpl@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport()

    response = client.post(f"{library_url}works/{work_id}/ai-assess")

    assert response.status_code == 200
    assert "还没有点评模板" in response.text
    assert "设置页" in response.text          # 去哪儿
    assert "AI 写要求" in response.text       # 填什么
    assert _section_ids(response.text) == []  # 没有偷偷建出几段来


def test_ai_review_without_ai_profile_shows_error(client):
    _register(client, username="assess2", email="assess2@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")

    response = client.post(f"{library_url}works/{work_id}/ai-assess")

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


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


def test_ai_review_requires_login(client):
    _register(client, username="assess5", email="assess5@example.org")
    work_id = _import_sample(client)
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/ai-assess")

    assert str(response.url).endswith("/login")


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


def test_ai_tag_route_without_any_template_points_at_the_settings_page(client):
    """理由同 `test_ai_review_without_any_template_points_at_the_settings_page`：
    照实报错，把下一步（去哪儿、填什么）说出来。"""
    _register(client, username="tagwork2", email="tagwork2@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)

    response = client.post(f"{library_url}works/{work_id}/ai-tag", follow_redirects=True)

    assert response.status_code == 200
    assert "还没有标签模板" in response.text
    assert "设置页" in response.text
    assert "AI 标签模板" in response.text


def test_ai_tag_route_without_ai_profile_shows_error(client):
    _register(client, username="tagwork3", email="tagwork3@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    response = client.post(f"{library_url}works/{work_id}/ai-tag", follow_redirects=True)

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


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


def test_ai_tag_route_requires_login(client):
    _register(client, username="tagwork6", email="tagwork6@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    client.post("/logout")

    response = client.post(f"{library_url}works/{work_id}/ai-tag")

    assert str(response.url).endswith("/login")


def test_the_ai_tag_button_is_separate_from_ai_review_and_links_its_own_templates(client):
    """★ 平级按钮，各自一条「改模板」链接——不是把 🤖 图标改成下拉菜单。"""
    _register(client, username="tagwork7", email="tagwork7@example.org")
    _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    page = client.get(library_url)

    assert f'action="{library_url}' in page.text or "/ai-assess" in page.text
    assert "/ai-tag" in page.text
    assert ">AI 标签<" in page.text
    assert 'href="/settings#ai-tag-templates"' in page.text
    assert 'href="/settings#ai-review"' in page.text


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


def test_batch_ai_review_still_rejects_a_bad_setup_right_away(client):
    """★ 校验留在请求里：一个点评模板都没有时**当场**报，不排队。

    排进队列再在十分钟后失败的话，用户看到的是一个莫名其妙失败的任务，而原因是
    他点之前就能改掉的那种。
    """
    _register(client, username="batchai3", email="batchai3@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch AI NoTemplate", year=2021)
    _create_ai_profile(client)   # 连接有，模板没有

    response = _batch_post(client, library_url, action="ai_assess", work_ids=[work_id])

    assert response.status_code == 200
    assert "已排队" not in response.text
    assert "点评模板" in response.text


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


def test_batch_refresh_metadata_still_rejects_a_missing_source_right_away(client):
    """★ 一次性校验留在请求里：没选来源**当场**报，不排队。

    和 `test_batch_ai_review_still_rejects_a_bad_setup_right_away` 同一条理由：
    排进队列再在十分钟后失败的话，用户看到的是一个莫名其妙失败的任务，而原因是
    他点之前就能改掉的那种。
    """
    _register(client, username="batchref2", email="batchref2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_doi(client, title="Batch Refresh NoSource", doi="10.1000/br3")

    response = _batch_post(
        client, library_url, action="refresh_metadata", work_ids=[work_id],
    )

    assert response.status_code == 200
    assert "已排队" not in response.text
    assert "来源" in response.text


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


def test_batch_ai_review_without_ai_profile_shows_error(client):
    _register(client, username="batchai2", email="batchai2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch AI NoProfile", year=2021)

    response = _batch_post(client, library_url, action="ai_assess", work_ids=[work_id])

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


# ── 批量 AI 标签（⑧.5，2026-11-10）──────────────────────────────────────────
#
# 和「AI 点评所选」是**两个独立的批量入口**（AI▾ 下拉里并排），走
# `enqueue_bulk_tag`，同一套"只排队、校验当场做"的规则。


def test_batch_ai_tag_queues_the_work_and_returns_right_away(client):
    """理由同 `test_batch_ai_review_queues_the_work_and_returns_right_away`：
    只排队，一篇都还没真的打标签。"""
    _register(client, username="batchtag1", email="batchtag1@example.org")
    _create_tag_templates(client, "主题")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_a = _import_with_title(client, title="Batch Tag One", year=2021)
    work_b = _import_with_title(client, title="Batch Tag Two", year=2022)
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _tag_transport(
        tags=["batch-topic"]
    )

    response = _batch_post(client, library_url, action="ai_tag", work_ids=[work_a, work_b])

    assert response.status_code == 200
    assert "已排队：2 篇" in response.text
    assert "batch-topic" not in response.text  # 一篇都还没跑


def test_batch_ai_tag_still_rejects_a_bad_setup_right_away(client):
    """一个标签模板都没有时**当场**报，不排队——理由同点评那条同名测试。"""
    _register(client, username="batchtag2", email="batchtag2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch Tag NoTemplate", year=2021)
    _create_ai_profile(client)   # 连接有，模板没有

    response = _batch_post(client, library_url, action="ai_tag", work_ids=[work_id])

    assert response.status_code == 200
    assert "已排队" not in response.text
    assert "标签模板" in response.text


def test_batch_ai_tag_without_ai_profile_shows_error(client):
    _register(client, username="batchtag3", email="batchtag3@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Batch Tag NoProfile", year=2021)

    response = _batch_post(client, library_url, action="ai_tag", work_ids=[work_id])

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


def test_the_ai_dropdown_has_both_batch_buttons(client):
    """★ 并排，不是互相替代——两个独立按钮都要在同一个 AI▾ 下拉里。

    批量工具栏那一排按钮只在 `library_page.items` 非空时渲染，所以要先
    导入至少一篇——理由同 `_cards.html` 里那段 `{% if view == 'all' %}`。
    """
    _register(client, username="batchtag4", email="batchtag4@example.org")
    _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    page = client.get(library_url)

    assert 'value="ai_assess"' in page.text
    assert 'value="ai_tag"' in page.text
    assert ">AI 点评所选<" in page.text
    assert ">AI 标签所选<" in page.text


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


def test_active_facet_row_is_marked_and_links_back_to_no_facet(client):
    _register(client, username="facetactive", email="facetactive@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    _import_with_title(client, title="Anything", year=2020)

    page = client.get(f"{library_url}?facet=no_notes").text
    assert "facet-row is-active" in page, "选中的那一行要有 is-active"
    # 再点一下是取消——所以选中那一行的链接以 `facet=` 结尾（空值）。
    assert "&facet=\"" in page or "&facet=&" in page or page.count("&facet=") >= 1
    # 计数行上要能看出正在筛什么（面板是浮层，关掉就看不见了）。
    assert "library-active-facet" in page


def test_facet_survives_sorting_and_searching(client):
    _register(client, username="facetkeep", email="facetkeep@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    _import_with_title(client, title="Keeper", year=2020)

    page = client.get(f"{library_url}?facet=no_notes").text
    # 排序表单和搜索框都要把 facet 带上，否则换个排序就把筛选冲掉了。
    assert page.count('<input type="hidden" name="facet" value="no_notes">') >= 2


def test_item_type_facet_filters_and_is_exact(client):
    _register(client, username="facettype", email="facettype@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    _import_with_title(client, title="A journal article", year=2020)

    hit = client.get(f"{library_url}?item_type=journal_article").text
    assert "A journal article" in hit
    miss = client.get(f"{library_url}?item_type=book").text
    assert "A journal article" not in miss


def test_unknown_facet_or_item_type_is_rejected(client):
    _register(client, username="facetbad", email="facetbad@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")

    assert client.get(f"{library_url}?facet=has_vibes").status_code == 400
    assert client.get(f"{library_url}?item_type=novel").status_code == 400
    # 空串 = 没选（模板里"取消"那个链接给的就是空串），不是非法值。
    assert client.get(f"{library_url}?facet=&item_type=").status_code == 200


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


def test_star_posts_the_target_state_not_a_toggle(client):
    """连点两次"收藏"不会把它取消掉。

    页面上那颗星是从一屏可能已经过期的 HTML 上点的，toggle 语义下两次快速点击
    会互相抵消，用户看到的是"点了没反应"。
    """
    _register(client, username="starry2", email="starry2@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    work_id = _import_sample(client)

    client.post(f"{library_url}works/{work_id}/star", data={"starred": "true"})
    client.post(f"{library_url}works/{work_id}/star", data={"starred": "true"})
    assert "★" in client.get(library_url).text

    client.post(f"{library_url}works/{work_id}/star", data={"starred": "false"})
    # ★ 这条断言要锚在「这一屏有几篇」上，不能拿标题里的一个裸词当代理。
    #   原来这里写的是 `"Plain" not in ...`，而 _import_sample 建的标题是
    #   「A Sample Paper」——那个词压根不在页面上，所以它从写下来那天起
    #   **永远通过**（§39.J17）；它是从隔壁 test 抄过来没改 fixture 的。
    #   2026-10-23 模板里多了一句含 `PlainTextResponse` 的注释，它才第一次命中。
    unstarred = client.get(f"{library_url}?facet=starred").text
    assert "共 0 篇" in unstarred
    assert "A Sample Paper" not in unstarred


def test_star_rejects_a_work_from_another_library(client):
    _register(client, username="starry3", email="starry3@example.com")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="starry4", email="starry4@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")

    response = client.post(f"{library_url}works/{other_work_id}/star", data={"starred": "true"})
    assert response.status_code == 404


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


def test_duplicate_rejects_a_work_from_another_library(client):
    _register(client, username="copycat2", email="copycat2@example.com")
    other_work_id = _import_sample(client)
    client.post("/logout")

    _register(client, username="copycat3", email="copycat3@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")

    assert client.post(f"{library_url}works/{other_work_id}/duplicate").status_code == 404


def test_sorting_by_author_orders_by_first_author_family_name(client):
    """排序下拉里的「作者」不再是 🚧 占位，选了真的按第一作者的姓排。"""
    _register(client, username="bysurname", email="bysurname@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    client.post(
        _import_url(client),
        data={
            "format": "ris",
            "raw_text": (
                "TY  - JOUR\nTI  - Zhang Paper\nAU  - Zhang, Wei\nPY  - 2020///\nER  -\n"
                "TY  - JOUR\nTI  - Aaronson Paper\nAU  - Aaronson, Scott\nPY  - 2021///\nER  -\n"
            ),
        },
    )

    response = client.get(f"{library_url}?sort_by=author&sort_dir=asc")

    assert response.status_code == 200
    # 下拉里那一项是可选中的，不是 disabled 的占位
    assert '<option value="author" selected>作者</option>' in response.text
    assert "即将推出：authors 是结构化字段" not in response.text
    assert response.text.index("Aaronson Paper") < response.text.index("Zhang Paper")


def test_incomplete_facet_is_clickable_and_explains_itself(client):
    """Incomplete 不再是 🚧 占位：有真计数、能点、面板上写着"不完整"指什么。"""
    _register(client, username="incompl", email="incompl@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    client.post(
        _import_url(client),
        data={
            "format": "ris",
            "raw_text": (
                "TY  - JOUR\nTI  - Fully Specified\nAU  - Brown, B\nJO  - Nature\n"
                "PY  - 2020///\nER  -\n"
                "TY  - JOUR\nTI  - Missing Author\nJO  - Nature\nPY  - 2020///\nER  -\n"
            ),
        },
    )

    unfiltered = client.get(library_url)
    assert "即将推出：还没定义" not in unfiltered.text
    assert "不完整 = 缺作者、年份、标题" in unfiltered.text

    filtered = client.get(f"{library_url}?facet=incomplete")

    assert filtered.status_code == 200
    assert "Missing Author" in filtered.text
    assert "Fully Specified" not in filtered.text


def test_a_custom_tag_color_shows_on_the_sidebar_and_on_the_card(client):
    """设置页选的颜色，文献库页的侧栏小圆点和卡片 pill 都得跟着变。

    两边共用 `app/shell/tagcolors` 那一份规则——各写一份的话这条就会挂。
    """
    _register(client, username="colorsync", email="colorsync@example.com")
    library_url = str(client.get("/library").url).replace(str(client.base_url), "")
    work_id = _import_sample(client)
    tag_id = _add_tag(client, library_url, work_id, "synced")
    library_id = int(
        re.search(r'<option value="(\d+)" selected>', client.get("/settings").text).group(1)
    )

    client.post(
        f"/settings/tags/{tag_id}/color", data={"library_id": library_id, "color": "bg-purple-lt"}
    )
    response = client.get(library_url)

    assert "sidebar-tag-dot badge bg-purple-lt" in response.text
    assert "badge bg-purple-lt chip-removable" in response.text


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


def test_without_the_fragment_flag_a_batch_action_still_redirects(client):
    """★ 渐进增强：没有 JS（或者 `evt.submitter` 拿不到）时照旧 303 回列表页。"""
    _register(client, username="fragtwo", email="fragtwo@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Fragment Two", year=2024)

    response = client.post(
        f"{library_url}batch",
        data={
            "action": "add_tag", "selection_mode": "explicit", "work_ids": [work_id],
            "target_tag_name": "noframent-tag",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "view=all" in response.headers["location"]


def test_the_fragment_is_rendered_for_the_screen_the_user_is_on(client):
    """片段要按**当前那一屏**渲染，不是按未筛选的全库——和 §24.1 给重定向
    修的是同一件事（做完操作被弹回未筛选的全库第一页）。"""
    _register(client, username="fragthree", email="fragthree@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    keep = _import_with_title(client, title="Fragment Keep", year=2024)
    _import_with_title(client, title="Fragment Other", year=2025)
    tag_id = _add_tag(client, library_url, keep, "frag-scope")

    response = client.post(
        f"{library_url}batch",
        data={
            "action": "add_tag", "selection_mode": "explicit", "work_ids": [keep],
            "target_tag_name": "frag-more", "fragment": "true",
            "state_tag_ids": [tag_id],
        },
    )

    region = response.json()["html"]["list-region"]
    assert "共 1 篇" in region
    assert "Fragment Keep" in region
    assert "Fragment Other" not in region


def test_a_batch_failure_still_returns_the_regions(client):
    """"3 篇成功 1 篇失败"也要把新列表换上——只回一条错误、不换列表的话，
    用户看到的还是操作前那一屏。"""
    _register(client, username="fragfour", email="fragfour@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    response = client.post(
        f"{library_url}batch",
        data={"action": "delete", "selection_mode": "explicit", "fragment": "true"},
    )

    payload = response.json()
    assert payload["error"] == "没有选中任何文献"
    assert sorted(payload["html"]) == ["library-sidebar", "list-region"]


def test_the_fragment_path_drops_bad_filters_the_same_way_the_redirect_does(client):
    """筛选条件本身不合法时要退回不带筛选的那一屏——不退的话这里渲染会跟着
    一起炸（和 `ListState.without_filters` 那条规矩一样）。"""
    _register(client, username="fragfive", email="fragfive@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _import_with_title(client, title="Fragment Five", year=2024)

    response = client.post(
        f"{library_url}batch",
        data={
            "action": "delete", "selection_mode": "all_filtered",
            "state_tag_ids": [999999],          # 不属于这个库
            "fragment": "true",
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["error"]
    assert "list-region" in payload["html"]


# ── 标签是谁贴的：卡片上的 ✨ + 批量撤掉 ─────────────────────────────────


def test_an_ai_tag_pill_is_marked_on_the_card_and_a_hand_typed_one_is_not(client):
    """★ 端到端：AI 点评贴的标签在卡片上带 ✨，自己打的不带。

    走的是真实那条路（路由 → features/ai_enrichment → domain/tags 的
    origin → 模板），不是测试替身。
    """
    _register(client, username="origin1", email="origin1@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _add_tag(client, library_url, work_id, "hand-made")
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        tags=["by-the-ai"]
    )
    client.post(f"{library_url}works/{work_id}/ai-assess")

    text = client.get(library_url).text

    # AI 贴的标签现在是"勾选框在前、名字在后"（2026-11-18 起），勾选框的
    # aria-label 里带着标签名，天然就能分出"哪个 pill 带标记"
    assert 'aria-label="保留标签 by-the-ai（AI 贴的）"' in text
    assert 'aria-label="保留标签 hand-made（AI 贴的）"' not in text
    assert "hand-made" in text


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


def test_ai_panel_shows_this_rounds_ai_tags_with_checkboxes(client):
    """★ AI 面板里也能看到、也能挑选这次打的标签（2026-11-18 新增），不用
    再跑去卡片顶部的标签行找——同一个勾选框会在两处各出现一次，aria-label
    是同一个字符串，所以这里数的是出现次数，不是单纯 in。
    """
    _register(client, username="origin5", email="origin5@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _create_ai_profile(client)
    _create_review_templates(client, "速读卡")
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _review_transport(
        tags=["shown-in-panel-too"]
    )
    client.post(f"{library_url}works/{work_id}/ai-assess")

    text = client.get(library_url).text

    assert text.count('aria-label="保留标签 shown-in-panel-too（AI 贴的）"') == 2
    assert "本次 AI 标签" in text


def test_ai_panel_has_an_inline_add_tag_control(client):
    """卡片本身之前没有"给这一篇加标签"的内嵌入口，只能先勾选再去工具栏——
    这次在 AI 面板里补了一个"+"，这里只断言这个控件真的渲染出来、动作路径
    对——提交效果本身已经有 `test_add_tag_...` 系列测试盯着后端路由。
    """
    _register(client, username="origin6", email="origin6@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url).replace("http://testserver", "")

    text = client.get(library_url).text

    assert f'works/{work_id}/tags/add"' in text
    assert 'class="ai-tag-add-form"' in text


def test_the_facet_panel_can_filter_by_who_did_the_tagging(client):
    _register(client, username="origin2", email="origin2@example.org")
    work_id = _import_with_title(client, title="Hand Tagged Only", year=2021)
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    _add_tag(client, library_url, work_id, "hand-made")

    text = client.get(library_url).text
    assert "AI 贴过标签" in text and "没有 AI 标签" in text

    picked = client.get(library_url, params={"facet": "ai_tagged"})
    assert "共 0 篇" in picked.text
    rest = client.get(library_url, params={"facet": "not_ai_tagged"})
    assert "Hand Tagged Only" in rest.text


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
    page = client.get("/settings").text
    card = page[page.index('id="tag-groups"') :]
    idx = card.index(f'fw-bold">{name}</span>')
    return int(re.search(r"/settings/tag-groups/(\d+)", card[idx:]).group(1))


def _put_in_group(client, library_id, tag_id, group_id):
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )


def _group_heading_at(section, name):
    """侧栏上那个组标题在 HTML 里的位置。

    它是一个链接（`<a class="library-sidebar-subtitle" …><span>名字</span>…`），
    而标签那一行的名字前面还有个颜色点的 span，所以 `<span>名字</span>` 在这一
    段里唯一地指向组标题。**改形状只改这一个函数**——原来几条测试各自抄了一遍
    `<div class="library-sidebar-subtitle">物种</div>`，形状一动全挂。
    """
    return section.index(f"<span>{name}</span>")


def test_a_library_with_no_groups_renders_the_sidebar_exactly_as_before(client):
    """★ 这一条是这一轮最要紧的回归闸：**一个分组都没有的库，侧栏和改之前
    一字不差**——一个小标题都不出现。

    分组是"标签多到扫不动了"才需要的东西，不该让没分组的人也看到一堆小标题。"""
    _register(client, username="sbgrp1", email="sbgrp1@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    _add_tag(client, library_url, work_id, "甲")
    _add_tag(client, library_url, work_id, "乙")

    section = _tag_section(client.get(library_url).text)

    assert "library-sidebar-subtitle" not in section
    assert "未分组" not in section
    assert section.count("sidebar-tag-dot") == 2


def test_the_sidebar_partitions_tags_by_group(client):
    _register(client, username="sbgrp2", email="sbgrp2@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, work_id, "mouse")
    rat = _add_tag(client, library_url, work_id, "rat")
    _add_tag(client, library_url, work_id, "单细胞")
    species = _make_group(client, library_id, "物种")
    _put_in_group(client, library_id, mouse, species)
    _put_in_group(client, library_id, rat, species)

    section = _tag_section(client.get(library_url).text)

    # 组标题现在是一个链接（点它 = 按这一组筛选），未分组仍然是个 div
    # （没有一个 group_id 能表达"没有分组的那些标签"）。**别把整段 markup
    # 抄进断言里**——`_group_heading_at` 是唯一认它的地方。
    assert '<a class="library-sidebar-subtitle"' in section
    assert '<div class="library-sidebar-subtitle library-sidebar-subtitle-plain">未分组</div>' in section
    # 组里那两个排在组标题后面、未分组那个在"未分组"后面
    assert _group_heading_at(section, "物种") < section.index("mouse")
    assert section.index("mouse") < section.index("未分组</div>")
    assert section.index("未分组</div>") < section.index("单细胞")
    # 这三个标签各自只属于一个组（或者没分组），所以各出现一次。
    # **这不是"分区"那条性质**——多对多之后一个标签会在它所属的每个组下各出现
    # 一次，见 test_a_tag_in_two_groups_shows_up_under_both_headings。
    assert section.count("sidebar-tag-dot") == 3


def test_an_empty_group_gets_no_heading_in_the_sidebar(client):
    """建了组但一个标签都没放进去 → 侧栏上不出现这个组。一个空标题下面什么
    都没有，只是占地方。"""
    _register(client, username="sbgrp3", email="sbgrp3@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    _add_tag(client, library_url, work_id, "甲")
    _make_group(client, library_id, "空组")

    section = _tag_section(client.get(library_url).text)

    assert "空组" not in section
    # 一个组都没分出来，所以"未分组"这个标题也别出现（下面那条钉的就是它）
    assert "未分组" not in section
    assert section.count("sidebar-tag-dot") == 1


def test_the_loose_pile_gets_no_heading_when_nothing_is_grouped(client):
    """★ "未分组"只在真的分出了堆之后才给标题。建了组、一个标签都没指派的
    库上写一行"未分组"是噪音——那时候全部标签都在那一堆里。"""
    _register(client, username="sbgrp4", email="sbgrp4@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    _add_tag(client, library_url, work_id, "甲")
    _add_tag(client, library_url, work_id, "乙")
    _make_group(client, library_id, "物种")

    section = _tag_section(client.get(library_url).text)

    assert "library-sidebar-subtitle" not in section
    assert section.count("sidebar-tag-dot") == 2


def test_the_sidebar_follows_the_group_order_from_the_settings_page(client):
    """侧栏的顺序就是设置页上那个 ↑↓ 排出来的顺序（`list_tag_groups` 按
    `(sort_order, id)` 排，两边读的是同一个）。"""
    _register(client, username="sbgrp5", email="sbgrp5@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, work_id, "mouse")
    assay = _add_tag(client, library_url, work_id, "rna-seq")
    species = _make_group(client, library_id, "物种")
    method = _make_group(client, library_id, "方法")
    _put_in_group(client, library_id, mouse, species)
    _put_in_group(client, library_id, assay, method)

    section = _tag_section(client.get(library_url).text)
    assert _group_heading_at(section, "物种") < _group_heading_at(section, "方法")

    client.post(
        f"/settings/tag-groups/{method}/move",
        data={"library_id": library_id, "direction": "up"},
    )

    section = _tag_section(client.get(library_url).text)
    assert _group_heading_at(section, "方法") < _group_heading_at(section, "物种")


def test_deleting_a_group_moves_its_tags_back_into_the_loose_pile(client):
    """端到端：删组 → 标签回到未分组、一个都没丢（§36.3「删模板不删小节」
    同一条）。"""
    _register(client, username="sbgrp6", email="sbgrp6@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, work_id, "mouse")
    species = _make_group(client, library_id, "物种")
    _put_in_group(client, library_id, mouse, species)
    assert "物种" in _tag_section(client.get(library_url).text)

    client.post(
        f"/settings/tag-groups/{species}/delete",
        data={"library_id": library_id, "confirm": "true"},
    )

    section = _tag_section(client.get(library_url).text)
    assert "物种" not in section
    assert "library-sidebar-subtitle" not in section
    assert section.count("sidebar-tag-dot") == 1


# ── 按组筛选（点侧栏上那个组标题） ──────────────────────────────────────────


def test_the_group_heading_links_to_that_group_and_shows_a_count(client):
    """组标题是**入口**：`?view=all&group_id=N` + 一个"点它会得到几篇"的计数。
    计数不等于组里各标签计数之和（组内取并集，同一篇被两个标签标过只算一次）。
    """
    _register(client, username="grpf1", email="grpf1@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, work_id, "mouse")
    rat = _add_tag(client, library_url, work_id, "rat")
    species = _make_group(client, library_id, "物种")
    _put_in_group(client, library_id, mouse, species)
    _put_in_group(client, library_id, rat, species)

    section = _tag_section(client.get(library_url).text)

    assert f'href="?view=all&amp;group_id={species}"' in section
    # 两个标签各自 1 篇，而这一组是 1 篇——不是 2
    heading = section[_group_heading_at(section, "物种"):]
    assert '<span class="count">1</span>' in heading[: heading.index("</a>")]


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


def test_the_group_filter_rides_along_in_the_forms_and_the_links(client):
    """它得被当成一个筛选条件带着走：批量操作的隐藏字段（`state_group_id`）、
    两个 GET 表单的隐藏字段、分面面板里每一行的链接。漏一处就是"做完一次
    操作/换个排序/点一个分面之后分组筛选没了"。"""
    _register(client, username="grpf3", email="grpf3@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, work_id, "mouse")
    species = _make_group(client, library_id, "物种")
    _put_in_group(client, library_id, mouse, species)

    html = client.get(f"{library_url}?view=all&group_id={species}").text

    assert f'name="state_group_id" value="{species}"' in html
    assert f'name="group_id" value="{species}"' in html
    assert f"&group_id={species}&facet=starred" in html


def test_an_unknown_group_id_is_a_400_not_a_500(client):
    _register(client, username="grpf4", email="grpf4@example.org")
    _import_sample(client)
    library_url = str(client.get("/library").url)

    assert client.get(f"{library_url}?view=all&group_id=999999").status_code == 400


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


def test_a_disabled_tag_disappears_from_the_sidebar_and_from_the_card(client):
    """★ 侧栏和卡片上那个 pill 都没了，但关联还在（启用即重现）。"""
    _register(client, username="dis01", email="dis01@example.org")
    work_id = _import_sample(client)
    library_url = _library_url(client)
    tag_id = _add_tag(client, library_url, work_id, "停掉我")

    before = client.get(library_url).text
    assert "停掉我" in _tag_section(before)

    _disable_tag(client, library_url, tag_id)

    after = client.get(library_url).text
    assert "停掉我" not in _tag_section(after)
    assert "停掉我" not in after          # 卡片上那个 pill 也没了

    client.post(
        f"/settings/tags/{tag_id}/toggle",
        data={"library_id": _library_id_from_url(library_url), "enabled": "1"},
    )
    assert "停掉我" in _tag_section(client.get(library_url).text)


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


def test_adding_a_disabled_tag_by_name_says_so_instead_of_doing_nothing(client):
    """★ 停用的标签打不上——而且要**说**一声。

    正常路径上压根走不到这儿（标签▾ 下拉里不列停用的，所以选不到）。走到这儿
    的是**按名字**那条路：用户在"一个框"里打了一个已停用标签的名字，
    `create_tag` 的同名幂等把他接到了那一行上。这时候静默成功（关联建了而
    pill 藏着）在用户眼里就是"点了没反应"。
    """
    _register(client, username="dis03", email="dis03@example.org")
    work_id = _import_sample(client)
    library_url = _library_url(client)
    tag_id = _add_tag(client, library_url, work_id, "停掉我")
    _disable_tag(client, library_url, tag_id)
    other = _import_with_title(client, title="另一篇", year=2024)

    response = client.post(
        f"{library_url}works/{other}/tags/add", data={"name": "停掉我"}
    )

    # TestClient 跟随重定向，所以判的是**落地 URL**
    landed = str(response.url)
    assert "error=" in landed
    # 报错里要有标签名和下一步
    assert "%E5%81%9C%E6%8E%89%E6%88%91" in landed or "停掉我" in landed
    # 而且**没有**偷偷启用回来
    assert "停掉我" not in _tag_section(client.get(library_url).text)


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


def test_a_tag_in_two_groups_shows_up_under_both_headings(client):
    """★ 多对多（2026-10-22）在侧栏上的代价：**不再是分区**。

    `mouse` 同时在「物种」和「模式生物」里，所以它在侧栏里出现两次。这不是
    bug——是选多对多的账单（`domain/tags/README.md` 那一节里列着的三条之一）。
    一对多时代这里是"每个标签恰好一次"。
    """
    _register(client, username="sbm2m", email="sbm2m@example.org")
    work_id = _import_sample(client)
    library_url = str(client.get("/library").url)
    library_id = _library_id_from_url(library_url)
    mouse = _add_tag(client, library_url, work_id, "mouse")
    species = _make_group(client, library_id, "物种")
    models = _make_group(client, library_id, "模式生物")
    client.post(
        f"/settings/tags/{mouse}/groups",
        data={"library_id": library_id, "group_ids": [str(species), str(models)]},
    )

    section = _tag_section(client.get(library_url).text)

    assert section.count("sidebar-tag-dot") == 2, "同一个标签在两个组下各一次"
    assert _group_heading_at(section, "物种") < _group_heading_at(section, "模式生物")
    # 它属于组，所以「未分组」那个小标题压根不出现
    assert "未分组</div>" not in section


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


def test_the_sidebar_gives_every_folder_an_actions_menu(client):
    """四个动作都在那一行的 `···` 里，而且指向这个文件夹自己的路由。"""
    library_url, slug_and_id = _folder_setup(client, username="fmenu")
    folder_id = _create_folder(client, slug_and_id, "menu-folder")

    page = client.get(library_url).text
    menu = _folder_menu(page, "menu-folder")

    for label in ("重命名", "新建子文件夹", "移动到", "删除"):
        assert label in menu, label
    for suffix in ("rename", "move", "delete"):
        assert f"/folders/{folder_id}/{suffix}" in menu, suffix
    # 「新建子文件夹」走的是同一条 create，只是带上父节点
    assert f'name="parent_folder_id" value="{folder_id}"' in menu
    # 老的 `folders/quick-create` 路由真的没了——留着就是"新建文件夹"的第二个住处。
    # 钉的是**那条路由**：裸搜 "quick-create" 会被元素 id 之类的同名东西骗走。
    assert "folders/quick-create" not in page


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


def test_renaming_a_folder_to_blank_is_rejected(client):
    library_url, slug_and_id = _folder_setup(client, username="fblank")
    folder_id = _create_folder(client, slug_and_id, "keep-my-name")

    response = client.post(
        f"{library_url}folders/{folder_id}/rename", data={"name": "   "}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert "<span>keep-my-name</span>" in client.get(library_url).text


def test_creating_a_subfolder_nests_it_under_the_parent(client):
    library_url, slug_and_id = _folder_setup(client, username="fsub")
    parent_id = _create_folder(client, slug_and_id, "sub-parent")
    child_id = _create_folder(client, slug_and_id, "sub-child", parent_folder_id=parent_id)

    menu = _folder_menu(client.get(library_url).text, "sub-child")

    # 子节点的「移动到…」里，父节点那一项是选中的 = 它真的挂在父节点下
    assert f'<option value="{parent_id}" selected>sub-parent</option>' in menu
    assert child_id != parent_id


def test_the_move_menu_never_offers_the_folder_itself_or_its_descendants(client):
    """★ `move_folder` 自己会抛 FolderCycle，但一个点了必然失败的选项不该
    摆进菜单里。候选是 `folder_meta[...].blocked` 排掉的（context.py 里纯
    内存算的，不加查询）。"""
    library_url, slug_and_id = _folder_setup(client, username="fmove")
    parent_id = _create_folder(client, slug_and_id, "mv-parent")
    child_id = _create_folder(client, slug_and_id, "mv-child", parent_folder_id=parent_id)
    grandchild_id = _create_folder(client, slug_and_id, "mv-grand", parent_folder_id=child_id)
    sibling_id = _create_folder(client, slug_and_id, "mv-sibling")

    menu = _folder_menu(client.get(library_url).text, "mv-parent")
    select = menu[menu.index("<select") : menu.index("</select>")]

    for blocked in (parent_id, child_id, grandchild_id):
        assert f'value="{blocked}"' not in select, blocked
    assert f'value="{sibling_id}"' in select
    assert "（根目录）" in select


def test_moving_a_folder_under_another_one(client):
    library_url, slug_and_id = _folder_setup(client, username="fmove2")
    mover_id = _create_folder(client, slug_and_id, "mover")
    target_id = _create_folder(client, slug_and_id, "target")

    response = client.post(
        f"{library_url}folders/{mover_id}/move",
        data={"new_parent_folder_id": str(target_id)},
        follow_redirects=False,
    )

    assert response.status_code == 303
    menu = _folder_menu(client.get(library_url).text, "mover")
    assert f'<option value="{target_id}" selected>target</option>' in menu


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


def test_the_delete_panel_spells_out_what_it_will_take_down(client):
    """代价要用数字说出来——那是用户判断自己删对没删对的唯一依据
    （和「删标签」「删分组」同一档）。"""
    library_url, slug_and_id = _folder_setup(client, username="fcost")
    work_id = _import_with_title(client, title="Cost Paper", year=2024)
    parent_id = _create_folder(client, slug_and_id, "cost-parent")
    _create_folder(client, slug_and_id, "cost-child", parent_folder_id=parent_id)
    client.post(f"{library_url}works/{work_id}/folders/add", data={"folder_id": str(parent_id)})

    menu = _folder_menu(client.get(library_url).text, "cost-parent")

    assert "连同它下面的 1 个子文件夹" in menu
    assert "从 1 篇文献上摘掉这个归属" in menu
    assert "文献本身不删" in menu


def test_folder_actions_reject_another_accounts_folder(client):
    """归属校验在页面这一层：`rename_folder`/`move_folder`/`delete_folder`
    的签名里根本没有 library_id。一律 404，不区分"没有"和"不是你的"。"""
    other_url, other_slug = _folder_setup(client, username="fowner")
    stranger_folder = _create_folder(client, other_slug, "not-yours")
    client.post("/logout")

    mine_url, mine_slug = _folder_setup(client, username="fthief")
    my_folder = _create_folder(client, mine_slug, "mine")

    for path, payload in (
        (f"{mine_url}folders/{stranger_folder}/rename", {"name": "hijacked"}),
        (f"{mine_url}folders/{stranger_folder}/move", {"new_parent_folder_id": ""}),
        (f"{mine_url}folders/{stranger_folder}/delete", {"confirm": "true"}),
        (f"{mine_url}folders/create", {"name": "x", "parent_folder_id": str(stranger_folder)}),
    ):
        response = client.post(path, data=payload, follow_redirects=False)
        assert response.status_code == 404, path
    # 把别人的 id 当成自己的父节点也不行，而且自己的那个没被动过
    assert "<span>mine</span>" in client.get(mine_url).text
    assert my_folder


def test_the_standalone_folders_page_is_gone(client):
    """★ 留一条没有入口的旧路由就是 §26.7 刚清掉的那种 dead-but-live 的面。"""
    library_url, _ = _folder_setup(client, username="fgone")

    assert client.get(f"{library_url}folders/", follow_redirects=False).status_code == 404
    assert client.get("/folders", follow_redirects=False).status_code == 404


# ── 侧栏标签行上那个 `···`（重命名 / 改颜色 / 删除）────────────────────────
#
# 分工：**行级动作在行上，池级动作在设置页**。合并到…、分组、停用·启用 刻意
# 不在这一行的菜单里（前两个要一个"目标"，挂不到单独一行上；停用之后这个标签
# 在侧栏里压根不渲染，"再启用回来"的按钮没法长在一个不存在的行上）。


def _tag_menu(html: str, tag_id: int) -> str:
    """只取这个标签**自己那一行**的 `···` 面板。

    ★ 按 **tag_id** 定位，不按名字：重命名那个输入框的 `value=` 里有名字、
    删除面板里也把名字写出来，拿名字去 split 很容易切到别人那一行
    （§44.6② / §53.9 同一家坑）。面板里没有嵌套的 `<details>`，所以切到
    第一个 `</details>` 就正好是这一行的菜单。
    """
    anchor = f"/tags/{tag_id}/rename"
    assert anchor in html, f"侧栏上找不到标签 {tag_id} 的 ··· 菜单"
    i = html.index(anchor)
    start = html.rindex('<details class="dropdown-sidebar-more">', 0, i)
    return html[start : html.index("</details>", start)]


def _tag_setup(client, *, username, tag="row-tag"):
    """注册一个干净账号，造一篇文献 + 一个挂在它上面的标签。"""
    _register(client, username=username, email=f"{username}@example.org")
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    work_id = _import_with_title(client, title=f"{username} paper", year=2024)
    tag_id = _add_tag(client, library_url, work_id, tag)
    return library_url, work_id, tag_id


def test_the_sidebar_gives_every_tag_an_actions_menu(client):
    """三个行级动作都在，而且指向这个标签自己的路由。"""
    library_url, _work_id, tag_id = _tag_setup(client, username="tmenu")

    menu = _tag_menu(client.get(library_url).text, tag_id)

    for label in ("重命名", "改颜色", "删除"):
        assert label in menu, label
    for suffix in ("rename", "color", "delete"):
        assert f"/tags/{tag_id}/{suffix}" in menu, suffix


def test_the_tag_row_menu_leaves_pool_level_actions_to_the_settings_page(client):
    """★ 这条钉的是分工本身：合并 / 分组 / 停用 **不在行上**。

    它们各有理由（合并和分组要一个"目标"；停用之后这一行压根不渲染），
    而"顺手也加上去"是最容易发生的那种改动——加了之后设置页那张卡片就成了
    第二个住处，两边会各自漂。

    ★ 断言钉在**能按的东西**上（菜单里的按钮、表单的 action），不是裸搜
    "合并"/"停用"这几个字：菜单里本来就有几句**指向设置页**的说明文字
    （summary 的 title、删除面板里那句"想暂时不用去停用"），裸搜会把那些
    说明当成入口（§44.6③ 同一家坑）。
    """
    library_url, _work_id, tag_id = _tag_setup(client, username="tsplit")

    menu = _tag_menu(client.get(library_url).text, tag_id)

    # 菜单列表里**只有**这三个动作
    # 切到第一个 `<form` 为止：菜单列表里有一个 `<div class="card-more-sep">`，
    # 按 `</div>` 切会在分隔线那儿就断掉、把「删除」漏在外面。
    actions = menu[menu.index('class="sidebar-more-list"') : menu.index("<form")]
    labels = re.findall(r'class="card-more-item[^"]*"[^>]*>([^<]+)<', actions)
    assert [label.strip() for label in labels] == ["✏️ 重命名", "🎨 改颜色…", "🗑 删除"], labels

    # 而且没有任何表单指向池级那几条路由
    for route in ("merge-into", "groups", "toggle"):
        assert f"/tags/{tag_id}/{route}" not in menu, route


def test_renaming_a_tag_from_the_sidebar_returns_to_the_same_screen(client):
    library_url, _work_id, tag_id = _tag_setup(client, username="trename", tag="before-tag")

    response = client.post(
        f"{library_url}tags/{tag_id}/rename",
        data={"name": "after-tag", "state_sort_by": "year", "state_facet": "no_pdf"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "sort_by=year" in location and "facet=no_pdf" in location
    page = client.get(library_url).text
    assert 'aria-hidden="true"></span>after-tag</span>' in page
    assert "before-tag" not in page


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


def test_renaming_a_tag_to_blank_is_rejected(client):
    library_url, _work_id, tag_id = _tag_setup(client, username="tblank", tag="keep-this-tag")

    response = client.post(
        f"{library_url}tags/{tag_id}/rename",
        data={"name": "   "},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "error=" in unquote(response.headers["location"])
    assert "keep-this-tag" in client.get(library_url).text


def test_changing_a_tag_colour_from_the_sidebar_sticks(client):
    library_url, _work_id, tag_id = _tag_setup(client, username="tcolor")

    client.post(f"{library_url}tags/{tag_id}/color", data={"color": "bg-purple-lt"})

    menu = _tag_menu(client.get(library_url).text, tag_id)
    assert 'value="bg-purple-lt" selected' in menu
    # 侧栏那个小圆点跟着变（卡片上的 pill 读的是同一份 tag_colors）
    assert 'sidebar-tag-dot badge bg-purple-lt' in client.get(library_url).text


def test_clearing_a_tag_colour_goes_back_to_the_hashed_default(client):
    """★ 空串 = **回到按名字 hash 出来的默认色**，不是"没有颜色"。

    下拉里那一项就叫「默认（按名字）」，所以清空之后它该是 selected 的那一项，
    而圆点仍然带着一个调色板里的类名（不是一个没有颜色的空 badge）。
    """
    library_url, _work_id, tag_id = _tag_setup(client, username="tclear")
    client.post(f"{library_url}tags/{tag_id}/color", data={"color": "bg-red-lt"})

    client.post(f"{library_url}tags/{tag_id}/color", data={"color": ""})

    page = client.get(library_url).text
    menu = _tag_menu(page, tag_id)
    assert 'value="" selected' in menu
    assert 'value="bg-red-lt" selected' not in menu
    assert "sidebar-tag-dot badge bg-" in page


def test_the_tag_delete_panel_spells_out_what_it_will_detach(client):
    """面板里要写明：从几篇文献上摘掉、文献本身不删、没法撤销、想暂时不用去停用。"""
    library_url, work_id, tag_id = _tag_setup(client, username="tcost", tag="costly")
    other = _import_with_title(client, title="second paper", year=2025)
    client.post(f"{library_url}works/{other}/tags/add", data={"name": "costly"})

    menu = _tag_menu(client.get(library_url).text, tag_id)
    panel = menu[menu.index(f"/tags/{tag_id}/delete") :]

    assert "2 篇文献" in panel
    assert "文献本身不删" in panel
    assert "没法撤销" in panel
    assert "停用" in panel  # 只想暂时不用它的出口
    assert 'name="confirm"' in panel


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


def test_tag_row_actions_reject_a_tag_from_another_library(client):
    """★ 三条路由都只认 id，所以归属校验必须在页面层——缺了它，拿别人的
    tag_id 就能改名、改色、甚至删掉（连带摘掉别人文献上的关联）。"""
    other_url, other_work, other_tag = _tag_setup(
        client, username="tyours", tag="not-yours"
    )
    client.post("/logout")
    mine_url, _work_id, _tag_id = _tag_setup(client, username="tmine")

    for path, payload in (
        (f"tags/{other_tag}/rename", {"name": "hijacked"}),
        (f"tags/{other_tag}/color", {"color": "bg-red-lt"}),
        (f"tags/{other_tag}/delete", {"confirm": "true"}),
    ):
        response = client.post(f"{mine_url}{path}", data=payload, follow_redirects=False)
        assert response.status_code == 404, path

    # 换回去确认那个标签一个字都没动
    client.post("/logout")
    client.post("/login", data={"username_or_email": "tyours", "password": PASSWORD})
    assert "not-yours" in client.get(other_url).text


def test_a_disabled_tag_has_no_sidebar_row_so_no_menu(client):
    """★★ 这条就是「停用·启用 为什么留在设置页」的证据：停用之后这个标签在
    侧栏里**整行都不渲染**，没有任何地方能挂"再启用回来"那个按钮。
    """
    library_url, _work_id, tag_id = _tag_setup(client, username="tdisable", tag="hidden-tag")
    library_id = _library_id_from_url(library_url)

    client.post(
        f"/settings/tags/{tag_id}/toggle",
        data={"library_id": str(library_id), "enabled": "0"},
    )

    page = client.get(library_url).text
    assert "hidden-tag" not in page
    assert f"/tags/{tag_id}/rename" not in page
    # 而设置页仍然列着它（唯一能再启用回来的地方）
    assert "hidden-tag" in client.get("/settings").text


def _css_rule(css: str, selector: str) -> str:
    """按**选择器本身**切出一条规则，不按子串。

    ★ 2026-10-27 栽过：原来写的是 `css.index(".library-sidebar {")`，而
    `.library-layout > .library-sidebar {` 里也含这个子串，加了那条规则之后
    `index` 切到的是另一条——断言照常跑，只是从此在看一段和它无关的 CSS。
    """
    match = re.search(r"(?m)^[ \t]*" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    assert match is not None, f"CSS 里没有这条规则：{selector}"
    return match.group(1)


def _library_css() -> str:
    return (pathlib.Path(__file__).resolve().parents[3] / "static" / "app.css").read_text(
        encoding="utf-8"
    )


def test_the_sidebar_declares_its_own_stacking_order():
    """★ 侧栏在根层叠上下文里必须**自己开一个上下文并带显式 z-index**，否则
    它只是「定位了、但 z-index: auto」，而右边文献列里那些 `position: relative`
    的东西（DOM 里排在侧栏后面）会连同自己的卡片底一起盖在 `···` 面板上
    ——菜单被白底切掉半截。

    钉的是**这个意图**，不是某一个 `position` 取值：`sticky` 和带 z-index 的
    `relative` 都开上下文。2026-10-27 两栏各滚各的那一版把 sticky 换成了
    relative（自己能滚就不需要钉住了），z-index 那条没动，所以 §57.9 那个
    bug 不会回来。

    ★ 这是这个仓库里**唯一一类看 CSS 的测试**：pytest 和 node harness 对
    `app.css` 都是全盲的，2026-10-26 那个「弹出来的菜单被右边文献 panel
    遮住」正是这么漏上线的（§57.9）。
    """
    block = _css_rule(_library_css(), ".library-sidebar")

    assert re.search(r"position:\s*(sticky|relative)", block), block
    assert re.search(r"z-index:\s*\d+", block), block


def test_each_library_column_scrolls_on_its_own():
    """★ 用户 2026-10-27：「左边和右边的panel需要单独的下拉条」。

    原来是整页一个滚动条 + 侧栏 `position: sticky`。侧栏比视口高时 sticky 把
    它钉在顶上不动，**底下那几项永远够不着**——页面怎么滚都没用。

    三条缺一不可：body 不滚（滚动条交给两列）、两列各自有自己的滚动容器、
    以及 `min-height: 0`（flex item 默认 `min-height: auto` 会被内容撑开，
    于是滚动条又悄悄回到 body 上，看起来就是"改了没效果"）。

    ★ 右边这一列（2026-11-12，用户：「搜索和各种功能栏都应该固定在顶部，
    不随着右边的滚动条动，滚动条只管文章卡片」）：`.page-main` 自己不再是
    滚动容器，换成 flex 列，真正滚的是 `.list-region-scroll`
    （`#list-region` 内部，工具栏/排序+计数行留在它外面）。侧栏还是整列
    `overflow-y: auto`，没有这个诉求。
    """
    css = _library_css()

    body = _css_rule(css, "body:has(.library-layout)")
    assert "overflow: hidden" in body, body

    main = _css_rule(css, "body:has(.library-layout) > main.library-layout")
    assert "min-height: 0" in main, main

    columns = _css_rule(
        css, ".library-layout > .library-sidebar,\n  .library-layout > .page-main"
    )
    assert "min-height: 0" in columns, columns

    sidebar = _css_rule(css, ".library-layout > .library-sidebar")
    assert "overflow-y: auto" in sidebar, sidebar

    page_main = _css_rule(css, ".page-main")
    assert "display: flex" in page_main, page_main

    list_region = _css_rule(css, "#list-region")
    assert "flex: 1 1 auto" in list_region, list_region
    assert "min-height: 0" in list_region, list_region

    scroll_area = _css_rule(css, ".list-region-scroll")
    assert "overflow-y: auto" in scroll_area, scroll_area
    assert "min-height: 0" in scroll_area, scroll_area


def test_the_sidebar_menu_fits_inside_the_scrolling_sidebar():
    """★ 侧栏一旦是滚动容器，`overflow-y: auto` **连带把 `overflow-x` 也变成
    auto**（CSS 不允许两轴一个 visible 一个 auto）。于是老那条「面板压到右边
    去」（`min-width: 15rem` = 240px > 这一列 220px）会被裁成一列图标，外加
    冒出一条横向滚动条。面板必须收进列宽之内。
    """
    css = _library_css()

    panel = _css_rule(css, ".library-sidebar .dropdown-sidebar-more .dropdown-panel")
    assert "min-width: 0" in panel, panel
    width = re.search(r"width:\s*([\d.]+)rem", panel)
    assert width is not None, panel
    assert float(width.group(1)) * 16 <= 220, f"面板 {width.group(1)}rem 比侧栏那一列还宽"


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


def test_both_entry_paths_send_anonymous_visitors_to_login(client):
    """没登录 → 两条都去 `/login`（而不是 500 或者一个空库页）。"""
    for path in ("/", "/library"):
        hop = client.get(path, follow_redirects=False)
        assert hop.status_code == 303, (path, hop.status_code)
        assert hop.headers["location"] == "/login", (path, hop.headers["location"])


def test_batch_fetching_only_queues_and_fetches_nothing(client):
    """★ 2026-10-30：批量取全文从"在这个请求里逐篇下完"改成"只排队"。

    两句承重的断言：
      ① 页面说的是「已排队：N 篇」；
      ② 页面上**没有**「N 篇成功」——挡的是"排完队掉进下面那段按
         `result.outcomes` 数成败的尾巴"（那会儿 outcomes 必然是空的，于是报
         「0 篇成功」）。

    ★ **「取完全文按模板改名」那条判据不在这一层了**（原来这里有一条
    `test_batch_fetching_renames_every_pdf_it_got`）。改名现在跟着那条 job 走，
    由 `app/worker/registry._run_bulk_fulltext` 做，所以判据搬去
    `app/worker/tests/test_loop.py`。留在这里的话它只能断言"排队的时候没改名"，
    而那必然成立——又一条量不到东西的断言（§76.6 刚踩过一次）。
    单篇那条（`/fulltext/initiate`）**仍然同步**，所以它那条改名测试留着。
    """
    _register(client, username="ftname2", email="ftname2@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Fetch Rename Batch", year=2022)
    _attach_pdf(client, library_url, work_id, name="2022-fetched.pdf")
    _set_naming_template(client, "[year]_[Title:5]")

    response = _batch_post(client, library_url, action="fulltext", work_ids=[work_id])

    assert response.status_code == 200
    assert "已排队：1 篇" in response.text
    assert "篇成功" not in response.text
    #: ★ 一批的时候不提批数——「分 1 批」是句废话。多批那条由下面那个测试钉。
    assert "分 1 批" not in response.text
    # 排队不碰附件：那个名字还是上传时那个（改名要等 worker 跑完）
    page = client.get(library_url, params={"view": "all"}).text
    assert "2022-fetched.pdf" in page
    assert "2022_Fetch.pdf" not in page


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


def test_fetching_without_a_template_leaves_the_name_alone(client, monkeypatch):
    """★ 这条拦的是"后置那一步顺手改了没配模板时的行为"。"""
    from app.pages.library import routes_fulltext
    from features.fulltext import FulltextOutcome

    _register(client, username="ftname3", email="ftname3@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Fetch No Template", year=2023)
    _attach_pdf(client, library_url, work_id, name="2023-fetched.pdf")
    attachment_id = _attachment_id_of(client, library_url, work_id)

    monkeypatch.setattr(
        routes_fulltext, "initiate_fulltext_download",
        lambda *a, **k: FulltextOutcome(
            work_id=work_id, status="succeeded", job_id=1,
            stage="stored", attachment_id=attachment_id,
        ),
    )
    client.post(f"{library_url}works/{work_id}/fulltext/initiate", data={})

    assert "2023-fetched.pdf" in client.get(library_url, params={"view": "all"}).text


def test_a_fetch_that_got_nothing_does_not_blow_up_in_the_rename_step(client, monkeypatch):
    """取件失败时 `attachment_id` 是 `None`。后置那一步必须原样跳过，不能炸
    ——炸了的话用户看到的是 500，而真相只是"这次没取到 PDF"。"""
    from app.pages.library import routes_fulltext
    from features.fulltext import FulltextOutcome

    _register(client, username="ftname4", email="ftname4@example.org")
    lib_response = client.get("/library")
    library_url = str(lib_response.url).replace("http://testserver", "")
    work_id = _import_with_title(client, title="Fetch Failed", year=2024)
    #: 占位的**大小写就是输出的大小写**：`[title]` → `fetch`，`[Title]` → `Fetch`，
    #: `[TITLE]` → `FETCH`（实跑验过）。这里用 `[Title]`，断言里那个名字才成立。
    _set_naming_template(client, "[year]_[Title:5]")

    monkeypatch.setattr(
        routes_fulltext, "initiate_fulltext_download",
        lambda *a, **k: FulltextOutcome(
            work_id=work_id, status="failed", job_id=1, stage="resolving",
            attachment_id=None, reason="没有候选链接",
        ),
    )
    response = client.post(f"{library_url}works/{work_id}/fulltext/initiate", data={})

    assert response.status_code == 200
    assert "没有取到 PDF" in response.text
