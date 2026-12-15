"""＋Add 导入弹框的接口，从上传一路走到文献卡片和导航栏提醒。引擎本身的规则在
`app/shell/tests/test_library_import.py`。"""

import io
import re
import zipfile

import pytest

from app.shell.deps import blob_store as blob_store_dependency
from app.shell.testing import tenant_session
from app.worker import library_export_job as export_jobs
from app.worker import library_import_job as jobs
from domain.jobs import list_active_jobs, transition

PASSWORD = "correct-horse-battery-staple"
BIBTEX = """@article{zotero_2022,
  title = {A Paper With {PDF} Attached}, author = {Lee, Mei}, journal = {Science}, year = {2022},
  doi = {10.1126/science.2022.0001}, keywords = {crispr, single-cell},
  file = {Full Text PDF:files/42/Lee - 2022.pdf:application/pdf}
}
"""
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


@pytest.fixture(autouse=True)
def _own_import_dir(tmp_path, monkeypatch):
    """暂存目录在磁盘上、按账号编号分；各个测试的账号都从 1 编号，不隔开会互相看见。"""
    from app.shell import library_export, library_import
    real = library_import.default_paths()
    for module in (library_import, library_export):
        monkeypatch.setattr(module, "default_paths", lambda: type(real)(
            tmp_path / "backups", tmp_path / "blobs", real.secret_key, real.passphrase_key))


def _register(client, username="pat"):
    client.post("/register", data={"username": username, "email": f"{username}@example.org", "password": PASSWORD,
                                   "confirm_password": PASSWORD})
    return str(client.get("/library").url).replace("http://testserver", "") + "imports"


def _work(client, monkeypatch):
    """替 worker 把队列里的导入任务跑完。"""
    store = client.app.dependency_overrides[blob_store_dependency]()
    monkeypatch.setattr(jobs, "blob_store", lambda: store)
    with tenant_session(client) as (session, account_id, _library_id):
        while queued := [j for j in list_active_jobs(session, account_id=account_id) if j.kind in jobs.KINDS]:
            job = transition(session, queued[0].id, "running", allowed=jobs.IMPORT_TRANSITIONS)
            (jobs.run_analyse_job if job.kind == jobs.JOB_KIND_IMPORT_ANALYSE else jobs.run_import_job)(session, job)
            transition(session, job.id, "succeeded", allowed=jobs.IMPORT_TRANSITIONS)


def _upload(client, base, slot, data):
    token = client.post(base).json()["token"]
    response = client.post(f"{base}/{token}/chunk", data={"slot": slot, "offset": 0}, files={"chunk": ("c", data)})
    assert response.json() == {"received": len(data)}
    return token


def _zip():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("My Library/My Library.bib", BIBTEX)
        archive.writestr("My Library/files/42/Lee - 2022.pdf", PDF_BYTES)
    return out.getvalue()


def test_zip_from_upload_to_card_and_banner(client, monkeypatch):
    base = _register(client)
    token = _upload(client, base, "archive", _zip())
    url = f"{base}/{token}"
    assert client.post(f"{url}/analyse", json={"source": "archive", "apply_keywords": True}).json()["state"] == "analysing"
    assert client.get("/activity").json()["imports"][0]["text"] == "查看导入进度"
    _work(client, monkeypatch)

    preview = client.get(url).json()
    assert preview["state"] == "ready" and preview["summary"]["matched"] == 1
    assert client.get("/activity").json()["imports"][0]["text"] == "导入分析好了，等你确认"
    assert "A Paper With PDF Attached" not in client.get("/library").text

    assert client.post(f"{url}/start", json={}).json()["state"] == "running"
    _work(client, monkeypatch)
    assert client.get(url).json()["progress"]["files_ok"] == 1
    [link] = client.get("/activity").json()["imports"]
    assert link["text"] == "导入完成，查看报告" and link["url"].endswith(f"?import={token}")
    assert client.get(link["url"]).status_code == 200
    client.post(f"{url}/seen")
    assert client.get("/activity").json()["imports"] == []

    page = client.get("/library").text
    assert "A Paper With PDF Attached" in page and "single-cell" in page
    download = client.get(re.search(r'href="(/l/[^"]*?/attachments/\d+/download)"', page).group(1))
    assert download.content == PDF_BYTES                    # 一路验到字节
    assert [d["token"] for d in client.get(base).json()] == [token]


def test_pasted_text_without_tags(client, monkeypatch):
    base = _register(client)
    token = client.post(base).json()["token"]
    client.post(f"{base}/{token}/analyse", json={"source": "none", "text": BIBTEX, "format": "bibtex"})
    _work(client, monkeypatch)
    client.post(f"{base}/{token}/start", json={})
    _work(client, monkeypatch)
    page = client.get("/library").text
    assert "A Paper With PDF Attached" in page and "single-cell" not in page


@pytest.mark.parametrize(("data", "words"), [
    ("@article{x, title = {中文标题}}".encode("gbk"), "不是 UTF-8"),
    (b"this is not bibtex at all", "没有读到任何文献"),
])
def test_bad_files_say_why(client, monkeypatch, data, words):
    base = _register(client)
    token = _upload(client, base, "bib-0", data)
    client.post(f"{base}/{token}/analyse", json={"source": "none", "bibs": [{"slot": "bib-0", "path": "x.bib"}]})
    _work(client, monkeypatch)
    status = client.get(f"{base}/{token}").json()
    assert status["state"] == "error" and words in status["error"]


def test_incomplete_requests_are_refused_not_500(client):
    base = _register(client)
    token = client.post(base).json()["token"]
    for body in ({}, {"source": "archive"}, {"source": "nonsense", "text": "x"}, {"bibs": ["x"]},
                 {"source": "zotero_webdav", "text": "x", "webdav": {"url": "file:///etc/passwd"}},
                 {"bibs": [{"slot": "../meta.json", "path": "a.bib"}]}):
        assert client.post(f"{base}/{token}/analyse", json=body).status_code == 422, body
    assert client.post(f"{base}/{token}/start", json={}).status_code == 422
    assert client.post(f"{base}/{token}/chunk", data={"slot": "meta.json"}, files={"chunk": ("c", b"x")}).status_code == 422


def test_other_people_and_strangers_see_nothing(client):
    mine = _register(client)
    token = client.post(mine).json()["token"]
    client.post("/logout")
    assert client.get(f"{mine}/{token}").status_code == 401
    theirs = _register(client, "other")
    assert client.get(f"{mine}/{token}").status_code == 404
    assert client.get(f"{theirs}/{token}").status_code == 404
    assert client.post(f"{theirs}/{token}/discard").status_code == 404


def test_export_to_zotero_comes_back_the_same(client, monkeypatch):
    """导出 → 下载 → 导进另一个账号：文献、标签、附件名、附件内容一样，自己库里什么都没变。"""
    base = _register(client)
    exports = base.replace("/imports", "/zotero-exports")
    token = _upload(client, base, "archive", _zip())
    client.post(f"{base}/{token}/analyse", json={"source": "archive", "apply_keywords": True})
    _work(client, monkeypatch)
    client.post(f"{base}/{token}/start", json={})
    _work(client, monkeypatch)
    client.post(f"{base}/{token}/seen")

    store = client.app.dependency_overrides[blob_store_dependency]()
    monkeypatch.setattr(export_jobs, "blob_store", lambda: store)
    made = client.post(exports, data={"scope": "library", "mode": "zip"}).json()
    with tenant_session(client) as (session, account_id, _library_id):
        [job] = [j for j in list_active_jobs(session, account_id=account_id)]
        job = transition(session, job.id, "running", allowed=export_jobs.EXPORT_TRANSITIONS)
        export_jobs.run_export_job(session, job)
        transition(session, job.id, "succeeded", allowed=export_jobs.EXPORT_TRANSITIONS)
    [link] = client.get("/activity").json()["imports"]
    assert link["what"] == "export" and link["text"] == "Zotero 导出好了，去下载"
    [item] = client.get(exports).json()
    assert (item["state"], item["works"], item["files"], item["missing_count"]) == ("done", 1, 1, 0)
    assert client.get("/activity").json()["imports"] == []
    bundle = client.get(f"{exports}/{made['token']}/download").content

    client.post("/logout")
    theirs = _register(client, "other")
    assert client.get(f"{theirs.replace('/imports', '/zotero-exports')}/{made['token']}/download").status_code == 404
    token = _upload(client, theirs, "archive", bundle)
    client.post(f"{theirs}/{token}/analyse", json={"source": "archive", "apply_keywords": True})
    _work(client, monkeypatch)
    client.post(f"{theirs}/{token}/start", json={})
    _work(client, monkeypatch)
    page = client.get("/library").text
    assert "A Paper With PDF Attached" in page and "single-cell" in page and "Lee - 2022.pdf" in page
    download = client.get(re.search(r'href="(/l/[^"]*?/attachments/\d+/download)"', page).group(1))
    assert download.content == PDF_BYTES


def test_export_refuses_what_it_cannot_do(client):
    exports = _register(client).replace("/imports", "/zotero-exports")
    assert client.post(exports, data={"scope": "library"}).status_code == 422            # 空库
    assert client.post(exports, data={"scope": "selection", "work_ids": [1], "mode": "pointers"}).status_code == 422
    client.post("/logout")
    assert client.get(exports).status_code == 401
