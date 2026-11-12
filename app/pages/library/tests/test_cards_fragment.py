"""下拉追加那条片段路由（`GET /l/<id>/cards`）。

★ 这一包测试**只走 HTTP**，不 import 任何别的 page 模块（跨 page import 禁止）。
"""

import re

PASSWORD = "correct-horse-battery-staple"
PAGE_SIZE = 50


def _register(client, *, username, email):
    return client.post("/register", data={
        "username": username, "email": email,
        "password": PASSWORD, "confirm_password": PASSWORD})


def _library_url(client) -> str:
    return str(client.get("/library").url).replace("http://testserver", "")


def _library_id(library_url: str) -> int:
    return int(library_url.rstrip("/").rpartition("-")[2])


def _import_many(client, library_url, count, *, prefix="Scroll"):
    """一次 import 多条：RIS 里多条记录拼在一起。"""
    ris = "".join(
        f"TY  - JOUR\nTI  - {prefix} Paper {i:03d}\nPY  - 2021///\n"
        f"DO  - 10.1000/{prefix.lower()}{i:03d}\nER  - \n\n"
        for i in range(count)
    )
    response = client.post(f"{library_url}import", data={"format": "ris", "raw_text": ris})
    assert response.status_code in (200, 303), response.status_code


def _card_titles(html: str) -> list[str]:
    return re.findall(r"Scroll Paper (\d{3})", html)


def _work_ids(html: str) -> list[str]:
    return re.findall(r'name="work_ids" value="(\d+)"', html)


def test_the_fragment_is_only_cards_no_wrapper(client):
    """★ 片段里**不能**有外层 `<ul>`／`<div id="list-region">`。

    判据造得能分辨：追加是往**已经存在的那个 `<ul>`** 里塞 `<li>`，片段再带一层
    `<ul>` 就会在页面上套出第二个列表（视觉上是卡片之间多一条分隔、而且
    「全选本页」那个 `querySelectorAll` 会数到两份）。
    """
    _register(client, username="frag1", email="frag1@example.org")
    library_url = _library_url(client)
    _import_many(client, library_url, 3)

    fragment = client.get(f"{library_url}cards", params={"view": "all", "page": 1})

    assert fragment.status_code == 200, fragment.text[:300]
    assert '<li class="work-card' in fragment.text
    #: 判的是**外层那个列表容器**没有跟着来。不能写 `"<ul" not in`：卡片内部
    #: 本来就有 `<ul class="attachment-list">`（附件面板），那条断言会因为一个
    #: 和本意无关的原因失败——我第一版就是这么写的。
    assert 'class="work-list' not in fragment.text
    assert 'id="list-region"' not in fragment.text


def test_page_two_is_the_next_slice_and_does_not_repeat_page_one(client):
    """★★ 这条是 ⑤ 的核心判据：第二页必须是**接着的**那一批，不是又来一遍第一页。

    `page` 没接上（或者 offset 算错）的症状是往下滚之后同样的卡片又出现一遍，
    而那看起来像"重复文献"而不是"分页坏了"。
    """
    _register(client, username="frag2", email="frag2@example.org")
    library_url = _library_url(client)
    _import_many(client, library_url, PAGE_SIZE + 7)

    first = client.get(f"{library_url}cards", params={"view": "all", "sort_by": "title", "page": 1})
    second = client.get(f"{library_url}cards", params={"view": "all", "sort_by": "title", "page": 2})

    assert len(_work_ids(first.text)) == PAGE_SIZE
    assert len(_work_ids(second.text)) == 7
    assert set(_work_ids(first.text)).isdisjoint(_work_ids(second.text))
    #: ★ 判据是「两页合起来恰好覆盖全部，不重不漏」，**不是**"第一页末尾小于
    #: 第二页开头"。后者要先知道默认排序方向是升还是降（实际是 `desc`），
    #: 于是一条本该测分页的断言会因为方向写反而失败——我第一版就栽在这儿。
    #: 这个写法和方向无关，而且"不漏"这件事它也量得到。
    #: 用集合：`_card_titles` 一张卡片会匹到两次（标题行 + 编辑面板里那个框），
    #: 所以数量本身没有意义。「不重」由上面那条 `isdisjoint` 量；这里量「不漏」。
    together = set(_card_titles(first.text)) | set(_card_titles(second.text))
    assert together == {f"{i:03d}" for i in range(PAGE_SIZE + 7)}


def test_the_sentinel_appears_only_while_there_is_a_next_page(client):
    """★ 「还有没有下一页」只有一个住处：模板里那个 `page < total_pages`。

    最后一页**不出哨兵**，于是前端没有可观察的东西 → 结构上不可能无限请求。
    这比"前端自己数页码"强：筛选变了、总数变了的时候数页码会错。
    """
    _register(client, username="frag3", email="frag3@example.org")
    library_url = _library_url(client)
    _import_many(client, library_url, PAGE_SIZE + 2)

    first = client.get(f"{library_url}cards", params={"view": "all", "page": 1})
    last = client.get(f"{library_url}cards", params={"view": "all", "page": 2})

    assert 'class="cards-sentinel"' in first.text
    assert 'data-next-page="2"' in first.text
    assert 'class="cards-sentinel"' not in last.text


def test_the_fragment_keeps_the_filter_so_scrolling_does_not_leak_other_works(client):
    """★★ 筛选必须跟着走。

    漏传筛选的症状是：按某个条件筛出 60 篇、往下滚，第 51 篇之后混进了**没筛掉**
    的文献——而用户看不出那是"分页漏了筛选"，只会觉得筛选不准。
    这条历史上真发生过（`_list_region.html` 分页链接那段注释里记着）。

    判据：搜 `Alpha`，第二页里**一条 `Beta` 都不能有**。
    """
    _register(client, username="frag4", email="frag4@example.org")
    library_url = _library_url(client)
    _import_many(client, library_url, PAGE_SIZE + 5, prefix="Alpha")
    _import_many(client, library_url, 20, prefix="Beta")

    second = client.get(f"{library_url}cards", params={
        "view": "all", "sort_by": "title", "query": "Alpha", "page": 2})

    assert second.status_code == 200, second.text[:300]
    assert "Alpha Paper" in second.text
    assert "Beta Paper" not in second.text


def test_the_fragment_wants_a_login(client):
    _register(client, username="frag5", email="frag5@example.org")
    library_url = _library_url(client)
    _import_many(client, library_url, 2)
    client.post("/logout")

    response = client.get(f"{library_url}cards", params={"view": "all", "page": 1})

    assert response.status_code == 401
    assert "work-card" not in response.text


def test_someone_elses_library_is_a_404(client):
    """库不存在和不是成员报同一个 404（不然能靠报错枚举别人有几个库）。"""
    _register(client, username="frag6", email="frag6@example.org")
    victim_library_url = _library_url(client)
    _import_many(client, victim_library_url, 2)
    client.post("/logout")

    _register(client, username="frag7", email="frag7@example.org")
    response = client.get(f"{victim_library_url}cards", params={"view": "all", "page": 1})

    assert response.status_code == 404
    assert "work-card" not in response.text


def test_the_fragment_does_not_compute_the_facet_counts(client, monkeypatch):
    """★ `cards_only=True` 真的跳过了分面计数 —— 不是一个不起作用的开关。

    判据造得能分辨：把 `count_facets` 换成"一调就炸"。片段仍然 200 → 它真没调；
    整页仍然要用它，所以整页会炸（那一半也断言了，不然"跳过"可能是因为我把
    monkeypatch 打错了地方 —— 一个永远不失败的检查比没有检查更坏，§39.J17）。

    为什么值得有这条：追加一页**不会**改变「整个库里各类有多少」，所以算它是纯
    白工。实测（300 篇的库，2026-11-02）占一次片段请求的 15%、约 35 ms。
    """
    from app.pages.library import context as ctx

    _register(client, username="frag8", email="frag8@example.org")
    library_url = _library_url(client)
    _import_many(client, library_url, 3)

    def boom(*args, **kwargs):
        raise AssertionError("片段不该算分面计数")

    monkeypatch.setattr(ctx, "count_facets", boom)

    fragment = client.get(f"{library_url}cards", params={"view": "all", "page": 1})
    assert fragment.status_code == 200, fragment.text[:200]
    assert '<li class="work-card' in fragment.text

    #: 对照：整页**确实**要用它。这一半证明上面那个 monkeypatch 真的打中了，
    #: 不是打在一个没人调的名字上。
    try:
        whole = client.get(library_url, params={"view": "all"})
    except AssertionError as exc:
        assert "片段不该算分面计数" in str(exc)
    else:
        assert whole.status_code >= 500, "整页居然也没算分面 —— monkeypatch 没打中"
