"""`/api/v1/exe?cmd=…` —— 一个端点一张表。

分三类：**端点自己的规矩**（帮助、不认识的 cmd、GET 闸、参数名打错）、
**每个 cmd 调对了没有**、以及 `cmd=import` 从 `/addwork` 搬过来的那一套
（那条路由 2026-10-28 被 `exe` 收掉了，测试跟着搬，不是重写）。

PubMed 一律打桩，理由见 `helpers.py`。
"""

import json

import httpx

from app.api.v1.tests.helpers import make_folder, record, register, setup
from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency
from app.shell.deps import db as db_dependency_for_history
from app.shell.deps import telegram_transport as telegram_transport_dependency
from infra.db import bind_test_tenant

CMDS = {"import", "ls", "dirs", "libs", "tags", "job",
        "mkdir", "mvdir", "rmdir", "cp", "mv", "unfile", "tag", "untag",
        "rm", "restore", "purge", "refresh", "fulltext", "review", "index", "merge",
        "cite", "export", "note", "note-set", "rename-files",
        "proxy-test", "mail-test", "intents", "mkintent", "discover", "mktopic", "dests", "route", "dups", "dismiss",
        "chat", "chatend", "chatroom", "rooms", "rooms-rm", "chattag", "aitag",
        "backup", "backups", "backup-file", "backup-import", "backup-rm", "history", "chats", "chat-log", "history-index", "history-read", "delete", "setintent", "screen"}


def _post(client, token, params):
    return client.post("/api/v1/exe", params=params, headers={"X-Api-Key": token})


def _get(client, token, params=None):
    return client.get("/api/v1/exe", params=params or {}, headers={"X-Api-Key": token})


# ── 端点自己的规矩 ───────────────────────────────────────────────────────


def test_the_help_lists_every_cmd_and_its_params(client, monkeypatch):
    """★ 「有哪些 cmd」唯一的出口。Radarr 那套靠反射，于是这个问题在它的 API 里
    没有住处，官方文档都列不全——这一条就是不让我们长成那样。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex1")
    response = _get(client, token)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["cmd"] is None and payload["ok"] is True
    listed = {row["name"]: row for row in payload["result"]["commands"]}
    assert set(listed) == CMDS, listed.keys()
    # 参数是从 pydantic 模型里读出来的，不是手抄的一份清单
    assert listed["import"]["params"]["term"]["required"] is True
    assert listed["import"]["params"]["create_dir"]["required"] is False
    assert listed["import"]["writes"] is True
    assert listed["ls"]["writes"] is False


def test_an_unknown_cmd_says_which_ones_exist(client, monkeypatch):
    """报错要能自教（§66.1）：只说"不认识"会让人回去翻文档。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex2")
    response = _post(client, token, {"cmd": "inport", "term": "1"})

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "inport" in detail and "import" in detail


def test_no_cmd_at_all_is_a_400(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex3")
    assert _post(client, token, {"term": "1"}).status_code == 400


def test_exe_needs_a_token_on_both_methods(client):
    assert client.post("/api/v1/exe", params={"cmd": "libs"}).status_code == 401
    assert client.get("/api/v1/exe").status_code == 401


def test_a_writing_cmd_is_refused_on_get_while_a_readonly_one_is_not(client, monkeypatch):
    """★ 两个断言必须在同一条测试里：只钉 405 的话，「把所有 cmd 都当成会写」
    这种退化不会被发现；只钉 200 同理。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex4")

    writing = client.get("/api/v1/exe", params={"cmd": "import", "term": "34069890"},
                         headers={"X-Api-Key": token})
    assert writing.status_code == 405, writing.text
    assert "POST" in writing.json()["detail"]

    readonly = _get(client, token, {"cmd": "dirs"})
    assert readonly.status_code == 200, readonly.text


def test_a_misspelled_param_is_a_422_not_silently_ignored(client, monkeypatch):
    """★ `creat_dir=true` 被忽略掉的症状是"我明明开了，怎么没建"——而那是查不
    出来的。所以参数名打错必须当场 422。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex5")
    response = _post(client, token, {"cmd": "import", "term": "1", "creat_dir": "true"})
    assert response.status_code == 422, response.text


def test_a_token_in_the_query_string_is_still_not_accepted(client, monkeypatch):
    """URL 会进服务器日志、浏览器历史和 Referer，而这个 token 等于整个账号。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex6")
    assert client.post("/api/v1/exe", params={"cmd": "libs", "apikey": token}).status_code == 401


# ── cmd=import（从 /addwork 搬过来的那一套）──────────────────────────────


def test_import_puts_everything_in_the_query_string(client, monkeypatch):
    token, url, library_id = setup(
        client, monkeypatch, username="ex7",
        by_pmid={"34069890": record("34069890", "By Query String")},
    )
    response = _post(client, token, {"cmd": "import", "term": "34069890",
                                     "type": "pmid", "library": str(library_id)})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["cmd"] == "import" and payload["job_id"] is None
    assert payload["result"]["counts"] == {"total": 1, "created": 1}
    assert "By Query String" in client.get(url, params={"view": "all"}).text


def test_import_guesses_pmid_from_a_number_and_title_from_text(client, monkeypatch):
    """★ 不给 `type` 时按值本身定，而且**回声**说认成了什么。两种输入一起断言，
    所以"全认成 pmid"或"全认成 title"的退化会被咬住。"""
    from features.metadata_lookup import TitleMatch
    token, _url, _lib = setup(
        client, monkeypatch, username="ex8",
        by_pmid={"34069890": record("34069890", "A Number")},
        title_matches={"Insulin Resistance In Brain": TitleMatch(
            record=record("40000001", "Insulin Resistance In Brain"),
            identifier="40000001", hit_count=1)},
    )
    response = _post(client, token, {"cmd": "import",
                                     "term": ["34069890", "Insulin Resistance In Brain"]})

    assert response.status_code == 200, response.text
    items = response.json()["result"]["items"]
    assert [i["type"] for i in items] == ["pmid", "title"]
    assert [i["outcome"] for i in items] == ["created", "created"]


def test_import_takes_an_explicit_type_over_the_guess(client, monkeypatch):
    from features.metadata_lookup import TitleMatch
    token, _url, _lib = setup(
        client, monkeypatch, username="ex9",
        by_pmid={"1234": record("1234", "Not This One")},
        title_matches={"1234": TitleMatch(
            record=record("40000002", "A Title Made Of Digits"),
            identifier="40000002", hit_count=1)},
    )
    response = _post(client, token, {"cmd": "import", "term": "1234", "type": "title"})

    assert response.status_code == 200, response.text
    item = response.json()["result"]["items"][0]
    assert item["type"] == "title" and item["pmid"] == "40000002"


def test_import_and_the_json_route_are_the_same_function(client, monkeypatch):
    """★ 钉「一个住处」：同一条输入走两条入口，除了第二次是合并之外回的东西一样。
    两边各写一套编排的话，这条会在某个字段上裂开。"""
    token, _url, library_id = setup(
        client, monkeypatch, username="ex10",
        by_pmid={"34069890": record("34069890", "Same Function")},
    )
    by_cmd = _post(client, token, {"cmd": "import", "term": "34069890"}).json()["result"]
    by_json = client.post(
        f"/api/v1/libraries/{library_id}/works",
        json={"items": [{"type": "pmid", "value": "34069890"}]},
        headers={"X-Api-Key": token},
    ).json()

    assert by_cmd["counts"] == {"total": 1, "created": 1}
    assert by_json["counts"] == {"total": 1, "merged": 1}
    assert by_cmd["library_id"] == by_json["library_id"]
    assert by_cmd["library_name"] == by_json["library_name"]
    assert by_cmd["items"][0]["work_id"] == by_json["items"][0]["work_id"]
    assert set(by_cmd) == set(by_json), "两条入口的响应形状必须一样"


def test_import_takes_a_dir_path_and_can_create_it(client, monkeypatch):
    token, url, _lib = setup(
        client, monkeypatch, username="ex11",
        by_pmid={"34069890": record("34069890", "Foldered By Query")},
    )
    response = _post(client, token, {"cmd": "import", "term": "34069890",
                                     "dir": "ER stress/brown", "create_dir": "true"})

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["dir_created"] is True
    assert result["dir_path"] == "ER stress/brown"
    listed = _get(client, token, {"cmd": "ls", "dir": "ER stress/brown"}).json()["result"]
    assert [row["id"] for row in listed["items"]] == [result["items"][0]["work_id"]]


def test_import_without_create_dir_refuses_a_path_that_is_not_there(client, monkeypatch):
    """默认不建：路径打错一个字母就多出一个装着几百篇文献的错文件夹，而请求是
    "成功"返回的。"""
    token, url, _lib = setup(
        client, monkeypatch, username="ex12",
        by_pmid={"34069890": record("34069890", "Should Not Exist")},
    )
    response = _post(client, token, {"cmd": "import", "term": "34069890",
                                     "dir": "ER stress/brwon"})
    assert response.status_code == 404, response.text
    assert "Should Not Exist" not in client.get(url, params={"view": "all"}).text


def test_import_reports_a_malformed_dir_as_400_and_a_missing_one_as_404(client, monkeypatch):
    """★ 两种错两个码，而且在同一条测试里断言——`errors.as_http` 那张映射是
    `works.py` 和 `exe.py` 共用的，退化成"都回 404"会被咬住。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex13")
    body = {"cmd": "import", "term": "1", "create_dir": "true"}
    malformed = _post(client, token, {**body, "dir": "a//b"})
    assert malformed.status_code == 400, malformed.text
    assert "不能有空的一段" in malformed.json()["detail"]
    fine = _post(client, token, {**body, "dir": "a/b"})
    assert fine.status_code == 200, fine.text
    assert fine.json()["result"]["dir_path"] == "a/b"


def test_import_without_a_term_is_a_422(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex14")
    assert _post(client, token, {"cmd": "import"}).status_code == 422


def test_import_rejects_an_unknown_type(client, monkeypatch):
    """`type=doi` 还没实现，就 422 说清楚，不要悄悄当标题查一遍。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex15")
    response = _post(client, token, {"cmd": "import", "term": "10.1000/x", "type": "doi"})
    assert response.status_code == 422, response.text


def test_import_without_a_library_uses_the_default_one(client, monkeypatch):
    token, _url, library_id = setup(
        client, monkeypatch, username="ex16",
        by_pmid={"34069890": record("34069890", "Default Library")},
    )
    response = _post(client, token, {"cmd": "import", "term": "34069890"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["library_id"] == library_id


def test_the_library_can_be_named_instead_of_numbered(client, monkeypatch):
    token, _url, library_id = setup(
        client, monkeypatch, username="ex17",
        by_pmid={"34069890": record("34069890", "By Library Name")},
    )
    name = next(row["name"] for row in _get(client, token, {"cmd": "libs"}).json()["result"]
                if row["id"] == library_id)
    response = _post(client, token, {"cmd": "import", "term": "34069890", "library": name})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["library_id"] == library_id


# ── cmd=dirs / libs ──────────────────────────────────────────────────────


def test_libs_tells_me_the_id_the_name_and_my_role(client, monkeypatch):
    """`role` 要看得见：往别人分享进来的库里灌东西多半不是本意。"""
    token, _url, library_id = setup(client, monkeypatch, username="ex18")
    rows = _get(client, token, {"cmd": "libs"}).json()["result"]
    assert [row["id"] for row in rows] == [library_id]
    assert rows[0]["role"] == "owner"


def test_dirs_gives_paths_i_can_paste_into_import(client, monkeypatch):
    """★ 把两头接上：列出来的 `path` 必须能**原样**填进 `cmd=import` 的 `dir`。
    否则"用路径不用 id"只是把一个猜不出来的数字换成一个猜不出来的字符串。"""
    token, url, _lib = setup(
        client, monkeypatch, username="ex19",
        by_pmid={"34069890": record("34069890", "Pasted Path")},
    )
    f2 = make_folder(client, url, "f2")
    make_folder(client, url, "f1", parent=str(f2))

    paths = [row["path"] for row in _get(client, token, {"cmd": "dirs"}).json()["result"]]
    assert "f2/f1" in paths, paths
    response = _post(client, token, {"cmd": "import", "term": "34069890", "dir": "f2/f1"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["dir_path"] == "f2/f1"


def test_dirs_of_another_accounts_library_is_a_404(client, monkeypatch):
    """★ 这条是归属校验**唯一**的钉子（§66.4）：`list_folder_paths` 自己不核对
    归属，不查的话 A 能把 B 库里所有文件夹的名字和结构列出来。
    （钉在 import 那条路上会假绿——那边 `import_parsed_records` 自己还会再查
    一次 `resolve_scope`，判据有第二个住处。）"""
    token, _url, _lib = setup(client, monkeypatch, username="ex20")
    client.post("/logout")
    register(client, username="ex20b", email="ex20b@example.org")
    other_url = str(client.get("/library").url).replace("http://testserver", "")
    other_library_id = int(other_url.rstrip("/").rsplit("-", 1)[1])
    make_folder(client, other_url, "别人的私密文件夹")

    response = _get(client, token, {"cmd": "dirs", "library": str(other_library_id)})
    assert response.status_code == 404, response.text


# ── cmd=ls ───────────────────────────────────────────────────────────────


def test_ls_shows_what_import_created(client, monkeypatch):
    token, url, _lib = setup(
        client, monkeypatch, username="ex21",
        by_pmid={"34069890": record("34069890", "Listed Work", year=2021)},
    )
    _post(client, token, {"cmd": "import", "term": "34069890"})
    result = _get(client, token, {"cmd": "ls"}).json()["result"]

    assert result["total"] == 1
    row = result["items"][0]
    assert row["title"] == "Listed Work"
    assert row["year"] == 2021
    assert row["authors"] == [{"family": "Zhao", "given": "Qian", "literal": None}]
    assert row["container_title"] == "Journal of Probes"


def test_ls_filtered_by_dir_only_shows_that_dir(client, monkeypatch):
    """★ 过滤器要**真的**过滤。不加对照（不过滤时两条都在）的话，"过滤器没生效"
    和"过滤对了"分辨不出来——2026-10-26 我就是拿一个没生效的过滤器清空了一个库
    （§58.6）。"""
    token, _url, _lib = setup(
        client, monkeypatch, username="ex22",
        by_pmid={"1": record("1", "In The Dir"), "2": record("2", "Outside")},
    )
    _post(client, token, {"cmd": "import", "term": "1", "dir": "keep", "create_dir": "true"})
    _post(client, token, {"cmd": "import", "term": "2"})

    everything = _get(client, token, {"cmd": "ls"}).json()["result"]
    assert {row["title"] for row in everything["items"]} == {"In The Dir", "Outside"}
    filtered = _get(client, token, {"cmd": "ls", "dir": "keep"}).json()["result"]
    assert [row["title"] for row in filtered["items"]] == ["In The Dir"]
    assert filtered["items"][0]["dirs"] == ["keep"]


def test_ls_filtered_by_tag_only_shows_that_tag(client, monkeypatch):
    token, url, _lib = setup(
        client, monkeypatch, username="ex23",
        by_pmid={"1": record("1", "Tagged"), "2": record("2", "Untagged")},
    )
    first = _post(client, token, {"cmd": "import", "term": "1"}).json()["result"]
    _post(client, token, {"cmd": "import", "term": "2"})
    work_id = first["items"][0]["work_id"]
    added = client.post(f"{url}works/{work_id}/tags/add", data={"name": "读过"})
    assert added.status_code in (200, 302, 303), added.text

    filtered = _get(client, token, {"cmd": "ls", "tag": "读过"}).json()["result"]
    assert [row["title"] for row in filtered["items"]] == ["Tagged"]
    assert filtered["items"][0]["tags"] == ["读过"]


def test_ls_with_an_unknown_tag_lists_the_ones_that_exist(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex24")
    response = _get(client, token, {"cmd": "ls", "tag": "没这个"})
    assert response.status_code == 404, response.text
    assert "没这个" in response.json()["detail"]


def test_ls_with_an_unknown_view_is_a_400_not_a_500(client, monkeypatch):
    """`list_library_page` 对不认识的 view 抛 ValueError——那是请求的问题，
    500 的意思是"我坏了"（翻译在 `errors.as_http` 一处）。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex25")
    response = _get(client, token, {"cmd": "ls", "view": "nope"})
    assert response.status_code == 400, response.text


# ── cmd=job ──────────────────────────────────────────────────────────────


def test_job_needs_an_id_and_an_unknown_one_is_a_404(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex26")
    assert _get(client, token, {"cmd": "job"}).status_code == 422
    assert _get(client, token, {"cmd": "job", "id": "999999"}).status_code == 404


def test_job_reports_a_real_background_job(client, monkeypatch):
    """用设置页那个「按模板重整已有附件」排一条真 job（§60），再用 cmd=job 读它。
    这个内存库是每个测试全新的，所以第一条 job 的 id 就是 1——断言里顺手核
    `kind`，不然"读到了别的东西"也会显得通过。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex27")
    queued = client.post("/settings/naming-templates/rename-existing", data={"confirm": "true"})
    assert queued.status_code in (200, 302, 303), queued.text

    response = _get(client, token, {"cmd": "job", "id": "1"})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["id"] == 1
    assert result["kind"].startswith("attachments.rename") or "rename" in result["kind"]
    assert result["status"] == "queued"
    assert result["finished_at"] is None


def test_another_accounts_job_is_a_404(client, monkeypatch):
    """★ 不是我的 job 和不存在回**同一个** 404：404/403 的差别本身就是一个可
    枚举的信息泄露。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex28")
    client.post("/logout")
    register(client, username="ex28b", email="ex28b@example.org")
    queued = client.post("/settings/naming-templates/rename-existing", data={"confirm": "true"})
    assert queued.status_code in (200, 302, 303), queued.text

    response = _get(client, token, {"cmd": "job", "id": "1"})
    assert response.status_code == 404, response.text


# ── 选对象：dir / tag / q 的那道闸 ───────────────────────────────────────


def _two_works(client, monkeypatch, username):
    """两篇文献：一篇在 keep/ 里，一篇不在任何文件夹里。"""
    token, url, library_id = setup(
        client, monkeypatch, username=username,
        by_pmid={"1": record("1", "In Keep"), "2": record("2", "Loose")},
    )
    _post(client, token, {"cmd": "import", "term": "1", "dir": "keep", "create_dir": "true"})
    _post(client, token, {"cmd": "import", "term": "2"})
    return token, url, library_id


def _titles(client, token, **params):
    rows = _get(client, token, {"cmd": "ls", **params}).json()["result"]["items"]
    return sorted(row["title"] for row in rows)


def test_a_write_cmd_with_no_selector_at_all_is_refused(client, monkeypatch):
    """★ 三个条件都不给就是对**整个库**动手，而那必须是用户说出来的，不能是他
    漏了一个参数的后果。2026-10-26 我就是拿一个没生效的过滤器清空了一个库
    （§58.6）。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex40")
    response = _post(client, token, {"cmd": "cp", "to": "keep"})
    assert response.status_code == 400, response.text
    assert "dir" in response.json()["detail"]


# ── mkdir / mvdir / rmdir ────────────────────────────────────────────────


def test_mkdir_creates_the_missing_levels_and_is_idempotent(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex41")
    first = _post(client, token, {"cmd": "mkdir", "dir": "a/b/c"})
    assert first.status_code == 200, first.text
    assert first.json()["result"]["dir_created"] is True
    assert first.json()["result"]["dir_path"] == "a/b/c"

    again = _post(client, token, {"cmd": "mkdir", "dir": "a/b/c"})
    assert again.status_code == 200, again.text
    assert again.json()["result"]["dir_created"] is False
    paths = {row["path"] for row in _get(client, token, {"cmd": "dirs"}).json()["result"]}
    assert paths == {"a", "a/b", "a/b/c"}


def test_mvdir_moves_the_folder_and_its_subtree(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex42")
    _post(client, token, {"cmd": "mkdir", "dir": "top/mid/leaf"})
    _post(client, token, {"cmd": "mkdir", "dir": "other"})

    moved = _post(client, token, {"cmd": "mvdir", "dir": "top/mid", "to": "other"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["result"]["dir_path"] == "other/mid"
    paths = {row["path"] for row in _get(client, token, {"cmd": "dirs"}).json()["result"]}
    assert paths == {"top", "other", "other/mid", "other/mid/leaf"}, paths


def test_mvdir_without_a_to_moves_it_to_the_root(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex43")
    _post(client, token, {"cmd": "mkdir", "dir": "top/mid"})
    moved = _post(client, token, {"cmd": "mvdir", "dir": "top/mid"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["result"]["dir_path"] == "mid"


def test_mvdir_into_its_own_subtree_is_a_400(client, monkeypatch):
    """挪进自己的子孙会在树里造出一个环。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex44")
    _post(client, token, {"cmd": "mkdir", "dir": "top/mid"})
    response = _post(client, token, {"cmd": "mvdir", "dir": "top", "to": "top/mid"})
    assert response.status_code == 400, response.text


def test_rmdir_needs_confirm(client, monkeypatch):
    """★ `Cmd.confirm` 的第一个消费方（§10.4）。没有 confirm 时**什么都没发生**
    ——两条断言一起：400 和"文件夹还在"。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex45")
    _post(client, token, {"cmd": "mkdir", "dir": "doomed/child"})

    refused = _post(client, token, {"cmd": "rmdir", "dir": "doomed"})
    assert refused.status_code == 400, refused.text
    assert "confirm" in refused.json()["detail"]
    paths = {row["path"] for row in _get(client, token, {"cmd": "dirs"}).json()["result"]}
    assert paths == {"doomed", "doomed/child"}


def test_rmdir_takes_the_whole_subtree_and_says_which_paths_went(client, monkeypatch):
    """"删了一个文件夹"和"删了一棵有 N 个子文件夹的树"是两件事，用户得看得见
    自己干了哪一件。文献一篇都不删。"""
    token, url, _lib = setup(
        client, monkeypatch, username="ex46",
        by_pmid={"1": record("1", "Survivor")},
    )
    _post(client, token, {"cmd": "mkdir", "dir": "doomed/child"})
    _post(client, token, {"cmd": "import", "term": "1", "dir": "doomed/child"})

    gone = _post(client, token, {"cmd": "rmdir", "dir": "doomed", "confirm": "true"})
    assert gone.status_code == 200, gone.text
    assert sorted(gone.json()["result"]["removed"]) == ["doomed", "doomed/child"]
    assert _get(client, token, {"cmd": "dirs"}).json()["result"] == []
    # ★ 文献还在（只清掉了归属）
    assert _titles(client, token) == ["Survivor"]


# ── cp / mv / unfile ─────────────────────────────────────────────────────


def test_cp_adds_the_selection_to_the_target_and_keeps_the_old_place(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex47")
    _post(client, token, {"cmd": "mkdir", "dir": "也放这儿"})

    done = _post(client, token, {"cmd": "cp", "dir": "keep", "to": "也放这儿"})
    assert done.status_code == 200, done.text
    result = done.json()["result"]
    assert result["total"] == 1
    assert done.json()["job_id"] is not None, "job id 挪到信封上了"
    assert "job_id" not in result, "★ 只有一个住处：result 里不该再有一份"
    assert _titles(client, token, dir="也放这儿") == ["In Keep"]
    assert _titles(client, token, dir="keep") == ["In Keep"], "原来的归属不动"


def test_mv_adds_to_the_target_and_removes_from_the_source(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex48")
    _post(client, token, {"cmd": "mkdir", "dir": "搬过去"})

    done = _post(client, token, {"cmd": "mv", "dir": "keep", "to": "搬过去"})
    assert done.status_code == 200, done.text
    assert _titles(client, token, dir="搬过去") == ["In Keep"]
    assert _titles(client, token, dir="keep") == [], "★ 来源里必须拿掉了，否则 mv 就是 cp"


def test_mv_without_a_source_dir_is_a_400(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex49")
    _post(client, token, {"cmd": "mkdir", "dir": "目标"})
    response = _post(client, token, {"cmd": "mv", "q": "Loose", "to": "目标"})
    assert response.status_code == 400, response.text
    assert "cp" in response.json()["detail"]


def test_mv_to_the_same_dir_is_a_400_not_a_quiet_removal(client, monkeypatch):
    """★ 加了又减等于把这些文献从文件夹里**拿出来**，而那绝不是打 mv 的人想要的。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex50")
    response = _post(client, token, {"cmd": "mv", "dir": "keep", "to": "keep"})
    assert response.status_code == 400, response.text
    assert _titles(client, token, dir="keep") == ["In Keep"]


def test_unfile_takes_them_out_of_the_dir_without_touching_the_work(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex51")
    done = _post(client, token, {"cmd": "unfile", "dir": "keep"})
    assert done.status_code == 200, done.text
    assert _titles(client, token, dir="keep") == []
    assert _titles(client, token) == ["In Keep", "Loose"], "文献本身一篇都没动"


def test_unfile_without_a_dir_is_a_400(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex52")
    assert _post(client, token, {"cmd": "unfile", "q": "Loose"}).status_code == 400


# ── tag / untag ──────────────────────────────────────────────────────────


def test_tag_creates_the_tag_if_it_is_not_there_and_applies_it(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex53")
    done = _post(client, token, {"cmd": "tag", "dir": "keep", "name": "读过"})
    assert done.status_code == 200, done.text
    assert done.json()["result"]["tag"] == "读过"
    assert _titles(client, token, tag="读过") == ["In Keep"]


def test_tag_only_touches_the_selection(client, monkeypatch):
    """★ 对照：没被选中的那篇不能被打上——"选择器没生效"和"选对了"必须分得开。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex54")
    _post(client, token, {"cmd": "tag", "q": "Loose", "name": "只给它"})
    assert _titles(client, token, tag="只给它") == ["Loose"]


def test_untag_removes_it_but_keeps_the_tag_itself(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex55")
    _post(client, token, {"cmd": "tag", "dir": "keep", "name": "读过"})
    done = _post(client, token, {"cmd": "untag", "dir": "keep", "name": "读过"})
    assert done.status_code == 200, done.text
    assert _titles(client, token, tag="读过") == []
    # 标签本身还在（还能按它筛，只是没人挂着它）——删标签是设置页的事
    assert _get(client, token, {"cmd": "ls", "tag": "读过"}).status_code == 200


def test_untag_with_a_name_that_does_not_exist_is_a_404(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex56")
    response = _post(client, token, {"cmd": "untag", "dir": "keep", "name": "没这个"})
    assert response.status_code == 404, response.text


def test_the_help_says_which_cmds_need_confirm(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex57")
    listed = {row["name"]: row
              for row in _get(client, token).json()["result"]["commands"]}
    assert listed["rmdir"]["needs_confirm"] is True
    assert listed["cp"]["needs_confirm"] is False


# ── rm / restore / purge ─────────────────────────────────────────────────


def test_rm_moves_them_to_the_trash_and_restore_brings_them_back(client, monkeypatch):
    """★ 一条测试走完整个来回：软删**可撤销**，所以它不该要 confirm。
    中间那一步断言「回收站里看得到」——不然"删了"和"删没了"分不出来。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex60")

    gone = _post(client, token, {"cmd": "rm", "dir": "keep"})
    assert gone.status_code == 200, gone.text
    assert gone.json()["result"]["total"] == 1
    assert _titles(client, token) == ["Loose"], "默认视图里看不到了"
    assert _titles(client, token, view="trash") == ["In Keep"], "在回收站里"

    back = _post(client, token, {"cmd": "restore", "q": "In Keep"})
    assert back.status_code == 200, back.text
    assert _titles(client, token) == ["In Keep", "Loose"]
    assert _titles(client, token, view="trash") == []


def test_restore_looks_in_the_trash_by_default(client, monkeypatch):
    """★ 这条钉的是那个默认值：`view` 默认 `all` 的话 restore 一篇都选不中，
    而症状是"点了什么都没发生"。这里**不传 view**。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex61")
    _post(client, token, {"cmd": "rm", "dir": "keep"})

    back = _post(client, token, {"cmd": "restore", "dir": "keep"})
    assert back.status_code == 200, back.text
    assert back.json()["result"]["counts"]["done"] == 1, back.text
    assert _titles(client, token) == ["In Keep", "Loose"]


def test_purge_needs_confirm(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex62")
    _post(client, token, {"cmd": "rm", "dir": "keep"})

    refused = _post(client, token, {"cmd": "purge", "dir": "keep"})
    assert refused.status_code == 400, refused.text
    assert "confirm" in refused.json()["detail"]
    assert _titles(client, token, view="trash") == ["In Keep"], "还在回收站里"


def test_purge_only_works_on_what_is_already_in_the_trash(client, monkeypatch):
    """★「先移入回收站」那一步是误操作唯一的缓冲（§58.6）。没进回收站的那篇
    记一条失败，不是悄悄被删掉——两条断言一起：failed 计数 + 它还在。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex63")

    response = _post(client, token, {"cmd": "purge", "q": "Loose", "view": "all",
                                     "confirm": "true"})
    assert response.status_code == 200, response.text
    counts = response.json()["result"]["counts"]
    assert counts["failed"] == 1 and counts["done"] == 0, counts
    assert _titles(client, token) == ["In Keep", "Loose"]


def test_purge_after_rm_really_removes_it(client, monkeypatch):
    """★ 这一篇**带一个附件**，刻意的：`purge_works` 要 `blob_store` 才能把字节
    删掉，而没有附件的话那个参数压根走不到——第一版固件没附件，于是"把
    blob_store 传成 None"这条变异不咬（§58.4 的形状：不咬先查探针）。"""
    token, url, _lib = _two_works(client, monkeypatch, "ex64")
    work_id = _get(client, token, {"cmd": "ls", "dir": "keep"}).json()["result"]["items"][0]["id"]
    uploaded = client.post(
        f"{url}works/{work_id}/attachments/upload",
        files={"file": ("probe.pdf", b"%PDF-1.4 probe", "application/pdf")},
    )
    assert uploaded.status_code in (200, 302, 303), uploaded.text
    assert _get(client, token, {"cmd": "ls", "dir": "keep"}
                ).json()["result"]["items"][0]["attachments"] == 1

    _post(client, token, {"cmd": "rm", "dir": "keep"})
    done = _post(client, token, {"cmd": "purge", "dir": "keep", "confirm": "true"})
    assert done.status_code == 200, done.text
    assert done.json()["result"]["counts"] == {"total": 1, "done": 1, "failed": 0}, done.text
    assert _titles(client, token) == ["Loose"]
    assert _titles(client, token, view="trash") == []


# ── refresh ──────────────────────────────────────────────────────────────


def test_refresh_needs_a_source_and_rejects_an_unknown_one(client, monkeypatch):
    """`source` 不猜：Crossref 和 PubMed 回来的字段不一样，猜错一次会把一库
    文献的字段覆盖成另一种写法。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex65")
    assert _post(client, token, {"cmd": "refresh", "dir": "keep"}).status_code == 422
    bad = _post(client, token, {"cmd": "refresh", "dir": "keep", "source": "scopus"})
    assert bad.status_code == 422, bad.text


def test_refresh_only_queues_and_does_not_look_anything_up(client, monkeypatch):
    """★ 2026-10-29：这条 cmd 只排队，那段网络 I/O 发生在 worker 里。

    承重的是 `counts` 里 done/failed **都是 0** 而 `total` 是真的：跑完的 job 和
    排队的 job 在这个回声里长得一模一样，只有 `status` 和 counts 分得开它们。
    「排了队顺手还是在请求里跑完了」会让 failed 变成 1（测试客户端那个默认
    transport 一律回 503），于是这条断言红。

    「注入的 transport 真的被用上了」那条判据**不在这一层了**，整条搬到
    `features/metadata_lookup/tests`（`run_bulk_refresh_job` 那几条）——端点既然
    不碰网络，这里就量不到它，留一条量不到的断言比没有断言糟（§39.J17）。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex66")
    response = _post(client, token, {"cmd": "refresh", "dir": "keep", "source": "pubmed"})

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["source"] == "pubmed"
    assert result["total"] == 1
    assert result["status"] == "queued", result
    assert result["counts"] == {"total": 1, "done": 0, "failed": 0}, result["counts"]
    # 排队的那条 job_id 就是要轮询的那个
    assert _post(client, token, {"cmd": "job", "id": response.json()["job_id"]}
                 ).json()["result"]["status"] == "queued"


def test_refresh_no_longer_caps_the_selection(client, monkeypatch):
    """★ 原来这里有一个 `MAX_REFRESH = 50`，和它的理由一起去掉了。

    那个上限是**同步跑**的代价（整段攥着 SQLite 的写锁，§12.2）。排队之后那个
    理由不存在了，而留着一个说不出理由的限制，下一个人就会随手改掉或者绕过。
    这条测试是那个判断的钉子：`MAX_REFRESH` 要是被谁加回来，它会红。"""
    from app.api.v1 import exe as exe_api

    assert not hasattr(exe_api, "MAX_REFRESH"), "上限回来了？那得先说清楚它的理由"
    token, _url, _lib = _two_works(client, monkeypatch, "ex67")
    response = _post(client, token, {"cmd": "refresh", "q": "In Keep", "source": "pubmed"})
    assert response.status_code == 200, response.text


def test_the_help_lists_the_dangerous_ones_correctly(client, monkeypatch):
    """`rm` 可撤销 → 不要 confirm；`purge` 不可撤销 → 要。两条一起断言，所以
    "全都要 confirm"或"全都不要"这种退化会被咬住。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex68")
    listed = {row["name"]: row
              for row in _get(client, token).json()["result"]["commands"]}
    assert listed["rm"]["needs_confirm"] is False
    assert listed["purge"]["needs_confirm"] is True
    assert listed["restore"]["params"]["view"]["default"] == "trash"


# ── cmd: fulltext / review ──────────────────────────────────────────────────


def test_fulltext_only_queues_and_has_no_escalate_switch(client, monkeypatch):
    """★ 这条 cmd 只排队，取件发生在 worker 里；而且**没有 `escalate` 这个参数**。

    两件事一起钉：
      ① 回声是 `queued` + counts 的 done/failed 全 0（`total` 是真的），
         而且 counts 里**没有** `awaiting` 这个键；
      ② 排出来的 payload 里**没有** `escalate_to_extension`，而显式传
         `escalate=true` **回 422**。

    ② 是 2026-11-02 改的（用户：「子任务自己停了就完了，我看到了自然会去认证，
    然后重新跑」）。批量从不把撞墙的那几篇交给扩展——登了机构 SSO 之后人机验证仍然
    是一个一个的，所以在批量上「停下来等人」必然变成几百条人工待办。

    ★ **判据是 422，不是「被忽略」。** `Params` 上那个 `extra="forbid"` 在这里正好
      承重：开关删掉之后，老脚本再传 `escalate=true` 会当场报错，而不是静悄悄按新
      行为跑。一个被收下又被忽略的参数正是 §39.J17 那类「永远不起作用的开关」。

    ★ 这里**不打桩**。端点压根不碰网络——直接读排出来的那条 job 的 payload。
    """
    from app.shell.deps import db as db_dep
    from domain.jobs import get_job

    token, _url, _lib = _two_works(client, monkeypatch, "ex70")

    response = _post(client, token, {"cmd": "fulltext", "dir": "keep"})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["status"] == "queued", result
    assert result["total"] == 1
    assert result["counts"]["done"] == 0 and result["counts"]["failed"] == 0
    assert "awaiting" not in result["counts"], result["counts"]
    assert "escalate" not in result, result

    #: ★ 必须走 `dependency_overrides` 里那个 session，**不能**直接调
    #: `app.shell.deps.db()`——后者给的是**生产**那个库（`app/shell/testing`
    #: 是用 override 把 db 换成内存库的），于是这条测试会去读真实的
    #: `data/dev.sqlite3`，而且读到的 job 根本不是这次建的。
    gen = client.app.dependency_overrides[db_dep]()
    session = next(gen)
    bind_test_tenant(session)
    try:
        queued = get_job(session, response.json()["job_id"])
        assert queued.kind == "fulltext_batch", queued.kind
        assert "escalate_to_extension" not in queued.payload, queued.payload
    finally:
        gen.close()

    asked = _post(client, token, {"cmd": "fulltext", "dir": "keep", "escalate": "true"})
    assert asked.status_code == 422, asked.text


#: ★ 「取完全文按模板改名」（§63）那条判据**不在这一层了**。改名现在跟着那条 job
#: 走，由 `app/worker/registry._run_bulk_fulltext` 做，所以钉它的测试搬去
#: `app/worker/tests/test_loop.py`（`test_the_bulk_fulltext_glue_*` 那两条）。
#: 留在这里的话它只能断言"排队的时候没改名"，而那必然成立——又一条量不到东西的
#: 断言（§76.6 刚踩过一次）。


def test_fulltext_splits_a_big_selection_into_batches(client, monkeypatch):
    """★ `fulltext` **不再拒绝"选太多"，而是切成几批**（2026-11-02，用户定：
    「提交多少无所谓，但是还是分批跑，这样中间有间隔，不容易出问题」）。

    换掉的是什么：以前这里是 `MAX_FULLTEXT = 20` + 一个 413，**而且只拦得住这道
    门**——网页批量那道门从来没有这个闸，482 篇能排成一条 job，然后在第 3600 秒
    被 worker 自己的扫租约标成 `worker_lost`。现在「一次最多几篇」住在
    `features.fulltext.FULLTEXT_BATCH_SIZE`，两道门自动同一个行为。

    ★★ **monkeypatch 必须打在 `features.fulltext.service` 上，不是 `exe`。**
      切批发生在 `enqueue_bulk_fulltext` 里，它读的是**自己模块的**全局量；打在
      `exe_api` 上只会改到 help 里那句话，于是这条测试会"通过"而什么都没量到
      （§39.J17 第 1 种假阴性：探针没读到被测代码）。判据要跟着它量得到的那一层走。
    """
    from features.fulltext import service as fulltext_service

    token, _url, _lib = _two_works(client, monkeypatch, "ex72")
    #: ★★ **选中数必须 > 一批的篇数，否则这条测试量不到「回声里的 counts 是全局的」。**
    #:   `_two_works` + `dir=keep` 只选中 1 篇；一批装 1 篇时「第一批的 total」和
    #:   「全局 total」是同一个数，于是"覆盖 counts"和"不覆盖"长得一模一样——变异体
    #:   「不覆盖 counts」就是这么从我手里活下来的一次（§39.J17 第 3 种：测试太弱）。
    #:   所以先把散着那篇也挪进 keep/，让 `dir=keep` 选中 2 篇。
    _post(client, token, {"cmd": "cp", "to": "keep", "q": "Loose"})
    monkeypatch.setattr(fulltext_service, "FULLTEXT_BATCH_SIZE", 1)

    response = _post(client, token, {"cmd": "fulltext", "dir": "keep"})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["total"] == 2, result          # 两篇都在 keep/ 里了
    #: 一批装 1 篇 → 2 批。用"选中数 == 批数"量切批真的按那个常量走，而不是写死 2。
    assert result["batches"] == result["total"], result
    assert len(result["job_ids"]) == result["batches"], result
    #: ★ 回声里的 `counts.total` 是**全局**的，不是第一批的——两者不一致的话调用方
    #:   没法用一个数当分母（`total=482` 配 `counts.total=20`）。这里第一批装 1 篇而
    #:   全局是 2，所以这条断言现在真的分得开。
    assert result["counts"]["total"] == 2, result
    assert result["job_ids"][0] == response.json()["job_id"], result


def test_fulltext_refuses_a_selection_that_matched_nothing(client, monkeypatch):
    """选中 0 篇 → 400，不是一条空 job。

    切批之后「N 篇 → ceil(N/size) 条」对 0 的答案是 0 条，于是没有 `jobs[0]` 可以
    回。以前这里会排一条 `total=0`、立刻成功的 job——横幅上多一行"取全文 0 / 0"，
    用户看不出发生了什么。
    """
    token, _url, _lib = _two_works(client, monkeypatch, "ex72b")

    response = _post(client, token, {"cmd": "fulltext", "q": "这个词一篇都不该命中"})
    assert response.status_code == 400, response.text
    assert "没选中任何文献" in response.json()["detail"]


def _ai_setup(client, *, templates=("甲段",)):
    """AI 连接 + 点评模板，都经设置页建——和页面那边的测试同一个做法。"""
    assert client.post("/settings/ai-profiles/create", data={
        "provider": "openai_compat", "name": "ai1", "model": "gpt-4o-mini",
        "api_key": "sk-test", "base_url": ""}).status_code == 200
    for name in templates:
        assert client.post("/settings/ai-review-templates", data={
            "name": name, "instruction": f"写一段关于{name}的点评"}).status_code == 200


def test_review_queues_it_and_the_job_id_is_the_one_to_poll(client, monkeypatch):
    """★ 这条钉的是**两种 job 分得清**（`review`/`discover` 都真排队，其余
    cmd 同步跑完回终态 job）：

    `status == "queued"` 且 counts 全是 0（一篇都还没跑）→ `job_id` 要轮询；
    同步那几条回来时 status 已是终态 → `job_id` 是历史记录。两种长一样的话，
    调用方只能靠"我打的是哪条 cmd"去记，而那是文档里的知识，不是回声里的事实。
    """
    token, _url, _lib = _two_works(client, monkeypatch, "ex73")
    _ai_setup(client)

    response = _post(client, token, {"cmd": "review", "dir": "keep"})
    assert response.status_code == 200, response.text
    payload = response.json()
    result = payload["result"]
    assert result["status"] == "queued", result
    assert result["counts"]["done"] == 0 and result["total"] == 1
    #: ★ `job_id` **只在信封上**，不在 result 里——分派器把它 pop 出来了（§70.4）。
    #: 两处都有就是两个住处。
    assert payload["job_id"] is not None and "job_id" not in result

    polled = _get(client, token, {"cmd": "job", "id": str(payload["job_id"])})
    assert polled.status_code == 200, polled.text
    assert polled.json()["result"]["status"] == "queued"


def test_a_synchronous_cmd_reports_a_finished_status(client, monkeypatch):
    """★ 和上面那条配对：同一个 `status` 字段，同步 cmd 回来时**不是** queued。
    少了这一条，「status 永远回 queued」那种退化没人会红。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex74")
    result = _post(client, token, {"cmd": "rm", "dir": "keep"}).json()["result"]
    assert result["status"] != "queued", result
    assert result["counts"]["done"] == 1, result


def test_review_without_an_ai_connection_is_a_conflict_not_a_crash(client, monkeypatch):
    """没配 AI 连接 → 409 + 那句现成的人话，不是 500。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex75")
    response = _post(client, token, {"cmd": "review", "dir": "keep"})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]


def test_review_without_any_template_is_a_conflict_not_a_502(client, monkeypatch):
    """★ 连接有、一个点评模板都没建。页面那条路 2026-10-24 之前整站回 **502**
    （`AiEnrichmentError.status_code` 就是 502），因为没人接这个异常。

    这里刻意**不**把它收进 `errors.as_http`：那个异常有两种含义（LLM 真失败 /
    配置不对），共用一张映射就得给两种含义挑同一个码。在这个调用点上只可能是
    配置——`enqueue_bulk_review` 一次 LLM 都不调。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex76")
    _ai_setup(client, templates=())
    response = _post(client, token, {"cmd": "review", "dir": "keep"})
    assert response.status_code == 409, response.text


def test_review_does_not_overwrite_hand_edited_reviews_by_default(client, monkeypatch):
    """★ 默认 False 是承重的：人工改过的那几段点评被盖掉是**不可撤销**的，
    而「我只是想给这批补个点评」的人不会想到自己顺手毁了之前改过的几段。
    要盖就显式说要盖。"""
    from app.api.v1 import exe as exe_api

    token, _url, _lib = _two_works(client, monkeypatch, "ex78")
    _ai_setup(client)
    captured = {}
    real = exe_api.enqueue_bulk_review

    def _spy(session, **kwargs):
        captured.update(kwargs)
        return real(session, **kwargs)

    monkeypatch.setattr(exe_api, "enqueue_bulk_review", _spy)

    assert _post(client, token, {"cmd": "review", "dir": "keep"}).status_code == 200
    assert captured["overwrite_edited"] is False, captured
    _post(client, token, {"cmd": "review", "dir": "keep", "overwrite": "true"})
    assert captured["overwrite_edited"] is True, captured


def test_review_does_not_take_a_connection_id(client, monkeypatch):
    """★ 用哪个连接由 `default_ai_profile_id` 回答（和网页上那个按钮同一个住处）。
    让调用方传一个内部自增 id，就是"文库 33"那个毛病再犯一次——所以传了要 422，
    不是收下再忽略。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex77")
    _ai_setup(client)
    response = _post(client, token, {"cmd": "review", "dir": "keep", "connection_id": "1"})
    assert response.status_code == 422, response.text


# ── cmd: index ────────────────────────────────────────────────────────────


def test_index_only_queues_it(client, monkeypatch):
    """★ 和 `review` 一样是真排队的 cmd：`status == "queued"`、counts 全 0
    （一篇都还没跑），`job_id` 才是要轮询的那个。这里**不打桩、不建真 PDF**——
    索引跑没跑完不是这一层的判据（那在 `features/pdf_index` 的测试里），
    这一层只钉"排对了队"。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex79")

    response = _post(client, token, {"cmd": "index", "dir": "keep"})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["status"] == "queued", result
    assert result["total"] == 1
    assert result["counts"] == {"total": 1, "done": 0, "skipped": 0, "failed": 0}

    from app.shell.deps import db as db_dep
    from domain.jobs import get_job

    gen = client.app.dependency_overrides[db_dep]()
    session = next(gen)
    bind_test_tenant(session)
    try:
        queued = get_job(session, response.json()["job_id"])
        assert queued.kind == "pdf_index_bulk", queued.kind
    finally:
        gen.close()


def test_index_refuses_a_selection_that_matched_nothing(client, monkeypatch):
    """选中 0 篇 → 400（`enqueue_bulk_index` 的 `ValueError` 经 `as_http` 翻成
    400），不是一条 total=0 的空 job——空 job 的横幅上多一行"索引 0/0"，
    用户看不出发生了什么。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex79b")

    response = _post(client, token, {"cmd": "index", "q": "这个词一篇都不该命中"})
    assert response.status_code == 400, response.text


# ── cmd: merge ──────────────────────────────────────────────────────────────


def _two_dupes(client, monkeypatch, username, *, rich_first=True):
    """两篇近似重复的文献，都在 `dup/` 里，**一篇字段多一篇字段少**。

    为什么要造得不一样：`keep=fullest` 的断言得分辨出"留了全的那篇"和"随便留
    了一篇"——两篇一样全的话这条断言什么都没验证（§63.3 那条形状）。
    """
    from caps.bibformats import Person, Record

    rich = Record(
        title="Dup Study On Insulin", pmid="11", year=2021,
        authors=(Person(family="Zhao", given="Qian"),),
        container_title="Journal of Probes", abstract="An abstract.",
        volume="7", pages="1-9",
    )
    lean = Record(title="Dup study on insulin", pmid="22", year=2021)
    token, url, library_id = setup(
        client, monkeypatch, username=username,
        by_pmid={"11": rich, "22": lean},
    )
    first, second = ("11", "22") if rich_first else ("22", "11")
    _post(client, token, {"cmd": "import", "term": first, "dir": "dup", "create_dir": "true"})
    _post(client, token, {"cmd": "import", "term": second, "dir": "dup"})
    return token, url, library_id


def _ids_in(client, token, **params):
    rows = _get(client, token, {"cmd": "ls", **params}).json()["result"]["items"]
    return [row["id"] for row in rows]


def test_merge_keeps_the_fullest_one_and_really_removes_the_other(client, monkeypatch):
    """★ 闭环：两篇进去、一篇出来，而且留下的是字段多的那篇。"""
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex80")
    before = _ids_in(client, token, dir="dup")
    assert len(before) == 2, before

    response = _post(client, token,
                     {"cmd": "merge", "dir": "dup", "keep": "fullest", "confirm": "true"})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["keep"]["title"] == "Dup Study On Insulin", result
    assert result["dropped"]["title"] == "Dup study on insulin", result
    assert result["keep"]["fields"] > result["dropped"]["fields"], result

    after = _ids_in(client, token, dir="dup")
    assert after == [result["keep"]["id"]], after
    #: 并掉那篇是**彻底**删掉的，不是进回收站——回收站里也不该有它。
    assert result["dropped"]["id"] not in _ids_in(client, token, view="trash")
    assert result["dropped"]["id"] not in _ids_in(client, token, view="all")


def test_merge_moves_the_identifiers_over(client, monkeypatch):
    """★ 合并承诺"信息不因为选了保留哪一条而消失"。这里钉的是**标识符**：被并
    掉那篇的 PMID 22 要落到留下那篇身上。

    怎么验：合并之后再 `import term=22`。判重走的就是标识符，所以它应该**认出
    那是已有的一篇**（`outcome` 不是 `created`、`work_id` 就是留下那篇），而不是
    又建一条。没搬过去的话这一次会建出第二条来——而那正是"合并把 PMID 弄丢了"
    在用户那边的表现形式。
    """
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex81")
    merged = _post(client, token,
                   {"cmd": "merge", "dir": "dup", "keep": "fullest", "confirm": "true"})
    kept = merged.json()["result"]["keep"]["id"]

    again = _post(client, token, {"cmd": "import", "term": "22", "dir": "dup"})
    assert again.status_code == 200, again.text
    item = again.json()["result"]["items"][0]
    assert item["work_id"] == kept, item
    assert item["outcome"] != "created", item
    assert _ids_in(client, token, dir="dup") == [kept]


def test_merge_needs_confirm(client, monkeypatch):
    """不可撤销 → 不给 confirm 一篇都不许动（§10.4）。"""
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex82")
    response = _post(client, token, {"cmd": "merge", "dir": "dup", "keep": "fullest"})
    assert response.status_code == 400, response.text
    assert len(_ids_in(client, token, dir="dup")) == 2, "拦住了就不该少一篇"


def test_merge_refuses_anything_but_exactly_two(client, monkeypatch):
    """★ 选中 1 篇或 3 篇都 400，而且把选中的列出来——否则"选中了 3 篇"这句话
    没法照着改条件。"""
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex83")
    #: 第三篇也进 dup/，于是同一个条件选中 3 篇。
    monkeypatch.setattr(
        "app.api.v1.works.fetch_records_by_pmids",
        lambda *a, **k: {"33": record("33", "Dup third one")},
    )
    _post(client, token, {"cmd": "import", "term": "33", "dir": "dup"})

    three = _post(client, token,
                  {"cmd": "merge", "dir": "dup", "keep": "fullest", "confirm": "true"})
    assert three.status_code == 400, three.text
    detail = three.json()["detail"]
    assert "3 篇" in detail and "Dup third one" in detail, detail

    one = _post(client, token,
                {"cmd": "merge", "q": "third", "keep": "fullest", "confirm": "true"})
    assert one.status_code == 400, one.text
    assert "1 篇" in one.json()["detail"], one.json()["detail"]
    assert len(_ids_in(client, token, dir="dup")) == 3, "两次都该一篇都没动"


def test_merge_refuses_to_guess_when_both_are_equally_full(client, monkeypatch):
    """★ 平局不猜：这一步不可撤销，而两篇一样全的时候"留哪个"真的没有答案。
    报 409 并指出改用 newest/oldest。"""
    token, _url, _lib = setup(
        client, monkeypatch, username="ex84",
        by_pmid={"11": record("11", "Same Fullness A"), "22": record("22", "Same Fullness B")},
    )
    _post(client, token, {"cmd": "import", "term": "11", "dir": "tie", "create_dir": "true"})
    _post(client, token, {"cmd": "import", "term": "22", "dir": "tie"})

    response = _post(client, token,
                     {"cmd": "merge", "dir": "tie", "keep": "fullest", "confirm": "true"})
    assert response.status_code == 409, response.text
    assert "newest" in response.json()["detail"]
    assert len(_ids_in(client, token, dir="tie")) == 2, "没分出来就一篇都不该动"

    #: 同一批文献，换成按入库时间就有答案了——所以上面那个 409 是"这条规则分不
    #: 出来"，不是"这两篇不能合"。
    done = _post(client, token,
                 {"cmd": "merge", "dir": "tie", "keep": "newest", "confirm": "true"})
    assert done.status_code == 200, done.text
    assert done.json()["result"]["keep"]["title"] == "Same Fullness B"


def test_keep_oldest_and_keep_newest_pick_opposite_ends(client, monkeypatch):
    """★ 两个取值一起断言，所以"两个都返回同一篇"这种退化会被咬住。"""
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex85")
    preview = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "oldest"})
    assert preview.status_code == 200, preview.text
    oldest = preview.json()["result"]["would_keep"]["id"]
    newest = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "newest"}
                  ).json()["result"]["would_keep"]["id"]
    assert oldest != newest, (oldest, newest)
    assert {oldest, newest} == set(_ids_in(client, token, dir="dup"))


def test_an_unknown_keep_rule_is_refused(client, monkeypatch):
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex86")
    response = _post(client, token,
                     {"cmd": "merge", "dir": "dup", "keep": "biggest", "confirm": "true"})
    assert response.status_code == 422, response.text
    assert "fullest" in str(response.json()["detail"])


def test_the_get_preview_changes_nothing_and_needs_no_confirm(client, monkeypatch):
    """★ 这条钉的是预演的两个性质：**不改任何东西**，而且**不要 confirm**。

    要 confirm 的话这道闸就不再是"不可撤销的拦一道"，而变成"连看一眼都要勾"
    ——于是人会养成随手带上 `confirm=true` 的习惯，那道闸也就废了。
    """
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex87")
    before = _ids_in(client, token, dir="dup")

    preview = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "fullest"})
    assert preview.status_code == 200, preview.text
    result = preview.json()["result"]
    assert result["dry_run"] is True
    assert result["would_keep"]["title"] == "Dup Study On Insulin"
    assert result["would_drop"]["title"] == "Dup study on insulin"
    assert _ids_in(client, token, dir="dup") == before, "预演动了数据"


def test_the_preview_says_the_same_thing_the_real_run_does(client, monkeypatch):
    """★ 预演和真做共用同一段"选哪两篇、留哪一篇"的判断。各写一份的话，预演
    说"会留 A"而真做留了 B，而这个 cmd 不可撤销——那种错只会在事后被发现。"""
    token, _url, _lib = _two_dupes(client, monkeypatch, "ex88")
    preview = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "fullest"}
                   ).json()["result"]
    real = _post(client, token,
                 {"cmd": "merge", "dir": "dup", "keep": "fullest", "confirm": "true"}
                 ).json()["result"]
    assert preview["would_keep"]["id"] == real["keep"]["id"]
    assert preview["would_drop"]["id"] == real["dropped"]["id"]


def test_the_preview_reports_which_side_is_starred(client, monkeypatch):
    """预演要让人看清自己在合什么，收藏是其中一项。

    （这条原来叫"会丢掉的那颗星"——`merge_works` 当时确实不搬 `starred`。
    2026-10-29 那个缺陷修了（收藏取"或"），所以这个字段现在回答的是"哪一篇被
    收藏过"，下面那条端到端的测试钉的才是"星真的跟过去了"。）"""
    token, url, _lib = _two_dupes(client, monkeypatch, "ex89")
    preview = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "fullest"}
                   ).json()["result"]
    doomed = preview["would_drop"]["id"]
    assert preview["would_drop"]["starred"] is False

    starred = client.post(f"{url}works/{doomed}/star", data={"starred": "true"})
    assert starred.status_code in (200, 302, 303), starred.text
    again = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "fullest"}
                 ).json()["result"]
    assert again["would_drop"]["starred"] is True, again


def test_merging_through_the_endpoint_carries_the_star_over(client, monkeypatch):
    """★ 端到端：收藏的是**被并掉**那一篇，合完留下那篇要是收藏的。

    钉在这一层而不是只钉 `features/dedupe_review`，因为这是用户真会走的那条路
    （他收藏的往往正是重复的那一条——那条先导进来、他读过了）。"""
    token, url, _lib = _two_dupes(client, monkeypatch, "ex89b")
    preview = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "fullest"}
                   ).json()["result"]
    doomed, survivor = preview["would_drop"]["id"], preview["would_keep"]["id"]
    client.post(f"{url}works/{doomed}/star", data={"starred": "true"})

    done = _post(client, token,
                 {"cmd": "merge", "dir": "dup", "keep": "fullest", "confirm": "true"})
    assert done.status_code == 200, done.text
    assert done.json()["result"]["keep"]["id"] == survivor
    assert done.json()["result"]["keep"]["starred"] is True, done.json()["result"]


def test_the_help_says_merge_has_a_dry_run(client, monkeypatch):
    """「有哪些 cmd」那个出口要完整：一条 cmd 有只读预演这件事也得在表里说。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex90")
    listed = {row["name"]: row for row in _get(client, token).json()["result"]["commands"]}
    assert listed["merge"]["has_preview"] is True
    assert listed["merge"]["needs_confirm"] is True
    #: 配对断言：别的会写的 cmd **没有**预演，所以"所有 cmd 都报有预演"会被咬住。
    assert listed["purge"]["has_preview"] is False
    assert listed["purge"]["method"] == "POST"
    assert listed["merge"]["method"] == "POST（GET 是只读预演）"


# ── cmd: tags ───────────────────────────────────────────────────────────────


def test_tags_lists_names_you_can_paste_straight_into_the_tag_filter(client, monkeypatch):
    """★ 这条把两头接上：列出来 → 立刻拿去筛。

    和 `dirs` 那条（§66.3）同一个理由：`tag=` 这个筛选器要是没有"有哪些值能填"
    的出口，"用名字不用 id"只是把一个猜不出来的数字换成一个猜不出来的字符串。
    """
    token, _url, _lib = _two_works(client, monkeypatch, "ex91")
    _post(client, token, {"cmd": "tag", "dir": "keep", "name": "读过"})

    listed = _get(client, token, {"cmd": "tags"})
    assert listed.status_code == 200, listed.text
    names = [row["name"] for row in listed.json()["result"]]
    assert names == ["读过"], listed.json()["result"]

    #: 原样填回去就能筛到——两头接上了。
    filtered = _get(client, token, {"cmd": "ls", "tag": names[0]})
    assert filtered.status_code == 200, filtered.text
    assert [row["title"] for row in filtered.json()["result"]["items"]] == ["In Keep"]


def test_tags_hides_disabled_ones_unless_asked(client, monkeypatch):
    """★ 停用的默认不列（跟着 `domain.tags.list_tags` 的默认走，那条规则只有一个
    住处），但每条都带 `enabled`，所以"为什么我筛不到它"看一眼就有答案。

    两个方向在同一条测试里：只钉"默认不列"的话，「永远不列」这种退化不会红；
    只钉 `include_disabled=true` 列得出来同理。"""
    token, _url, library_id = _two_works(client, monkeypatch, "ex92")
    _post(client, token, {"cmd": "tag", "dir": "keep", "name": "停用的"})
    tag_id = _get(client, token, {"cmd": "tags"}).json()["result"][0]["id"]
    #: 停用走设置页那条路（`/settings/tags/{id}/toggle`，要 library_id + 目标值）
    #: ——借另一个页面的 UI 布置前置条件，和别处的测试一样。
    off = client.post(f"/settings/tags/{tag_id}/toggle",
                      data={"enabled": "false", "library_id": str(library_id)})
    assert off.status_code in (200, 302, 303), off.text

    assert _get(client, token, {"cmd": "tags"}).json()["result"] == []
    shown = _get(client, token, {"cmd": "tags", "include_disabled": "true"}).json()["result"]
    assert [row["name"] for row in shown] == ["停用的"], shown
    assert shown[0]["enabled"] is False, shown


def test_dirs_does_not_quietly_accept_the_tags_only_switch(client, monkeypatch):
    """★ `include_disabled` 只属于 `tags`。`dirs` 收下再忽略的后果是"我开了啊，
    怎么没列出来"——而那是查不出来的（`cmd=job` 不收 `library` 同一条理由）。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex93")
    assert _get(client, token, {"cmd": "dirs", "include_disabled": "true"}).status_code == 422
    assert _get(client, token, {"cmd": "tags", "include_disabled": "true"}).status_code == 200


def test_tags_only_shows_my_own_librarys_tags(client, monkeypatch):
    """归属校验那道闸——A 不该能列出 B 库里的标签名（§66.4 同一个形状）。"""
    token_a, url_a, lib_a = _two_works(client, monkeypatch, "ex94")
    _post(client, token_a, {"cmd": "tag", "dir": "keep", "name": "甲的标签"})
    client.post("/logout")

    token_b, _url_b, _lib_b = _two_works(client, monkeypatch, "ex95")
    assert _get(client, token_b, {"cmd": "tags"}).json()["result"] == []
    assert _get(client, token_b, {"cmd": "tags", "library": str(lib_a)}).status_code == 404


# ── cmd: cite ───────────────────────────────────────────────────────────────


def test_cite_uses_my_default_style_when_i_dont_say_one(client, monkeypatch):
    """★ 用户 2026-10-29：「style 可以设置，不设置就用默认的」。

    两个方向在同一条测试里：换了设置里的默认之后回声要跟着变，所以"永远用
    代码里那个默认值"这种退化会被咬住。而 `style` **要回出去**——用了哪个默认
    必须说出来，否则换了设置之后输出变了而没人知道为什么。
    """
    token, _url, _lib = _two_works(client, monkeypatch, "ex100")

    first = _get(client, token, {"cmd": "cite", "dir": "keep"})
    assert first.status_code == 200, first.text
    assert first.json()["result"]["style"] == "apa", first.json()["result"]
    assert first.json()["result"]["items"][0]["cite"], "引用串是空的"

    assert client.post("/settings/citation-style",
                       data={"style": "vancouver"}).status_code == 200
    again = _get(client, token, {"cmd": "cite", "dir": "keep"})
    assert again.json()["result"]["style"] == "vancouver", again.json()["result"]
    #: 显式给的那个压过默认——否则 `style=` 这个参数等于没有。
    explicit = _get(client, token, {"cmd": "cite", "dir": "keep", "style": "apa"})
    assert explicit.json()["result"]["style"] == "apa"


def test_cite_can_give_keys_and_a_latex_command(client, monkeypatch):
    """★ 三种 output 是三个不同的问题。key 和 latex 一起断言：latex 里必须就是
    那几个 key，所以"latex 自己另算一套 key"会被咬住。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex101")
    keys = _get(client, token, {"cmd": "cite", "dir": "keep", "output": "key"})
    assert keys.status_code == 200, keys.text
    key = keys.json()["result"]["items"][0]["key"]
    assert key, keys.json()

    latex = _get(client, token, {"cmd": "cite", "dir": "keep", "output": "latex"})
    assert latex.status_code == 200, latex.text
    assert latex.json()["result"]["latex"] == f"\\cite{{{key}}}", latex.json()["result"]


def test_an_unknown_cite_output_is_refused(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex102")
    bad = _get(client, token, {"cmd": "cite", "dir": "keep", "output": "mla"})
    assert bad.status_code == 422, bad.text
    assert "text" in str(bad.json()["detail"])


# ── cmd: export ─────────────────────────────────────────────────────────────


def test_export_hands_back_the_file_itself_not_a_json_envelope(client, monkeypatch):
    """★ 整张表唯一不走信封的一条（用户 2026-10-29 问「export 直接返回打包的
    东西么」→ 是）。三件事一起钉：正文是真的 BibTeX、媒体类型不是 JSON、
    `Content-Disposition` 带文件名（于是 `curl -OJ` 能直接落地）。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex103")
    response = _get(client, token, {"cmd": "export", "dir": "keep", "format": "bibtex"})

    assert response.status_code == 200, response.text
    assert response.text.lstrip().startswith("@"), response.text[:120]
    assert "In Keep" in response.text
    assert "application/json" not in response.headers.get("content-type", "")
    assert "filename=\"library.bib\"" in response.headers.get("content-disposition", "")
    #: 信封的字段一个都不该出现——出现了就说明它又被包回去了。
    assert '"ok"' not in response.text and '"cmd"' not in response.text


def test_export_with_attachments_is_a_zip(client, monkeypatch):
    """`attachments=true` 换一种形状：zip 的头四个字节是 PK\x03\x04。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex104")
    response = _get(client, token,
                    {"cmd": "export", "dir": "keep", "format": "bibtex",
                     "attachments": "true"})
    assert response.status_code == 200, response.text
    assert response.content[:4] == b"PK\x03\x04", response.content[:20]
    assert response.headers.get("content-type") == "application/zip"


def test_export_refuses_a_format_it_cannot_write(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex105")
    bad = _get(client, token, {"cmd": "export", "dir": "keep", "format": "endnote"})
    assert bad.status_code == 422, bad.text
    assert "bibtex" in str(bad.json()["detail"])


def test_the_help_says_which_cmd_hands_back_a_file(client, monkeypatch):
    """「这条 cmd 回什么形状」要在表里，不在文档里。配对断言，所以"全都报 file"
    或者"全都报 json"两种退化都会被咬住。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex106")
    listed = {row["name"]: row for row in _get(client, token).json()["result"]["commands"]}
    assert listed["export"]["returns"] == "file"
    assert listed["cite"]["returns"] == "json"


# ── cmd: note / note-set ────────────────────────────────────────────────────


def test_note_round_trips_by_pmid(client, monkeypatch):
    """★ 用户 2026-10-29：「note 指明文章都先调用搜索功能（title 或者 pubmedid）」。
    纯数字当 PMID——和 `cmd=import` 共用 `item_type_of` 那个判断。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex107")
    assert _get(client, token, {"cmd": "note", "term": "1"}).json()["result"]["note"] is None

    written = _post(client, token, {"cmd": "note-set", "term": "1", "text": "读完了，有用"})
    assert written.status_code == 200, written.text
    assert written.json()["result"]["note"] == "读完了，有用"
    read_back = _get(client, token, {"cmd": "note", "term": "1"})
    assert read_back.json()["result"]["note"] == "读完了，有用"
    assert read_back.json()["result"]["title"] == "In Keep"


def test_note_can_point_by_title_too(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex108")
    response = _get(client, token, {"cmd": "note", "term": "In Keep"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["title"] == "In Keep"


def test_note_refuses_a_title_that_points_at_more_than_one(client, monkeypatch):
    """★ 指不到唯一一篇就 400 **并把命中的列出来**——"指到了别的一篇"要等用户
    发现笔记写错了地方才知道，而那时候已经写下去了。"""
    token, _url, _lib = setup(
        client, monkeypatch, username="ex109",
        by_pmid={"1": record("1", "Shared Prefix One"), "2": record("2", "Shared Prefix Two")},
    )
    _post(client, token, {"cmd": "import", "term": "1"})
    _post(client, token, {"cmd": "import", "term": "2"})

    response = _get(client, token, {"cmd": "note", "term": "Shared Prefix"})
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "2 篇" in detail and "Shared Prefix One" in detail, detail


def test_note_by_an_unknown_pmid_is_a_404(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex110")
    assert _get(client, token, {"cmd": "note", "term": "999999"}).status_code == 404


def test_an_empty_note_text_deletes_the_note(client, monkeypatch):
    token, _url, _lib = _two_works(client, monkeypatch, "ex111")
    _post(client, token, {"cmd": "note-set", "term": "1", "text": "先写一句"})
    cleared = _post(client, token, {"cmd": "note-set", "term": "1", "text": ""})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["result"]["note"] is None
    assert _get(client, token, {"cmd": "note", "term": "1"}).json()["result"]["note"] is None


def test_reading_a_note_may_use_get_but_writing_one_may_not(client, monkeypatch):
    """★ 读写分成两条 cmd 的理由就是这一条：`writes` 决定能不能走 GET，而一条
    cmd 只有一个 `writes`。合成一条的话要么读也得 POST，要么一条会写库的 cmd
    被放开了 GET——而 GET 会被预取、被重试、被 `<img src>` 触发。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex112")
    assert _get(client, token, {"cmd": "note", "term": "1"}).status_code == 200
    blocked = _get(client, token, {"cmd": "note-set", "term": "1", "text": "x"})
    assert blocked.status_code == 405, blocked.text
    assert _get(client, token, {"cmd": "note", "term": "1"}).json()["result"]["note"] is None


# ── cmd: rename-files / proxy-test / mail-test ──────────────────────────────


def test_rename_files_needs_confirm_then_queues_a_job(client, monkeypatch):
    """全账号批量改名：技术上可撤销（原名在 `original_filename` 里），但界面上
    没有"撤销"按钮，所以仍然要勾一道（和设置页那个按钮同一条理由，§60.2）。"""
    token, _url, _lib = _two_works(client, monkeypatch, "ex113")
    assert _post(client, token, {"cmd": "rename-files"}).status_code == 400

    queued = _post(client, token, {"cmd": "rename-files", "confirm": "true"})
    assert queued.status_code == 200, queued.text
    assert queued.json()["result"]["status"] == "queued"
    job_id = queued.json()["job_id"]
    assert job_id is not None
    assert _get(client, token, {"cmd": "job", "id": str(job_id)}
                ).json()["result"]["status"] == "queued"


def test_proxy_test_says_what_is_missing_instead_of_pretending(client, monkeypatch):
    """没填代理地址时回一句人话，不是 500，也不是假装开始测了。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex114")
    response = _post(client, token, {"cmd": "proxy-test"})
    assert response.status_code == 200, response.text
    assert "代理地址" in response.json()["result"]["message"], response.json()


def test_mail_test_without_any_profile_is_a_conflict(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex115")
    response = _post(client, token, {"cmd": "mail-test"})
    assert response.status_code == 409, response.text
    assert "设置页" in response.json()["detail"]


def test_mail_test_lists_your_profiles_when_the_name_is_wrong(client, monkeypatch):
    """★ 报错要能自教（§66.1）。刻意**不测**连通的那一路：那会真去连一个 SMTP
    服务器。不发信这件事由 `adapters/delivery/smtp.check` 定，这一层不绕过。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex116")
    made = client.post("/settings/mail-profiles", data={
        "name": "组里的邮箱", "host": "127.0.0.1", "port": "9",
        "security": "none", "username": "", "password": "",
        "from_address": "probe@example.org", "from_name": ""})
    assert made.status_code in (200, 302, 303), made.text

    response = _post(client, token, {"cmd": "mail-test", "name": "打错的名字"})
    assert response.status_code == 404, response.text
    assert "组里的邮箱" in response.json()["detail"], response.json()["detail"]


# ── cmd: intents / discover ─────────────────────────────────────────────────


def test_intents_lists_names_you_can_paste_into_discover(client, monkeypatch):
    """和 `dirs`/`tags`/`libs` 同一类：「那个参数能填什么」。没有它的话
    `discover` 就得收一个内部自增 `intent_id`。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex117")
    assert _get(client, token, {"cmd": "intents"}).json()["result"] == []

    made = client.post("/settings/intents/create", data={
        "name": "AD 药物重定位", "question_text": "阿尔茨海默的药物重定位有什么新进展"})
    assert made.status_code in (200, 302, 303), made.text

    listed = _get(client, token, {"cmd": "intents"})
    assert listed.status_code == 200, listed.text
    assert [row["name"] for row in listed.json()["result"]] == ["AD 药物重定位"]
    assert listed.json()["result"][0]["enabled"] is True

    #: ★ **第二个账号是承重的**：第一个注册出来的账号 id 恰好是 1，所以"把
    #: account_id 写死成 1"这种变异在只有一个账号的固件里和正确实现**结果一样**
    #: ——那条断言什么都没验证（§66.2 同一个形状）。B 必须看不到 A 的意图。
    client.post("/logout")
    token_b, _url_b, _lib_b = setup(client, monkeypatch, username="ex117b")
    assert _get(client, token_b, {"cmd": "intents"}).json()["result"] == []


def test_discover_lists_my_intents_when_the_name_is_wrong(client, monkeypatch):
    """两种情况一起钉：一个意图都没有时说"一个都没有"，有了之后把名字列出来。
    只钉一种的话，「报错永远是同一句」这种退化不会红。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex118")
    empty = _post(client, token, {"cmd": "discover", "intent": "随便"})
    assert empty.status_code == 404, empty.text
    assert "一个都没有" in empty.json()["detail"], empty.json()["detail"]

    client.post("/settings/intents/create",
                data={"name": "我的意图", "question_text": "问题是什么"})
    again = _post(client, token, {"cmd": "discover", "intent": "随便"})
    assert again.status_code == 404, again.text
    assert "我的意图" in again.json()["detail"], again.json()["detail"]


def _openai_query_transport(query: str, rationale: str = "因为这是核心关键词"):
    content = json.dumps({"query": query, "rationale": rationale})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def test_mkintent_creates_and_compiles(client, monkeypatch):
    """建意图顺手编译——不然建完还要再打一条命令才能跑。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119a")
    _ai_setup(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = (
        lambda: _openai_query_transport("CRISPR in vivo delivery")
    )
    try:
        response = _post(client, token, {
            "cmd": "mkintent", "name": "我的意图", "question": "CRISPR 体内递送的最新进展",
        })
    finally:
        del client.app.dependency_overrides[ai_llm_transport_dependency]
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["compile_status"] == "ready", result
    assert result["query"] == "CRISPR in vivo delivery", result

    listed = _get(client, token, {"cmd": "intents"}).json()["result"]
    assert [row["name"] for row in listed] == ["我的意图"]


def test_mkintent_without_ai_profile_still_creates_but_reports_skipped(client, monkeypatch):
    """没配 AI 连接、没配 Telegram 目的地时意图照样建出来——两步都只是跳过，
    回声里说清楚为什么，不是建了一半又报错回滚。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119b")

    response = _post(client, token, {"cmd": "mkintent", "name": "我的意图", "question": "问题"})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["compile_status"] == "skipped"
    assert result["follows_default"] is True and result["destinations"] == []

    listed = _get(client, token, {"cmd": "intents"}).json()["result"]
    assert [row["name"] for row in listed] == ["我的意图"]
    assert listed[0]["follows_default"] is True


def test_mkintent_does_not_touch_telegram_the_topic_is_made_on_first_push(client, monkeypatch):
    """话题懒创建：建意图时一次 Telegram 请求都不发（默认传输是确定性 503，发了就会失败）。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119f")
    _telegram_setup(client, token)
    response = _post(client, token, {"cmd": "mkintent", "name": "我的意图", "question": "问题"})
    assert response.status_code == 200, response.text
    assert "telegram_topic_status" not in response.json()["result"]
    assert _get(client, token, {"cmd": "intents"}).json()["result"][0]["follows_default"] is True


def test_mkintent_sets_a_default_daily_schedule(client, monkeypatch):
    """★ 用户要求"REST API 添加的时候自动给个更新时间，每天"——建完就有
    调度，不用再去设置页手动配一次，否则这个意图永远不会自动跑。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119g")

    response = _post(client, token, {"cmd": "mkintent", "name": "我的意图", "question": "问题"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["schedule_cron"] == "0 1 * * *"

    listed = _get(client, token, {"cmd": "intents"}).json()["result"]
    assert listed[0]["schedule_cron"] == "0 1 * * *"
    assert listed[0]["schedule_enabled"] is True


def test_mkintent_defaults_to_literature_only(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex119h")

    response = _post(client, token, {"cmd": "mkintent", "name": "我的意图", "question": "问题"})
    assert response.json()["result"]["search_kinds"] == ["literature"]

    listed = _get(client, token, {"cmd": "intents"}).json()["result"]
    assert listed[0]["search_kinds"] == ["literature"]


def test_mkintent_accepts_multiple_search_kinds(client, monkeypatch):
    """★ 用户要求"这个 intent 要加一个启用哪个搜索类型的复选框"——REST 这边
    对应的是可重复的 `search_kinds` 参数。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119i")

    response = _post(client, token, {
        "cmd": "mkintent", "name": "我的意图", "question": "问题",
        "search_kinds": ["literature", "grant"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["result"]["search_kinds"] == ["literature", "grant"]

    listed = _get(client, token, {"cmd": "intents"}).json()["result"]
    assert listed[0]["search_kinds"] == ["literature", "grant"]


def test_mkintent_rejects_unknown_search_kind(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex119j")

    response = _post(client, token, {
        "cmd": "mkintent", "name": "我的意图", "question": "问题", "search_kinds": ["preprint"],
    })
    assert response.status_code == 400, response.text


def test_mkintent_rejects_duplicate_name(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex119c")
    assert _post(client, token, {"cmd": "mkintent", "name": "重名", "question": "a"}).status_code == 200
    dup = _post(client, token, {"cmd": "mkintent", "name": "重名", "question": "b"})
    assert dup.status_code == 400, dup.text


def test_discover_without_ai_profile_is_409(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex119d")
    client.post("/settings/intents/create",
                data={"name": "没配AI", "question_text": "问题"})
    response = _post(client, token, {"cmd": "discover", "intent": "没配AI"})
    assert response.status_code == 409, response.text
    assert "AI" in response.json()["detail"], response.json()["detail"]


def test_discover_queues_a_job_once_the_intent_is_ready(client, monkeypatch):
    """★ `discover` 现在是真排队：拿到的是一个 `queued` 的 job_id，不是一个
    "跑完了找到几篇"的同步结果。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119e")
    _ai_setup(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = (
        lambda: _openai_query_transport("CRISPR in vivo delivery")
    )
    try:
        made = _post(client, token, {"cmd": "mkintent", "name": "我的意图", "question": "问题"})
    finally:
        del client.app.dependency_overrides[ai_llm_transport_dependency]
    assert made.json()["result"]["compile_status"] == "ready", made.json()

    response = _post(client, token, {"cmd": "discover", "intent": "我的意图"})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["result"] == {"intent": "我的意图"}
    assert payload["job_id"] is not None

    polled = _get(client, token, {"cmd": "job", "id": str(payload["job_id"])})
    assert polled.json()["result"]["status"] == "queued"


def test_discover_refuses_an_intent_with_no_compiled_query(client, monkeypatch):
    """★ 刚建的意图还没编译出检索式 → 409（请求没错，是这条意图**当前的状态**
    和它冲突），不是 500，也不是"排进队列但什么都没找到"。

    先配一条 AI 连接，不然这条 409 会被"这个账号没配 AI 连接"那条更早的检查
    挡住——那样这条测试其实什么都没验到还没编译这件事。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex119")
    client.post("/settings/ai-profiles/create", data={
        "provider": "openai_compat", "name": "测试连接", "model": "gpt-4o-mini", "api_key": "sk-test",
    })
    client.post("/settings/intents/create",
                data={"name": "还没编译", "question_text": "问题"})
    response = _post(client, token, {"cmd": "discover", "intent": "还没编译"})
    assert response.status_code == 409, response.text
    assert "检索式" in response.json()["detail"], response.json()["detail"]


# ── cmd: mktopic ─────────────────────────────────────────────────────────────


def _telegram_setup(client, token, *, chat_id="12345", bot_token="bot-token-abc"):
    """配一条 Telegram 目的地——走浏览器扩展那条配置入口（`POST
    /telegram/destinations`），和真实配置路径一致（网页设置页没有这个分区，
    见 `app/api/extension/telegram.py` 文件头）。"""
    response = client.post(
        "/api/extension/telegram/destinations",
        json={"name": "", "chat_id": chat_id, "thread_id": None, "bot_token": bot_token},
        headers={"X-Api-Key": token},
    )
    assert response.status_code == 200, response.text


def _create_forum_topic_transport(message_thread_id=99):
    def handler(request: httpx.Request) -> httpx.Response:
        assert "createForumTopic" in str(request.url), request.url
        return httpx.Response(200, json={"ok": True, "result": {
            "message_thread_id": message_thread_id, "name": "话题", "icon_color": 0,
        }})

    return httpx.MockTransport(handler)


def test_mktopic_creates_a_topic_and_persists_thread_id(client, monkeypatch):
    """建话题成功就把 `message_thread_id` 存回这个意图——之后 `discover` 推送
    才知道该发到哪个话题。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex120a")
    _telegram_setup(client, token)
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})

    client.app.dependency_overrides[telegram_transport_dependency] = (
        lambda: _create_forum_topic_transport(99)
    )
    try:
        response = _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    finally:
        del client.app.dependency_overrides[telegram_transport_dependency]
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result == {"intent": "我的意图", "topics": [
        {"destination": "12345", "thread_id": 99, "created": True}]}


def test_mktopic_is_idempotent_once_already_set(client, monkeypatch):
    """已经建过话题就直接回现成的那个值，不重新建——不打桩也能跑通，
    因为根本不该再碰网络。"""
    token, _url, _lib = setup(client, monkeypatch, username="ex120b")
    _telegram_setup(client, token)
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})

    client.app.dependency_overrides[telegram_transport_dependency] = (
        lambda: _create_forum_topic_transport(99)
    )
    try:
        first = _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    finally:
        del client.app.dependency_overrides[telegram_transport_dependency]
    assert first.json()["result"]["topics"][0]["created"] is True

    #: 第二次故意**不覆盖** `telegram_transport`——默认值是确定性 503，真的
    #: 发了网络请求的话这次就会报 `TelegramError`，而不是直接回现成的值。
    second = _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    assert second.status_code == 200, second.text
    assert second.json()["result"]["topics"] == [{"destination": "12345", "thread_id": 99, "created": False}]


def test_mktopic_without_telegram_destination_is_409(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex120c")
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})

    response = _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    assert response.status_code == 409, response.text


def test_mktopic_unknown_intent_is_404(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex120d")
    response = _post(client, token, {"cmd": "mktopic", "intent": "不存在"})
    assert response.status_code == 404, response.text


# ── cmd: dups / dismiss ─────────────────────────────────────────────────────


def _same_title_pair(client, monkeypatch, username):
    """两篇**标题年份一样**的文献 → 导入时会落一条"像重复"的候选。

    不给它们 doi/pmid 之外的共同标识符：标识符相同会被直接合并（那是另一条
    路），而这里要的正是"系统只是觉得像、要人来判断"那种。
    """
    token, url, library_id = setup(
        client, monkeypatch, username=username,
        by_pmid={"1": record("1", "Exactly The Same Title", year=2021),
                 "2": record("2", "Exactly The Same Title", year=2021)},
    )
    _post(client, token, {"cmd": "import", "term": "1", "dir": "dup", "create_dir": "true"})
    _post(client, token, {"cmd": "import", "term": "2", "dir": "dup"})
    return token, url, library_id


def test_dups_gives_a_handle_you_can_dismiss_with(client, monkeypatch):
    """★ 两头接上：列出来 → 原样把 `pair` 填进 `dismiss` → 这一对不再出现。

    `pair` 是上一条回应刚给的 handle（和 `cmd=job&id=` 同一个形状），所以这种
    内部 id 不犯「文库 33」那个毛病——不用事先记。
    """
    token, _url, _lib = _same_title_pair(client, monkeypatch, "ex120")

    listed = _get(client, token, {"cmd": "dups"})
    assert listed.status_code == 200, listed.text
    pairs = listed.json()["result"]
    assert len(pairs) == 1, pairs
    assert pairs[0]["reason"], "没说为什么像重复"
    both = {pairs[0]["a"]["id"], pairs[0]["b"]["id"]}
    assert both == set(_ids_in(client, token, dir="dup")), pairs

    done = _post(client, token, {"cmd": "dismiss", "pair": str(pairs[0]["pair"])})
    assert done.status_code == 200, done.text
    assert done.json()["result"]["counts"]["done"] == 1, done.text
    assert _get(client, token, {"cmd": "dups"}).json()["result"] == []
    #: ★ 两篇都还在——驳回不动数据，只是不再提示。
    assert set(_ids_in(client, token, dir="dup")) == both


def test_dups_only_shows_my_own_librarys_pairs(client, monkeypatch):
    """★ 归属那道闸。**第二个账号是承重的**：第一个注册出来的库 id 恰好是 1，
    所以"把 library_id 写死成 1"这种变异在只有一个账号的固件里和正确实现结果
    一样——那条断言什么都没验证（§66.2 / §74.5 同一个形状，这是第三次栽）。"""
    token_a, _url_a, lib_a = _same_title_pair(client, monkeypatch, "ex125")
    assert len(_get(client, token_a, {"cmd": "dups"}).json()["result"]) == 1
    client.post("/logout")

    token_b, _url_b, _lib_b = setup(client, monkeypatch, username="ex126")
    assert _get(client, token_b, {"cmd": "dups"}).json()["result"] == []
    assert _get(client, token_b, {"cmd": "dups", "library": str(lib_a)}).status_code == 404


def test_dismiss_describes_both_sides_the_way_merge_does(client, monkeypatch):
    """★ 同一篇文献在 `dups` 和 `merge` 的回声里必须长一样（共用
    `_merge_side`）。各写一套字段的话，两条 cmd 对同一篇的描述会慢慢长歪。"""
    token, _url, _lib = _same_title_pair(client, monkeypatch, "ex121")
    side = _get(client, token, {"cmd": "dups"}).json()["result"][0]["a"]
    #: 这一对标题年份一样 → `fullest` 分不出来，所以预演用 oldest。
    preview = _get(client, token, {"cmd": "merge", "dir": "dup", "keep": "oldest"}
                   ).json()["result"]["would_keep"]
    assert set(side) == set(preview), (sorted(side), sorted(preview))


def test_dismiss_refuses_a_pair_that_is_not_a_number(client, monkeypatch):
    token, _url, _lib = _same_title_pair(client, monkeypatch, "ex122")
    bad = _post(client, token, {"cmd": "dismiss", "pair": "第一对"})
    assert bad.status_code == 422, bad.text
    assert "cmd=dups" in bad.json()["detail"]


def test_dismissing_someone_elses_pair_fails_without_touching_it(client, monkeypatch):
    """★ 归属：B 拿着 A 那一对的 pair id 也驳不掉（`bulk_dismiss_candidates`
    自己按库过滤，所以这里钉的是"库 id 来自我的账号"这一步）。"""
    token_a, _url_a, _lib_a = _same_title_pair(client, monkeypatch, "ex123")
    pair_id = _get(client, token_a, {"cmd": "dups"}).json()["result"][0]["pair"]
    client.post("/logout")

    token_b, _url_b, _lib_b = setup(client, monkeypatch, username="ex124")
    attempt = _post(client, token_b, {"cmd": "dismiss", "pair": str(pair_id)})
    assert attempt.status_code == 200, attempt.text
    assert attempt.json()["result"]["counts"]["failed"] == 1, attempt.text

    #: A 那一对还在（没被 B 驳掉）。**不用重新登录**：令牌是按账号认的，和当前
    #: 这个 cookie 会话无关——第一版在这儿写了 `register(...)` 想"切回 A"，
    #: 那不是登录，而且撞上"用户名已被占用"，测试当场红。
    assert len(_get(client, token_a, {"cmd": "dups"}).json()["result"]) == 1


# ── level（Telegram 命令机器人按它决定直接跑还是先确认）──────────────────────


def test_help_gives_every_cmd_a_level_derived_from_writes_and_confirm(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="lv1")
    listed = {row["name"]: row for row in _get(client, token).json()["result"]["commands"]}
    assert all(row["level"] in ("read", "write", "irreversible") for row in listed.values())
    assert {n for n, r in listed.items() if r["level"] == "irreversible"} == {
        "rmdir", "purge", "rename-files", "merge", "rooms-rm", "backup-import", "backup-rm", "delete"}
    assert listed["ls"]["level"] == "read" and listed["import"]["level"] == "write"
    assert listed["chat"]["level"] == "write" and listed["chattag"]["level"] == "write"
    for row in listed.values():  # 不另存一份：level 和 writes/needs_confirm 永远对得上
        assert (row["level"] == "irreversible") == row["needs_confirm"]
        assert (row["level"] == "read") == (not row["writes"])


# ── cmd: chat / chatend ────────────────────────────────────────────────────


def _chat_transport(*replies: str):
    """每次 LLM 请求依次回一条 JSON 内容。`chat` 对没有全文索引的文献只发一次请求。"""
    bodies = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": bodies.pop(0)}}]})

    return httpx.MockTransport(handler)


def _with_ai(client, transport):
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: transport


def _unwith_ai(client):
    client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)


def _imported_work(client, token, monkeypatch=None):
    out = _post(client, token, {"cmd": "import", "term": "1001"})
    assert out.status_code == 200, out.text
    return out.json()["result"]["items"][0]["work_id"]


def test_chat_new_thread_then_continue_and_end_writes_note(client, monkeypatch):
    token, url, _lib = setup(client, monkeypatch, username="ch1",
                             by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    _ai_setup(client)
    work_id = _imported_work(client, token)

    _with_ai(client, _chat_transport(json.dumps({"answer": "第一轮回答"}),
                                     json.dumps({"answer": "第二轮回答"})))
    try:
        first = _post(client, token, {"cmd": "chat", "term": "1001", "text": "它是做什么的？"})
        assert first.status_code == 200, first.text
        r1 = first.json()["result"]
        assert r1["answer"] == "第一轮回答" and r1["role"] == "assistant" and r1["title"]
        thread_id = r1["thread_id"]

        second = _post(client, token, {"cmd": "chat", "text": "再说说", "thread_id": thread_id})
        assert second.json()["result"]["thread_id"] == thread_id
        assert second.json()["result"]["answer"] == "第二轮回答"
    finally:
        _unwith_ai(client)

    # 网页聊天页看得到同一场会话（同一张 ChatThread 表）
    page = client.get(f"{url}works/{work_id}/chat", params={"thread_id": thread_id}).text
    assert "第一轮回答" in page and "第二轮回答" in page

    _with_ai(client, _chat_transport(json.dumps(
        {"summary": "讨论了黄芩苷抗凋亡", "tags": ["apoptosis", "baicalin"]})))
    try:
        ended = _post(client, token, {"cmd": "chatend", "thread_id": thread_id})
    finally:
        _unwith_ai(client)
    assert ended.status_code == 200, ended.text
    result = ended.json()["result"]
    assert result["summary"] == "讨论了黄芩苷抗凋亡"
    assert result["suggested_tags"] == ["apoptosis", "baicalin"] and result["note_written"] is True

    note = _get(client, token, {"cmd": "note", "term": "1001", "type": "pmid"}).json()["result"]["note"]
    assert f"【AI 聊文献 · 会话 #{thread_id}】" in note and "讨论了黄芩苷抗凋亡" in note


def test_chatend_appends_to_existing_note_and_is_idempotent(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ch2",
                              by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    _ai_setup(client)
    work_id = _imported_work(client, token)
    _post(client, token, {"cmd": "note-set", "term": "1001", "type": "pmid", "text": "我自己的笔记"})

    _with_ai(client, _chat_transport(json.dumps({"answer": "答"})))
    try:
        thread_id = _post(client, token, {"cmd": "chat", "term": "1001", "text": "问"}
                          ).json()["result"]["thread_id"]
    finally:
        _unwith_ai(client)

    for summary in ("摘要一", "摘要二"):
        _with_ai(client, _chat_transport(json.dumps({"summary": summary, "tags": []})))
        try:
            assert _post(client, token, {"cmd": "chatend", "thread_id": thread_id}).status_code == 200
        finally:
            _unwith_ai(client)

    note = _get(client, token, {"cmd": "note", "term": "1001", "type": "pmid"}).json()["result"]["note"]
    assert note.startswith("我自己的笔记")           # 不覆盖原有笔记
    assert "摘要二" in note and "摘要一" not in note  # 同一会话重复收尾 = 原地换
    assert note.count("【AI 聊文献") == 1


def test_chat_rejects_a_work_from_nowhere_and_someone_elses_thread(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ch3")
    _ai_setup(client)
    assert _post(client, token, {"cmd": "chat", "term": "99999999", "text": "x"}).status_code == 404
    assert _post(client, token, {"cmd": "chat", "text": "x"}).status_code == 400   # 没有 term 也没有 thread_id
    assert _post(client, token, {"cmd": "chat", "thread_id": 1, "text": "x"}).status_code == 404
    assert _post(client, token, {"cmd": "chatend", "thread_id": 1}).status_code == 404
    assert _post(client, token, {"cmd": "chattag", "thread_id": 1, "name": "x"}).status_code == 404


def test_chat_without_ai_profile_is_a_system_message_not_a_crash(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ch4",
                              by_pmid={"1001": record("1001", "T")})
    work_id = _imported_work(client, token)
    out = _post(client, token, {"cmd": "chat", "term": "1001", "text": "hi"})
    assert out.status_code == 200, out.text
    assert out.json()["result"]["role"] == "system"
    assert "AI" in out.json()["result"]["answer"]


def test_chatend_without_ai_profile_is_400(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ch5",
                              by_pmid={"1001": record("1001", "T")})
    work_id = _imported_work(client, token)
    out = _post(client, token, {"cmd": "chat", "term": "1001", "text": "hi"})
    thread_id = out.json()["result"]["thread_id"]
    assert _post(client, token, {"cmd": "chatend", "thread_id": thread_id}).status_code == 400


def test_chattag_tags_exactly_the_chatted_work(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ch6",
                              by_pmid={"1001": record("1001", "Baicalin"), "1002": record("1002", "Baicalin Two")})
    _post(client, token, {"cmd": "import", "term": ["1001", "1002"]})
    out = _post(client, token, {"cmd": "chat", "term": "1001", "text": "hi"})  # 无 AI 连接 → 系统消息，会话照样建
    thread_id = out.json()["result"]["thread_id"]
    tagged = _post(client, token, {"cmd": "chattag", "thread_id": thread_id, "name": ["apoptosis", "baicalin"]})
    assert tagged.status_code == 200, tagged.text
    assert tagged.json()["result"]["tags"] == ["apoptosis", "baicalin"]
    only_first = _get(client, token, {"cmd": "ls", "tag": "apoptosis"}).json()["result"]
    assert [i["title"] for i in only_first["items"]] == ["Baicalin"]


def test_aitag_queues_and_refuses_when_unconfigured(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="at1",
                              by_pmid={"1001": record("1001", "Tag Me")})
    _post(client, token, {"cmd": "import", "term": "1001"})
    # 没配 AI 连接 → 409，不排队
    assert _post(client, token, {"cmd": "aitag", "q": "Tag Me"}).status_code == 409
    # 配了连接但一个标签模板都没有 → 仍然 409（配置错当场报，不排队）
    _ai_setup(client, templates=())
    no_tpl = _post(client, token, {"cmd": "aitag", "q": "Tag Me"})
    assert no_tpl.status_code == 409 and "标签模板" in no_tpl.json()["detail"]
    # 选不中任何东西 → 400
    assert _post(client, token, {"cmd": "aitag", "q": "zzz-no-such"}).status_code == 400
    # 建了标签模板 → 真排队
    assert client.post("/settings/ai-tag-templates", data={
        "name": "按机制", "instruction": "按作用机制打标签"}).status_code == 200
    out = _post(client, token, {"cmd": "aitag", "q": "Tag Me"})
    assert out.status_code == 200, out.text
    assert out.json()["job_id"] is not None and out.json()["result"]["status"] == "queued"


# ── cmd: dests / route / mkintent to= ────────────────────────────────────────

_DISCORD = "discord://123456789012345678/abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"


def _apprise_setup(client, name="我的Discord"):
    from infra.db import SessionFactory  # noqa: F401 — 走设置页路由，和真实配置路径一致
    response = client.post("/settings/telegram/apprise", data={"name": name, "url": _DISCORD})
    assert response.status_code == 200, response.text


def test_dests_lists_destinations_with_service_purposes_and_default(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex121a")
    _telegram_setup(client, token)
    _apprise_setup(client)
    rows = {row["name"]: row for row in _get(client, token, {"cmd": "dests"}).json()["result"]}
    assert rows["12345"]["service"] == "telegram" and rows["12345"]["default_push"] is True
    assert rows["我的Discord"]["service"] == "apprise:discord" and rows["我的Discord"]["purposes"] == ["push"]
    assert _DISCORD not in json.dumps(rows)                       # URL 是密文，不出现在任何回声里


def test_route_sets_and_clears_an_intents_destinations(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex121b")
    _telegram_setup(client, token)
    _apprise_setup(client)
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})

    done = _post(client, token, {"cmd": "route", "intent": "我的意图", "to": ["我的Discord", "12345"]})
    assert done.status_code == 200, done.text
    assert done.json()["result"] == {"intent": "我的意图", "destinations": ["我的Discord", "12345"],
                                     "follows_default": False}
    assert _get(client, token, {"cmd": "intents"}).json()["result"][0]["destinations"] == ["我的Discord", "12345"]

    cleared = _post(client, token, {"cmd": "route", "intent": "我的意图", "to": "default"})
    assert cleared.json()["result"]["follows_default"] is True


def test_route_rejects_an_unknown_destination_and_lists_the_valid_ones(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex121c")
    _telegram_setup(client, token)
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})
    response = _post(client, token, {"cmd": "route", "intent": "我的意图", "to": "不存在"})
    assert response.status_code == 400 and "12345" in response.json()["detail"]


def test_mkintent_to_routes_the_new_intent(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="ex121d")
    _apprise_setup(client)
    response = _post(client, token, {"cmd": "mkintent", "name": "我的意图", "question": "问题",
                                     "to": "我的Discord"})
    assert response.status_code == 200, response.text
    assert response.json()["result"]["destinations"] == ["我的Discord"]


# ── cmd: chatroom / rooms（聊天和意图的话题统一记在 rooms 表）──────────────────


def _delete_topic_transport(*, fail: str | None = None):
    calls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert "deleteForumTopic" in str(request.url), request.url
        calls.append(json.loads(request.content))
        if fail:
            return httpx.Response(400, json={"ok": False, "description": fail})
        return httpx.Response(200, json={"ok": True, "result": True})

    transport = httpx.MockTransport(handler)
    transport.calls = calls  # type: ignore[attr-defined]
    return transport


def _with_telegram(client, transport):
    client.app.dependency_overrides[telegram_transport_dependency] = lambda: transport


def _unwith_telegram(client):
    client.app.dependency_overrides.pop(telegram_transport_dependency, None)


def _chat_with_room(client, token, *, room=85):
    """开一场聊天，并让机器人把它的话题记下来；返回 (thread_id, destination_id)。"""
    _ai_setup(client)
    _imported_work(client, token)
    _with_ai(client, _chat_transport(json.dumps({"answer": "答"})))
    try:
        thread_id = _post(client, token, {"cmd": "chat", "term": "1001", "text": "问"}
                          ).json()["result"]["thread_id"]
    finally:
        _unwith_ai(client)
    destination_id = _get(client, token, {"cmd": "dests"}).json()["result"][0]["id"]
    recorded = _post(client, token, {"cmd": "chatroom", "thread_id": thread_id, "room": room,
                                     "destination": destination_id})
    assert recorded.status_code == 200, recorded.text
    return thread_id, destination_id


def test_rooms_lists_chat_and_intent_topics_together(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="rm1",
                              by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    _telegram_setup(client, token)
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})
    _with_telegram(client, _create_forum_topic_transport(99))
    try:
        _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    finally:
        _unwith_telegram(client)
    thread_id, _dest = _chat_with_room(client, token, room=85)

    rooms = _get(client, token, {"cmd": "rooms"}).json()["result"]["rooms"]
    assert {(r["kind"], r["room"], r["title"]) for r in rooms} == {
        ("intent", 99, "我的意图"), ("chat", 85, f"会话 #{thread_id}")}
    only_chat = _get(client, token, {"cmd": "rooms", "kind": "chat"}).json()["result"]["rooms"]
    assert [r["kind"] for r in only_chat] == ["chat"]


def test_rooms_delete_requires_confirm_then_deletes_the_chat_topic_only(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="rm2",
                              by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    _telegram_setup(client, token)
    thread_id, _dest = _chat_with_room(client, token, room=85)

    refused = _post(client, token, {"cmd": "rooms-rm", "thread_id": thread_id})
    assert refused.status_code == 400 and "confirm" in refused.json()["detail"]

    transport = _delete_topic_transport()
    _with_telegram(client, transport)
    try:
        done = _post(client, token, {"cmd": "rooms-rm", "thread_id": thread_id, "confirm": True})
    finally:
        _unwith_telegram(client)
    assert done.status_code == 200, done.text
    result = done.json()["result"]
    assert [r["room"] for r in result["deleted"]] == [85] and result["failed"] == []
    assert transport.calls == [{"chat_id": "12345", "message_thread_id": 85}]
    assert _get(client, token, {"cmd": "rooms"}).json()["result"]["rooms"] == []
    # 聊天记录本身还在：还能接着问
    assert _post(client, token, {"cmd": "rooms-rm", "thread_id": thread_id, "confirm": True}).status_code == 404


def test_rooms_delete_keeps_the_record_when_telegram_refuses(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="rm3",
                              by_pmid={"1001": record("1001", "Baicalin and apoptosis")})
    _telegram_setup(client, token)
    thread_id, _dest = _chat_with_room(client, token, room=85)

    _with_telegram(client, _delete_topic_transport(fail="Bad Request: not enough rights"))
    try:
        done = _post(client, token, {"cmd": "rooms-rm", "all": True, "confirm": True})
    finally:
        _unwith_telegram(client)
    result = done.json()["result"]
    assert result["deleted"] == [] and "not enough rights" in result["failed"][0]["error"]
    assert len(_get(client, token, {"cmd": "rooms"}).json()["result"]["rooms"]) == 1   # 还在，可重试


def test_rooms_delete_intent_topic_by_name_then_mktopic_recreates_it(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="rm4")
    _telegram_setup(client, token)
    client.post("/settings/intents/create", data={"name": "我的意图", "question_text": "问题"})
    _with_telegram(client, _create_forum_topic_transport(99))
    try:
        _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    finally:
        _unwith_telegram(client)

    _with_telegram(client, _delete_topic_transport())
    try:
        done = _post(client, token, {"cmd": "rooms-rm", "intent": "我的意图", "confirm": True})
    finally:
        _unwith_telegram(client)
    assert done.status_code == 200 and done.json()["result"]["deleted"][0]["room"] == 99

    _with_telegram(client, _create_forum_topic_transport(100))
    try:
        again = _post(client, token, {"cmd": "mktopic", "intent": "我的意图"})
    finally:
        _unwith_telegram(client)
    assert again.json()["result"]["topics"][0] == {"destination": "12345", "thread_id": 100, "created": True}


def test_rooms_rejects_bad_kind_and_unknown_intent(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="rm5")
    assert _get(client, token, {"cmd": "rooms", "kind": "nope"}).status_code == 400
    assert _post(client, token, {"cmd": "rooms-rm", "intent": "没有这个", "confirm": True}).status_code == 404


def test_chatroom_unknown_thread_is_404(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="rm6")
    response = _post(client, token, {"cmd": "chatroom", "thread_id": 999, "room": 1, "destination": 1})
    assert response.status_code == 404


# ── cmd: history ───────────────────────────────────────────────────────────


def test_history_reads_only_my_own_conversation(client, monkeypatch):
    from domain.ai_control import post_agent_message, post_user_text
    token, _url, _lib = setup(client, monkeypatch, username="hist1")
    session = next(client.app.dependency_overrides[db_dependency_for_history]())
    bind_test_tenant(session)
    post_user_text(session, account_id=1, room_id=None, text="帮我查阿尔茨海默的文献")
    post_agent_message(session, account_id=1, room_id=None, text="找到 21 篇")
    session.commit()
    body = _get(client, token, {"cmd": "history", "q": "阿尔茨海默"}).json()["result"]
    assert body["total"] == 1 and body["items"][0]["who"] == "用户"
    assert _get(client, token, {"cmd": "history"}).json()["result"]["total"] == 2
    assert _get(client, token, {"cmd": "history", "limit": 1}).json()["result"]["next_before"] is not None
    register(client, username="hist2", email="hist2@example.org")
    from app.api.v1.tests.helpers import api_token
    assert _get(client, api_token(client), {"cmd": "history"}).json()["result"]["total"] == 0


# ── cmd: chats / chat-log ──────────────────────────────────────────────────


def test_paper_chats_can_be_listed_searched_and_read(client, monkeypatch):
    from domain.chat_threads import append_message, create_thread
    from domain.works import create_work
    token, _url, library_id = setup(client, monkeypatch, username="cl1")
    session = next(client.app.dependency_overrides[db_dependency_for_history]())
    bind_test_tenant(session)
    work = create_work(session, library_id=library_id, title="Cognitive Resilience Paper")
    other = create_work(session, library_id=library_id, title="Unrelated Paper")
    t1 = create_thread(session, work_id=work.id, account_id=1)
    append_message(session, t1.id, role="user", content="主要结果是什么")
    append_message(session, t1.id, role="assistant", content="发现了 12 个韧性相关基因", citations=[{"page": 3}])
    t2 = create_thread(session, work_id=other.id, account_id=1)
    append_message(session, t2.id, role="user", content="随便问问")
    session.commit()

    listed = _get(client, token, {"cmd": "chats"}).json()["result"]
    assert listed["total"] == 2 and {i["paper"] for i in listed["items"]} == {work.title, other.title}
    one = _get(client, token, {"cmd": "chats", "term": work.title}).json()["result"]
    assert [i["thread_id"] for i in one["items"]] == [t1.id] and one["items"][0]["title"] == "主要结果是什么"
    found = _get(client, token, {"cmd": "chats", "q": "韧性"}).json()["result"]
    assert [i["thread_id"] for i in found["items"]] == [t1.id] and "韧性" in found["items"][0]["matches"][0]["text"]
    log = _get(client, token, {"cmd": "chat-log", "thread_id": t1.id}).json()["result"]
    assert [m["who"] for m in log["items"]] == ["user", "assistant"] and log["items"][1]["pages"] == [3]
    register(client, username="cl2", email="cl2@example.org")
    from app.api.v1.tests.helpers import api_token
    stranger = api_token(client)
    assert _get(client, stranger, {"cmd": "chat-log", "thread_id": t1.id}).status_code == 404
    assert _get(client, stranger, {"cmd": "chats"}).json()["result"]["total"] == 0


def test_history_index_then_read_a_segment(client, monkeypatch):
    from domain.ai_control import post_agent_message, post_topic_break, post_user_text
    token, _url, _lib = setup(client, monkeypatch, username="hx1")
    session = next(client.app.dependency_overrides[db_dependency_for_history]())
    bind_test_tenant(session)
    post_user_text(session, account_id=1, room_id=None, text="聊聊认知韧性")
    post_agent_message(session, account_id=1, room_id=None, text="结论在 id=1640 那篇")
    post_topic_break(session, account_id=1)
    post_user_text(session, account_id=1, room_id=None, text="另一件事")
    post_topic_break(session, account_id=1)
    session.commit()
    index = _get(client, token, {"cmd": "history-index"}).json()["result"]
    assert [i["title"] for i in index["items"]] == ["另一件事", "聊聊认知韧性"] and index["items"][1]["work_ids"] == [1640]
    found = _get(client, token, {"cmd": "history-index", "q": "1640"}).json()["result"]
    read = _get(client, token, {"cmd": "history-read", "id": found["items"][0]["id"]}).json()["result"]
    assert [m["who"] for m in read["items"]] == ["用户", "机器人"] and "1640" in read["items"][1]["text"]
    assert _get(client, token, {"cmd": "history-read", "id": 9999}).status_code == 404


# ── cmd: delete / setintent ────────────────────────────────────────────────


def _world(client, monkeypatch, username):
    from domain.folders import ensure_folder_path
    from domain.intents import create_intent
    from domain.tags import create_tag
    from domain.works import create_work
    token, _url, library_id = setup(client, monkeypatch, username=username)
    session = next(client.app.dependency_overrides[db_dependency_for_history]())
    bind_test_tenant(session)
    work = create_work(session, library_id=library_id, title="Deletable Paper")
    create_tag(session, library_id=library_id, name="临时")
    ensure_folder_path(session, library_id=library_id, path="项目/旧的")
    create_intent(session, account_id=1, name="认知韧性", question_text="找认知韧性研究")
    session.commit()
    return token, library_id, session, work


def test_delete_previews_first_and_needs_confirm(client, monkeypatch):
    token, _lib, _session, _work = _world(client, monkeypatch, "del1")
    preview = _get(client, token, {"cmd": "delete", "target": "认知韧性"}).json()["result"]
    assert preview["dry_run"] and preview["kind"] == "intent" and "不可恢复" in preview["effect"]
    assert _post(client, token, {"cmd": "delete", "target": "认知韧性"}).status_code in (400, 409, 422)
    done = _post(client, token, {"cmd": "delete", "target": "认知韧性", "confirm": "true"})
    assert done.status_code == 200 and done.json()["result"]["kind"] == "intent"
    assert _get(client, token, {"cmd": "intents"}).json()["result"] == []


def test_delete_each_kind_and_works_only_go_to_the_trash(client, monkeypatch):
    token, library_id, _session, work = _world(client, monkeypatch, "del2")
    for kind, target in (("tag", "临时"), ("folder", "项目/旧的"), ("work", work.title)):
        response = _post(client, token, {"cmd": "delete", "kind": kind, "target": target, "confirm": "true"})
        assert response.status_code == 200, (kind, response.text)
    trash = _get(client, token, {"cmd": "ls", "view": "trash"}).json()["result"]
    assert [i["title"] for i in trash["items"]] == [work.title]


def test_delete_asks_for_kind_when_ambiguous_and_404_when_nothing(client, monkeypatch):
    from domain.tags import create_tag
    token, library_id, session, _work = _world(client, monkeypatch, "del3")
    create_tag(session, library_id=library_id, name="认知韧性")
    session.commit()
    ambiguous = _get(client, token, {"cmd": "delete", "target": "认知韧性"})
    assert ambiguous.status_code == 409 and "kind=tag" in ambiguous.json()["detail"] and "kind=intent" in ambiguous.json()["detail"]
    assert _get(client, token, {"cmd": "delete", "target": "没有这个东西"}).status_code == 404
    assert _get(client, token, {"cmd": "delete", "target": "x", "kind": "planet"}).status_code == 400


def test_setintent_changes_in_place_and_rejudges_only_the_unimported(client, monkeypatch):
    from domain.intents import is_seen, list_intents, mark_seen, set_seen_outcome
    token, _lib, session, _work = _world(client, monkeypatch, "set1")
    [intent] = list_intents(session, account_id=1)
    for source_id in ("kept", "dropped"):
        mark_seen(session, intent_id=intent.id, source="pubmed", source_id=source_id)
    set_seen_outcome(session, intent_id=intent.id, source="pubmed", source_id="kept", outcome="imported")
    set_seen_outcome(session, intent_id=intent.id, source="pubmed", source_id="dropped", outcome="dismissed")
    session.commit()
    result = _post(client, token, {"cmd": "setintent", "intent": "认知韧性", "question": "只要单细胞研究",
                                   "lookback_days": 30, "cron": "0 8 * * 1"}).json()["result"]
    assert result["question"] == "只要单细胞研究" and result["lookback_days"] == 30
    assert result["schedule_cron"] == "0 8 * * 1" and result["will_rejudge"] == 1
    [after] = list_intents(session, account_id=1)
    assert after.id == intent.id                                    # 原地改，不是删了重建
    assert is_seen(session, intent_id=intent.id, source="pubmed", source_id="kept")
    assert not is_seen(session, intent_id=intent.id, source="pubmed", source_id="dropped")
    assert _post(client, token, {"cmd": "setintent", "intent": "认知韧性"}).status_code == 400
    assert _post(client, token, {"cmd": "setintent", "intent": "认知韧性", "cron": "bad"}).status_code == 400


# ── cmd: screen ────────────────────────────────────────────────────────────


def test_screen_lets_ai_read_abstracts_and_changes_nothing(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="scr1",
                              by_pmid={"1001": record("1001", "Microglial transitions"),
                                       "1002": record("1002", "A cohort study")})
    _ai_setup(client)
    first = _imported_work(client, token)
    second = _post(client, token, {"cmd": "import", "term": "1002"}).json()["result"]["items"][0]["work_id"]
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        content = json.dumps({"items": [{"id": first, "verdict": "yes", "reason": "摘要提到 snRNA-seq"},
                                        {"id": 999999, "verdict": "yes", "reason": "不在范围里的 id 要丢掉"}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    tags_before = _get(client, token, {"cmd": "tags"}).json()["result"]
    _with_ai(client, httpx.MockTransport(handler))
    try:
        response = _get(client, token, {"cmd": "screen", "q": "s", "question": "用了单细胞数据吗"})
    finally:
        _unwith_ai(client)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert [w["id"] for w in result["yes"]] == [first]
    assert result["unjudged"] == [second] and result["read"] == 2      # 模型漏判的如实报告
    assert "An abstract." in sent[0]                                  # 摘要确实给了模型
    assert _get(client, token, {"cmd": "tags"}).json()["result"] == tags_before


def test_screen_needs_a_scope(client, monkeypatch):
    token, _url, _lib = setup(client, monkeypatch, username="scr2")
    _ai_setup(client)
    assert _get(client, token, {"cmd": "screen", "question": "用了单细胞吗"}).status_code == 400


def test_a_chat_about_a_trashed_paper_does_not_break_the_list(client, monkeypatch):
    from domain.chat_threads import append_message, create_thread
    from domain.works import create_work, soft_delete_work
    token, _url, library_id = setup(client, monkeypatch, username="cl2")
    session = next(client.app.dependency_overrides[db_dependency_for_history]())
    kept = create_work(session, library_id=library_id, title="Kept")
    gone = create_work(session, library_id=library_id, title="Gone")
    for work in (kept, gone):
        append_message(session, create_thread(session, work_id=work.id, account_id=1).id, role="user", content="问")
    soft_delete_work(session, gone.id)
    session.commit()

    response = _get(client, token, {"cmd": "chats"})

    assert response.status_code == 200, response.text
    assert [i["paper"] for i in response.json()["result"]["items"]] == ["Kept"]
