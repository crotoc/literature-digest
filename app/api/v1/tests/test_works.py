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
)


def _post(client, token, library_id, body):
    return client.post(
        f"/api/v1/libraries/{library_id}/works",
        json=body,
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


# ── 门 ───────────────────────────────────────────────────────────────────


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


def test_too_many_items_is_413_and_says_how_many(client, monkeypatch):
    """导入是同步跑的，整段攥着 SQLite 的写锁，所以必须有上限。"""
    from app.api.v1.works import MAX_ITEMS

    token, url, library_id = setup(client, monkeypatch, username="v1o")
    items = [{"type": "pmid", "value": str(i)} for i in range(MAX_ITEMS + 1)]
    response = _post(client, token, library_id, {"items": items})
    assert response.status_code == 413
    assert str(MAX_ITEMS) in response.json()["detail"]


# ── 不带库段 = 默认库 ────────────────────────────────────────────────────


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
