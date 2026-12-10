"""`/drives`：登录门槛、添加网盘（备份口令只显示一次）、备份和附件两个文件夹、附件存到哪一个、搬位置。"""

import pytest

from app.pages.backups.tests.test_page import PASSWORD, _register, isolated_paths  # noqa: F401
from app.shell import storage_targets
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
