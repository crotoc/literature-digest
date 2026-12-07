"""扩展回传那条取件路。

★ 2026-10-27 之前 `app/api` **一条测试都没有**。开这个文件是因为"取件落盘
之后按模板改名"有三个入口，另外两个（单篇、批量）在 `app/pages/library` 的
测试里钉着，而这一条漏掉的话症状是"用扩展取回来的 PDF 不按模板命名"——
没有任何一步会报错。变异实测过：不写这个文件，拆掉那行接线没有任何测试会红。
"""

import re

from features.fulltext.service import PROXY_PROBE_HOST_PATTERN
from infra.db import bind_test_tenant

PASSWORD = "correct-horse-battery-staple"
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email,
              "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _api_token(client):
    """发一个令牌。明文只在这一次响应里出现（服务端只存哈希）。"""
    response = client.post("/settings/extension/tokens/create", data={"name": "测试"})
    assert response.status_code == 200, response.text
    match = re.search(r'<code class="user-select-all[^"]*"[^>]*>([^<]+)</code>', response.text)
    assert match is not None, "页面上没有明文令牌"
    return match.group(1).strip()


def _import_one(client, *, title, year):
    library_url = str(client.get("/library").url).replace("http://testserver", "")
    raw = f"TY  - JOUR\nTI  - {title}\nPY  - {year}///\nER  -\n"
    response = client.post(f"{library_url}import", data={"format": "ris", "raw_text": raw})
    work_id = int(re.search(r"work_id=(\d+)", response.text).group(1))
    return library_url, work_id


def _attach_pdf(client, library_url, work_id, name):
    response = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": (name, PDF_BYTES, "application/pdf")},
    )
    assert response.status_code == 200, response.text
    page = client.get(library_url, params={"view": "all"}).text
    return int(re.search(r"attachments/(\d+)/download", page).group(1))


def test_a_pdf_sent_back_by_the_extension_is_renamed_to_the_template(client, monkeypatch):
    """★ 三个取件入口要同一个行为。这一条漏掉的话，网页上点「在线查找 PDF」
    取回来的按模板命名，而扩展带登录态取回来的不按——同一个设置两种结果。

    打桩 `record_upload` 是因为真跑它需要一条「停在等扩展」的 job，而那要先
    有一次真实的下载尝试（路由没有可注入的 transport）。打桩打的正是接线
    开始的那一刻：取件返回了一个 attachment_id。
    """
    from app.api.extension import fulltext as fulltext_api

    _register(client, username="extapi1", email="extapi1@example.org")
    library_url, work_id = _import_one(client, title="Ext Rename Me", year=2021)
    attachment_id = _attach_pdf(client, library_url, work_id, "2021-from-extension.pdf")
    assert client.post(
        "/settings/naming-templates", data={"name": "t", "pattern": "[year]_[Title:3]"}
    ).status_code == 200
    token = _api_token(client)

    def uploaded(session, *a, **k):
        bind_test_tenant(session)          # 真的 record_upload 会按 trace 绑定文库，桩要做同样的事
        return attachment_id

    monkeypatch.setattr(fulltext_api, "record_upload", uploaded)
    response = client.post(
        "/api/extension/fulltext/upload",
        params={"job_id": 1},
        files={"file": ("whatever.pdf", PDF_BYTES, "application/pdf")},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "success"}
    page = client.get(library_url, params={"view": "all"}).text
    assert "2021_Ext.pdf" in page
    assert "2021-from-extension.pdf" not in page


def test_an_upload_that_stored_nothing_does_not_blow_up(client, monkeypatch):
    """`record_upload` 返回 `None`（校验没过 / 找不到 trace）时后置那一步要
    原样跳过。炸了的话扩展收到的是 500，而真相只是"这次没存下来"。"""
    from app.api.extension import fulltext as fulltext_api

    _register(client, username="extapi2", email="extapi2@example.org")
    token = _api_token(client)

    monkeypatch.setattr(fulltext_api, "record_upload", lambda *a, **k: None)
    response = client.post(
        "/api/extension/fulltext/upload",
        params={"job_id": 1},
        files={"file": ("whatever.pdf", PDF_BYTES, "application/pdf")},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "success"}


def test_a_crash_while_renaming_does_not_get_misreported_as_upload_failed(client, monkeypatch):
    """`record_upload` 已经成功落盘 + commit 之后，改名这一步（后置、单独的
    函数调用）再出的异常不该被说成"upload failed"——字节明明已经存下来了。

    原来这里是一个 `except Exception` 把 `record_upload` 和
    `rename_attachment_to_template` 两次调用一起包住，任何异常都回扩展一句
    `{"status": "failed", ...}`，和"upload 真的没成功"长得一模一样，扩展没
    办法区分"这次上传本身就没通过"和"已经存下来了，只是后面改名这一步服务端
    自己炸了"。收紧之后，改名步骤的异常应该原样穿到全局异常处理（500），不再
    被这里吞成一个假的"failed"。
    """
    from app.api.extension import fulltext as fulltext_api

    _register(client, username="extapi3", email="extapi3@example.org")
    token = _api_token(client)

    monkeypatch.setattr(fulltext_api, "record_upload", lambda *a, **k: 1)

    def _boom(*a, **k):
        raise RuntimeError("改名这一步自己炸了")

    monkeypatch.setattr(fulltext_api, "rename_attachment_to_template", _boom)

    response = client.post(
        "/api/extension/fulltext/upload",
        params={"job_id": 1},
        files={"file": ("whatever.pdf", PDF_BYTES, "application/pdf")},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 500
    assert response.json() != {"status": "failed", "reason": "改名这一步自己炸了"}


def test_the_upload_endpoint_still_refuses_an_unauthenticated_caller(client):
    """★ 加测试的同时把这条也钉上：令牌鉴权是这个端点唯一的门。"""
    response = client.post(
        "/api/extension/fulltext/upload",
        params={"job_id": 1},
        files={"file": ("whatever.pdf", PDF_BYTES, "application/pdf")},
    )

    assert response.status_code == 401


def test_next_command_surfaces_watch_pattern_to_the_wire(client):
    """★ `CommandResponse` 是白名单模型（和 `ObservationPayload` 同一条教训）：
    `features/fulltext/service.py` 一直在给「去登录」的 `open_visible` 命令算
    `watch_pattern`，但这个模型没声明这个字段的话，`next_command` 拼
    `CommandResponse(...)` 时就会把它悄悄漏掉——2026-11-09 实测过这个坑：
    标签页事件驱动的快路径（`extension/background.js` 的 `TAB_WATCHES`）
    因为这里漏了字段，从来没被真正订阅过，`chrome.tabs.onUpdated` 永远等不到
    匹配，一直在悄悄退化成"等 5 分钟耐心钟判超时"，而且**不报错**——界面上
    什么异常都看不出来，只有真跑一遍「去登录」卡住 5 分钟才会暴露。这条测试
    钉住"服务端算出来的 `watch_pattern` 真的到了扩展手上"这一步，不只测
    `features/fulltext/service.py` 自己（那边已经有
    `test_proxy_login_opens_a_real_tab_that_the_job_lifecycle_owns` 钉住了），
    因为上次正是"service 层对、API 层漏"这种两层之间对不齐的坑。
    """
    _register(client, username="extapi2", email="extapi2@example.org")
    token = _api_token(client)

    assert client.post(
        "/settings/proxies", data={"name": "测试代理", "template": "https://proxy.example.edu/login?url=$@"}
    ).status_code == 200

    headers = {"Authorization": f"Bearer {token}"}
    assert client.post("/settings/proxies/login").status_code == 200

    pending = client.get("/api/extension/fulltext/pending", headers=headers).json()
    assert len(pending) == 1
    job_id = pending[0]["job_id"]

    command = client.get(
        "/api/extension/fulltext/next", params={"job_id": job_id}, headers=headers
    ).json()
    assert command["op"] == "open_visible"
    assert command["watch_pattern"] == PROXY_PROBE_HOST_PATTERN


def test_start_triggers_the_same_download_path_as_the_card_button(client):
    """面板「下载全文」= `initiate_fulltext_download`，和卡片上「在线查找 PDF」
    同一条调用。这里用一篇没有 DOI/PMID 的文献，确定性地落到"没有标识符"
    那条失败分支，不用打桩网络请求就能钉住"扩展这条入口接得对"。"""
    _register(client, username="extapi3", email="extapi3@example.org")
    token = _api_token(client)
    library_url, work_id = _import_one(client, title="No Identifier Here", year=2023)

    response = client.post(
        "/api/extension/fulltext/start",
        params={"work_id": work_id},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert "DOI/PMID" in body["reason"]


def test_start_rejects_work_from_another_account(client):
    _register(client, username="extapi4", email="extapi4@example.org")
    _library_url, other_work_id = _import_one(client, title="Not Yours", year=2023)
    client.post("/logout")

    _register(client, username="extapi5", email="extapi5@example.org")
    token = _api_token(client)

    response = client.post(
        "/api/extension/fulltext/start",
        params={"work_id": other_work_id},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 404
