"""`/drives`：登录门槛、添加网盘（备份口令只显示一次）、备份和附件两个文件夹、附件存到哪一个、搬位置。"""

import io

import pytest

from app.pages.backups.tests.test_page import PASSWORD, _register, isolated_paths  # noqa: F401
from app.shell import backups, storage_targets
from app.shell.deps import db as db_dependency
from app.worker.attachment_job import JOB_KIND_ATTACHMENT_MOVE
from caps.remotestore.testing import MemoryRemoteStore
from domain.jobs import list_jobs
from infra.db import bind_account

ADD = {"name": "nas", "url": "https://dav.example.org", "username": "u", "password": "drive-secret"}


@pytest.fixture()
def drive(monkeypatch):
    store = MemoryRemoteStore()
    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: store)
    return store


def _target(client, target_id=1):
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        return storage_targets.get_target(session, 1, target_id)


def test_needs_login_and_is_a_tab_in_the_settings_menu(client):
    assert client.get("/drives", follow_redirects=False).status_code in (303, 401)
    _register(client, "alice")
    page = client.get("/drives").text
    assert "还没有" not in page and "添加网盘" in page and 'href="/drives"' in page


def test_add_a_drive_with_separate_backup_and_attachment_folders(client, drive):
    _register(client, "alice")
    added = client.post("/drives", data={**ADD, "folder": "scholarMind/backup", "attachment_folder": "scholarMind/files"})
    assert "已连接「nas」" in added.text and "只显示这一次" in added.text and "drive-secret" not in added.text
    assert "scholarMind/backup/" in added.text and "scholarMind/files/" in added.text
    target = _target(client)
    assert (target.folder, target.attachment_folder) == ("scholarMind/backup", "scholarMind/files")
    assert "已经有叫「nas」" in client.post("/drives", data=ADD).text


def test_the_backups_page_keeps_only_backup_settings_and_points_here(client, drive):
    _register(client, "alice")
    assert 'href="/drives"' in client.get("/backups").text
    client.post("/drives", data=ADD)
    page = client.get("/backups").text
    assert "立即备份" in page and "备份设置" in page and "附件存到这个网盘" not in page and "添加网盘" not in page


def test_attachments_go_to_one_drive_at_a_time(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    client.post("/drives", data={**ADD, "name": "second"})
    on = client.post("/drives/1/attachments", data={"on": "1"}).text
    assert "附件存在这里" in on and "网盘上 0 / 0 个" in on and "副本暂时保留" in on
    client.post("/drives/2/attachments", data={"on": "1"})
    assert [t.attachments for t in (_target(client, 1), _target(client, 2))] == [False, True]
    off = client.post("/drives/2/attachments", data={}).text
    assert "已停止往网盘传附件" in off and "附件存在这里" not in off


def test_changing_the_attachment_folder_offers_a_move_that_queues_a_job(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    client.post("/drives/1/attachments", data={"on": "1"})
    assert "没有需要搬的附件" in client.post("/drives/1/move").text
    saved = client.post("/drives/1/update", data={
        "name": "nas", "url": "https://dav.example.org", "username": "u", "folder": "ScholarMind/backup",
        "attachment_folder": "ScholarMind/new-files"})
    assert "搬到新位置" in saved.text and "ScholarMind/files/" in saved.text
    started = client.post("/drives/1/move").text
    assert "已开始把附件" in started
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        assert len(list_jobs(session, account_id=1, kind=JOB_KIND_ATTACHMENT_MOVE)) == 1
    client.post("/drives/1/move")
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        assert len(list_jobs(session, account_id=1, kind=JOB_KIND_ATTACHMENT_MOVE)) == 1      # 不重复排队


def test_other_accounts_cannot_touch_my_drive(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    _register(client, "bob")
    assert "找不到这个存储目标" in client.post("/drives/1/delete").text
    assert "找不到这个存储目标" in client.post("/drives/1/attachments", data={"on": "1"}).text


def test_cache_setting_is_saved_and_validated(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    client.post("/drives/1/attachments", data={"on": "1"})
    page = client.post("/drives/1/evict", data={"on": "1", "cache_mb": "2048"})
    assert "已保存" in page.text
    target = _target(client)
    assert (target.attachment_evict, target.attachment_cache_mb) == (True, 2048)
    assert "整数" in client.post("/drives/1/evict", data={"on": "1", "cache_mb": "abc"}).text
    client.post("/drives/1/evict", data={})
    assert _target(client).attachment_evict is False


def test_migrate_needs_another_drive_and_queues_a_job(client, drive):
    from app.worker.attachment_job import JOB_KIND_ATTACHMENT_MIGRATE
    _register(client, "alice")
    client.post("/drives", data=ADD)
    assert "没有存附件的网盘" in client.post("/drives/1/migrate").text
    client.post("/drives/1/attachments", data={"on": "1"})
    client.post("/drives", data={**ADD, "name": "nas2"})
    assert "已开始把附件从「nas」复制到「nas2」" in client.post("/drives/2/migrate").text
    assert "附件已经在这个网盘上了" in client.post("/drives/1/migrate").text
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        [job] = list_jobs(session, account_id=1, kind=JOB_KIND_ATTACHMENT_MIGRATE)
        assert job.payload == {"dest_id": 2}


def test_check_index_button_queues_a_job(client, drive):
    from app.worker.attachment_job import JOB_KIND_ATTACHMENT_CHECK
    _register(client, "alice")
    client.post("/drives", data=ADD)
    assert "附件没有存在" in client.post("/drives/1/check").text
    client.post("/drives/1/attachments", data={"on": "1"})
    assert "已开始核对" in client.post("/drives/1/check").text
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        [job] = list_jobs(session, account_id=1, kind=JOB_KIND_ATTACHMENT_CHECK)
        assert job.payload == {"accept_changed": False}


# ── OneDrive ──────────────────────────────────────────────────────────────

APP_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def microsoft(monkeypatch):
    from adapters.remote.tests.fake_graph import FakeMicrosoft
    server = FakeMicrosoft(APP_ID)
    monkeypatch.setattr(storage_targets, "transport_override", server.transport())
    storage_targets._access_tokens.clear()
    return server


def _add_onedrive(client, **extra):
    return client.post("/drives", data={"backend": "onedrive", "name": "我的 OneDrive", "client_id": APP_ID,
                                        "folder": "ScholarMind/backup", "attachment_folder": "ScholarMind/files",
                                        **extra})


def test_add_onedrive_saves_without_connecting_and_shows_the_connect_button(client, microsoft):
    _register(client, "alice")
    added = _add_onedrive(client)
    assert "已保存「我的 OneDrive」" in added.text and "只显示这一次" in added.text
    assert "未连接" in added.text and "连接 OneDrive" in added.text and 'id="od-pending-1"' not in added.text
    assert microsoft.log == []                                   # 添加时没联网


def test_connect_flow_shows_the_code_then_polling_finishes_it(client, microsoft):
    _register(client, "alice")
    _add_onedrive(client)
    started = client.post("/drives/1/onedrive/start")
    assert "ABCD-1234" in started.text and "devicelogin" in started.text and 'id="od-pending-1"' in started.text
    assert "dev-code" not in started.text                        # 设备码不给浏览器
    assert client.post("/drives/1/onedrive/poll").json() == {"status": "pending"}
    microsoft.approve()
    assert client.post("/drives/1/onedrive/poll").json() == {"status": "connected"}
    page = client.get("/drives").text
    assert "未连接" not in page and 'id="od-pending-1"' not in page and "连接正常" in page
    assert _target(client).connected is True


def test_poll_reports_a_declined_authorization(client, microsoft):
    _register(client, "alice")
    _add_onedrive(client)
    client.post("/drives/1/onedrive/start")
    microsoft.denied = True
    result = client.post("/drives/1/onedrive/poll").json()
    assert result["status"] == "error" and "拒绝" in result["message"]


def test_poll_needs_login(client):
    assert client.post("/drives/1/onedrive/poll").status_code == 401


def test_bad_application_id_is_refused_on_add(client, microsoft):
    _register(client, "alice")
    assert "36 位" in _add_onedrive(client, client_id="oops").text


def test_onedrive_edit_form_has_no_webdav_fields(client, microsoft):
    _register(client, "alice")
    page = _add_onedrive(client).text
    assert 'name="client_id" value="' + APP_ID in page
    assert page.count('name="username"') == 1                    # 只剩「添加网盘」表单里那个（被 JS 按类型隐藏）


def test_running_migration_shows_progress_and_asks_the_page_to_auto_refresh(client, drive):
    from domain.jobs import create_job, update_counts
    _register(client, "alice")
    client.post("/drives", data={**ADD, "name": "old"})
    client.post("/drives/1/attachments", data={"on": "1"})
    client.post("/drives", data={**ADD, "name": "new"})
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        job = create_job(session, account_id=1, kind="attachment_migrate", payload={"dest_id": 2})
        update_counts(session, job.id, {"total": 7, "done": 7})
        session.commit()
    page = client.get("/drives").text
    assert 'data-busy="1"' in page and "正在把附件迁到新网盘" in page and 'id="migrate-banner"' in page
    assert "已复制 7 /" in page and "progress-bar" in page


def test_idle_page_does_not_auto_refresh(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    assert 'data-busy="0"' in client.get("/drives").text and "migrate-banner" not in client.get("/drives").text.split("<script>")[0]


def test_finishing_the_microsoft_login_goes_to_the_page_not_a_reload_that_resubmits_the_form(client, microsoft):
    """授权页是「点连接」那次 POST 的返回；reload 会再 POST 一次，又要一个新码，提醒就永远消不掉。"""
    _register(client, "alice")
    _add_onedrive(client)
    page = client.post("/drives/1/onedrive/start").text
    assert "location.reload()" not in page and "location.href = '/drives'" in page
    microsoft.approve()
    client.post("/drives/1/onedrive/poll")
    assert 'id="od-pending-1"' not in client.get("/drives").text


# ── 操作结果显示在对应功能区里，不在页面最顶（⑧） ──────────────────────────────

def _slot(page: str, name: str) -> str:
    """槽 `fb-<name>` 里的内容（到下一个槽或卡片结束前）。"""
    start = page.index(f'id="fb-{name}"')
    return page[start:start + 700]


def test_test_result_shows_in_that_drives_own_card_not_at_the_top(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    page = client.post("/drives/1/test").text
    assert "连接正常" in _slot(page, "drive-1") and "alert-info" in _slot(page, "drive-1")
    assert 'class="alert alert-info mb-0">连接正常' not in page      # 页面顶部的老位置没有第二份
    assert page.index('id="fb-drive-1"') > page.index("附件默认存储")   # 在网盘卡片里，卡片在默认存储区下面


def test_attachment_actions_report_inside_the_default_storage_area(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    page = client.post("/drives/1/attachments", data={"on": "1"}).text
    assert page.count("已设为默认附件存储") == 1 and "已设为默认附件存储" in _slot(page, "attachments")
    assert page.index('id="fb-attachments"') < page.index('id="fb-drive-1"')    # 默认存储区在网盘卡片之上


def test_errors_are_shown_in_the_slot_as_danger(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    page = client.post("/drives/attachments/default", data={"target_id": ""}).text
    assert "先选一个网盘" in _slot(page, "attachments") and "alert-danger" in _slot(page, "attachments")
    assert page.count("先选一个网盘") == 1


def test_add_form_reports_next_to_its_own_button(client, drive):
    _register(client, "alice")
    page = client.post("/drives", data={**ADD, "url": "not a url", "name": ""}).text
    assert 'id="fb-add"' in page and page.count("给这个存储目标起个名字") == 1
    assert "给这个存储目标起个名字" in _slot(page, "add")


def test_a_plain_page_load_has_no_leftover_message_anywhere(client, drive):
    _register(client, "alice")
    client.post("/drives", data=ADD)
    client.post("/drives/1/test")
    page = client.get("/drives").text
    assert "ld-feedback" not in page.split("<script>")[0]


# ── OneDrive 跳转登录（授权码 + PKCE） ───────────────────────────────────

SITE = "https://site.example"


@pytest.fixture()
def https_site(monkeypatch):
    """站点配了 https 对外网址，并且浏览器就是从这个地址访问的。"""
    from infra.config import settings
    monkeypatch.setattr(settings(), "public_base_url", SITE)


def _state_of(location):
    from urllib.parse import parse_qs, urlsplit
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


def test_redirect_button_only_appears_on_the_configured_https_address(client, microsoft, https_site):
    _register(client, "alice")
    _add_onedrive(client)
    assert "/oauth/redirect" not in client.get("/drives").text                # 测试客户端的 host 不是 site.example
    page = client.get("/drives", headers={"host": "site.example"}).text
    assert "/drives/1/oauth/redirect" in page and "用验证码连接" in page and "/drives/1/onedrive/start" in page


def test_redirect_login_round_trip_connects_the_drive(client, microsoft, https_site):
    _register(client, "alice")
    _add_onedrive(client)
    go = client.post("/drives/1/oauth/redirect", headers={"host": "site.example"}, follow_redirects=False)
    assert go.status_code == 303 and "login.microsoftonline.com" in go.headers["location"]
    query = _state_of(go.headers["location"])
    assert query["redirect_uri"] == SITE + "/drives/onedrive/callback" and query["code_challenge_method"] == "S256"
    raw = client.get("/drives/onedrive/callback", params={"code": "good-code", "state": query["state"]},
                     follow_redirects=False)
    assert raw.status_code == 303 and raw.headers["location"] == "/drives?connected=1"     # 地址栏里不留授权码
    back = client.get(raw.headers["location"])
    assert "已连接 OneDrive" in back.text and "未连接" not in back.text
    assert _target(client).connected is True
    assert microsoft.last_form["code_verifier"] and microsoft.last_form["redirect_uri"] == SITE + "/drives/onedrive/callback"
    # state 一次性：同一个回调再来一次不行
    again = client.get("/drives/onedrive/callback", params={"code": "good-code", "state": query["state"]})
    assert "没有找到这次授权" in again.text


def test_callback_rejects_a_forged_or_missing_state(client, microsoft, https_site):
    _register(client, "alice")
    _add_onedrive(client)
    client.post("/drives/1/oauth/redirect", headers={"host": "site.example"}, follow_redirects=False)
    assert "没有找到这次授权" in client.get("/drives/onedrive/callback", params={"code": "good-code", "state": "forged"}).text
    assert "没有返回授权信息" in client.get("/drives/onedrive/callback", params={"code": "good-code"}).text
    assert _target(client).connected is False


def test_callback_shows_a_refusal_and_unregistered_address_clearly(client, microsoft, https_site):
    _register(client, "alice")
    _add_onedrive(client)
    denied = client.get("/drives/onedrive/callback", params={"error": "access_denied", "state": "x"})
    assert "拒绝了授权" in denied.text
    microsoft.redirect_uris = {"https://other.example/cb"}
    go = client.post("/drives/1/oauth/redirect", headers={"host": "site.example"}, follow_redirects=False)
    state = _state_of(go.headers["location"])["state"]
    wrong = client.get("/drives/onedrive/callback", params={"code": "good-code", "state": state})
    assert "没有登记这个回调地址" in wrong.text and _target(client).connected is False


def test_redirect_login_is_refused_on_an_address_it_cannot_serve(client, microsoft, https_site):
    _register(client, "alice")
    _add_onedrive(client)
    refused = client.post("/drives/1/oauth/redirect", follow_redirects=False)       # host 不对
    assert refused.status_code == 200 and "不能用跳转登录" in refused.text


def test_callback_needs_login(client, microsoft):
    assert client.get("/drives/onedrive/callback", params={"code": "c", "state": "s"},
                      follow_redirects=False).status_code in (303, 401)


# ── Google Drive（只有跳转登录） ─────────────────────────────────────────

@pytest.fixture()
def google(monkeypatch):
    """假的 Google：登录服务（换令牌/续期）+ Drive，按主机名分流；站点配了 Google 应用和 https 对外网址。"""
    import httpx

    from adapters.remote.tests.fake_gdrive import FakeDrive
    from infra.config import settings

    drive = FakeDrive()
    seen: list[dict] = []

    def handle(request):
        if request.url.host != "oauth2.googleapis.com":
            return drive.handle(request)
        form = dict(pair.split("=", 1) for pair in request.content.decode().split("&"))
        seen.append(form)
        if form["client_secret"] != "g-secret" or form["client_id"] != "g-id":
            return httpx.Response(401, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            if form["code"] != "g-code" or not form["code_verifier"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "tok", "refresh_token": "g-refresh", "expires_in": 3599})
        if form["refresh_token"] != "g-refresh":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3599})

    monkeypatch.setattr(storage_targets, "transport_override", httpx.MockTransport(handle))
    storage_targets._access_tokens.clear()
    monkeypatch.setattr(settings(), "google_client_id", "g-id")
    monkeypatch.setattr(settings(), "google_client_secret", "g-secret")
    monkeypatch.setattr(settings(), "public_base_url", SITE)
    drive.oauth_requests = seen
    return drive


def _add_gdrive(client, **extra):
    return client.post("/drives", data={"backend": "gdrive", "name": "我的谷歌盘", "folder": "ScholarMind/backup",
                                        "attachment_folder": "ScholarMind/files", **extra})


def test_google_drive_is_only_offered_when_the_server_has_a_google_app(client, monkeypatch):
    from infra.config import settings
    _register(client, "alice")
    assert 'value="gdrive"' not in client.get("/drives").text
    monkeypatch.setattr(settings(), "google_client_id", "g-id")
    monkeypatch.setattr(settings(), "google_client_secret", "g-secret")
    assert 'value="gdrive"' in client.get("/drives").text
    monkeypatch.setattr(settings(), "google_client_secret", "")
    assert "还没有配置 Google 应用" in _add_gdrive(client).text


def test_google_drive_round_trip_connects_and_stores_through_the_drive_api(client, google):
    _register(client, "alice")
    added = _add_gdrive(client)
    assert "已保存「我的谷歌盘」" in added.text and "未连接" in added.text and "Google Drive" in added.text
    # 不是从配置的 https 地址打开的：不给连接按钮，只说明原因；也不能直接发起
    assert "/oauth/redirect" not in added.text and "https 网址" in added.text
    page = client.get("/drives", headers={"host": "site.example"}).text
    assert "/drives/1/oauth/redirect" in page and "连接 Google Drive" in page and "用验证码连接" not in page

    go = client.post("/drives/1/oauth/redirect", headers={"host": "site.example"}, follow_redirects=False)
    assert go.status_code == 303 and go.headers["location"].startswith("https://accounts.google.com/")
    query = _state_of(go.headers["location"])
    assert query["scope"] == "https://www.googleapis.com/auth/drive.file" and query["access_type"] == "offline"
    raw = client.get("/drives/onedrive/callback", params={"code": "g-code", "state": query["state"]},
                     follow_redirects=False)
    assert raw.status_code == 303 and raw.headers["location"] == "/drives?connected=1"
    back = client.get(raw.headers["location"])
    assert "已连接 Google Drive" in back.text and "连接正常" in back.text
    target = _target(client)
    assert target.connected and target.backend == "gdrive" and target.label == "Google Drive"
    assert google.files() == {}                                              # 连接时写的探测文件已删掉

    # 之后用刷新令牌续期，经 store_for 真的能存取
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        storage_targets._access_tokens.clear()
        store = storage_targets.store_for(session, 1, 1, secret_key=backups.default_paths().secret_key)
        store.put("ScholarMind/files/a.pdf", io.BytesIO(b"hello"))
        assert b"".join(store.get("ScholarMind/files/a.pdf")) == b"hello"
    assert any(form["grant_type"] == "refresh_token" for form in google.oauth_requests)


def test_google_denial_and_a_forged_state_connect_nothing(client, google):
    _register(client, "alice")
    _add_gdrive(client)
    assert "拒绝了授权" in client.get("/drives/onedrive/callback", params={"error": "access_denied"}).text
    client.post("/drives/1/oauth/redirect", headers={"host": "site.example"}, follow_redirects=False)
    assert "没有找到这次授权" in client.get("/drives/onedrive/callback", params={"code": "g-code", "state": "x"}).text
    assert _target(client).connected is False
