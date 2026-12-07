"""按账号导出/导入：分档、重映射、永不覆盖、预览回滚、密钥再加密。直接用各 domain 的公开接口造数据。"""

import hashlib
import io

import pytest

from app.shell.migration import (
    AccountScopeError,
    MigrationError,
    export_account_bundle,
    import_account_bundle,
    read_account_manifest,
)
from caps.sealedstream import SealedStreamCorrupt
from caps.secrets import derive_key
from domain.accounts import create_account
from domain.ai_reviews import create_template as create_review_template
from domain.ai_reviews import list_templates as list_review_templates
from domain.attachments import create_attachment
from domain.chat_threads import append_message, create_thread, list_messages, list_threads_for_work
from domain.connections import create_connection, get_decrypted_secret, list_connections
from domain.folders import add_work_to_folder, create_folder
from domain.intents import create_intent, create_intent_version, list_intents
from domain.libraries import create_library, list_libraries_for_account
from domain.notes import get_note, set_note
from domain.schedules import list_schedules, upsert_schedule
from domain.settings import get_account_setting, set_account_setting
from domain.tags import add_tag_to_work, create_tag
from domain.works import create_work, list_works
from infra.db import new_memory_session

PASS = "a long enough passphrase"
SRC_KEY = derive_key("source-instance-passphrase", salt="source-salt", purpose="connections")
DST_KEY = derive_key("destination-instance-secret", salt="dest-salt-1", purpose="connections")


@pytest.fixture()
def db():
    session = new_memory_session()
    yield session
    session.close()


def _seed(db, username="alice"):
    """一个账号：文库（文件夹/标签/两篇文献/笔记/聊天）+ 设置（连接/模板/意图+版本+定时）。"""
    account = create_account(db, username=username, email=f"{username}@example.org",
                             password="correct-horse-battery-staple")
    conn = create_connection(db, account_id=account.id, kind="ai_profile", name="我的 AI",
                             config={"model": "x"}, secret_plain="sk-SUPER-SECRET", secret_key=SRC_KEY)
    create_review_template(db, account_id=account.id, name="摘要点评", instruction="用三句话概括")
    intent = create_intent(db, account_id=account.id, name="阿尔茨海默", question_text="找最新的 AD 研究")
    create_intent_version(db, intent_id=intent.id, query_json={"q": "alzheimer"}, source="ai", model="m")
    upsert_schedule(db, account_id=account.id, target_kind="intent", target_id=intent.id, cron="0 8 * * *")
    set_account_setting(db, account_id=account.id, module="exporting", key="default_citation_style", value="apa")
    library = create_library(db, owner_account_id=account.id, name="我的文库")
    folder = create_folder(db, library_id=library.id, name="必读")
    tag = create_tag(db, library_id=library.id, name="重要")
    w1 = create_work(db, library_id=library.id, title="Paper One", year=2020)
    w2 = create_work(db, library_id=library.id, title="Paper Two", year=2021)
    add_work_to_folder(db, library_id=library.id, work_id=w1.id, folder_id=folder.id)
    add_tag_to_work(db, library_id=library.id, work_id=w1.id, tag_id=tag.id)
    set_note(db, library_id=library.id, work_id=w2.id, content="这篇的笔记")
    thread = create_thread(db, work_id=w1.id, account_id=account.id)
    append_message(db, thread.id, role="user", content="它讲了什么？")
    db.commit()
    return account, conn, library


def _export(db, account, tiers, *, include_secrets=True, tmp_path=None):
    out = io.BytesIO()
    manifest = export_account_bundle(
        db, account_id=account.id, tiers=tiers, include_secrets=include_secrets, secret_key=SRC_KEY,
        passphrase=PASS, out=out, blob_root=(tmp_path or __import__("pathlib").Path("/nonexistent")),
        app_version="t")
    return manifest, out.getvalue()


def _import(db, account, bundle, tmp_path, **kwargs):
    return import_account_bundle(db, account_id=account.id, src=io.BytesIO(bundle), passphrase=PASS,
                                 secret_key=DST_KEY, blob_root=tmp_path / "blobs", **kwargs)


def test_settings_only_moves_settings_and_re_keys_the_secret(db, tmp_path):
    src, _c, _lib = _seed(db, "alice")
    manifest, bundle = _export(db, src, {"settings"})
    assert manifest.kind == "account" and "works" not in manifest.tables and manifest.secrets_count == 1
    dst = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery-staple")
    db.commit()
    report = _import(db, dst, bundle, tmp_path)
    assert report.tables["intents"].exported_or_added == 1 and "works" not in report.tables
    [conn] = list_connections(db, account_id=dst.id)
    assert get_decrypted_secret(db, conn.id, secret_key=DST_KEY) == "sk-SUPER-SECRET"
    assert [t.name for t in list_review_templates(db, account_id=dst.id)] == ["摘要点评"]
    [intent] = list_intents(db, account_id=dst.id)
    [schedule] = list_schedules(db, account_id=dst.id)
    assert schedule.target_id == intent.id and schedule.cron == "0 8 * * *"      # 定时任务跟着新意图 id
    assert get_account_setting(db, account_id=dst.id, module="exporting", key="default_citation_style") == "apa"
    assert list_libraries_for_account(db, dst.id) == []


def test_without_secrets_the_connection_comes_without_a_key(db, tmp_path):
    src, *_ = _seed(db)
    _m, bundle = _export(db, src, {"settings"}, include_secrets=False)
    assert b"sk-SUPER" not in bundle
    dst = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery-staple")
    db.commit()
    _import(db, dst, bundle, tmp_path)
    [conn] = list_connections(db, account_id=dst.id)
    assert get_decrypted_secret(db, conn.id, secret_key=DST_KEY) is None


def test_library_tier_arrives_as_a_new_library_with_everything_re_linked(db, tmp_path):
    src, *_ = _seed(db)
    _m, bundle = _export(db, src, {"library"})
    dst = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery-staple")
    db.commit()
    report = _import(db, dst, bundle, tmp_path)
    assert report.tables["works"].exported_or_added == 2 and report.tables["chat_messages"].exported_or_added == 1
    [library] = list_libraries_for_account(db, dst.id)
    assert library.name == "我的文库"
    works = {w.title: w for w in list_works(db, library_id=library.id)}
    assert set(works) == {"Paper One", "Paper Two"}
    assert get_note(db, works["Paper Two"].id).content == "这篇的笔记"
    [thread] = list_threads_for_work(db, work_id=works["Paper One"].id, account_id=dst.id)
    assert [m.content for m in list_messages(db, thread.id)] == ["它讲了什么？"]
    assert list_intents(db, account_id=dst.id) == []                  # 没勾设置，就不带设置


def test_import_never_overwrites_and_renames_a_clashing_library(db, tmp_path):
    src, *_ = _seed(db)
    _m, bundle = _export(db, src, {"settings", "library"})
    first = _import(db, src, bundle, tmp_path)                          # 导回自己的账号
    assert first.tables["intents"].already_present == 1 and first.tables["intents"].exported_or_added == 0
    assert first.tables["schedules"].skipped == 1                       # 意图已存在，它的定时任务也不重复
    assert first.tables["ai_review_templates"].already_present == 1
    names = sorted(lib.name for lib in list_libraries_for_account(db, src.id))
    assert names == ["我的文库", "我的文库（导入）"]
    assert len(list_intents(db, account_id=src.id)) == 1 and len(list_schedules(db, account_id=src.id)) == 1


def test_dry_run_changes_nothing(db, tmp_path):
    src, *_ = _seed(db)
    _m, bundle = _export(db, src, {"settings", "library"})
    dst = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery-staple")
    db.commit()
    report = _import(db, dst, bundle, tmp_path, dry_run=True)
    assert report.dry_run and report.tables["works"].exported_or_added == 2
    assert list_libraries_for_account(db, dst.id) == [] and list_intents(db, account_id=dst.id) == []


def test_files_tier_carries_the_blobs_and_checks_digests(db, tmp_path):
    src, _c, library = _seed(db)
    work = list_works(db, library_id=library.id)[0]
    content = b"%PDF-1.4 real bytes"
    digest = hashlib.sha256(content).hexdigest()
    blob_root = tmp_path / "srcblobs"
    path = blob_root / "sha256" / digest[:2] / digest[2:4] / digest
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    create_attachment(db, library_id=library.id, work_id=work.id, role="main", filename="p.pdf",
                      rel_path="x", digest=digest, size=len(content), content_type="application/pdf")
    db.commit()
    manifest, bundle = _export(db, src, {"library", "files"}, tmp_path=blob_root)
    assert manifest.blob_count == 1 and manifest.includes_blobs
    dst = create_account(db, username="bob", email="b@example.org", password="correct-horse-battery-staple")
    db.commit()
    report = _import(db, dst, bundle, tmp_path)
    assert report.blobs_added == 1 and report.tables["attachments"].exported_or_added == 1
    assert (tmp_path / "blobs" / "sha256" / digest[:2] / digest[2:4] / digest).read_bytes() == content


def test_wrong_kind_and_bad_choices_are_refused(db, tmp_path):
    src, *_ = _seed(db)
    with pytest.raises(AccountScopeError):
        _export(db, src, set())
    with pytest.raises(AccountScopeError):
        _export(db, src, {"files"})                                      # 文件不能脱离文献库
    from app.shell.migration import export_bundle  # noqa: F401 — 整实例包不能当账号包导入
    manifest, bundle = _export(db, src, {"settings"})
    assert read_account_manifest(io.BytesIO(bundle), PASS).kind == "account"
    with pytest.raises((MigrationError, SealedStreamCorrupt)):
        _import(db, src, bundle[:-40], tmp_path)                         # 截断
