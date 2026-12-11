"""OneDrive 作存储目标：不联网先存、设备码授权、令牌续期并保存新的刷新令牌、同步/读取走同一个 `store_for`。"""

import io

import pytest

from adapters.remote.tests.fake_graph import FakeMicrosoft
from app.shell import storage_targets
from caps.remotestore import RemoteAuthError
from caps.secrets import derive_key
from domain.accounts import create_account
from infra.db import bind_account, new_memory_session_factory

KEY = derive_key("onedrive-test-instance-secret", salt="od-salt-1", purpose="connections")
APP_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def db():
    with new_memory_session_factory()() as session:
        yield session


@pytest.fixture(autouse=True)
def _fresh_token_cache():
    storage_targets._access_tokens.clear()


@pytest.fixture()
def ms():
    return FakeMicrosoft(APP_ID)


def _account(db):
    account = create_account(db, username="alice", email="a@example.org", password="correct-horse-battery")
    bind_account(db, account.id)
    return account.id


def _target(db, account_id, **overrides):
    args = dict(name="我的 OneDrive", client_id=APP_ID, folder="ScholarMind/backup", tiers={"settings", "library"},
                include_secrets=False, keep=7, frequency="", hour=3, passphrase="", secret_key=KEY)
    args.update(overrides)
    target, generated = storage_targets.create_onedrive_target(db, account_id, **args)
    db.commit()
    return target, generated


def _connect(db, account_id, target_id, ms):
    storage_targets.onedrive_start(db, account_id, target_id, secret_key=KEY, transport=ms.transport())
    ms.approve()
    assert storage_targets.onedrive_poll(db, account_id, target_id, secret_key=KEY, transport=ms.transport()) == "connected"
    db.commit()


def test_create_saves_without_network_and_is_not_connected_yet(db):
    account_id = _account(db)
    target, generated = _target(db, account_id)
    assert (target.backend, target.connected, target.url) == ("onedrive", False, "OneDrive")
    assert target.attachment_folder == "ScholarMind/backup/files" and generated  # 口令只显示一次
    with pytest.raises(storage_targets.StorageError, match="连接 OneDrive"):
        storage_targets.store_for(db, account_id, target.id, secret_key=KEY)


@pytest.mark.parametrize("bad", ["not-a-guid", "1111111-2222-3333-4444-555555555555", "g" * 8 + "-2222-3333-4444-555555555555"])
def test_application_id_must_look_like_a_guid(db, bad):
    account_id = _account(db)
    with pytest.raises(storage_targets.StorageError, match="36 位"):
        _target(db, account_id, client_id=bad)


def test_folder_with_a_name_onedrive_refuses_is_rejected_up_front(db):
    account_id = _account(db)
    with pytest.raises(storage_targets.StorageError, match="不能含"):
        _target(db, account_id, folder="a:b/backup")


def test_device_code_flow_connects_and_proves_it_can_write(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    shown = storage_targets.onedrive_start(db, account_id, target.id, secret_key=KEY, transport=ms.transport())
    assert shown["user_code"] == "ABCD-1234" and "devicelogin" in shown["verification_uri"]
    assert storage_targets.onedrive_pending(db, account_id, target.id, secret_key=KEY)["user_code"] == "ABCD-1234"
    assert storage_targets.onedrive_poll(db, account_id, target.id, secret_key=KEY, transport=ms.transport()) == "pending"
    ms.approve()
    assert storage_targets.onedrive_poll(db, account_id, target.id, secret_key=KEY, transport=ms.transport()) == "connected"
    db.commit()
    after = storage_targets.get_target(db, account_id, target.id)
    assert after.connected and after.last_ok is True
    assert "ScholarMind/backup" in ms.graph.dirs                       # 试写时建出了文件夹
    assert storage_targets.onedrive_pending(db, account_id, target.id, secret_key=KEY) is None
    assert storage_targets.credentials(db, account_id, target.id, secret_key=KEY)[1]   # 备份口令还在


def test_declined_authorization_is_explained_and_clears_the_code(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    storage_targets.onedrive_start(db, account_id, target.id, secret_key=KEY, transport=ms.transport())
    ms.denied = True
    with pytest.raises(storage_targets.StorageError, match="拒绝"):
        storage_targets.onedrive_poll(db, account_id, target.id, secret_key=KEY, transport=ms.transport())
    assert storage_targets.onedrive_pending(db, account_id, target.id, secret_key=KEY) is None
    assert not storage_targets.get_target(db, account_id, target.id).connected


def test_wrong_application_id_is_reported_not_swallowed(db):
    account_id = _account(db)
    target, _ = _target(db, account_id, client_id="99999999-2222-3333-4444-555555555555")
    with pytest.raises(storage_targets.StorageError, match="应用 ID"):
        storage_targets.onedrive_start(db, account_id, target.id, secret_key=KEY,
                                       transport=FakeMicrosoft(APP_ID).transport())


def test_store_for_works_for_put_get_and_saves_the_rotated_refresh_token(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    _connect(db, account_id, target.id, ms)
    storage_targets._access_tokens.clear()                              # 模拟 access token 过期 / 换了进程
    store = storage_targets.store_for(db, account_id, target.id, secret_key=KEY, transport=ms.transport())
    store.put("x/y.bin", io.BytesIO(b"hello"))
    assert b"".join(store.get("x/y.bin")) == b"hello"
    assert ms.refresh_tokens == {"refresh-2"}                           # 微软换发了新的
    stored = storage_targets._secret_data(db, target.id, secret_key=KEY)
    assert stored["refresh_token"] == "refresh-2" and stored["passphrase"]


def test_two_processes_do_not_break_each_other_after_rotation(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    _connect(db, account_id, target.id, ms)
    for _round in range(3):                                             # 每轮像一个新进程：缓存清空，只信数据库里的
        storage_targets._access_tokens.clear()
        store = storage_targets.store_for(db, account_id, target.id, secret_key=KEY, transport=ms.transport())
        store.check()
    assert ms.refresh_tokens == {"refresh-4"}


def test_revoked_authorization_says_reconnect(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    _connect(db, account_id, target.id, ms)
    storage_targets._access_tokens.clear()
    ms.revoked = True
    with pytest.raises(storage_targets.StorageError, match="重新连接"):
        storage_targets.store_for(db, account_id, target.id, secret_key=KEY, transport=ms.transport()).check()


def test_check_target_records_the_result(db, ms, monkeypatch):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    _connect(db, account_id, target.id, ms)
    real = storage_targets.store_for
    monkeypatch.setattr(storage_targets, "store_for", lambda *a, **k: real(*a, **k, transport=ms.transport()))
    assert storage_targets.check_target(db, account_id, target.id, secret_key=KEY) == (True, "连接正常")


def test_changing_the_application_id_requires_reauthorization(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    _connect(db, account_id, target.id, ms)
    changed = storage_targets.update_onedrive_target(
        db, account_id, target.id, client_id="99999999-2222-3333-4444-555555555555")
    assert changed.connected is False and changed.client_id.startswith("99999999")
    with pytest.raises(storage_targets.StorageError, match="连接 OneDrive"):
        storage_targets.store_for(db, account_id, target.id, secret_key=KEY)


def test_changing_attachment_folder_remembers_the_old_one_like_webdav(db):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    storage_targets.set_attachments(db, account_id, target.id, True)      # 只有存着附件的网盘才有文件要搬
    changed = storage_targets.update_onedrive_target(db, account_id, target.id, attachment_folder="ScholarMind/pdf")
    assert (changed.attachment_folder, changed.attachment_from) == ("ScholarMind/pdf", "ScholarMind/backup/files")


def test_auth_error_type_is_not_leaked_as_a_crash(db, ms):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    _connect(db, account_id, target.id, ms)
    ms.graph.token = "changed-server-side"                              # 令牌被服务器拒绝，续期给的也是新令牌 → 应当恢复
    storage_targets._access_tokens.clear()
    store = storage_targets.store_for(db, account_id, target.id, secret_key=KEY, transport=ms.transport())
    store.check()                                                        # 续期换到新令牌后成功
    assert RemoteAuthError  # noqa: B018  （保证导入被用到；真正的失效路径见上面 revoked 用例）


def test_site_wide_application_id_means_users_do_not_have_to_fill_it(db, ms, monkeypatch):
    from infra.config import settings
    monkeypatch.setattr(settings(), "onedrive_client_id", APP_ID)
    account_id = _account(db)
    target, _ = _target(db, account_id, client_id="")
    assert target.client_id == ""                                       # 没自己填，用站点的
    _connect(db, account_id, target.id, ms)                             # 用站点的 ID 走完设备码流程
    assert storage_targets.get_target(db, account_id, target.id).connected


def test_own_application_id_wins_over_the_site_one(db, monkeypatch):
    from infra.config import settings
    monkeypatch.setattr(settings(), "onedrive_client_id", "99999999-2222-3333-4444-555555555555")
    assert storage_targets.effective_client_id({"client_id": APP_ID}) == APP_ID
    assert storage_targets.effective_client_id({}).startswith("99999999")


def test_without_site_id_the_user_must_supply_one(db):
    account_id = _account(db)
    with pytest.raises(storage_targets.StorageError, match="ONEDRIVE_CLIENT_ID"):
        _target(db, account_id, client_id="")


def test_changing_folder_of_a_drive_that_holds_no_attachments_records_no_old_location(db):
    """回归：还不是默认附件存储时那里没有文件，不能记「旧位置」——否则之后改回去会被当成已搬回原处。"""
    account_id = _account(db)
    target, _ = _target(db, account_id)
    first = storage_targets.update_onedrive_target(db, account_id, target.id, attachment_folder="A/files")
    assert first.attachment_from == ""
    back = storage_targets.update_onedrive_target(db, account_id, target.id, attachment_folder="ScholarMind/backup/files")
    assert back.attachment_from == ""


def test_changing_folder_of_the_default_attachment_drive_remembers_where_files_still_are(db):
    account_id = _account(db)
    target, _ = _target(db, account_id)
    storage_targets.set_attachments(db, account_id, target.id, True)
    old = storage_targets.get_target(db, account_id, target.id).attachment_folder
    moved = storage_targets.update_onedrive_target(db, account_id, target.id, attachment_folder="New/files")
    assert moved.attachment_from == old
    again = storage_targets.update_onedrive_target(db, account_id, target.id, attachment_folder="Newer/files")
    assert again.attachment_from == old                                   # 文件还在最早那个位置
    home = storage_targets.update_onedrive_target(db, account_id, target.id, attachment_folder=old)
    assert home.attachment_from == ""                                     # 改回文件所在的位置：不用搬
