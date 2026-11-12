"""POST /api/v1/works —— JSON 批量那条路。

PubMed 那两个调用一律打桩——真打 NCBI 的验证在实跑脚本里（`live_api_pmid.py`），
单元测试要的是**编排**对不对：下标对不对、文件夹路径解析对不对、归属校验在不在。
"""

from app.api.v1.tests.helpers import (
    library_of,
    make_folder,
    record,
    register,
    setup,
    work_ids_on,
)


def _post(client, token, library_id, body):
    return client.post(
        f"/api/v1/libraries/{library_id}/works",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )


def _get_params(client, token, library_id, params):
    """URL 那条路（`/addwork`）。**参数全在 query 里**，没有 body，文库也是
    `?library=`——这条路由刻意不收 `/libraries/{library}/addwork` 那种路径段，
    不然"路径和 query 不一致时听谁的"就得编一个优先级出来。"""
    return client.post(
        "/api/v1/addwork",
        params={"library": str(library_id), **params},
        headers={"Authorization": f"Bearer {token}"},
    )


# ── PMID 那条路 ──────────────────────────────────────────────────────────


def test_a_pmid_becomes_a_work(client, monkeypatch):
    token, url, library_id = setup(
        client, monkeypatch, username="v1a",
        by_pmid={"34069890": record("34069890", "Insulin Resistance")},
    )
    response = _post(client, token, library_id,
                     {"items": [{"type": "pmid", "value": "34069890"}]})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["counts"]["created"] == 1
    item = payload["items"][0]
    assert item["outcome"] == "created"
    assert item["work_id"] is not None
    assert item["pmid"] == "34069890"
    assert "Insulin Resistance" in client.get(url, params={"view": "all"}).text


def test_a_pmid_pubmed_does_not_know_is_reported_not_invented(client, monkeypatch):
    """查不到就是查不到。编一条只有 PMID 的空记录进库，用户以后点开才发现
    里面什么都没有，而请求当时是成功的。"""
    token, url, library_id = setup(client, monkeypatch, username="v1b", by_pmid={})
    response = _post(client, token, library_id,
                     {"items": [{"type": "pmid", "value": "99999999"}]})

    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["outcome"] == "not_found"
    assert item["work_id"] is None
    assert "PMID" in item["reason"]


def test_outcomes_stay_lined_up_with_the_input_when_some_are_missing(client, monkeypatch):
    """★ 这条最承重：只有一部分 PMID 查得到，入库的记录就比输入少，
    `import_parsed_records` 的 outcomes 是**按入库那批**排的。对不齐的症状是
    「第 3 条的 work_id 报到了第 2 条身上」——两条都成功，谁都不会报错。
    """
    token, url, library_id = setup(
        client, monkeypatch, username="v1c",
        by_pmid={
            "11111111": record("11111111", "First Paper"),
            "33333333": record("33333333", "Third Paper"),
        },
    )
    response = _post(client, token, library_id, {"items": [
        {"type": "pmid", "value": "11111111"},
        {"type": "pmid", "value": "22222222"},
        {"type": "pmid", "value": "33333333"},
    ]})

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [i["index"] for i in items] == [0, 1, 2]
    assert [i["outcome"] for i in items] == ["created", "not_found", "created"]
    assert items[1]["work_id"] is None
    assert items[0]["work_id"] != items[2]["work_id"]
    page = client.get(url, params={"view": "all"}).text
    assert "First Paper" in page and "Third Paper" in page


# ── 标题那条路 ───────────────────────────────────────────────────────────


def test_a_title_reports_how_many_hits_it_was_picked_from(client, monkeypatch):
    """命中 1 条是查找，命中两万条是猜——两者都产出一条记录，所以这个数
    必须回出去。"""
    from features.metadata_lookup import TitleMatch

    token, url, library_id = setup(
        client, monkeypatch, username="v1d",
        title_matches={"Defective proteostasis": TitleMatch(
            record=record("36693451", "Defective proteostasis"),
            identifier="36693451", hit_count=1)},
    )
    response = _post(client, token, library_id,
                     {"items": [{"type": "title", "value": "Defective proteostasis"}]})

    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["outcome"] == "created"
    assert item["hit_count"] == 1
    assert item["pmid"] == "36693451"


def test_a_title_with_no_hits_does_not_fall_back_to_a_loose_search(client, monkeypatch):
    """`<标题>[Title]` 回 0 条时报出来。退回自由词搜索会把"找不到"变成
    "给你一篇别的"，而后者是静悄悄写错数据。"""
    token, url, library_id = setup(client, monkeypatch, username="v1e")
    response = _post(client, token, library_id,
                     {"items": [{"type": "title", "value": "No Such Paper Anywhere"}]})

    item = response.json()["items"][0]
    assert item["outcome"] == "not_found"
    assert item["work_id"] is None
    assert item["hit_count"] == 0


# ── 文件夹 ───────────────────────────────────────────────────────────────






def test_a_full_path_puts_the_works_in_that_folder(client, monkeypatch):
    token, url, library_id = setup(
        client, monkeypatch, username="v1f",
        by_pmid={"34069890": record("34069890", "Foldered Paper")},
    )
    f2 = make_folder(client, url, "f2")
    make_folder(client, url, "f1", parent=str(f2))

    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}],
        "dir": "f2/f1",
    })

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["dir_path"] == "f2/f1"
    work_id = payload["items"][0]["work_id"]
    page = client.get(url, params={"view": "all", "folder_id": payload["dir_id"]}).text
    assert str(work_id) in page


def test_a_nested_folder_does_not_answer_to_its_bare_name(client, monkeypatch):
    """★ 用户定的规矩：路径从库根开始。`f2/f1` 存在时传 `f1` 算不匹配。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1g",
        by_pmid={"34069890": record("34069890", "Nope")},
    )
    f2 = make_folder(client, url, "f2")
    make_folder(client, url, "f1", parent=str(f2))

    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}],
        "dir": "f1",
    })

    assert response.status_code == 404, response.text
    assert "f1" in response.json()["detail"]


def test_a_failed_folder_lookup_creates_nothing(client, monkeypatch):
    """文件夹指不到就整条请求不做——把文献建进库但没进文件夹，用户看到
    「成功」却在文件夹里找不到它们，比当场报错糟得多。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1h",
        by_pmid={"34069890": record("34069890", "Must Not Exist")},
    )
    _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}],
        "dir": "nope",
    })

    assert "Must Not Exist" not in client.get(url, params={"view": "all"}).text


def test_folder_and_folder_id_together_is_a_bad_request(client, monkeypatch):
    token, url, library_id = setup(client, monkeypatch, username="v1i")
    f = make_folder(client, url, "f2")
    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "1"}], "dir": "f2", "dir_id": f,
    })
    assert response.status_code == 400


def test_a_folder_id_from_another_library_is_a_404(client, monkeypatch):
    """`get_folder` 只认 folder_id，不核对库归属——这个检查必须在这一层做，
    不然拿着自己的 library_id 加别人的 folder_id 就能往别人的文件夹里塞东西。

    没有"新建文库"的路由（每个账号注册时拿到唯一一个），所以借第二个账号
    来造一个别人的文件夹。
    """
    # ① 先注册 B，在 B 自己的库里建一个文件夹
    register(client, username="v1jb", email="v1jb@example.org")
    other_url, _ = library_of(client)
    victim_folder = make_folder(client, other_url, "别人的文件夹")

    # ② 换成 A（同一个 client，重新登录即换账号）
    token, url, library_id = setup(
        client, monkeypatch, username="v1ja",
        by_pmid={"34069890": record("34069890", "Cross Library")},
    )
    assert url != other_url, "两个账号应该各有一个库"

    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}], "dir_id": victim_folder,
    })

    assert response.status_code == 404, response.text
    assert "Cross Library" not in client.get(url, params={"view": "all"}).text


def test_a_folder_id_that_does_not_exist_is_a_404(client, monkeypatch):
    token, url, library_id = setup(client, monkeypatch, username="v1q")
    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "1"}], "dir_id": 999999,
    })
    assert response.status_code == 404


# ── 门 ───────────────────────────────────────────────────────────────────


def test_no_token_is_401(client, monkeypatch):
    register(client, username="v1k", email="v1k@example.org")
    _, library_id = library_of(client)
    response = client.post(f"/api/v1/libraries/{library_id}/works",
                           json={"items": [{"type": "pmid", "value": "1"}]})
    assert response.status_code == 401


def test_x_api_key_header_works_too(client, monkeypatch):
    """radarr/prowlarr 那种 `X-Api-Key` 也认（curl 顺手），但**只认请求头**
    ——`?apikey=` 会把等于整个账号的 token 写进日志和浏览器历史。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1l",
        by_pmid={"34069890": record("34069890", "Via Api Key")},
    )
    response = client.post(
        f"/api/v1/libraries/{library_id}/works",
        json={"items": [{"type": "pmid", "value": "34069890"}]},
        headers={"X-Api-Key": token},
    )
    assert response.status_code == 200, response.text
    assert response.json()["counts"]["created"] == 1


def test_a_token_in_the_query_string_is_not_accepted(client, monkeypatch):
    token, url, library_id = setup(client, monkeypatch, username="v1m")
    response = client.post(
        f"/api/v1/libraries/{library_id}/works",
        params={"apikey": token},
        json={"items": [{"type": "pmid", "value": "1"}]},
    )
    assert response.status_code == 401


def test_a_library_that_is_not_mine_is_a_404(client, monkeypatch):
    token, url, library_id = setup(client, monkeypatch, username="v1n")
    response = _post(client, token, library_id + 10_000,
                     {"items": [{"type": "pmid", "value": "1"}]})
    assert response.status_code == 404


def test_too_many_items_is_413_and_says_how_many(client, monkeypatch):
    """导入是同步跑的，整段攥着 SQLite 的写锁，所以必须有上限。"""
    from app.api.v1.works import MAX_ITEMS

    token, url, library_id = setup(client, monkeypatch, username="v1o")
    items = [{"type": "pmid", "value": str(i)} for i in range(MAX_ITEMS + 1)]
    response = _post(client, token, library_id, {"items": items})
    assert response.status_code == 413
    assert str(MAX_ITEMS) in response.json()["detail"]


def test_an_unknown_item_type_is_rejected(client, monkeypatch):
    """不认识的 type 报错，不猜。猜的话打错一个字就是整批静悄悄什么都没做。"""
    token, url, library_id = setup(client, monkeypatch, username="v1p")
    response = _post(client, token, library_id,
                     {"items": [{"type": "doi", "value": "10.1/x"}]})
    assert response.status_code == 422


# ── 可发现性：{library} 收名字，GET 把能填的值列出来 ──────────────────────


def test_the_library_can_be_addressed_by_its_name(client, monkeypatch):
    """★ 用户 2026-10-28：「这个里面的 33 是什么? 完全没有规律的 rest url 会
    非常不容易使用」。数字 id 照旧能用，名字也要能用。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1r",
        by_pmid={"34069890": record("34069890", "By Name")},
    )
    name = client.get("/api/v1/exe", params={"cmd": "libs"},
                      headers={"X-Api-Key": token}).json()["result"][0]["name"]

    response = client.post(
        f"/api/v1/libraries/{name}/works",
        json={"items": [{"type": "pmid", "value": "34069890"}]},
        headers={"X-Api-Key": token},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["library_id"] == library_id
    assert payload["library_name"] == name


def test_a_wrong_library_name_says_which_ones_exist(client, monkeypatch):
    """只说"找不到"会让人回去翻网页——而那正是要治的病。"""
    token, url, library_id = setup(client, monkeypatch, username="v1s")
    response = client.post(
        "/api/v1/libraries/没有这个库/works",
        json={"items": [{"type": "pmid", "value": "1"}]},
        headers={"X-Api-Key": token},
    )
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert str(library_id) in detail, f"报错要把我的文库列出来：{detail}"










# ── 不带库段 = 默认库 ────────────────────────────────────────────────────


def test_posting_without_a_library_uses_the_default_one(client, monkeypatch):
    """★ 用户 2026-10-28：「应该就用默认的用户的library / 或者第一个library」。
    `POST /api/v1/works` 不带库段。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1w",
        by_pmid={"34069890": record("34069890", "Default Library")},
    )
    response = client.post(
        "/api/v1/works",
        json={"items": [{"type": "pmid", "value": "34069890"}]},
        headers={"X-Api-Key": token},
    )
    assert response.status_code == 200, response.text
    assert response.json()["library_id"] == library_id
    assert "Default Library" in client.get(url, params={"view": "all"}).text


def test_the_default_library_is_the_same_one_the_web_ui_lands_on(client, monkeypatch):
    """★ 这一条承重：「默认库是哪个」必须只有一个住处。网页 `/library` 重定向
    到的那个库，和 `POST /api/v1/works` 灌进去的那个库，必须是同一个——不然
    用户在网页上看 A 库、脚本往 B 库里灌，而两边都"成功"。
    """
    token, url, library_id = setup(client, monkeypatch, username="v1x")
    landed = str(client.get("/library").url).replace("http://testserver", "")
    assert landed == url

    response = client.post(
        "/api/v1/works", json={"items": [{"type": "pmid", "value": "1"}]},
        headers={"X-Api-Key": token},
    )
    assert response.json()["library_id"] == library_id




def test_another_accounts_real_library_id_is_a_404(client, monkeypatch):
    """★ 这一条比 `library_id + 10_000` 那条承重：那个 id **根本不存在**，所以
    "不核对归属"和"核对了"都会 404，分辨不出来。这里用的是账号 B **真实存在**
    的库 id——不核对归属的话 A 就能往 B 的库里灌文献。
    """
    register(client, username="v1zb", email="v1zb@example.org")
    other_url, other_library_id = library_of(client)

    token, url, library_id = setup(
        client, monkeypatch, username="v1za",
        by_pmid={"34069890": record("34069890", "Into Someone Elses Library")},
    )
    assert other_library_id != library_id

    response = client.post(
        f"/api/v1/libraries/{other_library_id}/works",
        json={"items": [{"type": "pmid", "value": "34069890"}]},
        headers={"X-Api-Key": token},
    )
    assert response.status_code == 404, response.text




# ── create_folder：缺的那几级自动建 ──────────────────────────────────────


def test_create_folder_makes_the_missing_levels_and_says_so(client, monkeypatch):
    token, url, library_id = setup(
        client, monkeypatch, username="v1ze",
        by_pmid={"34069890": record("34069890", "Auto Foldered")},
    )
    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}],
        "dir": "ER stress/brown",
        "create_dir": True,
    })

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["dir_created"] is True
    assert payload["dir_path"] == "ER stress/brown"
    wid = payload["items"][0]["work_id"]
    assert work_ids_on(client, url, folder_id=payload["dir_id"]) == {wid}


def test_create_folder_off_by_default(client, monkeypatch):
    """★ 默认必须是关的：路径打错一个字母就会多出一个装着几百篇文献的错
    文件夹，而请求是"成功"返回的。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1zf",
        by_pmid={"34069890": record("34069890", "Should Not Exist")},
    )
    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}],
        "dir": "ER stress/brwon",
    })

    assert response.status_code == 404, response.text
    assert "Should Not Exist" not in client.get(url, params={"view": "all"}).text


def test_create_folder_reports_false_when_the_folder_was_already_there(client, monkeypatch):
    """★ 这条承力：开着 create_folder 时"找到了"和"刚建的"必须分得开，不然
    打错路径和打对路径的响应长得一模一样。"""
    token, url, library_id = setup(
        client, monkeypatch, username="v1zg",
        by_pmid={"34069890": record("34069890", "Second Time")},
    )
    f2 = make_folder(client, url, "f2")
    make_folder(client, url, "f1", parent=str(f2))

    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "34069890"}],
        "dir": "f2/f1",
        "create_dir": True,
    })
    assert response.status_code == 200, response.text
    assert response.json()["dir_created"] is False


def test_create_folder_with_folder_id_is_a_bad_request(client, monkeypatch):
    """一个不存在的 folder_id 没法"建出来"。收了它再忽略掉比报错糟——调用方
    会以为自己开了而其实没开。"""
    token, url, library_id = setup(client, monkeypatch, username="v1zh")
    f = make_folder(client, url, "f2")
    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "1"}],
        "dir_id": f, "create_dir": True,
    })
    assert response.status_code == 400, response.text


def test_a_malformed_folder_path_is_a_400_not_a_404(client, monkeypatch):
    """★ 这条钉的是「两种错回两个码」：`a//b` 根本不是一条路径（400 请求写
    错了），而 `a/b` 是一条合法路径、只是指不到东西（404 找不到）。同一条
    请求里把两个码都断言上，所以"两边都回 404"这种退化会被咬住。"""
    token, url, library_id = setup(client, monkeypatch, username="v1zj")
    body = {"items": [{"type": "pmid", "value": "1"}], "create_dir": True}
    malformed = _post(client, token, library_id, {**body, "dir": "a//b"})
    assert malformed.status_code == 400, malformed.text
    assert "不能有空的一段" in malformed.json()["detail"]
    # 同样开着 create_folder，合法的那条路径是建得出来的——所以 400 不是
    # "create_folder 这条路整个不通"。
    fine = _post(client, token, library_id, {**body, "dir": "a/b"})
    assert fine.status_code == 200, fine.text
    assert fine.json()["dir_path"] == "a/b"


def test_create_folder_does_not_resolve_an_ambiguous_level(client, monkeypatch):
    """同一层两个同名文件夹时，开着 create_folder 也要报 409，不能新建第三个。"""
    token, url, library_id = setup(client, monkeypatch, username="v1zi")
    make_folder(client, url, "dup")
    make_folder(client, url, "dup")
    response = _post(client, token, library_id, {
        "items": [{"type": "pmid", "value": "1"}],
        "dir": "dup/child", "create_dir": True,
    })
    assert response.status_code == 409, response.text
























