"""`/backups`：登录门槛、创建（口令只显示一次）、查看口令需登录密码、下载、删除、预览→确认导入。"""

import re

import pytest

from app.shell import backups as service
from app.shell.deps import db as db_dependency
from app.worker.backup_job import LOCAL_BACKUP_TRANSITIONS, run_local_backup_job
from caps.secrets import derive_key
from domain.jobs import list_jobs, transition
from infra.db import bind_account

PASSWORD = "correct-horse-battery-staple"


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch):
    paths = service.Paths(
        backups_dir=tmp_path / "backups", blob_root=tmp_path / "blobs",
        secret_key=derive_key("page-test-instance-secret", salt="page-salt-1", purpose="connections"),
        passphrase_key=derive_key("page-test-instance-secret", salt="page-salt-1", purpose="backup-passphrases"))
    monkeypatch.setattr(service, "default_paths", lambda: paths)
    return paths


def _register(client, name):
    client.cookies.clear()
    response = client.post("/register", data={"username": name, "email": f"{name}@example.org",
                                              "password": PASSWORD, "confirm_password": PASSWORD})
    assert response.status_code in (200, 302, 303), response.text


def _run_local_jobs(client, account_id=1):
    """页面只排队；这里替 worker 跑掉。"""
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, account_id)
        for job in list_jobs(session, account_id=account_id, kind="local_backup", status="queued"):
            transition(session, job.id, "running", allowed=LOCAL_BACKUP_TRANSITIONS)
            run_local_backup_job(session, job)
            transition(session, job.id, "succeeded", allowed=LOCAL_BACKUP_TRANSITIONS)
            session.commit()


def _create(client, data):
    response = client.post("/backups/create", data=data)
    _run_local_jobs(client)
    return response


def _passphrase_from(html: str) -> str:
    return re.search(r'id="bk-pass" readonly value="([^"]+)"', html).group(1)


def test_create_shows_the_passphrase_once_and_lists_the_record(client):
    _register(client, "alice")
    created = _create(client, {"tier_settings": "1", "tier_library": "1"})
    passphrase = _passphrase_from(created.text)
    assert len(passphrase) == 29 and "另存一份" in created.text
    again = client.get("/backups")
    assert passphrase not in again.text and "输登录密码查看" in again.text and "文献库 + 设置" in again.text


def test_nothing_selected_and_files_without_library_are_explained(client):
    _register(client, "alice")
    assert "至少要选一项" in client.post("/backups/create", data={}).text
    assert "要同时备份文献库数据" in client.post("/backups/create", data={"tier_files": "1"}).text


def test_reveal_needs_the_login_password(client):
    _register(client, "alice")
    passphrase = _passphrase_from(_create(client, {"tier_settings": "1"}).text)
    wrong = client.post("/backups/1/reveal", data={"password": "not-my-password"})
    assert passphrase not in wrong.text and "登录密码不对" in wrong.text
    right = client.post("/backups/1/reveal", data={"password": PASSWORD})
    assert passphrase in right.text
    assert "上次查看" in client.get("/backups").text


def test_user_chosen_passphrase_is_not_stored(client):
    _register(client, "alice")
    created = _create(client, {"tier_settings": "1", "passphrase_mode": "own",
                               "own_passphrase": "my own long passphrase"})
    assert 'id="bk-pass"' not in created.text and "你自己保管" in client.get("/backups").text
    assert "至少 12" in client.post("/backups/create", data={"tier_settings": "1", "passphrase_mode": "own",
                                                           "own_passphrase": "short"}).text


def test_download_returns_the_encrypted_file_and_is_private(client):
    _register(client, "alice")
    _create(client, {"tier_settings": "1"})
    got = client.get("/backups/1/download")
    assert got.status_code == 200 and got.content.startswith(b"SMSEAL1\n")
    assert "scholarmind-alice-" in got.headers["content-disposition"]
    _register(client, "bob")
    assert client.get("/backups/1/download", follow_redirects=False).headers["location"] == "/backups"


def test_delete_removes_the_record_and_the_file(client, isolated_paths):
    _register(client, "alice")
    _create(client, {"tier_settings": "1"})
    assert list((isolated_paths.backups_dir / "1").glob("*.smb"))
    client.post("/backups/1/delete")
    assert not list((isolated_paths.backups_dir / "1").glob("*.smb"))
    assert "还没有备份" in client.get("/backups").text


def test_preview_then_confirm_import_between_accounts(client):
    _register(client, "alice")
    passphrase = _passphrase_from(_create(client, {"tier_settings": "1", "tier_library": "1"}).text)
    data = client.get("/backups/1/download").content
    _register(client, "bob")
    preview = client.post("/backups/import/preview", files={"file": ("b.smb", data)}, data={"passphrase": passphrase})
    assert "预览" in preview.text
    token = re.search(r'name="token" value="([0-9a-f]{32})"', preview.text).group(1)
    chosen = {"token": token, "parts": ["library", "preferences"]}
    wrong = client.post("/backups/import/confirm", data={**chosen, "passphrase": "wrong passphrase here"})
    assert "口令不对" in wrong.text
    nothing = client.post("/backups/import/confirm", data={"token": token, "passphrase": passphrase})
    assert "至少勾选一项" in nothing.text
    done = client.post("/backups/import/confirm", data={**chosen, "passphrase": passphrase})
    assert "导入完成" in done.text


def test_import_refuses_garbage_and_wrong_passphrase(client):
    _register(client, "alice")
    bad = client.post("/backups/import/preview", files={"file": ("x.smb", b"not a bundle")},
                      data={"passphrase": "whatever passphrase"})
    assert "不是 ScholarMind 加密文件" in bad.text


def test_chunked_upload_reassembles_the_file_and_previews_it(client):
    _register(client, "chunker")
    created = _create(client, {"tier_settings": "1", "tier_library": "1"})
    passphrase = _passphrase_from(created.text)
    record_id = re.search(r"/backups/(\d+)/download", client.get("/backups").text).group(1)
    data = client.get(f"/backups/{record_id}/download").content
    middle = len(data) // 2

    first = client.post("/backups/import/chunk", data={"offset": "0"}, files={"chunk": data[:middle]}).json()
    wrong = client.post("/backups/import/chunk", data={"token": first["token"], "offset": "0"},
                        files={"chunk": data[:middle]})
    assert wrong.status_code == 409 and wrong.json()["received"] == middle          # 重发的块不会写两遍
    rest = client.post("/backups/import/chunk", data={"token": first["token"], "offset": str(middle)},
                       files={"chunk": data[middle:]}).json()
    assert rest["received"] == len(data)
    preview = client.post("/backups/import/preview", data={"token": first["token"], "passphrase": passphrase})
    assert "还没有写入任何东西" in preview.text

    client.cookies.clear()
    assert client.post("/backups/import/chunk", data={"offset": "0"}, files={"chunk": b"x"}).status_code == 401


def test_wrong_passphrase_can_be_retried_without_uploading_again(client):
    _register(client, "retry")
    created = _create(client, {"tier_settings": "1"})
    passphrase = _passphrase_from(created.text)
    record_id = re.search(r"/backups/(\d+)/download", client.get("/backups").text).group(1)
    data = client.get(f"/backups/{record_id}/download").content

    failed = client.post("/backups/import/preview", data={"passphrase": "wrong-passphrase-1"},
                         files={"file": ("a.smb", data)})
    token = re.search(r'name="token" value="([0-9a-f]{32})"', failed.text).group(1)
    assert "不用重传" in failed.text
    again = client.post("/backups/import/preview", data={"token": token, "passphrase": f"  {passphrase} "})
    assert "还没有写入任何东西" in again.text


def test_uploads_waiting_for_import_are_listed_and_only_their_owner_can_delete_them(client):
    _register(client, "owner")
    first = client.post("/backups/import/chunk", data={"offset": "0", "name": "big-one.smb"},
                        files={"chunk": b"x" * 10}).json()
    assert "big-one.smb" in client.get("/backups").text

    _register(client, "other")
    assert "big-one.smb" not in client.get("/backups").text
    client.post("/backups/import/discard", data={"token": first["token"]})
    client.cookies.clear()
    client.post("/login", data={"username_or_email": "owner", "password": PASSWORD})
    assert "big-one.smb" in client.get("/backups").text

    client.post("/backups/import/discard", data={"token": first["token"]})
    assert "big-one.smb" not in client.get("/backups").text


def test_backups_is_a_tab_of_the_settings_page_not_a_nav_item(client):
    _register(client, "tabber")
    page = client.get("/backups").text
    assert 'class="settings-menu-item active"\n           href="/backups"' in page and 'id="bk-root"' in page
    assert 'class="nav-link" href="/backups"' not in page and 'class="nav-link active" href="/settings"' in page
    assert client.get("/settings?tab=backups", follow_redirects=False).headers["location"] == "/backups"


def test_imports_are_kept_in_history_and_can_be_imported_again_under_a_chosen_name(client):
    _register(client, "keeper")
    _create(client, {"tier_settings": "1", "tier_library": "1"})
    record_id = re.search(r"/backups/(\d+)/download", client.get("/backups").text).group(1)

    preview = client.post(f"/backups/{record_id}/import/preview")          # 系统存着口令，不用输
    assert "另建一个" in preview.text and "（备份 " in preview.text
    library_id = re.search(r'name="library_ids" value="(\d+)"', preview.text).group(1)
    done = client.post("/backups/import/confirm", data={
        "record_id": record_id, "parts": ["library"], "library_ids": [library_id], "library_names": ["第二份"]})
    assert "导入完成" in done.text and "导入过 1 次" in done.text and "文库「第二份」" in done.text

    data = client.get(f"/backups/{record_id}/download").content
    mine = client.post("/backups/import/chunk", data={"offset": "0", "name": "from-elsewhere.smb"},
                       files={"chunk": data}).json()
    passphrase = re.search(r'user-select-all">([^<]+)<',
                           client.post(f"/backups/{record_id}/reveal", data={"password": PASSWORD}).text).group(1)
    client.post("/backups/import/confirm", data={"token": mine["token"], "passphrase": passphrase,
                                                 "parts": ["library"]})
    page = client.get("/backups").text
    assert "from-elsewhere.smb" in page and "导入的文件" in page
    assert "已上传、还没导入的文件" not in page



def test_add_a_drive_back_up_through_the_worker_and_download(client, monkeypatch):
    from app.shell import storage_targets
    from app.worker.backup_job import run_remote_backup_job
    from caps.remotestore.testing import MemoryRemoteStore
    from domain.backups import list_records

    drive = MemoryRemoteStore()
    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: drive)
    _register(client, "alice")
    added = client.post("/drives", data={
        "name": "nas", "url": "https://dav.example.org", "username": "u", "password": "drive-secret",
        "folder": "ScholarMind/backup"})
    assert "已连接「nas」" in added.text and "只显示这一次" in added.text and "drive-secret" not in added.text
    client.post("/backups/targets/1/update", data={
        "tiers": ["settings", "library"], "keep": "3", "frequency": "daily", "hour": "8"})
    queued = client.post("/backups/targets/1/run")
    assert "已排队" in queued.text

    # 页面只排队；这里直接跑那条任务
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        [job] = [j for j in list_jobs(session, account_id=1) if j.kind == "remote_backup"]
        assert "passphrase" not in job.payload
        run_remote_backup_job(session, job)

    page = client.get("/backups").text
    assert "网盘：nas" in page and "备份成功" in page and len(drive.files) == 1
    download = client.get("/backups/1/download")
    assert download.content == next(iter(drive.files.values()))[0]
    assert "连接正常" in client.post("/drives/1/test").text

    # 现有的「创建备份」表单选网盘：只导这次勾的内容，不改网盘自己的设置
    queued = client.post("/backups/create", data={"tier_settings": "1", "destination": "1"})
    assert "已排队备份到「nas」" in queued.text
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        job = max((j for j in list_jobs(session, account_id=1) if j.kind == "remote_backup"), key=lambda j: j.id)
        assert job.payload == {"target_id": 1, "tiers": ["settings"], "include_secrets": False}
        run_remote_backup_job(session, job)
        assert list_records(session, account_id=1)[0].tiers == ["settings"]
        assert storage_targets.get_target(session, 1, 1).tiers == ["library", "settings"]
    assert len(drive.files) == 2
    assert "网盘上的文件没有动" in client.post("/drives/1/delete").text and len(drive.files) == 2


def test_backup_runs_in_the_background_and_the_job_forgets_the_passphrase(client):
    _register(client, "alice")
    client.post("/backups/create", data={"tier_settings": "1", "passphrase_mode": "own",
                                         "own_passphrase": "my own long passphrase"})
    waiting = client.get("/backups/records").text
    assert "排队中" in waiting and 'data-active="1"' in waiting
    assert "正在进行" in client.post("/backups/create", data={"tier_settings": "1"}).text
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        [job] = list_jobs(session, account_id=1, kind="local_backup")
        assert "my own long passphrase" not in str(job.payload)
    _run_local_jobs(client)
    done = client.get("/backups/records").text
    assert "备份完成" in done and 'data-active=""' in done
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        [job] = list_jobs(session, account_id=1, kind="local_backup")
        assert "sealed_passphrase" not in job.payload
    client.cookies.clear()
    assert client.get("/backups/records").status_code == 401


# ── ⑧：操作结果放在各自的功能区里，不再是 5 秒就消失的浮动提示 ──────────────────────

def _slot(page: str, name: str) -> str:
    start = page.index(f'id="fb-{name}"')
    return page[start:start + 600]


def test_create_errors_and_success_show_inside_the_create_card(client):
    _register(client, "alice")
    bad = client.post("/backups/create", data={}).text
    assert "至少要选一项" in _slot(bad, "bk-create") and "alert-danger" in _slot(bad, "bk-create")
    assert bad.count("至少要选一项") == 1                            # 页面顶部没有第二份
    ok = _create(client, {"tier_settings": "1"}).text
    assert "已开始在后台备份" in _slot(ok, "bk-create") and "alert-info" in _slot(ok, "bk-create")


def test_wrong_login_password_when_revealing_shows_in_the_records_card(client):
    _register(client, "alice")
    _create(client, {"tier_settings": "1"})
    wrong = client.post("/backups/1/reveal", data={"password": "not-my-password"}).text
    assert "登录密码不对" in _slot(wrong, "bk-records") and wrong.count("登录密码不对") == 1


def test_no_floating_toast_is_left_in_the_page(client):
    _register(client, "alice")
    page = client.get("/backups").text
    assert "bk-toast" not in page and "bk-flash" not in page


def test_backup_targets_follow_the_ticked_drives_and_one_shared_setting(client, monkeypatch):
    from app.shell import storage_targets
    from caps.remotestore.testing import MemoryRemoteStore

    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: MemoryRemoteStore())
    _register(client, "alice")
    for name in ("nas", "box"):
        client.post("/drives", data={"name": name, "url": "https://dav.example.org", "username": "u",
                                     "password": "p", "folder": f"{name}/backup"})
    page = client.get("/backups").text
    assert "网盘备份设置（统一一份）" in page and "立即备份到默认网盘「nas」" in page

    saved = client.post("/backups/settings", data={
        "tiers": ["settings"], "keep": "4", "frequency": "daily", "hour": "6", "default_target_id": "2"})
    assert "统一的备份设置已保存" in saved.text and 'id="fb-bk-settings"' in saved.text
    assert "立即备份到默认网盘「box」" in saved.text and saved.text.count("每天 06:00 UTC") == 2

    off = client.post("/backups/targets/2/enable", data={})                 # 没勾 = 关
    assert "不再备份到这里" in off.text and "立即备份到默认网盘「nas」" in off.text
    assert "没有勾选" in client.post("/backups/targets/2/run").text

    # 单独设置，再改回统一
    client.post("/backups/targets/1/update", data={"own": "1", "tiers": ["library"], "keep": "9",
                                                   "frequency": "weekly", "hour": "2"})
    assert "单独设置" in client.get("/backups").text
    client.post("/backups/targets/1/update", data={"passphrase": ""})
    assert "· 单独设置" not in client.get("/backups").text

    # 文献文件 + 附件就存在这个网盘：提示会多占一份
    client.post("/backups/settings", data={"tiers": ["library", "files"], "keep": "4", "default_target_id": "1"})
    for session in client.app.dependency_overrides[db_dependency]():
        bind_account(session, 1)
        storage_targets.set_attachments(session, 1, 1, True)
        session.commit()
    assert "同样的文件会在网盘上多存一份" in client.get("/backups").text
