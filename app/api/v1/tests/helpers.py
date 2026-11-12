"""`app/api/v1/tests` 两个测试文件共用的夹具。

抽出来的理由只有一个：`test_works.py`（JSON 批量那条路）和 `test_exe.py`
（命令端点）要用同一套"注册一个账号 → 拿一个令牌 → 找到它的默认库 → 把 PubMed
那两个调用打桩"。抄两份的那一份慢慢长歪时，没人会发现。

PubMed 真打 NCBI 的验证在实跑脚本里（服务器 `/tmp/v2patch/live_*.py`），
单元测试要的是**编排**对不对：下标对不对、路径解析对不对、归属校验在不在。
"""

import re

from caps.bibformats import Person, Record

PASSWORD = "correct-horse-battery-staple"


def register(client, *, username, email):
    response = client.post(
        "/register",
        data={"username": username, "email": email,
              "password": PASSWORD, "confirm_password": PASSWORD},
    )
    assert response.status_code in (200, 302, 303), response.text
    return response

def api_token(client):
    response = client.post("/settings/extension/tokens/create", data={"name": "测试"})
    assert response.status_code == 200, response.text
    match = re.search(r'<code class="user-select-all[^"]*"[^>]*>([^<]+)</code>', response.text)
    assert match is not None, "页面上没有明文令牌"
    return match.group(1).strip()

def library_of(client):
    """登录后那个默认文库的 (url, id)。id 在 slug 末尾那一段。"""
    url = str(client.get("/library").url).replace("http://testserver", "")
    library_id = int(re.search(r"-(\d+)/?$", url.rstrip("/")).group(1))
    return url, library_id

def record(pmid, title, year=2021):
    return Record(
        title=title, pmid=pmid, year=year,
        authors=(Person(family="Zhao", given="Qian"),),
        container_title="Journal of Probes", abstract="An abstract.",
    )

def setup(client, monkeypatch, *, username, by_pmid=None, title_matches=None):
    from app.api.v1 import works as works_api
    from features.metadata_lookup import TitleMatch

    register(client, username=username, email=f"{username}@example.org")
    token = api_token(client)
    url, library_id = library_of(client)

    monkeypatch.setattr(works_api, "fetch_records_by_pmids",
                        lambda *a, **k: dict(by_pmid or {}))
    matches = dict(title_matches or {})
    monkeypatch.setattr(
        works_api, "find_record_by_title",
        lambda session, *, account_id, title: matches.get(title, TitleMatch(hit_count=0)),
    )
    return token, url, library_id

def work_ids_on(client, url, **params):
    """那一页列出来的 work id。按 `work-select` 那个 checkbox 的 value 取——
    `str(work_id) in page` 那种写法会撞上 HTML 里任何一个同样数字的子串，
    于是断言永远成立（§39.J17）。"""
    page = client.get(url, params={"view": "all", **params}).text
    return {int(x) for x in re.findall(r'class="work-select[^"]*"[^>]*value="(\d+)"', page)}

def make_folder(client, url, name, parent=""):
    data = {"name": name}
    if parent:
        data["parent_folder_id"] = parent
    response = client.post(f"{url}folders/create", data=data)
    assert response.status_code in (200, 302, 303), response.text
    page = client.get(url, params={"view": "all"}).text
    ids = re.findall(rf'folder_id=(\d+)"[^>]*>\s*{re.escape(name)}\b', page)
    if not ids:
        ids = re.findall(r"folder_id=(\d+)", page)
    return int(ids[-1])
