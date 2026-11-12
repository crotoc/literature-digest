"""去重复核那两条动作（合并 / 不是重复）。

2026-10-30 从 `app/pages/dedupe/tests/` 搬过来的，连带改了三处——**都是因为被测的
东西真的变了**，不是为了让测试绿：

1. `candidate_id` 从「去重列表页的 HTML」改成从 `/activity?library=` 的 JSON 里取。
   那张页面这一轮删了（用户：「去重不需要单独一个主页」），而待处理栈是它唯一的
   入口，所以测试也该走那条路。
2. 两条路由从回 303 改成回 JSON（`{"ok": true}` / `{"ok": false, "error": …}`），
   断言跟着改。
3. 删掉了两条只测那张页面本身的（入口要登录、页面上显示两条标题）。「导入两篇同名
   的会生成一条待确认」这件事仍然测，只是改成在栈里看见它。

★ 这一包测试**只走 HTTP**，不 import 任何别的 page 模块（跨 page import 禁止）。
"""

import re

PASSWORD = "correct-horse-battery-staple"

SAME_TITLE_RIS = """TY  - JOUR
TI  - Duplicate Candidate Paper
PY  - 2021///
ER  -
"""


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _login(client, *, username_or_email):
    """★ 断言登录**真的成功了**。

    字段叫 `username_or_email`（不是 `username`）。写错的话 FastAPI 回 422，
    client 没登上，后面 `/activity` 回的就不是待处理栈——于是测试死在一个
    `KeyError: 'attention'` 上，看着像被测代码坏了。这里当场判掉。
    """
    response = client.post(
        "/login", data={"username_or_email": username_or_email, "password": PASSWORD}
    )
    assert response.status_code in (200, 303), response.status_code
    assert "attention" in client.get("/activity").json(), "登录没生效"
    return response


def _library_url(client) -> str:
    return str(client.get("/library").url).replace("http://testserver", "")


def _library_id(library_url: str) -> int:
    """`/l/<slug>-<id>/` 里那个 id。和服务端 `library_id_from_segment` 同一条规则：
    只认最后一个 `-` 之后的数字。"""
    return int(library_url.rstrip("/").rpartition("-")[2])


def _import(client, raw_text=SAME_TITLE_RIS) -> int:
    r = client.post(f"{_library_url(client)}import", data={"format": "ris", "raw_text": raw_text})
    match = re.search(r"work_id=(\d+)", r.text)
    assert match is not None, r.text
    return int(match.group(1))


def _make_pending_pair(client):
    """导入两篇标题/年份完全一样的记录 → 自动建一条 pending 候选。"""
    work_id = _import(client)
    dup_work_id = _import(client)
    return _library_url(client), work_id, dup_work_id


def _dedupe_items(client, library_url):
    attention = client.get(f"/activity?library={_library_id(library_url)}").json()["attention"]
    for category in attention["categories"]:
        if category["key"] == "dedupe":
            return category["items"]
    return []


def _candidate_id(client, library_url) -> int:
    items = _dedupe_items(client, library_url)
    assert len(items) == 1, items
    return items[0]["candidate_id"]


def test_importing_same_title_year_puts_a_pair_in_the_stack(client):
    """★ 导入两篇同名同年的 → 待处理栈里出现一条「可能重复，等你确认」。

    原来这一条看的是去重页面的 HTML（两次出现标题 + `title_year_key_match`）。
    页面没了，但**同样三件事**现在从栈的 JSON 里能看到，而且更准（是结构化的）。
    """
    _register(client, username="ada6", email="ada6@example.org")
    library_url, _, _ = _make_pending_pair(client)

    items = _dedupe_items(client, library_url)

    assert len(items) == 1
    item = items[0]
    assert item["left"]["title"] == "Duplicate Candidate Paper"
    assert item["right"]["title"] == "Duplicate Candidate Paper"
    assert item["reason"] == "title_year_key_match"


def test_dismiss_candidate_empties_the_stack(client):
    _register(client, username="brecht6", email="brecht6@example.org")
    library_url, _, _ = _make_pending_pair(client)
    candidate_id = _candidate_id(client, library_url)

    response = client.post(f"{library_url}dedupe/{candidate_id}/dismiss")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    # ★ 处理完最后一条 → 整个类别消失（这就是「点完空了提醒就没了」）。
    assert _dedupe_items(client, library_url) == []


def test_dismiss_rejects_candidate_id_from_another_library(client):
    """★★ 拿别人库里的 candidate_id 来驳回 → 失败，而且**说得出来**。

    回 200 + `ok: false` 而不是 4xx：这不是"请求不合法"，是"你要处理的那条不在
    这个库里"。popup 要把这句话显示出来，当成成功的话用户会以为自己点动了。
    """
    _register(client, username="celia6", email="celia6@example.org")
    celia_library_url, _, _ = _make_pending_pair(client)
    candidate_id = _candidate_id(client, celia_library_url)
    client.post("/logout")

    _register(client, username="deshawn6", email="deshawn6@example.org")
    deshawn_library_url = _library_url(client)

    response = client.post(f"{deshawn_library_url}dedupe/{candidate_id}/dismiss")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "不属于这个库，或已经被处理过" in body["error"]


def test_merge_keeping_one_side_deletes_the_other(client):
    # record_duplicate_candidate 的 work_id 是刚导入的那条（第二次 import 的
    # dup_work_id）、candidate_work_id 是命中的既有记录（第一次 import 的
    # work_id）——所以 keep="work" 实际保留的是 dup_work_id，删掉 work_id。
    # 标题完全相同不能用来区分两条记录，这里改用各自的 /edit 路由地址
    # （带着唯一的 work_id）当标记。
    _register(client, username="elan6", email="elan6@example.org")
    library_url, work_id, dup_work_id = _make_pending_pair(client)
    candidate_id = _candidate_id(client, library_url)

    response = client.post(f"{library_url}dedupe/{candidate_id}/merge", data={"keep": "work"})

    assert response.json() == {"ok": True}
    assert _dedupe_items(client, library_url) == []

    # 保留的那条（dup_work_id）还在文库列表里；被合并掉的那条（work_id）
    # 已经彻底消失（不是回收站，trash 视图里也看不到）。
    all_view = client.get(f"{library_url}?view=all")
    assert f"works/{dup_work_id}/edit" in all_view.text
    assert f"works/{work_id}/edit" not in all_view.text
    trash_view = client.get(f"{library_url}?view=trash")
    assert f"works/{work_id}" not in trash_view.text


def test_merge_rejects_invalid_keep_value(client):
    """`keep` 只认 `work` / `candidate`。这个**仍然是 400**——它和"候选没了"不是
    同一类：传别的值只能是调用方写错了，不是用户的数据状态变了。"""
    _register(client, username="farrah6", email="farrah6@example.org")
    library_url, _, _ = _make_pending_pair(client)
    candidate_id = _candidate_id(client, library_url)

    response = client.post(f"{library_url}dedupe/{candidate_id}/merge", data={"keep": "nonsense"})

    assert response.status_code == 400


def test_merge_rejects_candidate_id_from_another_library(client):
    """★ 和「打别人的库地址」那条是**两个不同的闸**，都得有测试。

    这一条打的是**自己的**库地址（所以 `require_library` 放行），但 candidate_id
    是别人库里的。挡住它的是 `list_duplicate_candidates(library_id=...)` 那个过滤
    ——合并要动两条 work，拿错库的候选就是在动别人的数据。

    2026-10-30 这条测试是补的：变异「候选不在这个库里也回 ok」当时活了下来，因为
    merge 这一侧根本没人走到那个分支（原有的跨库测试只打了 dismiss）。
    """
    _register(client, username="juno6", email="juno6@example.org")
    victim_library_url, _, _ = _make_pending_pair(client)
    candidate_id = _candidate_id(client, victim_library_url)
    client.post("/logout")

    _register(client, username="kito6", email="kito6@example.org")
    own_library_url = _library_url(client)
    assert own_library_url != victim_library_url

    response = client.post(
        f"{own_library_url}dedupe/{candidate_id}/merge", data={"keep": "work"}
    )

    assert response.status_code == 200
    assert response.json()["ok"] is False
    #: 那条候选在它自己的库里**原封不动**
    client.post("/logout")
    _login(client, username_or_email="juno6")
    assert _candidate_id(client, victim_library_url) == candidate_id


def test_merge_requires_login(client):
    """★ 未登录回 **401 + 一句话**，不回登录页的 HTML。

    和 `/activity` 同一条理由（§33.6）：这段响应是被 JS 读的，回整页等于把登录表单
    塞进 popup。原来它回 303 到 `/login`，那是给表单提交用的形状。
    """
    _register(client, username="gable6", email="gable6@example.org")
    library_url, _, _ = _make_pending_pair(client)
    candidate_id = _candidate_id(client, library_url)
    client.post("/logout")

    response = client.post(f"{library_url}dedupe/{candidate_id}/merge", data={"keep": "work"})

    assert response.status_code == 401
    assert "<html" not in response.text.lower()


def test_posting_to_someone_elses_library_url_is_a_404(client):
    """★★ 动作路由自己也要过「这是不是他的库」。

    和上面那条不一样：那条打的是**自己的**库地址、但 candidate_id 是别人的
    （于是栽在"候选不在这个库里"）。这一条打的是**别人的库地址**，必须在更早一步
    就被 `require_library` 挡住——否则 A 能拿 B 的库 id 去动 B 库里的候选。

    库不存在和不是成员报同一个 404（不然可以靠报错枚举别人有几个库）。
    """
    _register(client, username="hana6", email="hana6@example.org")
    victim_library_url, _, _ = _make_pending_pair(client)
    candidate_id = _candidate_id(client, victim_library_url)
    client.post("/logout")

    _register(client, username="ivan6", email="ivan6@example.org")

    for url in (
        f"{victim_library_url}dedupe/{candidate_id}/dismiss",
        f"{victim_library_url}dedupe/{candidate_id}/merge",
    ):
        response = client.post(url, data={"keep": "work"})
        assert response.status_code == 404, url
