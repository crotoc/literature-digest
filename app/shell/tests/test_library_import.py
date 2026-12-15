"""文献库导入：三种附件来源、预览不写库、重跑不重复、断点、取消、账号隔离。"""

import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.shell import library_import as li
from app.shell import storage_targets
from caps.blobstore import BlobStore
from caps.blobstore.testing import MemoryBackend
from caps.remotestore import RemoteUnavailable
from caps.remotestore.testing import MemoryRemoteStore
from domain.accounts import create_account
from domain.attachments import list_attachments_for_work
from domain.folders import list_folder_paths, list_work_ids_in_folder
from domain.libraries import create_library
from domain.tags import list_tags_for_work
from domain.works import list_works
from infra.db import bind_account, bind_library, new_memory_session_factory

pytest.importorskip("features.importing")
uploading = pytest.importorskip("features.uploading")


def pdf(text: str) -> bytes:
    return b"%PDF-1.4\n%" + text.encode() + b"\n%%EOF"


def bib(*entries: tuple[str, str], doi=True) -> str:
    """`(标题, 附件路径)`；路径按 Zotero 的规则转义。"""
    out = []
    for i, (title, path) in enumerate(entries):
        path = path.replace("\\", "\\\\").replace(":", "\\:")
        out.append(f"@article{{k{i},\n title={{{title}}}, author={{Wang, A}}, year={{2020}}, keywords={{Aging}},"
                   + (f" doi={{10.1/{i}}}," if doi else "")
                   + (f" file={{PDF:{path}:application/pdf}}," if path else "") + "\n}")
    return "\n".join(out)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    real = li.default_paths()
    monkeypatch.setattr(li, "default_paths", lambda: type(real)(
        tmp_path / "backups", tmp_path / "blobs", real.secret_key, real.passphrase_key))
    with new_memory_session_factory()() as db:
        account = create_account(db, username="alice", email="a@example.org", password="correct-horse-battery")
        bind_account(db, account.id)
        library = create_library(db, owner_account_id=account.id, name="L").id
        bind_library(db, library)
        db.commit()
        yield Env(db, account.id, library)


class Env:
    def __init__(self, db, account, library):
        self.db, self.account, self.library = db, account, library
        self.blobs = BlobStore(MemoryBackend())

    def prepare(self, source, text="", *, uploads=None, **options):
        draft = li.create_draft(self.account, self.library)
        for slot, data in (uploads or {}).items():
            li.append_chunk(self.account, draft.token, slot, 0, io.BytesIO(data))
        options.setdefault("bibs", [])
        li.configure(self.db, self.account, draft.token, name="x", source=source, text=text, **options)
        li.analyse(self.db, self.account, draft.token)
        return draft

    def run(self, draft, seconds=60.0):
        more = li.run_slice(self.db, self.account, draft.token, blob_store=self.blobs, seconds=seconds)
        return more, li.status(draft, active=False)

    def files(self):
        return {w.title: sorted(a.filename for a in list_attachments_for_work(self.db, w.id))
                for w in list_works(self.db, library_id=self.library)}


def zip_of(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def test_zip_export_preview_writes_nothing_then_import(env):
    data = zip_of({"My Export/My Export.bib": bib(("A", "files/1/What is x?.pdf"), ("B", "files/2/gone.pdf")).encode(),
                   "My Export/files/1/What is x?.pdf": pdf("a")})
    draft = env.prepare(li.ARCHIVE, uploads={"archive": data}, folder="Zotero 导入")
    summary = draft.meta["summary"]
    assert (summary["total"], summary["created"], summary["files"], summary["matched"], summary["lost"]) == (2, 2, 2, 1, 1)
    assert list_works(env.db, library_id=env.library) == []

    li.start(env.account, draft.token)
    more, status = env.run(draft)
    assert not more and status["state"] == li.DONE
    assert env.files() == {"A": ["What is x?.pdf"], "B": []}
    assert status["problems"] == [["B", "files/2/gone.pdf：没找到这个文件"]]
    [(folder, path)] = list_folder_paths(env.db, library_id=env.library)
    assert path == "Zotero 导入" and len(list_work_ids_in_folder(env.db, folder.id)) == 2
    work = list_works(env.db, library_id=env.library)[0]
    assert [t.name for t in list_tags_for_work(env.db, work.id)] == ["Aging"]
    assert not (draft.path / "archive").exists()                      # 导完，原件清掉


@pytest.mark.parametrize("doi", [True, False])
def test_importing_twice_adds_nothing(env, doi):
    data = zip_of({"e.bib": bib(("A", "files/1/a.pdf"), ("B", "files/2/b.pdf"), doi=doi).encode(),
                   "files/1/a.pdf": pdf("a"), "files/2/b.pdf": pdf("b")})
    for expected in ("created", "merged"):
        draft = env.prepare(li.ARCHIVE, uploads={"archive": data})
        assert draft.meta["summary"][expected] == 2
        li.start(env.account, draft.token)
        _, status = env.run(draft)
        assert status["progress"][expected] == 2 and status["progress"]["files_ok"] == 2
    assert env.files() == {"A": ["a.pdf"], "B": ["b.pdf"]}


def test_same_title_by_someone_else_is_flagged_not_merged(env):
    env.run(li.start(env.account, env.prepare(li.NO_FILES, "@article{a, title={Editorial}, year={2020}, author={Wang, A}}").token))
    draft = env.prepare(li.NO_FILES, "@article{a, title={Editorial}, year={2020}, author={Li, B}}")
    assert draft.meta["summary"]["flagged"] == 1
    _, status = env.run(li.start(env.account, draft.token))
    assert status["progress"]["flagged"] == 1 and len(list_works(env.db, library_id=env.library)) == 2


@pytest.fixture()
def dav(monkeypatch):
    store = MemoryRemoteStore()
    store.put("zotero/ABCD2345.zip", io.BytesIO(zip_of({"paper.pdf": pdf("one")})))
    store.put("zotero/ABCD2345.prop", io.BytesIO(b"<x/>"))
    store.put("zotero/WXYZ6789.zip", io.BytesIO(zip_of({"old name.pdf": pdf("two")})))
    monkeypatch.setattr(storage_targets, "open_store", lambda url, username, password: store)
    return store


DAV = {"url": "https://dav.example.org", "username": "u", "password": "s3cret-pw"}


def test_zotero_webdav_matches_by_key_and_leaves_it_untouched(env, dav):
    before = dict(dav.files)
    text = bib(("A", "/Users/me/Zotero/storage/ABCD2345/paper.pdf"), ("B", r"C:\Users\me\Zotero\storage\WXYZ6789\new.pdf"),
               ("C", "/Users/me/Zotero/storage/QQQQ2222/x.pdf"), ("D", "/Users/me/Papers/linked.pdf"))
    draft = env.prepare(li.ZOTERO_DAV, text, webdav=DAV)
    assert draft.meta.get("error") is None
    assert (draft.meta["summary"]["matched"], draft.meta["summary"]["lost"]) == (2, 2)
    assert "s3cret-pw" not in "".join(p.read_text(errors="ignore") for p in draft.path.iterdir())
    _, status = env.run(li.start(env.account, draft.token))
    assert env.files() == {"A": ["paper.pdf"], "B": ["new.pdf"], "C": [], "D": []}
    assert status["progress"]["files_failed"] == 2
    assert dav.files == before


def test_a_dead_drive_pauses_and_resume_finishes(env, dav, monkeypatch):
    for i in range(6):
        dav.put(f"zotero/AAAA222{i + 2}.zip", io.BytesIO(zip_of({"p.pdf": pdf(str(i))})))
    text = bib(*((f"T{i}", f"/z/storage/AAAA222{i + 2}/p.pdf") for i in range(6)))
    draft = env.prepare(li.ZOTERO_DAV, text, webdav=DAV)
    real = dav.get
    monkeypatch.setattr(dav, "get", lambda path: (_ for _ in ()).throw(RemoteUnavailable("超时")))
    _, status = env.run(li.start(env.account, draft.token))
    assert status["state"] == li.PAUSED and "超时" in status["error"] and status["progress"]["done"] == 3
    monkeypatch.setattr(dav, "get", real)
    li.resume(env.account, draft.token)
    _, status = env.run(draft)
    assert status["state"] == li.DONE and status["progress"]["files_ok"] == 6 and status["progress"]["done"] == 6
    assert all(names == ["p.pdf"] for names in env.files().values())


def test_local_folder_asks_only_for_matched_files(env):
    manifest = [{"path": "storage/ABCD2345/a.pdf", "size": len(pdf("a"))}, {"path": "storage/ZZZZ2222/other.pdf", "size": 9},
                {"path": "moved/b.pdf", "size": len(pdf("b"))}]
    text = bib(("A", "/me/Zotero/storage/ABCD2345/a.pdf"), ("B", "/me/Zotero/storage/BBBB2222/b.pdf"))
    draft = env.prepare(li.LOCAL, text, manifest=manifest)
    assert [n["slot"] for n in li.needed_uploads(env.account, draft.token)] == ["file-0"]
    assert draft.meta["summary"]["by_name_list"][0][1:] == ["/me/Zotero/storage/BBBB2222/b.pdf", "moved/b.pdf"]
    assert {n["slot"] for n in li.needed_uploads(env.account, draft.token, accept_names=True)} == {"file-0", "file-2"}
    data = pdf("a")
    assert li.append_chunk(env.account, draft.token, "file-0", 0, io.BytesIO(data[:5])) == 5
    with pytest.raises(li.ChunkOutOfOrder) as caught:
        li.append_chunk(env.account, draft.token, "file-0", 0, io.BytesIO(data))
    assert caught.value.received == 5
    li.append_chunk(env.account, draft.token, "file-0", 5, io.BytesIO(data[5:]))
    env.run(li.start(env.account, draft.token))
    assert env.files() == {"A": ["a.pdf"], "B": []}


def test_interrupted_run_ends_the_same_as_an_unbroken_one(env):
    data = zip_of({"e.bib": bib(*((f"T{i}", f"files/{i}/a.pdf") for i in range(5)), doi=False).encode(),
                   **{f"files/{i}/a.pdf": pdf(str(i)) for i in range(5)}})
    draft = li.start(env.account, env.prepare(li.ARCHIVE, uploads={"archive": data}).token)
    assert env.run(draft, seconds=0)[0] and env.run(draft, seconds=0)[0]             # 一段一篇
    assert li.status(draft, active=True)["progress"]["done"] == 2
    progress = json.loads((draft.path / "progress.json").read_text())
    (draft.path / "progress.json").write_text(json.dumps({**progress, "pos": 1}))   # 提交了，没来得及记进度
    more, status = env.run(draft)
    assert not more and status["state"] == li.DONE and status["progress"]["done"] == 5
    assert env.files() == {f"T{i}": ["a.pdf"] for i in range(5)}


def test_cancel_keeps_what_is_in_and_can_continue(env):
    draft = li.start(env.account, env.prepare(li.NO_FILES, bib(("A", ""), ("B", ""))).token)
    li.request_cancel(env.account, draft.token)
    more, status = env.run(draft)
    assert not more and status["state"] == li.CANCELLED and status["can_resume"]
    li.resume(env.account, draft.token)
    assert env.run(draft)[1]["progress"]["created"] == 2


def test_the_same_chunk_sent_twice_at_once_lands_once(env):
    """代理超时后浏览器会重发，而第一次其实收到了：两份同时到也只能接上一份。"""
    draft = li.create_draft(env.account, env.library)
    data = b"x" * 3_000_000

    def send(_):
        try:
            return li.append_chunk(env.account, draft.token, "archive", 0, io.BytesIO(data))
        except li.ChunkOutOfOrder as exc:
            return exc.received

    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(send, range(8))) == {len(data)}
    assert draft.size_of("archive") == len(data)


def test_other_accounts_and_bad_names_are_refused(env):
    draft = li.create_draft(env.account, env.library)
    with pytest.raises(li.LibraryImportError):
        li.get_draft(env.account + 1, draft.token)
    for token in ("../x", "", "0" * 32):
        with pytest.raises(li.LibraryImportError):
            li.get_draft(env.account, token)
    for slot in ("meta.json", "../x", "file-1/../../x"):
        with pytest.raises(li.LibraryImportError):
            li.append_chunk(env.account, draft.token, slot, 0, io.BytesIO(b"x"))


def test_broken_file_explains_itself(env):
    draft = env.prepare(li.NO_FILES, "@article{a, title={x")
    assert draft.meta["state"] == li.ERROR and "解析失败" in draft.meta["error"]


def test_attachments_follow_the_naming_template(env):
    uploading.add_naming_template(env.db, account_id=env.account, name="A", pattern="[Authors:1] [year] - [Title]")
    data = zip_of({"e.bib": bib(("Great", "files/1/raw.pdf")).encode(), "files/1/raw.pdf": pdf("a")})
    env.run(li.start(env.account, env.prepare(li.ARCHIVE, uploads={"archive": data}).token))
    assert env.files() == {"Great": ["Wang 2020 - Great.pdf"]}
