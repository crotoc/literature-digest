import json
import re
from urllib.parse import unquote

import httpx

from app.shell.deps import ai_llm_transport as ai_llm_transport_dependency
from app.shell.deps import db as db_dependency
from app.shell.deps import log_file as log_file_dependency
from app.shell.deps import (
    metadata_lookup_transport as metadata_lookup_transport_dependency,
)
from domain.accounts import verify_password
from domain.ai_tag_templates import list_templates as list_tag_templates
from domain.jobs import claim_next_job
from features.ai_enrichment import resolve_ai_profile
from features.tag_grouping import JOB_KIND_PROPOSE, run_propose_job
from infra.db import bind_test_tenant

PASSWORD = "correct-horse-battery-staple"

#: 右边那一栏到这里为止（后面是外框自己的脚本）
PANE_END = "// 别处的链接和老书签"


def _tab(client, tab, query=""):
    """设置页一次只渲染一个 tab。"""
    return client.get(f"/settings?tab={tab}{query}").text


def _import_url(client) -> str:
    """`POST {这个库}/import` 的地址。

    2026-10-27 导入从 `/import` 搬到了文库底下（`/l/<slug>-<id>/import`）：
    导到哪个库由 **URL** 回答，不再有 `library_id` 表单字段。`/library` 会
    303 到 `/l/<slug>-<id>/`（带尾斜杠），所以直接接上 `import`。
    """
    response = client.get("/library")
    return str(response.url).replace("http://testserver", "") + "import"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def test_save_citation_style_then_it_shows_as_selected(client):
    _register(client, username="bob3", email="bob3@example.org")

    save_response = client.post("/settings/citation-style", data={"style": "vancouver"})

    assert save_response.status_code == 200
    assert '<option value="vancouver" selected>' in save_response.text
    assert '<option value="apa" selected>' not in save_response.text


# ── 附件命名：列表 + 一条生效（§39.G）─────────────────────────────────────
#
# 2026-10-23 从「一个输入框存一条模板」改成这个形状。切片辅助 `_naming_card`
# 和 `_body_of` 在文件下面（模块级函数，调用时才解析，所以定义顺序无所谓）。

PATTERN_A = "[firstauthor]_[year]_[title:30]"
PATTERN_B = "[YEAR]-[journal]"


def _make_naming(client, name, pattern):
    client.post("/settings/naming-templates", data={"name": name, "pattern": pattern})
    return _naming_id_from_settings(_tab(client, "naming"), name)


def _naming_id_from_settings(html, name):
    card = _naming_card(html)
    idx = card.find(name)
    assert idx != -1, card
    match = re.search(r"naming-templates/(\d+)/", card[idx:])
    assert match is not None, card[idx:]
    return int(match.group(1))


def _naming_row_of(card, template_id):
    """★ 按**那一行自己的 id** 切，不按名字——同名的两行会把 split() 骗走
    （§50.8 J12：切片辅助带着"它只对哪张卡片有效"的前提，所以这是这张卡片
    自己的一份）。"""
    anchor = f"/settings/naming-templates/{template_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    #: ★ 终点有**两种**：下一行，或者列表本身结束（最后一行的情况）。
    #: 只找"下一行"的话，最后一行会一路切到卡片末尾，把 `.card-body` 里的
    #: 东西也算成这一行的内容——2026-10-27 卡片底部加了「重整已有附件」的
    #: 确认框，于是「删除不要确认」那条断言被一个根本不在这一行里的
    #: `name="confirm"` 绊倒了。
    ends = [e for e in (card.find('<div class="list-group-item">', i),
                        card.find('<div class="card-body">', i)) if e != -1]
    return card[start : min(ends) if ends else len(card)]


def test_the_first_naming_template_becomes_the_active_one(client):
    """加第一条就直接生效——不然用户加完一条还得再点一次「设为生效」才会被用，
    而他压根不知道还有这一步（页面上那条模板看着就是配好了的）。"""
    _register(client, username="nm3", email="nm3@example.org")
    tid = _make_naming(client, "按作者年份", PATTERN_A)
    row = _naming_row_of(_naming_card(_tab(client, "naming")), tid)
    assert not _star_is_hidden(row)

    # 第二条**不**抢生效
    second = _make_naming(client, "按期刊", PATTERN_B)
    card = _naming_card(_tab(client, "naming"))
    assert "生效的是「按作者年份」" in card
    assert _star_is_hidden(_naming_row_of(card, second))


def test_a_naming_pattern_with_an_unknown_placeholder_is_rejected_and_keeps_the_panel_open(client):
    """★ §39.D6：存失败要带着 `edit=` 回来，让那一块**继续开着**。

    错误提示在页面顶部、这张卡片在中间，不开着的话用户只看到一条横幅，自己
    填的东西全没了。拒的时机也要对：**保存这一刻**就拒，而不是等几天后上传
    附件时才发现名字写错了。
    """
    _register(client, username="nm7", email="nm7@example.org")

    response = client.post(
        "/settings/naming-templates",
        data={"name": "坏的", "pattern": "[doi]_[year]"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    # ★ 错误文案在 Location 里是**百分号编码**的（`_back_to_settings` 用
    #   urlencode 拼 query），所以要先 unquote 再找中文——直接找会永远不命中，
    #   而那种断言是"永远失败"还算好，反过来写成 `not in` 就是永远通过了。
    assert "不认识的占位" in unquote(location)
    assert "edit=naming-new" in location
    assert location.endswith("#naming")
    assert "坏的" not in _naming_card(_tab(client, "naming"))


# ── 数据源凭据 ───────────────────────────────────────────────────────────


def _connection_id_from_settings(html, name):
    """每个连接卡片的名字后面紧跟着它自己的 connections/{id}/... 路径，
    从 name 出现的位置往后找第一个这样的路径就是它的 connection_id。
    """
    idx = html.find(name)
    assert idx != -1, html
    match = re.search(r"connections/(\d+)/", html[idx:])
    assert match is not None, html[idx:]
    return int(match.group(1))


def _star_is_hidden(row):
    """这一行的 ★ 现在是**藏着**的吗。

    ★ 永远渲染、显隐靠 visibility（§39.C3），所以判定只看那个元素自己的属性
    ——和 `_slot_is_hidden` 同一个形状。抽出来是因为这一串原来在这个文件里
    抄了九遍（AI 连接 / 数据源凭据 / 机构代理三张卡片各几处）。
    """
    assert "settings-mark-flag" in row
    return "visibility:hidden" in row.split("settings-mark-flag", 1)[1].split(">", 1)[0]


def test_create_crossref_credential_then_it_shows_in_the_list(client):
    _register(client, username="finn7", email="finn7@example.org")

    response = client.post(
        "/settings/connections/create",
        data={"source": "crossref", "name": "my-crossref", "plain_value": "finn7@example.org"},
    )
    assert response.status_code == 200
    assert "my-crossref" in response.text
    assert "Crossref" in response.text


def test_toggle_then_set_default_then_delete(client):
    _register(client, username="hank7", email="hank7@example.org")
    client.post(
        "/settings/connections/create", data={"source": "crossref", "name": "toggle-me", "plain_value": ""}
    )
    index = client.get("/settings?tab=sources")
    connection_id = _connection_id_from_settings(index.text, "toggle-me")

    toggled = client.post(f"/settings/connections/{connection_id}/toggle", data={"enabled": "0"})
    assert "已停用" in toggled.text

    defaulted = client.post(f"/settings/connections/{connection_id}/set-default")
    assert "默认" in defaulted.text

    deleted = client.post(f"/settings/connections/{connection_id}/delete")
    assert "toggle-me" not in deleted.text


# ── 数据源凭据改成 §39 的形状（2026-10-21，§39.I 的第 4 张）────────────────
#
# 和第 3 张（AI 连接）同构，但有两处**不能照抄**，各有一条测试钉着：
#   ① 两个 source 不对称：crossref 有 mailto（明文、回填得回来），pubmed 有
#      api_key（加密、永远回填不回来）。所以"框空着"在两边的意思正好相反。
#   ② `★` 是按 (账号, kind) 存的，整张卡片只有一个；而消费方是**按 source
#      各自挑**的。给 crossref 设默认不影响 pubmed。


def _sources_card(html):
    return html[html.index('id="sources" data-tab="sources"') : html.index(PANE_END)]


def _row_of(card, connection_id):
    """★ 按**那一行自己的 id** 切，不按名字——同名的两行会把 split() 骗走
    （实跑的时候被残留的同名行骗过一次，"清空 mailto 没生效"是假报警）。"""
    anchor = f"/settings/connections/{connection_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def _make_source(client, source, name, **extra):
    client.post("/settings/connections/create", data={"source": source, "name": name, **extra})
    return _connection_id_from_settings(_tab(client, "sources"), name)


def test_a_blank_plain_value_clears_it_but_a_blank_secret_leaves_it_alone(client):
    """★★ 这张卡片的核心不对称，**一条测试同时钉住两边**。

    规则跟着"这个字段回填得回来吗"走：明文字段在页面上看得见，所以把框清空就是
    "我要去掉它"；凭据字段永远看不见，所以框是空的只能是"我没打算改"——否则改
    一下名字就把凭据弄丢了，而且一点提示都没有。
    """
    _register(client, username="src39h", email="src39h@example.org")
    cross = _make_source(client, "crossref", "甲", plain_value="a@example.org")
    pub = _make_source(client, "pubmed", "乙", secret_value="first-key")

    # crossref：清空 = 去掉它
    client.post(f"/settings/connections/{cross}/update", data={"name": "甲", "plain_value": ""})
    row = _row_of(_sources_card(_tab(client, "sources")), cross)
    assert "a@example.org" not in row
    assert "没填" in row

    # pubmed：改名、凭据留空 → 凭据还在（"配好了"是 has_secret 渲染出来的）
    client.post(f"/settings/connections/{pub}/update", data={"name": "乙改名", "secret_value": ""})
    row = _row_of(_sources_card(_tab(client, "sources")), pub)
    assert "乙改名" in row
    assert "配好了" in row, "凭据留空把它弄丢了"


# == 标签库改成 §39 的形状（2026-10-21，§39.I 的第 5 张，§39.H 那个例外）==
#
# 它不是"默认"那一套，所以**没有标记图标、也没有 ★**（§39.B2 那一排按钮和
# 那一组标记都是模板不是清单）。合并从"勾两个 + 一个合并按钮"改成行上的
# 「合并到…」，于是"选中态"不用跨行维护了。
#
# ★ 2026-10-22 起**有状态点**：标签和分组都能停用了（§46.9②）。原来这里写着
# "标签没有启用/停用这个概念"——那句话不成立了。


def _tags_card(html):
    # 切到紧跟它的那张卡片（现在是「标签分组」）。插新卡片时要跟着改——
    # 不改的话下一张卡片的内容会被当成这一张的（2026-10-21 踩过）。
    return html[html.index('id="tags" data-tab="tags"') : html.index('id="tag-groups"')]


def _tag_row(card, tag_id):
    # ★ 匹配到 `class="list-group-item"` 那个引号就停，不取到 `>`：标签这张
    # 卡片的每一行现在多挂了 `data-tag-*`（供 JS 现场拼「合并到…」下拉用，
    # 见 `_tag_pool.html`），精确匹配 `...">` 的话这一行永远找不到。
    anchor = f"/settings/tags/{tag_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item"', 0, i)
    nxt = card.find('<div class="list-group-item"', i)
    return card[start : nxt if nxt != -1 else len(card)]


def _pad_tag_pool(client, library_url, work_id, prefix):
    """把标签池垫到 `MIN_POOL_FOR_GROUPING` 以上，好让 AI 那一段真的跑到。

    「AI 建议分组」在池子小于这个数时**在联网之前**就返回空列表（2026-10-22
    加的地板：8 个标签里 6 个来自同一篇文献时，模型只能硬凑——用户当时的原话
    是"现在的 ai 建议分组非常扯"）。所以凡是要验提案渲染/action/文案的测试，
    都得先把池子垫够，否则它们会在地板上就通过/失败，和自己的名字说的不是
    一回事。

    只 POST，不回读 id（`_add_tag` 每次还要 GET 一次 `/settings`，这里不需要）。
    """
    from features.tag_grouping import MIN_POOL_FOR_GROUPING

    for i in range(MIN_POOL_FOR_GROUPING):
        client.post(f"{library_url}works/{work_id}/tags/add", data={"name": f"{prefix}-pad-{i}"})


def _seed_tags(client, *names):
    work_id = _import_one(client)
    library_url = _library_url(client)
    ids = [_add_tag(client, library_url, work_id, name) for name in names]
    return ids


def test_merging_one_tag_into_another_with_a_blank_name_uses_the_targets_name(client):
    """★ 「合并到…」的默认语义就是"并进去"：`target_name` 留空 = 用目标的名字。

    名字在**服务端**从 `into_tag_id` 解析，不让页面传上来——页面上那个下拉的
    value 是 id，让它同时传 id 和 name 就等于把"这个 id 叫什么"复制一份到前端。
    """
    _register(client, username="tag39h", email="tag39h@example.org")
    (tag_a, tag_b) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        f"/settings/tags/{tag_a}/merge-into",
        data={"library_id": library_id, "into_tag_id": tag_b, "target_name": ""},
    )

    assert response.status_code == 200
    card = _tags_card(response.text)
    assert 'fw-bold">乙</span>' in card
    assert 'fw-bold">甲</span>' not in card
    assert "现在有 1 个标签" in card


def test_merging_a_tag_into_itself_is_rejected_and_keeps_the_panel_open(client):
    """合并到自己什么都不会发生，所以照实拒掉，而且把那一块留在开着的状态。"""
    _register(client, username="tag39j", email="tag39j@example.org")
    (tag_id, _) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        f"/settings/tags/{tag_id}/merge-into",
        data={"library_id": library_id, "into_tag_id": tag_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "error=" in location
    assert f"edit=tag-merge-{tag_id}" in location
    assert location.endswith("#tags")
    assert 'fw-bold">甲</span>' in client.get("/settings?tab=tags").text


def test_deleting_a_tag_needs_the_confirm_box(client):
    """★★ 这一页唯一一个**要勾确认**的删除。

    规矩是 §10.4 那条——**可撤销的不拦，不可撤销的拦**。回收站里的软删、吊销
    令牌、删 AI 连接都不拦（删错了重配一个就是了，或者本来就能 Restore）；
    删标签**没有撤销**：一个用在 40 篇文献上的标签删掉之后那 40 条关联也一起
    没了，重建一个同名标签是空的。
    """
    _register(client, username="tag39m", email="tag39m@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    refused = client.post(
        f"/settings/tags/{tag_id}/delete",
        data={"library_id": library_id},
        follow_redirects=False,
    )
    assert refused.status_code == 303
    assert "error=" in refused.headers["location"]
    assert f"edit=tag-del-{tag_id}" in refused.headers["location"]
    assert 'fw-bold">甲</span>' in client.get("/settings?tab=tags").text, "没勾确认却真删了"

    done = client.post(
        f"/settings/tags/{tag_id}/delete",
        data={"library_id": library_id, "confirm": "true"},
    )
    assert done.status_code == 200
    assert 'fw-bold">甲</span>' not in _tags_card(done.text)


def test_bulk_disabling_turns_off_only_the_checked_tags(client):
    _register(client, username="tag39s", email="tag39s@example.org")
    (tag_a, tag_b) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        "/settings/tags/bulk",
        data={"library_id": library_id, "tag_ids": [tag_a], "action": "disable"},
    )

    assert response.status_code == 200
    assert "已停用 1 个标签" in response.text
    card = _tags_card(response.text)
    assert "is-off" in _tag_row(card, tag_a)
    assert "is-off" not in _tag_row(card, tag_b)


def test_bulk_deleting_needs_the_confirm_box(client):
    _register(client, username="tag39t", email="tag39t@example.org")
    (tag_a, tag_b) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    refused = client.post(
        "/settings/tags/bulk",
        data={"library_id": library_id, "tag_ids": [tag_a, tag_b], "action": "delete"},
    )
    assert refused.status_code == 200
    assert "没法撤销" in refused.text
    assert 'fw-bold">甲</span>' in client.get("/settings?tab=tags").text, "没勾确认却真删了"

    done = client.post(
        "/settings/tags/bulk",
        data={
            "library_id": library_id, "tag_ids": [tag_a, tag_b],
            "action": "delete", "confirm": "true",
        },
    )
    assert done.status_code == 200
    assert "删掉了 2 个标签" in done.text
    card = _tags_card(done.text)
    assert 'fw-bold">甲</span>' not in card
    assert 'fw-bold">乙</span>' not in card


def test_bulk_action_silently_drops_tag_ids_from_another_library(client):
    """换库之间切换时表单没刷新过会混进别的库的 id——过滤掉，不 404 整个批量操作。"""
    _register(client, username="tag39v", email="tag39v@example.org")
    (other_tag,) = _seed_tags(client, "别人的")
    client.post("/logout")

    _register(client, username="tag39w", email="tag39w@example.org")
    (mine,) = _seed_tags(client, "我的")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        "/settings/tags/bulk",
        data={"library_id": library_id, "tag_ids": [mine, other_tag], "action": "disable"},
    )
    assert response.status_code == 200
    assert "已停用 1 个标签" in response.text


# ── 日志 ────────────────────────────────────────────────────────────────


def _seed_log(client, tmp_path, entries):
    """把 app/shell/deps.log_file 换成一个测试自己写的文件，绕开
    app.shell.testing 默认分配的、测试代码摸不到的临时文件——这里的
    entries 直接按 infra.logging.JsonFormatter 落盘的字段写，不走真实
    的 logging 调用链（那条链路在应用启动时就绑定了生产配置的日志
    文件，和这里的 dependency override 是两条独立路径，互不影响）。
    """
    log_path = tmp_path / "seeded.log"
    with log_path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    client.app.dependency_overrides[log_file_dependency] = lambda: log_path
    return log_path


# ── 日志 ────────────────────────────────────────────────────────────────
#
# 条目在 `GET /settings/logs/fragment`，不在 `/settings` 里：整页渲染不该为了
# 一张默认折叠的卡片去解析整份 app.log（见 page.py 里那段注释）。所以下面这
# 几条打的是片段路由。


def test_the_settings_page_itself_does_not_render_any_log_entries(client, tmp_path):
    """★ 这条是钉住"loading 不为日志付费"的那条。页面里只该有那张折叠的壳，
    一条日志都不该出现——它一出现就说明整页渲染又去读日志文件了。"""
    _register(client, username="noa9", email="noa9@example.org")
    _seed_log(
        client,
        tmp_path,
        [{"ts": "2026-01-01T00:00:00", "level": "INFO", "logger": "app", "msg": "hello-info-line"}],
    )

    response = client.get("/settings?tab=logs")

    assert response.status_code == 200
    assert 'id="log-entries-body"' in response.text
    assert "hello-info-line" not in response.text


def test_logs_fragment_lists_seeded_entries(client, tmp_path):
    _register(client, username="opal9", email="opal9@example.org")
    _seed_log(
        client,
        tmp_path,
        [
            {"ts": "2026-01-01T00:00:00", "level": "INFO", "logger": "app", "msg": "hello-info-line"},
            {"ts": "2026-01-01T00:00:01", "level": "ERROR", "logger": "app", "msg": "boom-error-line"},
        ],
    )

    response = client.get("/settings/logs/fragment")

    assert "hello-info-line" in response.text
    assert "boom-error-line" in response.text


def test_clear_log_route_empties_the_file_and_shows_notice(client, tmp_path):
    _register(client, username="ruth9", email="ruth9@example.org")
    log_path = _seed_log(
        client,
        tmp_path,
        [{"ts": "2026-01-01T00:00:00", "level": "INFO", "logger": "app", "msg": "to-be-cleared"}],
    )

    response = client.post("/settings/logs/clear")

    assert response.status_code == 200
    assert "已清空日志" in response.text
    assert "to-be-cleared" not in response.text
    assert log_path.read_text(encoding="utf-8") == ""


def test_export_log_route_returns_filtered_jsonl(client, tmp_path):
    _register(client, username="sana9", email="sana9@example.org")
    _seed_log(
        client,
        tmp_path,
        [
            {"ts": "2026-01-01T00:00:00", "level": "INFO", "logger": "app", "msg": "info-only-line"},
            {"ts": "2026-01-01T00:00:01", "level": "ERROR", "logger": "app", "msg": "error-only-line"},
        ],
    )

    response = client.get("/settings/logs/export", params={"log_min_level": "ERROR"})

    assert response.status_code == 200
    assert "error-only-line" in response.text
    assert "info-only-line" not in response.text
    assert "app-log-export.jsonl" in response.headers["content-disposition"]


# ── AI 模型连接 ──────────────────────────────────────────────────────────


def _ai_profile_id_from_settings(html, name):
    idx = html.find(name)
    assert idx != -1, html
    match = re.search(r"ai-profiles/(\d+)/", html[idx:])
    assert match is not None, html[idx:]
    return int(match.group(1))


def test_create_ai_profile_then_it_shows_in_the_list(client):
    _register(client, username="finn8", email="finn8@example.org")

    response = client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "my-openai", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    assert response.status_code == 200
    assert "my-openai" in response.text
    assert "gpt-4o-mini" in response.text


def test_toggle_then_set_default_then_delete_ai_profile(client):
    _register(client, username="hank8", email="hank8@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "toggle-me", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    index = client.get("/settings?tab=ai")
    connection_id = _ai_profile_id_from_settings(index.text, "toggle-me")

    toggled = client.post(f"/settings/ai-profiles/{connection_id}/toggle", data={"enabled": "0"})
    assert "已停用" in toggled.text

    defaulted = client.post(f"/settings/ai-profiles/{connection_id}/set-default")
    assert "默认" in defaulted.text

    deleted = client.post(f"/settings/ai-profiles/{connection_id}/delete")
    assert "toggle-me" not in deleted.text


def test_ai_profile_mutations_reject_connection_of_source_credential_kind(client):
    _register(client, username="noa8", email="noa8@example.org")
    client.post("/settings/connections/create", data={"source": "crossref", "name": "not-an-ai-profile"})
    index = client.get("/settings?tab=sources")
    connection_id = _connection_id_from_settings(index.text, "not-an-ai-profile")

    response = client.post(
        f"/settings/ai-profiles/{connection_id}/toggle", data={"enabled": "0"}
    )
    assert response.status_code == 404


# ── AI 模型连接改成 §39 的形状（2026-10-21，§39.I 的第 3 张）──────────────
#
# 第一张有 `★` 默认标记的卡片（§39.G）：**绿点/红点说的是"这条能不能用"，
# `★` 说的是"不指定时用哪条"——两件事，两种标记**。混成一个以后必然解释不清。
#
# 后端只动了一处：`POST .../rotate-key` 换成 `POST .../update`（名字/模型/
# base_url/可选的 key），见上面 `test_rotate_ai_profile_api_key`。


def _ai_card(html):
    # `id="ai"` 这个前缀也会命中 `id="ai-review"`，所以连 data-tab 一起当锚点。
    return html[html.index('id="ai" data-tab="ai"') : html.index(PANE_END)]


def _capturing_transport():
    """把每次请求的 Authorization 头记下来的桩。

    "留空 = 别动 key" 这件事**只能从真实的那条解密路径上验**：页面上永远看
    不到 key（加密存库、不回填），所以断言"页面里还有旧 key"是验不了的，
    而直接读库会绕开 `features/ai_enrichment` 那层解密。
    """
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    return seen, httpx.MockTransport(handler)


def test_a_failed_check_puts_a_dot_and_a_bang_on_the_check_icon(client):
    """★ 上次测试没通要在行上看得出来，不用点开。

    base_url 指向 `127.0.0.1:1`：本机立刻 connection refused，不走 DNS、
    不碰外网，所以这条测试是确定性的也是快的。
    """
    _register(client, username="ai39d", email="ai39d@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={
            "provider": "openai_compat",
            "name": "连不上的",
            "model": "gpt-x",
            "base_url": "http://127.0.0.1:1/v1",
            "api_key": "sk-1",
        },
    )
    index = client.get("/settings?tab=ai")
    connection_id = _ai_profile_id_from_settings(index.text, "连不上的")

    client.post(f"/settings/ai-profiles/{connection_id}/check")
    card = _ai_card(_tab(client, "ai"))
    icon = _mark_icon(card, "check")

    assert not _slot_is_hidden(icon, "settings-mark-dot")
    assert not _slot_is_hidden(icon, "settings-mark-warn")
    assert "没通" in card


def test_saving_an_edit_with_a_blank_api_key_leaves_the_key_alone(client):
    """★ 「留空 = 别动它」——不是清空。

    key 加密存库、永不回填到页面上，所以这个表单每次打开那个框都是空的；
    把空串当"清掉"的话，改一下模型名就把 key 弄丢了，而且**一点提示都没有**。
    """
    _register(client, username="ai39g", email="ai39g@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "甲", "model": "gpt-x", "api_key": "sk-first"},
    )
    client.post("/settings/intents/create", data={"name": "i", "question_text": "q"})
    index = client.get("/settings?tab=ai")
    connection_id = _ai_profile_id_from_settings(index.text, "甲")
    intent_id = _intent_id_from_settings(_tab(client, "intents"), "i")

    seen, transport = _capturing_transport()
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: transport
    client.post(f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)})
    assert "sk-first" in seen[-1]

    saved = client.post(
        f"/settings/ai-profiles/{connection_id}/update",
        data={"name": "改过名", "model": "gpt-y", "base_url": "", "api_key": ""},
    )
    assert "改过名" in saved.text
    assert "gpt-y" in saved.text

    client.post(f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)})
    assert "sk-first" in seen[-1], "留空把 key 弄丢了"

    # 填了才换
    client.post(
        f"/settings/ai-profiles/{connection_id}/update",
        data={"name": "改过名", "model": "gpt-y", "base_url": "", "api_key": "sk-second"},
    )
    client.post(f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)})
    assert "sk-second" in seen[-1]
    client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)


# ── 研究意图 ─────────────────────────────────────────────────────────────


def _intent_id_from_settings(html, name):
    idx = html.find(name)
    assert idx != -1, html
    match = re.search(r"intents/(\d+)/", html[idx:])
    assert match is not None, html[idx:]
    return int(match.group(1))


def _openai_transport(payload: dict):
    """和 `app/pages/library/tests/test_library.py` 同名 helper 同一种
    构造方式——按项目约定各测试文件各自复制一份，不跨目录 import。"""
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def test_create_intent_then_it_shows_in_the_list(client):
    _register(client, username="finn10", email="finn10@example.org")

    response = client.post(
        "/settings/intents/create",
        data={"name": "crispr-radar", "question_text": "CRISPR base editing 体内递送的最新进展"},
    )
    assert response.status_code == 200
    assert "crispr-radar" in response.text
    assert "还没编译出检索式" in response.text


def test_update_intent_changes_candidate_limit_and_lookback(client):
    _register(client, username="hank10", email="hank10@example.org")
    client.post("/settings/intents/create", data={"name": "update-me", "question_text": "q"})
    index = client.get("/settings?tab=intents")
    intent_id = _intent_id_from_settings(index.text, "update-me")

    response = client.post(
        f"/settings/intents/{intent_id}/update",
        data={
            "name": "update-me", "question_text": "q2", "candidate_limit": "10", "lookback_days": "3",
            "search_kinds": ["literature"],
        },
    )
    assert response.status_code == 200
    assert "候选上限 10" in response.text
    assert "回溯 3 天" in response.text


def test_update_intent_without_any_search_kind_is_rejected_and_changes_nothing(client):
    """★ 回归测试：`search_kinds` 校验排在 `candidate_limit`/`lookback_days`
    后面，之前的实现是"校验一个字段就顺手赋值"，`search_kinds` 校验失败
    时前面已经校验通过的字段已经写进了 ORM 对象——哪怕整条更新因为异常
    被拒绝，这次请求后续渲染报错页面时的查询仍然会把那半条更新带进库。
    `update_intent` 现在先把全部字段校验完才一次性赋值，这里钉住"一个
    字段没通过，所有字段都不改"。"""
    _register(client, username="hank11", email="hank11@example.org")
    client.post("/settings/intents/create", data={"name": "no-kind", "question_text": "q"})
    index = client.get("/settings?tab=intents")
    intent_id = _intent_id_from_settings(index.text, "no-kind")

    response = client.post(
        f"/settings/intents/{intent_id}/update",
        data={"name": "no-kind", "question_text": "q2", "candidate_limit": "10", "lookback_days": "3"},
    )
    assert response.status_code == 200
    assert "不能是空的" in response.text

    after = client.get("/settings?tab=intents")
    assert "候选上限 10" not in after.text
    assert "回溯 3 天" not in after.text
    assert "q2" not in after.text


def test_toggle_then_delete_intent(client):
    _register(client, username="ivy10", email="ivy10@example.org")
    client.post("/settings/intents/create", data={"name": "toggle-me", "question_text": "q"})
    index = client.get("/settings?tab=intents")
    intent_id = _intent_id_from_settings(index.text, "toggle-me")

    toggled = client.post(f"/settings/intents/{intent_id}/toggle", data={"enabled": "0"})
    assert "已停用" in toggled.text

    deleted = client.post(f"/settings/intents/{intent_id}/delete")
    assert "toggle-me" not in deleted.text


# ── 立即运行（⑥.b 从首页搬到这里，2026-11-02）───────────────────────────────
#
# ★ **这三条是搬过来的判据，不是新写的。** 原来住在 `app/pages/home/tests/test_home.py`
#   （`test_run_now_*`），路由是 `/intents/{id}/run-now`；首页删掉之后它们必须跟着
#   功能走到这里，路由变成 `/settings/intents/{id}/run-now`。
#   「搬实现时把判据一起搬」——留在原地会随首页一起被删，而那是**悄悄少掉三条判据**，
#   测试总数降了也没人会注意（§76.6 / ④ 那次踩过）。
#
# 首页那 12 条里其余的处理：6 条这边**早就有等价的**（`test_intent_mutations_require_login`、
# `..._reject_intent_id_from_another_account`、`test_toggle_then_delete_intent`、
# `test_create_intent_then_it_shows_in_the_list`、`test_every_toggle_form_on_this_page_...`、
# `test_replaying_a_stale_toggle_request_...`），3 条是首页自己的（欢迎语、nav 里有首页、
# 首页显示意图列表）→ 功能没了，判据一起作废。


def _empty_sources_transport():
    """让 crossref/pubmed 的 search() 都回"没有命中"。

    这里只关心 `run_discovery` 整条路径能不能同步跑通并落一条成功的
    `DiscoveryRun`；候选怎么解析/去重在 `features/discovery` 自己的测试里覆盖过。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "esearch.fcgi" in url:
            return httpx.Response(200, json={"esearchresult": {"idlist": []}})
        if "efetch.fcgi" in url:
            return httpx.Response(200, text="<PubmedArticleSet/>")
        return httpx.Response(200, json={"status": "ok", "message": {"items": [], "total-results": 0}})

    return httpx.MockTransport(handler)


def _intent_with_ready_query(client, *, name, query="radar query"):
    """建一个意图 + 一个 AI 连接，并把检索式编译出来——「立即运行」的前提。"""
    client.post("/settings/intents/create", data={"name": name, "question_text": "q"})
    client.post(
        "/settings/ai-profiles/create",
        data={
            "provider": "openai_compat", "name": f"{name}-ai",
            "model": "gpt-4o-mini", "api_key": "sk-test",
        },
    )
    index = client.get("/settings?tab=intents")
    intent_id = _intent_id_from_settings(index.text, name)
    connection_id = _ai_profile_id_from_settings(_tab(client, "ai"), f"{name}-ai")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"query": query, "rationale": "r"}
    )
    client.post(f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)})
    del client.app.dependency_overrides[ai_llm_transport_dependency]
    return intent_id


def test_run_now_shows_error_when_intent_disabled(client):
    """停用的意图点「立即运行」→ 拒绝。

    ★ 这条拦的是「按钮 disabled 就够了」那种想法：模板上那个按钮在停用时是
    disabled 的，但 disabled 只挡鼠标，挡不住重放一个 POST（§39.G2 同一类）。
    """
    _register(client, username="ivy12s", email="ivy12s@example.org")
    intent_id = _intent_with_ready_query(client, name="disabled-intent")
    client.post(f"/settings/intents/{intent_id}/toggle", data={"enabled": "0"})

    response = client.post(f"/settings/intents/{intent_id}/run-now")
    assert response.status_code == 200
    assert "已停用" in response.text


def test_run_now_succeeds_after_query_compiled(client):
    """编译过检索式 + 启用着 → 真的同步跑一遍发现，并把结果写在页面上。"""
    _register(client, username="jett12s", email="jett12s@example.org")
    intent_id = _intent_with_ready_query(client, name="run-me")
    client.app.dependency_overrides[metadata_lookup_transport_dependency] = (
        lambda: _empty_sources_transport()
    )

    response = client.post(f"/settings/intents/{intent_id}/run-now")

    assert response.status_code == 200
    assert "发现完了" in response.text
    #: 跑过之后那一行不该再说「还没有运行过」——⑥.b 搬进来的「最近一次运行」就是它
    assert "还没有运行过" not in response.text


def test_compile_intent_query_route_succeeds_and_shows_query(client):
    _register(client, username="liam10", email="liam10@example.org")
    client.post("/settings/intents/create", data={"name": "compile-me", "question_text": "q"})
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "my-ai", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    index = client.get("/settings?tab=intents")
    intent_id = _intent_id_from_settings(index.text, "compile-me")
    connection_id = _ai_profile_id_from_settings(_tab(client, "ai"), "my-ai")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"query": "crispr[tiab] AND base editing[tiab]", "rationale": "聚焦标题/摘要关键词"}
    )

    response = client.post(
        f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)}
    )
    assert response.status_code == 200
    assert "crispr[tiab]" in response.text
    assert "检索式编译成功" in response.text


def test_upsert_then_delete_intent_schedule(client):
    # 故意不用模板里占位符文案同款的 "0 9 * * *"（`placeholder="...0 9 * * *"`
    # 本身就一直出现在 HTML 里），换一个不会和占位符撞上的 cron 串，
    # 靠精确匹配 `value="..."` 属性而不是裸子串来确认保存/删除生效。
    _register(client, username="pike10", email="pike10@example.org")
    client.post("/settings/intents/create", data={"name": "schedule-me", "question_text": "q"})
    index = client.get("/settings?tab=intents")
    intent_id = _intent_id_from_settings(index.text, "schedule-me")

    response = client.post(
        f"/settings/intents/{intent_id}/schedule", data={"cron": "0 10 * * *", "enabled": "on"}
    )
    assert response.status_code == 200
    assert 'value="0 10 * * *"' in response.text

    deleted = client.post(f"/settings/intents/{intent_id}/schedule/delete")
    assert deleted.status_code == 200
    assert 'value="0 10 * * *"' not in deleted.text


# ── 标签库 ───────────────────────────────────────────────────────────────
#
# 这一块是从文献库页搬过来的（E7 TODO 清单里那条）：合并标签 / AI 分组提案 /
# AI 重复标签都是对**整个标签池**做手术，不是"浏览文献时顺手对这一篇做点
# 什么"，Paperpile 的文献库页上也没有它们。
#
# **测试里仍然要用文献库页的路由来造标签**（`works/{id}/tags/add`）——那条是
# "给这一篇打个标签"，本来就该留在文献库页。设置页只管标签池本身。
#
# 设置页其余每一块都是账号级的，只有这一块带 `library_id`：标签是库内实体
# （`tags` 上 UNIQUE(library_id, name)，`work_tags` 自己也带 library_id），
# 跨库合并无法表达，所以必须先选一个库。


def _import_one(client, *, title="Tag Pool Paper") -> int:
    response = client.post(
        _import_url(client),
        data={"format": "ris", "raw_text": f"TY  - JOUR\nTI  - {title}\nPY  - 2023///\nER  -\n"},
    )
    match = re.search(r"work_id=(\d+)", response.text)
    assert match is not None, response.text
    return int(match.group(1))


def _library_url(client) -> str:
    return str(client.get("/library").url).replace(str(client.base_url), "")


def _add_tag(client, library_url, work_id, name) -> int:
    """打一个标签，并从**设置页**上把它的 id 读回来。

    不从文献库页的侧栏抓（test_library.py 里那个 `_add_tag` 是那么做的）：
    这里要验的就是设置页，顺手确认标签出现在设置页的勾选列表里。
    """
    client.post(f"{library_url}works/{work_id}/tags/add", data={"name": name})
    return _tag_id_from_settings(_tab(client, "tags"), name)


def _tag_id_from_settings(html, name) -> int:
    """从设置页的标签池里把某个标签的 id 读出来。

    §44 把这张卡片从"勾选列表"改成了一行一个标签，原来那个锚点
    （`name="tag_ids" value="..."` 那个复选框）**没了**。现在锚的是
    "名字" + "它后面那一行自己的路由路径"——和别的几张卡片的
    `_connection_id_from_settings` / `_ai_profile_id_from_settings` 同一个套路，
    而路由路径比任何视觉元素都稳。
    """
    idx = html.find(f'fw-bold">{name}</span>')
    assert idx != -1, f"设置页上没找到标签「{name}」"
    match = re.search(r"/settings/tags/(\d+)/", html[idx:])
    assert match is not None, html[idx : idx + 400]
    return int(match.group(1))


def _tag_library_id_from_settings(html) -> int:
    match = re.search(r'<option value="(\d+)" selected>', html)
    assert match is not None, f"设置页上没有选中的文库：{html}"
    return int(match.group(1))


def _create_ai_profile(client, *, name="tagai"):
    return client.post(
        "/settings/ai-profiles/create",
        data={
            "provider": "openai_compat", "name": name, "model": "gpt-4o-mini",
            "api_key": "sk-test", "base_url": "",
        },
    )


def test_propose_groups_shows_proposed_cluster(client):
    """提案跑完之后**原地渲染**，不重定向——提案不落库，重定向会把它丢掉。

    路由本身只负责排队（同步校验通过就 303 不了，立刻回一个"排上队了"的
    占位），真正的提案内容要等 worker（这里手动代跑）跑完之后去
    `/settings/tags/propose-result/{job_id}` 才能看到。"""
    _register(client, username="sprop2", email="sprop2@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "prop")
    tag_a = _add_tag(client, library_url, work_id, "prop-a")
    tag_b = _add_tag(client, library_url, work_id, "prop-b")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    _create_ai_profile(client)

    transport = _openai_transport({"clusters": [{"name": "grouped-tag", "tag_ids": [tag_a, tag_b]}]})

    enqueue_response = client.post(
        "/settings/tags/propose-groups", data={"library_id": library_id, "fragment": "true"}
    )
    assert enqueue_response.status_code == 200
    job_id = _run_queued_propose_job(client, enqueue_response.text, transport=transport)

    response = client.get(f"/settings/tags/propose-result/{job_id}")

    assert response.status_code == 200
    assert "AI 分组提案" in response.text
    assert "grouped-tag" in response.text
    assert "prop-a" in response.text
    assert "prop-b" in response.text


def test_propose_simplify_shows_merge_and_disable_proposals(client):
    """一次提案里两种东西都要能渲染出来：建议合并的簇 + 建议停用的单条。"""
    _register(client, username="sprop11", email="sprop11@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "simp")
    specific_a = _add_tag(client, library_url, work_id, "iranian-patients")
    specific_b = _add_tag(client, library_url, work_id, "patient-population")
    vague = _add_tag(client, library_url, work_id, "screening")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    _create_ai_profile(client)

    transport = _openai_transport(
        {
            "merges": [{"name": "patient-population", "tag_ids": [specific_a, specific_b]}],
            "disables": [{"tag_id": vague, "reason": "太泛，没区分度"}],
        }
    )

    enqueue_response = client.post(
        "/settings/tags/propose-simplify", data={"library_id": library_id, "fragment": "true"}
    )
    assert enqueue_response.status_code == 200
    job_id = _run_queued_propose_job(client, enqueue_response.text, transport=transport)

    response = client.get(f"/settings/tags/propose-result/{job_id}")

    assert response.status_code == 200
    assert "AI 精简建议" in response.text
    assert "iranian-patients" in response.text
    assert "patient-population" in response.text
    assert "screening" in response.text
    assert "太泛，没区分度" in response.text
    assert "确认合并" in response.text
    assert "确认停用" in response.text


# ── 确认一条合并建议只去掉那一条（用户 2026-10-20："只点了一组，整个推荐都
#    关闭了，这是不对的"）────────────────────────────────────────────────


def test_confirming_a_merge_as_a_fragment_only_returns_the_tag_pool(client):
    """★ 提案**不落库**（只提案，确认才改库），所以确认那一下整页刷新会把剩下
    的建议一起弄丢。片段这条路只回标签池那一块，页面不重载，剩下几条还在。"""
    _register(client, username="smergefrag1", email="smergefrag1@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "frag-a")
    tag_b = _add_tag(client, library_url, work_id, "frag-b")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        "/settings/tags/merge",
        data={
            "library_id": library_id,
            "tag_ids": [tag_a, tag_b],
            "target_name": "frag-merged",
            "fragment": "true",
        },
    )

    assert response.status_code == 200
    assert 'id="tag-pool"' in response.text
    assert 'fw-bold">frag-merged</span>' in response.text
    assert "<span>frag-a</span>" not in response.text
    # 只回那一块：既不是整页，也不碰提案结果区（服务端手里已经没有那份提案了）
    assert "<!doctype html>" not in response.text.lower()
    assert 'id="tag-proposals"' not in response.text


# ── AI 点评模板（用户 2026-10-20："搞成可以填多个、选多个的列表模式"）──────


def _template_ids(text: str) -> list[int]:
    import re

    return [int(n) for n in re.findall(r'action="/settings/ai-review-templates/(\d+)"', text)]


def test_the_review_template_card_starts_empty_and_takes_a_new_section(client):
    _register(client, username="tpl1", email="tpl1@example.org")

    page = client.get("/settings?tab=ai-review").text
    assert 'id="ai-review"' in page
    assert "还没有模板" in page

    response = client.post(
        "/settings/ai-review-templates",
        data={"name": "一句话结论", "instruction": "用一句话说结论"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "一句话结论" in response.text
    assert "用一句话说结论" in response.text
    assert len(_template_ids(response.text)) == 1


def test_compiling_a_description_fills_the_box_without_saving_it(client):
    """★ 编译结果是**提案**：填进输入框，用户确认才存。

    所以这条断言两件事——回来的那段文字是 AI 写的，而**重新打开设置页看不到
    它**（没落库）。和两个 AI 标签提案按钮同一个产品选择。
    """
    _register(client, username="tplcomp", email="tplcomp@example.org")
    _create_ai_profile(client)
    client.post(
        "/settings/ai-review-templates",
        data={"name": "待编译", "description": "我想要一段速读"},
    )
    template_id = _template_ids(_tab(client, "ai-review"))[0]
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"instruction": "用 3-5 句写一段速读，摘要里没有的不要编"}
    )

    response = client.post(
        "/settings/ai-review-templates/compile",
        data={
            "template_id": template_id,
            "name": "待编译",
            "description": "我想要一段速读",
            "fragment": "true",
        },
    )

    assert response.status_code == 200
    assert response.json()["instruction"] == "用 3-5 句写一段速读，摘要里没有的不要编"
    assert "用 3-5 句写一段速读" not in client.get("/settings?tab=ai-review").text


def test_saving_an_edit_does_not_silently_disable_or_reorder(client):
    """★ 行内那个编辑面板只发名字/描述/要求三个字段。

    `enabled` / `sort_order` 要是写成 `Form(False)` / `Form(0)`，用户只改了个
    名字，这个模板就被**悄悄停用并挪到最前面**了——而他什么提示都看不到。
    """
    _register(client, username="tpl4b", email="tpl4b@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-review-templates", data={"name": name, "description": "人话"})
    ids = _template_ids(_tab(client, "ai-review"))

    response = client.post(
        f"/settings/ai-review-templates/{ids[1]}",
        data={"name": "乙改名", "description": "人话", "instruction": ""},
        follow_redirects=True,
    )

    assert "现在有 2 个、勾中 2 个" in response.text     # 没被停用
    assert "已停用" not in response.text
    # 顺序没动。**不要拿名字在 HTML 里的先后位置来断言**：成功提示
    # 「「乙改名」存好了」在页面顶部的横幅里，比卡片还早出现。
    assert _template_ids(response.text) == ids


def test_moving_a_template_changes_the_order_on_the_page(client):
    _register(client, username="tpl4c", email="tpl4c@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-review-templates", data={"name": name, "description": "人话"})
    ids = _template_ids(_tab(client, "ai-review"))

    response = client.post(
        f"/settings/ai-review-templates/{ids[1]}/move",
        data={"direction": "up"},
        follow_redirects=True,
    )

    assert _template_ids(response.text) == [ids[1], ids[0]]


def test_deleting_a_template_says_the_existing_sections_stay(client):
    """那些字可能是用户自己改过的——删模板不该把它们一起扔掉，而且得说清楚。"""
    _register(client, username="tpl5", email="tpl5@example.org")
    client.post("/settings/ai-review-templates", data={"name": "待删", "instruction": "x"})
    template_id = _template_ids(_tab(client, "ai-review"))[0]

    response = client.post(
        f"/settings/ai-review-templates/{template_id}/delete", follow_redirects=True
    )

    assert "删了「待删」" in response.text
    assert "留着" in response.text
    assert _template_ids(response.text) == []


# ── AI 标签模板（⑧.1，2026-11-10）────────────────────────────────────────
#
# 和上面「AI 点评模板」那组路由结构对称，但设置页**还没有**给它配一张卡片
# （那是 ⑧.6 的工作），所以这里不能照抄 `_template_ids` 那种从渲染好的
# HTML 里拿 id 的写法——改用 `domain/ai_tag_templates` 直接查库，拿 session
# 的方式见 `app/pages/activity/tests/test_activity.py` 开头那句注释。


def _tag_session(client):
    return client.app.dependency_overrides[db_dependency]()


def _run_queued_propose_job(client, response_text, *, transport):
    """手动把 propose 路由刚排进队列的那条 job 跑完。

    测试环境没有真的 worker 进程在转，这里代它做 `app/worker/loop.py` +
    `app/worker/registry.py` 的 `_run_tag_grouping_propose` 做的事：从响应
    （带 `data-pending-job-id` 的那个片段）里挖出 job_id，用
    `claim_next_job` 把它从 `queued` 抢成 `running`（`run_propose_job` 结尾
    会切到 `succeeded`/`failed`，这条边只在 `running` 下合法，跳过抢占这
    一步会在那里炸 `InvalidTransition`），解析 `connection_id` 对应的 AI
    连接，再调 `run_propose_job`。调用方随后应该去
    `/settings/tags/propose-result/{job_id}` 取真正的结果，不是看这次
    enqueue 的响应——enqueue 的响应只是"排上队了"那一刻的占位。"""
    match = re.search(r'data-pending-job-id="(\d+)"', response_text)
    assert match is not None, f"响应里没有排队中的 job id：{response_text}"
    job_id = int(match.group(1))

    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        job = claim_next_job(session, kinds=[JOB_KIND_PROPOSE], worker_id="test", lease_seconds=3600)
        assert job is not None and job.id == job_id, f"没抢到预期的 job（抢到的是 {job!r}）"
        provider, model, base_url, api_key = resolve_ai_profile(session, job.payload["connection_id"])
        run_propose_job(
            session, job, provider=provider, model=model, api_key=api_key, base_url=base_url,
            transport=transport, resolve=lambda host: ["93.184.216.34"],
        )
        session.commit()
    finally:
        gen.close()
    return job_id


def _tag_template_ids(client, username: str) -> list[int]:
    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account_id = verify_password(
            session, username_or_email=username, password=PASSWORD
        ).id
        return [t.id for t in list_tag_templates(session, account_id=account_id)]
    finally:
        gen.close()


def test_a_tag_template_can_be_created_and_persists(client):
    _register(client, username="ttpl1", email="ttpl1@example.org")

    response = client.post(
        "/settings/ai-tag-templates",
        data={"name": "研究方法", "instruction": "按研究方法打标签"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    ids = _tag_template_ids(client, "ttpl1")
    assert len(ids) == 1


def test_saving_a_tag_template_edit_does_not_silently_disable_or_reorder(client):
    """理由同点评模板那条同名测试：`enabled`/`sort_order` 必须是可选的。"""
    _register(client, username="ttpl9", email="ttpl9@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-tag-templates", data={"name": name, "description": "人话"})
    ids = _tag_template_ids(client, "ttpl9")

    client.post(
        f"/settings/ai-tag-templates/{ids[1]}",
        data={"name": "乙改名", "description": "人话", "instruction": ""},
    )

    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account_id = verify_password(session, username_or_email="ttpl9", password=PASSWORD).id
        templates_now = list_tag_templates(session, account_id=account_id)
        assert all(t.enabled for t in templates_now)
        assert [t.id for t in templates_now] == ids
    finally:
        gen.close()


def test_deleting_a_tag_template_removes_it(client):
    _register(client, username="ttpl14", email="ttpl14@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "待删", "instruction": "x"})
    template_id = _tag_template_ids(client, "ttpl14")[0]

    response = client.post(
        f"/settings/ai-tag-templates/{template_id}/delete", follow_redirects=True
    )

    assert "删了「待删」" in response.text
    assert _tag_template_ids(client, "ttpl14") == []


# ── 浏览器扩展令牌（2026-10-21 照 §39 那份布局规范改）─────────────────────
#
# 改之前它是一张 `<table>` + 三段 prose + 一直摊着的新建表单。后端一行没动。


def _make_token(client, name):
    """发一个令牌，返回它的 id。

    这条路由**直接渲染整页**（明文只有这一次能拿到，重定向会把它带进 URL），
    所以 id 得从回来那一页上捞。
    """
    page = client.post("/settings/extension/tokens/create", data={"name": name}).text
    return int(re.findall(r"/settings/extension/tokens/(\d+)/revoke", page)[-1])


def _extension_card(html):
    return html[html.index('id="extension"') : html.index(PANE_END)]


def _mark_icon(card, panel):
    """某一行上那个图标按钮的 HTML。

    **不能只按 `data-panel="x"` 切**：面板区（`.settings-row-main`）在 DOM 里排
    在按钮组（`.settings-row-actions`）前面，而两者的 `data-panel` 值一模一样，
    那样切出来的是面板 div。所以连 class 一起当锚点。
    """
    head = f'class="settings-mark-icon" data-panel="{panel}"'
    assert head in card, panel
    return card.split(head, 1)[1].split("</button>", 1)[0]


def _slot_is_hidden(icon, cls):
    """图标上那个圆点 / `!` 现在是**藏着**的吗。

    它们永远渲染、显隐靠 `visibility`（§39.C3），所以判定要**只看那个元素自己
    的属性**——按固定字符数去截会把属性截断（`[:40]` 刚好切在 `visibilit` 上，
    踩过）。
    """
    assert cls in icon, cls
    return "visibility:hidden" in icon.split(cls, 1)[1].split(">", 1)[0]


def test_the_plaintext_token_shows_up_above_the_list(client):
    """明文只显示这一次，所以它得在用户一眼能看见的地方——列表上面。"""
    _register(client, username="ext6", email="ext6@example.org")

    page = client.post("/settings/extension/tokens/create", data={"name": "甲"}).text
    card = _extension_card(page)

    assert "只显示这一次" in card
    assert card.index("alert-success") < card.index("list-group list-group-flush")
    # 这条路由不能 303（明文会进 URL → 浏览器历史 + 访问日志），所以靠表单
    # action 上那个片段把人带回这张卡片
    assert 'action="/settings/extension/tokens/create#extension"' in card


def test_revoking_comes_back_to_the_extension_card(client):
    _register(client, username="ext7", email="ext7@example.org")
    token_id = _make_token(client, "甲")

    response = client.post(
        f"/settings/extension/tokens/{token_id}/revoke", follow_redirects=False
    )

    assert response.headers["location"].endswith("#extension")


# ── 研究意图改成 §39 的形状（2026-10-21，§39.I 的第 2 张）─────────────────
#
# 改之前这是整页最乱的一张：一行上摊 5 段正文 + 底下一个 `<details>` 里塞两个
# 表单 + 行上一个选 AI 连接的 `<select>`。后端只动了一处（编译不再强制要
# connection_id，见下面那条测试）。


def _make_intent(client, name, question="一句问题"):
    client.post("/settings/intents/create", data={"name": name, "question_text": question})
    return _intent_id_from_settings(_tab(client, "intents"), name)


def test_compiling_uses_the_default_ai_connection_when_none_is_given(client):
    """★ 行上不再摆一个选 AI 连接的下拉：没传就用账号默认那个。

    这一页另外两处调 LLM 的地方（AI 点评模板的编译、AI 标签提案）本来就是这么
    解析的，只有这里要用户在每一行先挑一次——而他在「AI 模型连接」那一块已经
    答过"哪个是默认"了。传了还是用传来那个（向后兼容）。
    """
    _register(client, username="int-h", email="int-h@example.org")
    intent_id = _make_intent(client, "用默认")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "默认那个", "model": "m", "api_key": "sk-x"},
    )
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"query": "foo[tiab]", "rationale": "r"}
    )

    response = client.post(f"/settings/intents/{intent_id}/compile", data={})

    assert response.status_code == 200
    assert "检索式编译成功" in response.text
    assert "foo[tiab]" in response.text
    client.app.dependency_overrides.pop(ai_llm_transport_dependency, None)


# ── 标签分组（§39.I 之外的一张新卡片，2026-10-21）───────────────────────────
#
# 它和「标签库」长得像但管的是另一件事：那张卡片管标签本身（改色/合并/删），
# 这张管"把标签分堆"。两张都是**库级**的（设置页上唯一的两块），所以都有一个
# 选库的下拉。


def _tag_groups_card(html):
    """「标签分组」是标签库 tab 的最后一张卡片。"""
    return html[
        html.index('id="tag-groups"')
        : html.index(PANE_END)
    ]


def _group_row(card, group_id):
    anchor = f"/settings/tag-groups/{group_id}"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def _group_id_from_settings(html, name) -> int:
    card = _tag_groups_card(html)
    idx = card.find(f'fw-bold">{name}</span>')
    assert idx != -1, f"设置页上没找到分组「{name}」"
    match = re.search(r"/settings/tag-groups/(\d+)", card[idx:])
    assert match is not None, card[idx : idx + 400]
    return int(match.group(1))


def _make_group(client, library_id, name) -> int:
    client.post("/settings/tag-groups", data={"library_id": library_id, "name": name})
    return _group_id_from_settings(_tab(client, "tags"), name)


def _group_names(client):
    card = _tag_groups_card(_tab(client, "tags"))
    return re.findall(r'fw-bold">([^<]+)</span>', card)


def test_renaming_a_group(client):
    _register(client, username="grp07", email="grp07@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")

    client.post(
        f"/settings/tag-groups/{group_id}",
        data={"library_id": library_id, "name": "模式生物"},
    )

    assert _group_names(client) == ["模式生物"]


def test_deleting_a_group_needs_the_confirm_box(client):
    """★ §10.4「不可撤销的拦」：标签和文献都没事，但**归属没了**——一个二十
    个标签的组删掉之后要一个个点回去，没有哪个动作能把它变回来。"""
    _register(client, username="grp13", email="grp13@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")

    response = client.post(
        f"/settings/tag-groups/{group_id}/delete",
        data={"library_id": library_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert f"edit=grp-del-{group_id}" in response.headers["location"]
    # 真的没删掉
    assert _group_names(client) == ["物种"]


def test_deleting_a_group_keeps_the_tags_and_says_how_many_came_loose(client):
    """★ 删组不删标签：标签回到「未分组」，而提示里要把"有几个"说出来——
    那是用户判断自己删对没删对的唯一依据。"""
    _register(client, username="grp14", email="grp14@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    response = client.post(
        f"/settings/tag-groups/{group_id}/delete",
        data={"library_id": library_id, "confirm": "true"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "notice=" in response.headers["location"]
    page = client.get("/settings?tab=tags").text
    assert _tag_groups_card(page).count('fw-bold">') == 0
    # 标签本身还在，而且回到了未分组
    assert 'fw-bold">甲</span>' in _tags_card(page)
    assert "1 个标签还没分组" in _tag_groups_card(page)


# ── AI 提案：两种提案长得一样，后果完全不同 ────────────────────────────────


def test_the_two_kinds_of_proposal_post_to_different_routes(client):
    """★★ 这一轮最要紧的一条断言。

    「建议分组」和「找重复」渲染出来的是**同一个形状**（同一份片段、同一个
    `__mergeOneProposal` 发的 fetch），但后果完全不同：一边建组（可逆、标签
    一个不动），一边合并（不可逆）。§34.1 那笔债就是模板里写死了一个 action、
    而两种提案共用它——于是"按钮说分组、点下去在合并"。

    所以 action 和按钮文案必须跟着提案的种类走，而且得有东西钉住它。"""
    _register(client, username="grp30", email="grp30@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "kind")
    tag_a = _add_tag(client, library_url, work_id, "kind-a")
    tag_b = _add_tag(client, library_url, work_id, "kind-b")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    _create_ai_profile(client)

    transport = _openai_transport({"clusters": [{"name": "一组", "tag_ids": [tag_a, tag_b]}]})

    groups_enqueue = client.post(
        "/settings/tags/propose-groups", data={"library_id": library_id, "fragment": "true"}
    )
    groups_job_id = _run_queued_propose_job(client, groups_enqueue.text, transport=transport)
    groups = client.get(f"/settings/tags/propose-result/{groups_job_id}").text
    assert 'action="/settings/tag-groups/apply"' in groups
    assert "确认分组" in groups
    assert "不可逆" not in groups            # 分组不毁任何东西，别拿合并那套话吓人
    assert "/settings/tags/merge" not in groups

    dups_enqueue = client.post(
        "/settings/tags/propose-duplicates", data={"library_id": library_id, "fragment": "true"}
    )
    dups_job_id = _run_queued_propose_job(client, dups_enqueue.text, transport=transport)
    dups = client.get(f"/settings/tags/propose-result/{dups_job_id}").text
    assert 'action="/settings/tags/merge"' in dups
    assert "确认合并" in dups
    assert "不可逆" in dups
    assert "/settings/tag-groups/apply" not in dups


def test_applying_a_group_proposal_creates_the_group_and_returns_the_tag_pool(client):
    """点「确认分组」回的是**标签池**那一块（每行的分组灰字变了），和
    「确认合并」同一个形状——所以前端那个 `__mergeOneProposal` 一行都不用改。"""
    _register(client, username="grp31", email="grp31@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "apply-a")
    tag_b = _add_tag(client, library_url, work_id, "apply-b")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        "/settings/tag-groups/apply",
        data={
            "library_id": library_id,
            "tag_ids": [str(tag_a), str(tag_b)],
            "target_name": "物种",
            "fragment": "true",
        },
    )

    assert response.status_code == 200
    assert '<div id="tag-pool"' in response.text
    assert "<html" not in response.text
    # 两个标签都进了那个新组
    assert response.text.count("· 物种") == 2
    assert _group_names(client) == ["物种"]


# == 标签 / 分组停用（2026-10-22，§46.9②）================================
#
# 停用 = **打不上**，而"打不上"靠界面上彻底不可见来实现（标签▾ 下拉里不列
# 停用的，所以选不到）。设置页是**唯一**还列着它们的地方——看不见就等于停用
# 一次就再也启用不回来了。


def _disable_tag(client, library_id, tag_id):
    return client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "0"}
    )


def test_disabling_a_tag_keeps_it_on_this_card_so_you_can_enable_it_back(client):
    """★★ 这一条是整件事的闸。

    `list_tags` 默认**不含**停用的（刻意的默认，让每个消费方自动正确），设置
    页因此要显式传 `include_disabled=True`。漏传的话这张卡片上那一行直接消失
    ——而它是唯一能把标签启用回来的入口，于是停用变成了一个不可逆操作，还
    不报任何错。
    """
    _register(client, username="tgl02", email="tgl02@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    _disable_tag(client, library_id, tag_id)

    card = _tags_card(_tab(client, "tags"))
    assert 'fw-bold">甲</span>' in card          # 还在
    row = _tag_row(card, tag_id)
    assert "settings-state-dot is-off" in row    # 红点
    assert ">启用</button>" in row               # 按钮翻过来了

    client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "1"}
    )
    assert "settings-state-dot is-on" in _tag_row(_tags_card(_tab(client, "tags")), tag_id)


def test_disabling_a_group_disables_the_tags_in_it_and_says_how_many(client):
    """★ 组上那个开关是对**整组成员**的批量开关（用户 2026-10-22 指出的）。

    归属一个都不改——所以组里计数还是 1，点「启用」全都回来。提示里要把
    "连几个标签一起"说出来：对称级联会把组里本来单独停用的那一个也启用回来，
    那个数是用户判断自己点对没点对的唯一依据。
    """
    _register(client, username="tgl06", email="tgl06@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")
    _put_in_group_via_settings(client, library_id, tag_id, group_id)

    off = client.post(
        f"/settings/tag-groups/{group_id}/toggle",
        data={"library_id": library_id, "enabled": "0"},
    )

    assert "连里面 1 个标签一起停用了" in off.text
    row = _group_row(_tag_groups_card(off.text), group_id)
    assert "settings-state-dot is-off" in row
    assert ">启用</button>" in row
    assert "（1 个标签）" in row, "归属不动"
    # ★ 这就是用户报的那件事：组停用了，上面那个标签也得是红点
    assert "settings-state-dot is-off" in _tag_row(_tags_card(off.text), tag_id)


def test_a_tag_outside_the_group_is_not_touched_by_the_group_toggle(client):
    """★★ 单向：组上的动作只碰**它自己的**成员，组外的标签一个都别动。"""
    _register(client, username="tgl06c", email="tgl06c@example.org")
    inside, outside = _seed_tags(client, "组里的", "组外的")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")
    _put_in_group_via_settings(client, library_id, inside, group_id)

    off = client.post(
        f"/settings/tag-groups/{group_id}/toggle",
        data={"library_id": library_id, "enabled": "0"},
    )

    card = _tags_card(off.text)
    assert "settings-state-dot is-off" in _tag_row(card, inside)
    assert "settings-state-dot is-on" in _tag_row(card, outside)


def _put_in_group_via_settings(client, library_id, tag_id, group_id):
    return client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )


# == 分组的「编辑」面板里勾选成员（2026-10-22，用户指出 v1 就是这么做的）==
#
# v1 的形状是**标签池按组分节**（每组一张表列出组内标签 + 一条批量工具条）。
# v2 的标签池是平铺的一行一个，所以"勾选成员"挂在**组自己那一行**的编辑面板
# 里——同一件事，复用 §39.D5 那套行内编辑面板，不另造一套分节视图。


def test_unchecking_everything_really_empties_the_group(client):
    """★ 全都取消勾的时候浏览器**一个 `tag_ids` 都不发**，这一下必须真的清空。

    靠的是 `members_submitted` 那个隐藏标记：没有它的话"全取消"和"这个表单
    压根没带成员那一段"在服务端看来一模一样。
    """
    _register(client, username="mem03", email="mem03@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    client.post(
        f"/settings/tag-groups/{group_id}",
        data={"library_id": library_id, "name": "物种", "members_submitted": "1"},
    )

    assert "（0 个标签）" in _group_row(_tag_groups_card(_tab(client, "tags")), group_id)


def test_renaming_without_the_members_marker_leaves_the_members_alone(client):
    """★★ 这条是那个隐藏标记存在的全部理由。

    一个只想改名字的请求（旧书签、脚本、以后拆出去的另一个表单）不带
    `members_submitted`，**不能**被当成"清空成员"——那会悄悄洗掉整组归属，
    而且什么提示都没有。
    """
    _register(client, username="mem04", email="mem04@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    client.post(
        f"/settings/tag-groups/{group_id}", data={"library_id": library_id, "name": "改个名"}
    )

    page = client.get("/settings?tab=tags").text
    row = _group_row(_tag_groups_card(page), group_id)
    assert "改个名" in row
    assert "（1 个标签）" in row          # 成员一个没动


def test_editing_one_group_does_not_empty_another(client):
    """★ 这个面板回答的是"这个组里有哪些标签"，不是"每个标签该在哪个组"。

    属于**别的**组、又没被勾的标签一个都不碰——不这么限制的话，编辑 A 组会把
    B 组清空（它那几个标签在 A 的列表里都是没勾的状态）。
    """
    _register(client, username="mem05", email="mem05@example.org")
    in_a, in_b = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    group_a = _make_group(client, library_id, "A 组")
    group_b = _make_group(client, library_id, "B 组")
    client.post(
        f"/settings/tags/{in_a}/groups", data={"library_id": library_id, "group_ids": str(group_a)}
    )
    client.post(
        f"/settings/tags/{in_b}/groups", data={"library_id": library_id, "group_ids": str(group_b)}
    )

    # 编辑 A 组，只勾它自己那一个
    client.post(
        f"/settings/tag-groups/{group_a}",
        data={
            "library_id": library_id,
            "name": "A 组",
            "members_submitted": "1",
            "tag_ids": [str(in_a)],
        },
    )

    card = _tag_groups_card(_tab(client, "tags"))
    assert "（1 个标签）" in _group_row(card, group_a)
    assert "（1 个标签）" in _group_row(card, group_b)    # B 组没被洗掉


# ── ★ 启停按钮必须传目标值（2026-10-22，§39.G2 有了反例）─────────────────
#
# 实测：AI 连接 / 数据源凭据 / 研究意图 / AI 点评模板四个按钮原来都是
# `enabled = not x.enabled`——在服务端"翻一下"。后果是按钮上写着「停用」、
# 点完却变成启用：从一屏已经过期的页面上点、连点两下、或者两个标签页同时
# 点，结果取决于到达顺序。下面两条分别钉住"表单里有目标值"和"同一个请求
# 重放两次结果一样"。


def test_replaying_a_stale_toggle_request_twice_lands_on_the_same_state(client):
    """★ 同一个启停请求重放两次，结果和重放一次一样（幂等）。

    这就是"在一屏过期的页面上连点两下"。服务端"翻一下"的话第二次会把它
    弹回启用——用户看到的是"按钮写着停用，点完却启用了"。
    """
    _register(client, username="tgtstale", email="tgtstale@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "stale-me", "model": "m", "api_key": "sk-test"},
    )
    profile_id = _ai_profile_id_from_settings(_tab(client, "ai"), "stale-me")

    def row_now():
        # `_row_of` 是写死 `/settings/connections/` 的（那是凭据卡片的），
        # 这里按 AI 连接自己那一行的 id 切。
        card = _ai_card(_tab(client, "ai"))
        i = card.index(f"/settings/ai-profiles/{profile_id}/")
        start = card.rfind('<div class="list-group-item">', 0, i)
        nxt = card.find('<div class="list-group-item">', i)
        return card[start : nxt if nxt != -1 else len(card)]

    url = f"/settings/ai-profiles/{profile_id}/toggle"
    client.post(url, data={"enabled": "0"})
    after_once = row_now()
    client.post(url, data={"enabled": "0"})          # 过期那一屏上再点一下
    after_twice = row_now()

    assert "settings-state-dot is-off" in after_once
    assert "settings-state-dot is-off" in after_twice, "重放把它弹回成了启用"
# ── §39.I 第 6–10 张：五张**单值型**卡片（2026-10-22）────────────────────────
#
# §39.A5：单值设置不是列表，所以保持"一个表单"的形状——硬塞成 list-group 是为
# 形式牺牲内容。这一轮做的只有 §39.A2（标题行 + 一句现状摘要 + 右端一个 `?`）
# 和 §39.F4（正文里一段 prose 都不留）。**后端一行没动。**


def _card_between(html, start_id, end_marker):
    return html[html.index(f'id="{start_id}"') : html.index(end_marker)]


def _naming_card(html):
    return _card_between(html, "naming", PANE_END)


def _mail_card(html):
    return _card_between(html, "mail", PANE_END)


def _proxy_card(html):
    return _card_between(html, "proxy", PANE_END)


# ── §39.I 第 10 张：邮件发送改成「列表 + 单选生效」（2026-10-23）──────────────
#
# 用户 2026-10-22：「邮件发送也是一样，都按照一个逻辑。」
#
# 存的地方本来就是 `domain/connections` 的 `kind="smtp"`（§33.1），所以
# `enabled`（这条能不能用）和 `is_default`（★ 发信实际用哪条）本来就是两列、
# 两种标记（§39.G1）。**四张卡片里只有这一张零数据迁移**：老代码建行时就是
# enabled + is_default，库里已有的每一条本来就满足"生效的那条"的条件。
#
# 和机构代理那张的唯一结构性差别：**「测一下」按行给**（SMTP 凭据在服务端，
# 服务端自己就能测；代理那条必须交给扩展，而那条循环是账号级的，§52.6）。


def _make_mail(client, name, host, **extra):
    data = {
        "name": name,
        "host": host,
        "port": "587",
        "username": "me@example.org",
        "from_addr": "me@example.org",
        "security": "starttls",
        "password": "app-password",
    }
    data.update(extra)
    client.post("/settings/mail-profiles", data=data)
    return _mail_id_from_settings(_tab(client, "mail"), name)


def _mail_id_from_settings(html, name):
    """★ 锚在**那一行的粗体名字**上，不是裸文本：标题栏那句摘要里也会出现
    「生效的是「甲」」，裸 find() 会先命中它（§39.J13 那条——气泡和摘要里几乎
    一定提到了同一句话）。"""
    card = _mail_card(html)
    idx = card.find(f'fw-bold">{name}</span>')
    assert idx != -1, f"设置页上没找到发信配置「{name}」"
    match = re.search(r"mail-profiles/(\d+)/", card[idx:])
    assert match is not None, card[idx : idx + 400]
    return int(match.group(1))


def _mail_row_of(card, profile_id):
    """★ 按**那一行自己的 id** 切，不按名字——同名的两行会把 split() 骗走
    （§50.8 J12：切片辅助带着"它只对哪张卡片有效"的前提，所以这里是邮件自己
    的一份，不复用 `_row_of` / `_proxy_row_of`）。"""
    anchor = f"/settings/mail-profiles/{profile_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def test_the_first_mail_profile_becomes_the_active_one(client):
    """★ 只配一个邮箱的人加完就该能发信，不该再点一次「设为生效」。"""
    _register(client, username="ml3", email="ml3@example.org")
    first = _make_mail(client, "甲", "smtp.a.example")
    card = _mail_card(_tab(client, "mail"))
    assert "生效的是「甲」" in card
    assert _star_is_hidden(_mail_row_of(card, first)) is False

    second = _make_mail(client, "乙", "smtp.b.example")
    card = _mail_card(_tab(client, "mail"))
    assert "生效的是「甲」" in card, "第二条不该抢生效"
    assert _star_is_hidden(_mail_row_of(card, second)) is True


def test_saving_an_edit_with_a_blank_password_keeps_the_stored_one(client):
    """★★ 密码框永远是空的（我们永不回填），所以"没填"必须等于"别动"——否则
    改一次端口就把密码弄丢，而且一点提示都没有。

    这里只断言"还存着"（面板上那句「已存，留空就是不改」）。**存着的是不是
    原来那个密码**由 `features/mail_delivery` 那条测试走真实加解密路径验
    （页面上永远看不到密码，所以在这一层验不了那件事）。
    """
    _register(client, username="ml11", email="ml11@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example", password="first-secret")
    assert "已存，留空就是不改" in _mail_row_of(_mail_card(_tab(client, "mail")), profile_id)

    client.post(
        f"/settings/mail-profiles/{profile_id}/update",
        data={
            "name": "甲", "host": "smtp.a.example", "port": "2525",
            "username": "me@example.org", "from_addr": "me@example.org",
            "security": "starttls", "password": "",
        },
    )
    row = _mail_row_of(_mail_card(_tab(client, "mail")), profile_id)
    assert "已存，留空就是不改" in row, "改个端口把密码弄丢了"
    assert "2525" in row


def test_clearing_the_password_is_its_own_button_not_an_empty_box(client):
    """★★ 「我没打算改」和「我要清掉」在那个永远空着的框里长得一模一样，所以
    「清掉」必须是一个**独立的、明确按下去的动作**。

    形状上它是同一个表单里带 `formaction` 的提交按钮（面板本身就是 `<form>`，
    不能嵌套，§0.3），而且必须 **formnovalidate**——不然浏览器会先拦下来要求
    「发信服务器」必填，而清密码根本不读那几个字段（§41.3 「删掉定时」同一招）。
    """
    _register(client, username="ml12", email="ml12@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example", password="to-be-cleared")
    row = _mail_row_of(_mail_card(_tab(client, "mail")), profile_id)
    assert f'formaction="/settings/mail-profiles/{profile_id}/clear-password"' in row
    i = row.index(f"/settings/mail-profiles/{profile_id}/clear-password")
    assert "formnovalidate" in row[row.rfind("<button", 0, i) : i]

    client.post(f"/settings/mail-profiles/{profile_id}/clear-password")
    row = _mail_row_of(_mail_card(_tab(client, "mail")), profile_id)
    assert "已存，留空就是不改" not in row
    # 清掉之后那个按钮也跟着消失（没有密码可清了）
    assert "clear-password" not in row


def test_the_password_is_never_rendered_into_the_page(client):
    """★ 把密码回填到 HTML 里等于让任何能看到这个页面的人（或者"查看源代码"）
    拿到它。所以整页里不该出现那个字符串，而且那个框的 value 是空的。"""
    _register(client, username="ml13", email="ml13@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example", password="super-secret-pw")
    page = client.get("/settings?tab=mail").text
    assert "super-secret-pw" not in page
    row = _mail_row_of(_mail_card(page), profile_id)
    i = row.index('name="password"')
    assert 'value=""' in row[i : i + 200]


def test_a_failed_test_comes_back_with_the_reason_not_a_500(client):
    """测不通是"这次没测通"，不是页面坏了（和取件那边同一套）。

    `127.0.0.1:1` 本机立刻 connection refused——不走 DNS、不碰外网，确定性的
    也是快的（§42.5 同一招）。
    """
    _register(client, username="ml16", email="ml16@example.org")
    profile_id = _make_mail(client, "甲", "127.0.0.1", port="1", security="none", password="")
    response = client.post(f"/settings/mail-profiles/{profile_id}/test", follow_redirects=False)
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    row = _mail_row_of(_mail_card(_tab(client, "mail")), profile_id)
    # ✓ 那个标记上：圆点亮着（测过了）+ `!`（没通）
    assert _slot_is_hidden(_mark_icon(row, "check"), "settings-mark-dot") is False
    assert _slot_is_hidden(_mark_icon(row, "check"), "settings-mark-warn") is False


# ── §39.I 第 8 张：机构代理改成「列表 + 单选生效」（2026-10-23）──────────────
#
# 用户 2026-10-22：「机构代理需要从 paperpile 里面找出他们的选择列表，然后让我们
# 选择，然后你也一样让我能够添加多条，然后启用一条。」
#
# 存的地方是 `domain/connections` 的 `kind="download_proxy"`，所以 `enabled`
# （这条能不能用）和 `is_default`（★ 取件实际用哪条）本来就是两列、两种标记
# （§39.G1）。清单在 `caps/proxylist`，**按需搜**，不铺进整页（§33.6）。


PROXY_A = "http://proxy.library.aaa.edu/login?url=$@"


def _make_proxy(client, name, template):
    client.post("/settings/proxies", data={"name": name, "template": template})
    return _proxy_id_from_settings(_tab(client, "proxy"), name)


def _proxy_id_from_settings(html, name):
    card = _proxy_card(html)
    idx = card.find(name)
    assert idx != -1, card
    match = re.search(r"proxies/(\d+)/", card[idx:])
    assert match is not None, card[idx:]
    return int(match.group(1))


def _proxy_row_of(card, proxy_id):
    """★ 按**那一行自己的 id** 切，不按名字——同名的两行会把 split() 骗走
    （§50.8 J12 那条：切片辅助带着"它只对哪张卡片有效"的前提，所以这里是
    机构代理自己的一份，不复用 `_row_of`，那个写死了 connections 的路径）。
    """
    anchor = f"/settings/proxies/{proxy_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def test_the_first_proxy_becomes_the_active_one(client):
    """加第一条就直接生效——不然用户加完一条还得再点一次「设为生效」才会被用，
    而他压根不知道还有这一步（页面上那条代理看着就是配好了的）。"""
    _register(client, username="prx40", email="prx40@example.org")
    pid = _make_proxy(client, "甲校", PROXY_A)
    row = _proxy_row_of(_proxy_card(_tab(client, "proxy")), pid)
    assert "settings-mark-flag" in row
    assert not _star_is_hidden(row)


def test_a_proxy_address_without_the_placeholder_is_rejected_and_keeps_the_panel_open(client):
    """★ §39.D6：存失败要带着 `edit=` 回来，不然用户填的东西全没了——而错误
    提示在页面顶部、这张卡片在中间，他只会看到一条横幅。
    """
    _register(client, username="prx46", email="prx46@example.org")
    bad = client.post(
        "/settings/proxies",
        data={"name": "甲校", "template": "http://proxy.library.aaa.edu/login?url="},
        follow_redirects=False,
    )
    assert bad.status_code == 303
    location = bad.headers["location"]
    assert "error=" in location
    assert "edit=proxy-new" in location
    assert location.endswith("#proxy")
    assert "甲校" not in _proxy_card(_tab(client, "proxy"))


def test_the_institution_list_is_fetched_on_demand_not_rendered_into_the_page(client):
    """★★ 1002 条、86 KB：铺进每一次 `/settings` 就是 §33.6 那个"为没人看的
    东西付费"的原样重犯。整页里只该有一个数字（"清单有多少所"），条目本身
    走 `GET /settings/proxies/search`。
    """
    _register(client, username="prx48", email="prx48@example.org")
    html = client.get("/settings?tab=proxy").text
    assert "Vanderbilt University" not in html
    assert 'class="proxy-pick"' not in html
    assert "1002" in _proxy_card(html)               # 气泡里那句"清单有 N 所"

    hit = client.get("/settings/proxies/search?q=vanderbilt")
    assert hit.status_code == 200
    assert 'class="proxy-pick"' in hit.text
    assert "proxy.library.vanderbilt.edu" in hit.text

    miss = client.get("/settings/proxies/search?q=zzqqxx")
    assert 'class="proxy-pick"' not in miss.text
    assert "zzqqxx" in miss.text                     # 照实说清单里没有
    # 空查询是**浏览**，不是"什么都不给"——清单那么长，先看几条比干瞪眼好
    assert 'class="proxy-pick"' in client.get("/settings/proxies/search").text


def test_the_proxy_status_endpoint_answers_json(client):
    _register(client, username="prx50", email="prx50@example.org")
    _make_proxy(client, "甲校", PROXY_A)
    payload = client.get("/settings/proxies/status").json()
    assert payload["running"] is False
    assert payload["ok"] is False
    assert payload["label"] == "还没测过"


# ── 按模板重整已有附件（2026-10-27）──────────────────────────────────────
#
# 用户：「我们需要在模板那个地方加一个更新的按钮，如果我选择了新模板，要对所有
# 已经存在的文件进行改名。背景里面做，局部刷新，显示成功时间。」
#
# 真正改名那一段在 `features/uploading` 自己的测试里（页面测试够不到 worker）。
# 这一组只管**页面这一侧**：按钮在不在、拦不拦、轮询接口回什么。

RENAME_URL = "/settings/naming-templates/rename-existing"
RENAME_PROGRESS_URL = "/settings/naming-templates/rename-progress"


def test_renaming_everything_asks_for_confirmation_first(client):
    """§10.4：界面上没有一个写着「撤销」的按钮，所以这一下要先勾确认。"""
    _register(client, username="rn3", email="rn3@example.org")

    response = client.post(RENAME_URL, data={})

    assert "要先勾上确认" in response.text
    # 没排队：状态那一行还是空的
    assert "正在后台重整" not in _naming_card(response.text)


def test_confirming_queues_it_and_the_card_says_it_is_running(client):
    _register(client, username="rn4", email="rn4@example.org")
    _make_naming(client, "甲", PATTERN_A)

    response = client.post(RENAME_URL, data={"confirm": "true"})

    assert "排好队了" in response.text
    assert "正在后台重整" in _naming_card(response.text)


def test_a_second_run_is_refused_while_the_first_is_still_pending(client):
    """★ 两条一起跑会互相覆盖对方刚写好的名字，谁赢取决于时序。"""
    _register(client, username="rn6", email="rn6@example.org")
    client.post(RENAME_URL, data={"confirm": "true"})

    response = client.post(RENAME_URL, data={"confirm": "true"})

    assert "已经有一次重整在跑了" in response.text


def test_progress_tells_the_page_whether_it_is_still_running(client):
    _register(client, username="rn7", email="rn7@example.org")

    before = client.get(RENAME_PROGRESS_URL)
    assert before.status_code == 200
    assert before.json() == {"running": False, "text": ""}

    client.post(RENAME_URL, data={"confirm": "true"})

    after = client.get(RENAME_PROGRESS_URL)
    assert after.json()["running"] is True
    assert after.json()["text"] == "正在后台重整……"


# ── 时间按配置的时区显示（2026-10-27）────────────────────────────────────
#
# `app/shell/templating.local_time` 没有自己的 tests 目录（`app/shell` 的东西
# 一向在页面测试里覆盖，`tagcolors` 也是这样），所以放这儿。


def _fake_settings(tz):
    class _S:
        timezone = tz
    return lambda: _S()


def test_local_time_shifts_a_naive_utc_timestamp_into_the_configured_zone(monkeypatch):
    """★ 库里存的是**朴素 UTC**。直接 strftime 等于把 UTC 的数字当本地时间
    给用户看，而没有任何一步会报错——用户只会觉得"这个时间怎么不对"。"""
    from datetime import datetime

    from app.shell import templating

    moment = datetime(2026, 7, 1, 12, 0)   # 朴素 UTC

    monkeypatch.setattr(templating, "settings", _fake_settings("America/Chicago"))
    assert templating.local_time(moment) == "07-01 07:00"      # CDT = UTC-5

    monkeypatch.setattr(templating, "settings", _fake_settings("Asia/Shanghai"))
    assert templating.local_time(moment) == "07-01 20:00"      # UTC+8


# ── 越权：拿别的账号的 id ────────────────────────────────────────────────


def test_another_accounts_records_are_not_found(client):
    """设置页上每一类按 id 操作的记录：别的账号一律 404（不区分"没有"和"不是你的"）。"""
    _register(client, username="owner9", email="owner9@example.org")
    naming = _make_naming(client, "甲", PATTERN_A)
    source = _make_source(client, "crossref", "别人的凭据")
    _create_ai_profile(client, name="别人的AI")
    ai = _ai_profile_id_from_settings(_tab(client, "ai"), "别人的AI")
    intent = _make_intent(client, "别人的意图")
    client.post("/settings/ai-review-templates", data={"name": "我的点评", "instruction": "x"})
    review = _template_ids(_tab(client, "ai-review"))[0]
    client.post("/settings/ai-tag-templates", data={"name": "我的标签模板", "instruction": "x"})
    tag_template = _tag_template_ids(client, "owner9")[0]
    mail = _make_mail(client, "甲邮", "smtp.example.org")
    proxy = _make_proxy(client, "甲校", "https://ezproxy.example.edu/login?url=$@")
    _seed_tags(client, "secret-tag")
    html = _tab(client, "tags")
    library_id = _tag_library_id_from_settings(html)
    tag = _tag_id_from_settings(html, "secret-tag")
    group = _make_group(client, library_id, "别人的组")
    client.post("/logout")

    _register(client, username="intruder9", email="intruder9@example.org")
    mine = _tag_library_id_from_settings(_tab(client, "tags"))

    off = {"enabled": "0"}
    attempts = [
        (f"naming-templates/{naming}/update", {"name": "偷", "pattern": PATTERN_A}),
        (f"naming-templates/{naming}/set-active", {}),
        (f"naming-templates/{naming}/delete", {}),
        (f"connections/{source}/toggle", off),
        (f"connections/{source}/set-default", {}),
        (f"connections/{source}/update", {"name": "抢", "plain_value": ""}),
        (f"connections/{source}/delete", {}),
        (f"ai-profiles/{ai}/toggle", off),
        (f"ai-profiles/{ai}/set-default", {}),
        (f"ai-profiles/{ai}/update", {"name": "抢", "model": "m"}),
        (f"ai-profiles/{ai}/delete", {}),
        (f"intents/{intent}/toggle", off),
        (f"intents/{intent}/delete", {}),
        (f"intents/{intent}/compile", {"connection_id": str(ai)}),
        (f"intents/{intent}/update", {"name": "抢", "question_text": "q", "candidate_limit": "5", "lookback_days": "7"}),
        (f"intents/{intent}/run-now", {}),
        (f"intents/{intent}/schedule", {"cron": "5 4 * * *"}),
        (f"intents/{intent}/schedule/delete", {}),
        (f"connections/{source}/check", {}),
        (f"ai-profiles/{ai}/check", {}),
        ("ai-review-templates/compile", {"template_id": review, "description": "人话", "fragment": "true"}),
        ("ai-tag-templates/compile", {"template_id": tag_template, "description": "人话", "fragment": "true"}),
        (f"tags/{tag}/merge-into", {"library_id": mine, "into_tag_id": tag}),
        (f"tags/{tag}/groups", {"library_id": mine}),
        (f"ai-review-templates/{review}", {"name": "抢", "instruction": "y"}),
        (f"ai-review-templates/{review}/delete", {}),
        (f"ai-tag-templates/{tag_template}", {"name": "抢", "instruction": "y"}),
        (f"ai-tag-templates/{tag_template}/delete", {}),
        *[(f"mail-profiles/{mail}/{a}", {"host": "h", **off})
          for a in ("update", "toggle", "set-active", "test", "delete", "clear-password")],
        (f"proxies/{proxy}/update", {"name": "x", "template": "https://x.example/?url=$@"}),
        (f"proxies/{proxy}/toggle", off),
        (f"proxies/{proxy}/set-active", {}),
        (f"proxies/{proxy}/delete", {}),
        (f"tags/{tag}/delete", {"library_id": mine, "confirm": "true"}),
        (f"tags/{tag}/color", {"library_id": mine, "color": "bg-red-lt"}),
        (f"tags/{tag}/toggle", {"library_id": mine, **off}),
        (f"tag-groups/{group}", {"library_id": mine, "name": "抢"}),
        (f"tag-groups/{group}/toggle", {"library_id": mine, **off}),
        (f"tag-groups/{group}/delete", {"library_id": mine, "confirm": "true"}),
    ]
    for path, data in attempts:
        response = client.post(f"/settings/{path}", data=data, follow_redirects=False)
        assert response.status_code == 404, (path, response.status_code)

    # 库 id 本身也要校验归属（999999 = 分库模式下"不是我的库"唯一的写法）
    foreign = 999999
    assert client.get(f"/settings?tag_library_id={foreign}").status_code == 404
    response = client.post("/settings/tag-groups", data={"library_id": foreign, "name": "x"})
    assert response.status_code == 404
    assert "secret-tag" not in client.get("/settings?tab=tags").text


def test_merge_tags_rejects_tag_id_from_another_library(client):
    """标签是库内实体，所以"把别的库的标签合进这个库"必须被拒。

    这一条同时是「为什么要选库」的反面证据：如果跨库可行，这里就不该报错了。
    """
    _register(client, username="smerge3", email="smerge3@example.org")
    other_work_id = _import_one(client)
    other_library_url = _library_url(client)
    other_a = _add_tag(client, other_library_url, other_work_id, "other-a")
    other_b = _add_tag(client, other_library_url, other_work_id, "other-b")
    client.post("/logout")

    _register(client, username="smerge4", email="smerge4@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [other_a, other_b], "target_name": "x"},
    )

    assert response.status_code == 200
    assert "不属于这个库" in response.text


def test_get_settings_rejects_a_tag_library_of_another_account(client):
    """`?tag_library_id=` 也要校验归属——否则换个 id 就能读到别人库里的标签名。

    （目前没有"新建文库"的 UI 入口，所以"切到另一个自己的库"这条路只有
    这个负向断言能从 HTTP 这一层验到。）
    """
    _register(client, username="peeklib1", email="peeklib1@example.org")
    work_id = _import_one(client)
    _add_tag(client, _library_url(client), work_id, "secret-tag")
    other_library_id = _tag_library_id_from_settings(_tab(client, "tags"))
    client.post("/logout")

    _register(client, username="peeklib2", email="peeklib2@example.org")
    _import_one(client)

    response = client.get(f"/settings?tag_library_id={other_library_id}")

    assert response.status_code == 404
    assert "secret-tag" not in response.text


def test_one_account_does_not_see_another_accounts_rename(client):
    _register(client, username="rn9", email="rn9@example.org")
    client.post(RENAME_URL, data={"confirm": "true"})
    client.post("/logout")

    _register(client, username="rn10", email="rn10@example.org")

    assert client.get(RENAME_PROGRESS_URL).json() == {"running": False, "text": ""}


# ── 一次一个 tab ──────────────────────────────────────────────────────────


def test_only_the_active_tab_is_rendered_and_a_post_lands_back_on_it(client):
    _register(client, username="tabs1", email="tabs1@example.org")

    first = client.get("/settings").text
    assert 'id="ai" data-tab="ai"' in first
    assert first.count('data-tab="') == 1 and 'href="#all"' not in first

    saved = client.post("/settings/citation-style", data={"style": "apa"}, follow_redirects=False)
    assert saved.headers["location"] == "/settings?tab=citation#citation"
    failed = client.post("/settings/naming-templates/rename-existing")
    assert 'id="naming" data-tab="naming"' in failed.text and "要先勾上确认" in failed.text
    assert failed.text.count('data-tab="') == 1


def test_tag_library_shows_50_at_a_time_and_keeps_the_view_after_a_post(client):
    _register(client, username="tabs2", email="tabs2@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    names = [f"bulk-{n:03d}" for n in range(55)]
    for name in names:
        client.post(f"{library_url}works/{work_id}/tags/add", data={"name": name})
    ids = [_tag_id_from_settings(_tab(client, "tags", f"&tag_q={name}"), name) for name in names]
    library_id = _tag_library_id_from_settings(_tab(client, "tags"))

    page = _tab(client, "tags")
    assert page.count('id="tag-row-') == 50 and "再显示 50 个" in page and "还有 5 个没显示" in page
    assert _tab(client, "tags", "&tags_shown=100").count('id="tag-row-') == 55
    found = _tab(client, "tags", "&tag_q=BULK-054")
    assert found.count('id="tag-row-') == 1 and f'id="tag-row-{ids[54]}"' in found

    # 合并目标要能选到没显示出来的标签
    merging = _tab(client, "tags", f"&edit=tag-merge-{ids[0]}")
    assert f'<option value="{ids[54]}">' in merging

    response = client.post(
        f"/settings/tags/{ids[54]}/toggle",
        data={"library_id": library_id, "enabled": "0", "tag_q": "bulk-05", "tags_shown": "100"},
    )
    assert "tab=tags" in str(response.url) and "tag_q=bulk-05" in str(response.url)
    assert "tags_shown=100" in str(response.url)
    assert response.text.count('id="tag-row-') == 5 and "已停用" in response.text



# ── 邮件：Outlook（微软账号授权）───────────────────────────────────────────────


def _fake_microsoft(monkeypatch, *, approved):
    """微软登录 + Graph 的一个最小假货；`approved` 是个可变 dict，测试里改它模拟用户点了同意。"""
    import httpx

    from features.mail_delivery import service as mail_service

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/devicecode"):
            return httpx.Response(200, json={"device_code": "secret-dev-code", "user_code": "WXYZ-9876",
                                             "expires_in": 900, "interval": 5,
                                             "verification_uri": "https://microsoft.com/devicelogin"})
        if url.endswith("/token"):
            if not approved["yes"]:
                return httpx.Response(400, json={"error": "authorization_pending"})
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600})
        if "/me" in url:
            return httpx.Response(200, json={"mail": "me@outlook.example"})
        return httpx.Response(500)

    monkeypatch.setattr(mail_service, "transport_override", httpx.MockTransport(handle))


def test_outlook_button_only_shows_when_the_site_has_a_microsoft_app(client, monkeypatch):
    from infra.config import settings
    _register(client, username="ol1", email="ol1@example.org")
    monkeypatch.setattr(settings(), "onedrive_client_id", "", raising=False)
    assert 'action="/settings/mail-profiles/outlook"' not in _tab(client, "mail")
    monkeypatch.setattr(settings(), "onedrive_client_id", "app-id", raising=False)
    assert 'action="/settings/mail-profiles/outlook"' in _tab(client, "mail")


def test_outlook_connect_flow_shows_the_code_then_polling_connects(client, monkeypatch):
    from infra.config import settings
    monkeypatch.setattr(settings(), "onedrive_client_id", "app-id", raising=False)
    approved = {"yes": False}
    _fake_microsoft(monkeypatch, approved=approved)
    _register(client, username="ol2", email="ol2@example.org")

    created = client.post("/settings/mail-profiles/outlook", follow_redirects=True)
    page = _tab(client, "mail") if created.status_code != 200 else created.text
    card = _mail_card(page)
    assert "WXYZ-9876" in card and "devicelogin" in card and "未连接" in card
    assert "secret-dev-code" not in page                     # 设备码只在服务器这边
    assert "/outlook/poll" in card

    profile_id = int(card.split("/settings/mail-profiles/")[1].split("/")[0])
    assert client.post(f"/settings/mail-profiles/{profile_id}/outlook/poll").json() == {"status": "pending"}
    approved["yes"] = True
    assert client.post(f"/settings/mail-profiles/{profile_id}/outlook/poll").json() == {"status": "connected"}

    card = _mail_card(_tab(client, "mail"))
    assert "me@outlook.example" in card and "未连接" not in card
    assert "WXYZ-9876" not in card
    assert "生效的是" in card                                # 第一条自动生效，连接后就能发信


def test_outlook_poll_of_someone_elses_profile_is_not_found(client, monkeypatch):
    from infra.config import settings
    monkeypatch.setattr(settings(), "onedrive_client_id", "app-id", raising=False)
    _fake_microsoft(monkeypatch, approved={"yes": True})
    _register(client, username="ol3", email="ol3@example.org")
    client.post("/settings/mail-profiles/outlook")
    other = client.post("/settings/mail-profiles/9999/outlook/poll")
    assert other.status_code in (403, 404) or other.json().get("status") == "error"


# ── 载入示例 ──────────────────────────────────────────────────────────────


def test_load_examples_fills_each_category_and_never_overwrites(client):
    _register(client, username="ex1", email="ex1@example.org")

    # 先自己建一个和示例同名的意图：载入后不能被覆盖、也不能重复
    client.post(
        "/settings/intents/create",
        data={"name": "某疾病的新进展", "question_text": "我自己写的问题", "search_kinds": ["literature"]},
    )
    for kind in ("naming", "review", "tag", "intent"):
        response = client.post(f"/settings/examples/{kind}")
        assert response.status_code == 200, kind  # 跟随 303 回设置页

    assert "作者_年份_标题" in _tab(client, "naming")
    review_page = _tab(client, "ai-review")
    assert "速读" in review_page and "研究方法" in review_page
    intents_page = _tab(client, "intents")
    assert "某方法的新用法" in intents_page and "可以申请的基金" in intents_page
    assert "我自己写的问题" in intents_page
    assert "【某疾病】" not in intents_page  # 同名的示例被跳过，没有覆盖也没有重复

    # 再点一次：全是同名，什么都不会多出来
    again = client.post("/settings/examples/review").text
    assert "载入了 0 个示例" in again and "没动" in again


def test_example_ai_templates_are_loaded_unselected(client):
    _register(client, username="ex2", email="ex2@example.org")
    client.post("/settings/examples/tag")
    page = _tab(client, "ai-review")
    assert "现在有 3 个、勾中 0 个" in page


def test_unknown_example_kind_is_404(client):
    _register(client, username="ex3", email="ex3@example.org")
    assert client.post("/settings/examples/nope").status_code == 404
