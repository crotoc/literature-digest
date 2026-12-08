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
