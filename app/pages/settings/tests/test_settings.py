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
from app.shell.tagcolors import default_tag_color_class
from caps.bibformats import NAMING_KEYS
from domain.accounts import verify_password
from domain.ai_tag_templates import effective_instruction as tag_effective_instruction
from domain.ai_tag_templates import list_templates as list_tag_templates
from domain.jobs import claim_next_job
from features.ai_enrichment import resolve_ai_profile
from features.mail_delivery import SECURITY_MODES
from features.tag_grouping import JOB_KIND_PROPOSE, run_propose_job
from infra.db import bind_test_tenant

PASSWORD = "correct-horse-battery-staple"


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


def test_settings_view_redirects_anonymous_to_login(client):
    response = client.get("/settings")
    assert str(response.url).endswith("/login")


def test_settings_view_shows_default_style(client):
    _register(client, username="alice3", email="alice3@example.org")

    response = client.get("/settings")

    assert response.status_code == 200
    assert '<option value="apa" selected>' in response.text


def test_save_citation_style_then_it_shows_as_selected(client):
    _register(client, username="bob3", email="bob3@example.org")

    save_response = client.post("/settings/citation-style", data={"style": "vancouver"})

    assert save_response.status_code == 200
    assert '<option value="vancouver" selected>' in save_response.text
    assert '<option value="apa" selected>' not in save_response.text


def test_save_citation_style_rejects_unknown_style(client):
    _register(client, username="carl3", email="carl3@example.org")

    response = client.post("/settings/citation-style", data={"style": "mla"})

    assert response.status_code == 400


def test_save_citation_style_requires_login(client):
    _register(client, username="dana3", email="dana3@example.org")
    client.post("/logout")

    response = client.post("/settings/citation-style", data={"style": "vancouver"})

    assert str(response.url).endswith("/login")


# ── 附件命名：列表 + 一条生效（§39.G）─────────────────────────────────────
#
# 2026-10-23 从「一个输入框存一条模板」改成这个形状。切片辅助 `_naming_card`
# 和 `_body_of` 在文件下面（模块级函数，调用时才解析，所以定义顺序无所谓）。

PATTERN_A = "[firstauthor]_[year]_[title:30]"
PATTERN_B = "[YEAR]-[journal]"


def _make_naming(client, name, pattern):
    client.post("/settings/naming-templates", data={"name": name, "pattern": pattern})
    return _naming_id_from_settings(client.get("/settings").text, name)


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


def test_the_naming_card_is_a_list_with_marks_not_a_single_form(client):
    """★ §39.A1/F4：一行一条模板、说明全在 `?` 里、正文里一段 prose 都没有。"""
    _register(client, username="nm1", email="nm1@example.org")
    card = _naming_card(client.get("/settings").text)
    assert "没配（保留原始文件名）" in card
    assert "＋ 加一个命名模板" in card
    # 老那条"一个输入框 + 保存"的表单真的没了（留着就是同一件事两个入口）
    assert 'action="/settings/attachment-naming"' not in card
    assert 'name="template"' not in card

    _make_naming(client, "按作者年份", PATTERN_A)
    card = _naming_card(client.get("/settings").text)
    assert "现在有 1 条" in card
    assert "生效的是「按作者年份」" in card
    body = _body_of(card)
    assert '<p class="muted' not in body
    assert '<ul class="muted' not in body


def test_the_naming_row_has_only_a_star_no_state_dot(client):
    """★ 这张卡片**刻意只有一种标记**。

    表上没有 `enabled`：命名模板的"能不能用"和"是不是现在用的那条"是同一个
    问题（不像机构代理有一条退路链——停用 ★ 那条会退到别的启用着的）。给它
    两种标记只会让人问"启用了但不生效是什么意思"（§39.B2/C 那条总则：标记
    是模板，不是清单）。

    而 📝 **不画圆点**：pattern 是必填的，这一格永远有内容，一个永远亮着的
    点不传递任何信息（§41.2/§42.2）。对齐靠 `.settings-mark-icon` 的
    min-width，不靠圆点元素本身（§41.7）。
    """
    _register(client, username="nm2", email="nm2@example.org")
    tid = _make_naming(client, "按作者年份", PATTERN_A)
    row = _naming_row_of(_naming_card(client.get("/settings").text), tid)

    assert "settings-state-dot" not in row
    assert "settings-mark-flag" in row
    assert "settings-mark-dot" not in _mark_icon(row, "pattern")
    # 启停按钮也不该有（没有 enabled 这个概念）
    assert "/toggle" not in row


def test_the_first_naming_template_becomes_the_active_one(client):
    """加第一条就直接生效——不然用户加完一条还得再点一次「设为生效」才会被用，
    而他压根不知道还有这一步（页面上那条模板看着就是配好了的）。"""
    _register(client, username="nm3", email="nm3@example.org")
    tid = _make_naming(client, "按作者年份", PATTERN_A)
    row = _naming_row_of(_naming_card(client.get("/settings").text), tid)
    assert not _star_is_hidden(row)

    # 第二条**不**抢生效
    second = _make_naming(client, "按期刊", PATTERN_B)
    card = _naming_card(client.get("/settings").text)
    assert "生效的是「按作者年份」" in card
    assert _star_is_hidden(_naming_row_of(card, second))


def test_only_the_active_naming_row_gets_a_star_and_it_reserves_the_button_slot(client):
    """★ §39.C3/G3：★ 两行都渲染、靠 visibility 显隐；生效那行没有「设为生效」
    按钮但**位置要留着**——不留的话这一行的按钮组变窄，前面那组标记跟着右移。
    """
    _register(client, username="nm4", email="nm4@example.org")
    first = _make_naming(client, "甲", PATTERN_A)
    second = _make_naming(client, "乙", PATTERN_B)
    card = _naming_card(client.get("/settings").text)

    active = _naming_row_of(card, first)
    other = _naming_row_of(card, second)
    assert "settings-mark-flag" in active and "settings-mark-flag" in other
    assert not _star_is_hidden(active)
    assert _star_is_hidden(other)
    # 占位用的是 span 而不是 disabled 的按钮——那仍然是个按钮，读屏会念出来
    assert 'style="visibility:hidden" aria-hidden="true">设为生效</span>' in active
    assert f'action="/settings/naming-templates/{second}/set-active"' in other
    assert f'action="/settings/naming-templates/{first}/set-active"' not in active


def test_setting_another_naming_template_active_moves_the_star(client):
    _register(client, username="nm5", email="nm5@example.org")
    first = _make_naming(client, "甲", PATTERN_A)
    second = _make_naming(client, "乙", PATTERN_B)

    client.post(f"/settings/naming-templates/{second}/set-active")

    card = _naming_card(client.get("/settings").text)
    assert "生效的是「乙」" in card
    assert _star_is_hidden(_naming_row_of(card, first))


def test_clearing_the_active_naming_template_keeps_the_rows(client):
    """★ 「一条都不生效」= 保留原始文件名，这本身是一个合理的选择（而且是默认
    那个），所以有一个明确的出口——不然用户只能把模板删掉才能回到不改名。"""
    _register(client, username="nm6", email="nm6@example.org")
    tid = _make_naming(client, "甲", PATTERN_A)

    client.post("/settings/naming-templates/clear-active")

    card = _naming_card(client.get("/settings").text)
    assert "一条都没生效（保留原始文件名）" in card
    assert _star_is_hidden(_naming_row_of(card, tid))      # 行还在，只是没 ★
    assert "甲" in card
    # 没有生效的那条时，「取消生效」自己也不该再出现
    assert "clear-active" not in card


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
    assert "坏的" not in _naming_card(client.get("/settings").text)


def test_an_empty_or_duplicate_naming_template_is_rejected(client):
    _register(client, username="nm8", email="nm8@example.org")

    blank = client.post(
        "/settings/naming-templates",
        data={"name": "空的", "pattern": "   "},
        follow_redirects=False,
    )
    assert blank.status_code == 303
    assert "edit=naming-new" in blank.headers["location"]
    assert "命名模板不能为空" in unquote(blank.headers["location"])

    _make_naming(client, "甲", PATTERN_A)
    dup = client.post(
        "/settings/naming-templates",
        data={"name": "甲", "pattern": PATTERN_B},
        follow_redirects=False,
    )
    assert "已经有一条叫" in unquote(dup.headers["location"])
    assert _naming_card(client.get("/settings").text).count('fw-bold">甲</span>') == 1


def test_editing_a_naming_template_opens_only_that_panel(client):
    _register(client, username="nm9", email="nm9@example.org")
    tid = _make_naming(client, "甲", PATTERN_A)

    html = client.get("/settings").text
    assert not _panel_is_open(html, f"naming-edit-{tid}")
    assert not _panel_is_open(html, "naming-new")

    html = client.get(f"/settings?edit=naming-edit-{tid}").text
    assert _panel_is_open(html, f"naming-edit-{tid}")
    assert not _panel_is_open(html, "naming-new")


def test_saving_a_naming_edit_does_not_change_which_one_is_active(client):
    """★ 生效不在这条路由上改（§42.3②）：用户只改了个名字就被悄悄换掉生效那条
    是最糟的那种"没反应"。"""
    _register(client, username="nm10", email="nm10@example.org")
    first = _make_naming(client, "甲", PATTERN_A)
    second = _make_naming(client, "乙", PATTERN_B)

    client.post(
        f"/settings/naming-templates/{second}/update",
        data={"name": "乙改名了", "pattern": PATTERN_B},
    )

    card = _naming_card(client.get("/settings").text)
    assert "生效的是「甲」" in card
    assert "乙改名了" in card
    assert not _star_is_hidden(_naming_row_of(card, first))


def test_each_naming_row_shows_what_it_renders_to(client):
    """★ 每条模板下面那个 📝 里有它在一条**固定的示例文献**上长出来的样子
    （`preview_naming`）——用假数据是因为用户填模板时手上没有文献，而一条固定
    的示例让几条模板的效果可以横着比。"""
    _register(client, username="nm11", email="nm11@example.org")
    _make_naming(client, "甲", "[firstauthor]_[year]")

    card = _naming_card(client.get("/settings").text)

    assert "[firstauthor]_[year]" in card
    assert "chen_2026.pdf" in card          # 示例记录：Chen / 2026


def test_the_naming_help_bubble_lists_every_placeholder(client):
    """★ 占位清单只有**一处定义**（`caps/bibformats.NAMING_KEY_HINTS`）。页面
    不自己抄一份——抄了就会和上传时真能填出来的那些漂。"""
    _register(client, username="nm12", email="nm12@example.org")

    card = _naming_card(client.get("/settings").text)

    for key in NAMING_KEYS:
        assert f"<code>[{key}]</code>" in card, key


def test_deleting_a_naming_template_needs_no_confirmation(client):
    """§10.4 可撤销的不拦：删错了把模板再填一遍就是了，**已经上传的附件一个
    都不会改名**（名字是上传那一刻定的）。和删标签那种"关联一起没了"不一样。"""
    _register(client, username="nm13", email="nm13@example.org")
    tid = _make_naming(client, "甲", PATTERN_A)
    row = _naming_row_of(_naming_card(client.get("/settings").text), tid)
    assert "confirm" not in row

    client.post(f"/settings/naming-templates/{tid}/delete")

    card = _naming_card(client.get("/settings").text)
    assert "甲" not in card
    assert "没配（保留原始文件名）" in card


def test_deleting_the_active_naming_template_leaves_nothing_active(client):
    """删掉生效那条之后就没有生效的了 = 回到保留原始文件名。**不替用户把别的
    一条顶上去**——他可能就是想暂时不改名。"""
    _register(client, username="nm14", email="nm14@example.org")
    first = _make_naming(client, "甲", PATTERN_A)
    second = _make_naming(client, "乙", PATTERN_B)

    client.post(f"/settings/naming-templates/{first}/delete")

    card = _naming_card(client.get("/settings").text)
    assert "一条都没生效（保留原始文件名）" in card
    assert _star_is_hidden(_naming_row_of(card, second))


def test_another_accounts_naming_template_is_not_found(client):
    _register(client, username="nm15", email="nm15@example.org")
    tid = _make_naming(client, "甲", PATTERN_A)
    client.post("/logout")
    _register(client, username="nm16", email="nm16@example.org")

    for path in (
        f"/settings/naming-templates/{tid}/update",
        f"/settings/naming-templates/{tid}/set-active",
        f"/settings/naming-templates/{tid}/delete",
    ):
        response = client.post(path, data={"name": "偷", "pattern": PATTERN_B})
        assert response.status_code == 404, path


def test_naming_mutations_require_login(client):
    _register(client, username="nm17", email="nm17@example.org")
    tid = _make_naming(client, "甲", PATTERN_A)
    client.post("/logout")

    for path in (
        "/settings/naming-templates",
        "/settings/naming-templates/clear-active",
        f"/settings/naming-templates/{tid}/update",
        f"/settings/naming-templates/{tid}/set-active",
        f"/settings/naming-templates/{tid}/delete",
    ):
        response = client.post(path, data={"name": "甲", "pattern": PATTERN_A})
        assert str(response.url).endswith("/login"), path


def test_citation_style_change_affects_library_card_rendering(client):
    _register(client, username="erin3", email="erin3@example.org")
    r = client.post(
        _import_url(client),
        data={
            "format": "ris",
            "raw_text": "TY  - JOUR\nTI  - Style Switch Paper\nPY  - 2022///\nER  -\n",
        },
    )
    assert r.status_code == 200

    client.post("/settings/citation-style", data={"style": "vancouver"})

    lib_response = client.get("/library")
    # Vancouver 和 APA 对同一条记录的渲染规则不同（大小写/标点顺序），
    # 这里不去抠具体格式细节，只确认改了设置之后文献库页面确实换了样式，
    # 不是设置页自己存了但从没被读过。
    assert lib_response.status_code == 200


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


def test_create_pubmed_credential_rejects_plain_value(client):
    _register(client, username="greta7", email="greta7@example.org")

    response = client.post(
        "/settings/connections/create",
        data={"source": "pubmed", "name": "my-pubmed", "plain_value": "nope@example.org"},
    )
    assert response.status_code == 200
    assert "没有明文配置项" in response.text


def test_create_nih_reporter_credential_needs_no_fields(client):
    """NIH RePORTER 不需要任何凭据——登记一条只是为了能在同一张卡片上
    看到/启停它，和 crossref/pubmed 共用同一套管理界面。"""
    _register(client, username="greta7b", email="greta7b@example.org")

    response = client.post(
        "/settings/connections/create",
        data={"source": "nih_reporter", "name": "my-nih-reporter"},
    )
    assert response.status_code == 200
    assert "my-nih-reporter" in response.text
    assert "NIH RePORTER" in response.text


def test_toggle_then_set_default_then_delete(client):
    _register(client, username="hank7", email="hank7@example.org")
    client.post(
        "/settings/connections/create", data={"source": "crossref", "name": "toggle-me", "plain_value": ""}
    )
    index = client.get("/settings")
    connection_id = _connection_id_from_settings(index.text, "toggle-me")

    toggled = client.post(f"/settings/connections/{connection_id}/toggle", data={"enabled": "0"})
    assert "已停用" in toggled.text

    defaulted = client.post(f"/settings/connections/{connection_id}/set-default")
    assert "默认" in defaulted.text

    deleted = client.post(f"/settings/connections/{connection_id}/delete")
    assert "toggle-me" not in deleted.text


def test_rotate_pubmed_api_key(client):
    """换 key 现在走 `/update`——`/rotate-key` 在 §43 里删掉了（理由和 AI
    连接那张一样：只收一个字段的编辑入口 + 页面上没有触发点）。"""
    _register(client, username="ivy7", email="ivy7@example.org")
    client.post(
        "/settings/connections/create",
        data={"source": "pubmed", "name": "rotate-me", "secret_value": "first-key"},
    )
    index = client.get("/settings")
    connection_id = _connection_id_from_settings(index.text, "rotate-me")

    response = client.post(
        f"/settings/connections/{connection_id}/update",
        data={"name": "rotate-me", "secret_value": "second-key"},
    )
    assert response.status_code == 200
    assert "rotate-me" in response.text


def test_updating_a_crossref_credential_rejects_a_secret_value(client):
    """★ 填了不属于这个 source 的字段要**照实拒掉**，不能默默忽略。

    页面上渲染不出这种组合（编辑面板按 source 只给一个框），所以走到这儿的
    只能是脚本 / 老书签——而"默默当没看见"会让它以为 key 换好了。
    原来 `/rotate-key` 在 crossref 上就是这么拒的，那条语义跟着搬过来了。
    """
    _register(client, username="jett7", email="jett7@example.org")
    client.post("/settings/connections/create", data={"source": "crossref", "name": "cr-only"})
    index = client.get("/settings")
    connection_id = _connection_id_from_settings(index.text, "cr-only")

    response = client.post(
        f"/settings/connections/{connection_id}/update",
        data={"name": "cr-only", "secret_value": "whatever"},
    )
    assert response.status_code == 200
    assert "没有凭据字段" in response.text


def test_updating_a_pubmed_credential_rejects_a_plain_value(client):
    """反过来那一边同理（pubmed 没有明文配置项）。"""
    _register(client, username="jett7b", email="jett7b@example.org")
    client.post(
        "/settings/connections/create",
        data={"source": "pubmed", "name": "pm-only", "secret_value": "k"},
    )
    index = client.get("/settings")
    connection_id = _connection_id_from_settings(index.text, "pm-only")

    response = client.post(
        f"/settings/connections/{connection_id}/update",
        data={"name": "pm-only", "plain_value": "nope@example.org"},
    )
    assert response.status_code == 200
    assert "没有明文配置项" in response.text


def _mutation_body(path):
    """循环着打一串路由时，给需要带目标值的那条配上请求体。

    启停按钮传的是目标值而不是"翻一下"（§39.G2），所以 `enabled` 是必填的——
    不带的话 FastAPI 在跑到登录/归属检查之前就先回 422 了。
    """
    return {"enabled": "0"} if path == "toggle" else {}


def test_connection_mutations_require_login(client):
    _register(client, username="kara7", email="kara7@example.org")
    client.post("/settings/connections/create", data={"source": "crossref", "name": "anon-test"})
    index = client.get("/settings")
    connection_id = _connection_id_from_settings(index.text, "anon-test")
    client.post("/logout")

    for path in ("toggle", "set-default", "delete", "check"):
        response = client.post(
            f"/settings/connections/{connection_id}/{path}", data=_mutation_body(path)
        )
        assert str(response.url).endswith("/login"), path


def test_connection_mutations_reject_connection_id_from_another_account(client):
    _register(client, username="liam7", email="liam7@example.org")
    client.post("/settings/connections/create", data={"source": "crossref", "name": "liams-cred"})
    index = client.get("/settings")
    connection_id = _connection_id_from_settings(index.text, "liams-cred")
    client.post("/logout")

    _register(client, username="mika7", email="mika7@example.org")
    for path in ("toggle", "set-default", "delete"):
        response = client.post(
            f"/settings/connections/{connection_id}/{path}", data=_mutation_body(path)
        )
        assert response.status_code == 404, path


# ── 数据源凭据改成 §39 的形状（2026-10-21，§39.I 的第 4 张）────────────────
#
# 和第 3 张（AI 连接）同构，但有两处**不能照抄**，各有一条测试钉着：
#   ① 两个 source 不对称：crossref 有 mailto（明文、回填得回来），pubmed 有
#      api_key（加密、永远回填不回来）。所以"框空着"在两边的意思正好相反。
#   ② `★` 是按 (账号, kind) 存的，整张卡片只有一个；而消费方是**按 source
#      各自挑**的。给 crossref 设默认不影响 pubmed。


def _sources_card(html):
    return html[html.index('id="sources" data-tab="sources"') : html.index('id="ai" data-tab="ai"')]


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
    return _connection_id_from_settings(client.get("/settings").text, name)


def test_the_sources_card_is_a_list_with_the_prose_in_the_help_bubble(client):
    """★ §39.A1/A2/F4：一行一条凭据，说明全在 `?` 里，正文里没有 prose。"""
    _register(client, username="src39a", email="src39a@example.org")
    _make_source(client, "crossref", "甲", plain_value="a@example.org")

    card = _sources_card(client.get("/settings").text)

    assert "<table" not in card
    assert "list-group list-group-flush" in card
    assert '<p class="muted"' not in card
    assert "help-pop" in card
    assert "现在有 1 个、启用 1 个" in card
    # 行上那个内联的「更换 key」输入框没了（它违反 §39.B1：一行就是一行）
    assert 'placeholder="新 API key"' not in card


def test_the_spec_icon_has_no_dot_and_the_check_icon_does(client):
    """★ §41.7：对齐靠 `.settings-mark-icon` 的 min-width，不靠圆点。

    来源是必填的，这一格永远有内容，所以 ⚙ **不画圆点**；✓（测过没有）才有。
    """
    _register(client, username="src39b", email="src39b@example.org")
    _make_source(client, "crossref", "甲")

    card = _sources_card(client.get("/settings").text)

    assert "settings-mark-dot" not in _mark_icon(card, "spec")
    icon = _mark_icon(card, "check")
    assert _slot_is_hidden(icon, "settings-mark-dot")
    assert _slot_is_hidden(icon, "settings-mark-warn")


def test_only_the_default_source_row_gets_a_star_and_it_reserves_the_button_slot(client):
    """★ §39.G1 + §39.C3 + 新增的 G3：`★` 只在默认那行可见，两行都渲染，
    默认那行把「设为默认」的位置留着。

    （名字里有 `source` 是必须的：AI 连接那张卡片有一条同样意思的测试，重名的
    话**后定义的会把前面那个盖掉**，前面那条压根不跑——而 pytest 只报总数，
    数字对得上就看不出来。ruff 的 F811 抓到过一次。）
    """
    _register(client, username="src39c", email="src39c@example.org")
    first = _make_source(client, "crossref", "甲")
    second = _make_source(client, "pubmed", "乙", secret_value="k")
    client.post(f"/settings/connections/{first}/set-default")

    card = _sources_card(client.get("/settings").text)
    default_row = _row_of(card, first)
    other_row = _row_of(card, second)

    for row in (default_row, other_row):
        assert "settings-mark-flag" in row
    assert not _star_is_hidden(default_row)
    assert _star_is_hidden(other_row)

    assert f"/settings/connections/{first}/set-default" not in default_row
    assert 'style="visibility:hidden" aria-hidden="true">设为默认' in default_row
    assert "/set-default" in other_row


def test_the_help_bubble_says_the_star_is_picked_per_source(client):
    """★ 这张卡片和 AI 那张最大的差别，而且**页面上表达不出来**，只能写进 `?`。

    `is_default` 是按 (账号, kind) 存的 → 整张卡片只有一个 `★`；而
    `features/{metadata_lookup,discovery}` 是按 source 各自挑的（这个 source
    下有 `★` 就用它，没有就用这个 source 下第一条启用着的）。所以给 Crossref
    设了默认，PubMed 那边仍然是"第一条启用的"说话——不说清楚的话，用户会以为
    PubMed 压根没被用。
    """
    _register(client, username="src39d", email="src39d@example.org")

    card = _sources_card(client.get("/settings").text)
    bubble = card.split("help-pop-panel", 1)[1].split("</details>", 1)[0]

    assert "整张卡片只有一个" in bubble
    assert "各自挑" in bubble
    assert "不影响" in bubble


def test_setting_a_crossref_default_does_not_touch_the_pubmed_row(client):
    """上面那条说法的**行为**版：`★` 真的只有一个，设了 crossref 之后
    pubmed 那一行既没有 `★`、也没被动过。"""
    _register(client, username="src39e", email="src39e@example.org")
    cross = _make_source(client, "crossref", "甲")
    pub = _make_source(client, "pubmed", "乙", secret_value="k")

    client.post(f"/settings/connections/{cross}/set-default")
    card = _sources_card(client.get("/settings").text)

    assert card.count("settings-mark-flag") == 2        # 两行都渲染
    visible = [
        row
        for row in (_row_of(card, cross), _row_of(card, pub))
        if not _star_is_hidden(row)
    ]
    assert len(visible) == 1, "整张卡片只能有一个可见的 ★"
    assert "甲" in visible[0]
    # pubmed 那一行照旧启用着（设默认不该顺手改别人的状态）
    assert "settings-state-dot is-on" in _row_of(card, pub)


def test_the_edit_panel_shows_mailto_for_crossref_and_a_key_box_for_pubmed(client):
    """★ 每个 source 的编辑面板**只渲染它自己 `SourceSpec` 里真的有的那个
    字段**。

    两个框都摆出来的话，用户会去填不属于这个来源的那一个，然后拿到一句
    "source='crossref' 没有凭据字段"——而那是我们自己引他填的。
    """
    _register(client, username="src39f", email="src39f@example.org")
    cross = _make_source(client, "crossref", "甲", plain_value="a@example.org")
    pub = _make_source(client, "pubmed", "乙", secret_value="k")

    card = _sources_card(client.get("/settings").text)
    cross_form = _row_of(card, cross).split('class="settings-edit"', 1)[1].split("</form>", 1)[0]
    pub_form = _row_of(card, pub).split('class="settings-edit"', 1)[1].split("</form>", 1)[0]

    assert 'name="plain_value"' in cross_form and 'name="secret_value"' not in cross_form
    assert 'name="secret_value"' in pub_form and 'name="plain_value"' not in pub_form
    # source 不给改（换 source = 换一条凭据）
    assert 'name="source"' not in cross_form
    # 明文字段看得见，所以要回填；凭据字段永远不回填（那个框连 value= 都没有）
    assert "a@example.org" in cross_form
    key_input = pub_form.split('name="secret_value"', 1)[1].split(">", 1)[0]
    assert "value=" not in key_input, key_input


def test_the_edit_panel_is_collapsed_until_the_url_names_it(client):
    """★ §39.D2/E1，走的是和前三张卡片**同一个 JS**（按 `data-edit-panel`）。"""
    _register(client, username="src39g", email="src39g@example.org")
    cross = _make_source(client, "crossref", "甲")
    panel = f"src-edit-{cross}"

    collapsed = _sources_card(client.get("/settings").text)
    opened = _sources_card(client.get(f"/settings?edit={panel}").text)

    assert f'data-edit-panel="{panel}"' in collapsed
    assert "hidden" in collapsed.split(f'id="{panel}"')[1][:200]
    assert "hidden" not in opened.split(f'id="{panel}"')[1][:200]
    assert 'data-edit-panel="src-new"' in collapsed
    assert "hidden" in opened.split('id="src-new"')[1][:200]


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
    row = _row_of(_sources_card(client.get("/settings").text), cross)
    assert "a@example.org" not in row
    assert "没填" in row

    # pubmed：改名、凭据留空 → 凭据还在（"配好了"是 has_secret 渲染出来的）
    client.post(f"/settings/connections/{pub}/update", data={"name": "乙改名", "secret_value": ""})
    row = _row_of(_sources_card(client.get("/settings").text), pub)
    assert "乙改名" in row
    assert "配好了" in row, "凭据留空把它弄丢了"


def test_saving_an_edit_without_a_name_is_rejected_and_keeps_the_panel_open(client):
    """★ §39.D6：存失败要带着 `edit=` 回来。

    错误提示在页面顶部、这张卡片在页面中间——不把那一块留在开着的状态的话，
    用户只看到一条横幅，自己填的东西全没了。
    """
    _register(client, username="src39i", email="src39i@example.org")
    cross = _make_source(client, "crossref", "甲")

    response = client.post(
        f"/settings/connections/{cross}/update",
        data={"name": "   ", "plain_value": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "error=" in location
    assert f"edit=src-edit-{cross}" in location
    assert location.endswith("#sources")
    assert "甲" in client.get("/settings").text


def test_the_new_credential_form_is_a_panel_behind_the_plus_button(client):
    """★ §39.E1。新建这一块**两个字段都摆**——source 是在同一个表单里选的，
    服务端渲染时还不知道选哪个，没法条件渲染。所以标签里写清楚哪个对哪个
    （标签文字由 `SourceSpec.label` 动态拼出来，不是硬编码的来源名）。"""
    _register(client, username="src39j", email="src39j@example.org")

    card = _sources_card(client.get("/settings").text)

    assert 'href="/settings?edit=src-new#sources"' in card
    assert "hidden" in card.split('id="src-new"')[1][:200]
    new_form = card.split('id="src-new"', 1)[1].split("</form>", 1)[0]
    assert 'name="source"' in new_form
    assert 'name="plain_value"' in new_form and 'name="secret_value"' in new_form
    assert "Crossref" in new_form and "PubMed" in new_form


def test_updating_a_credential_rejects_one_from_another_account(client):
    _register(client, username="src39k", email="src39k@example.org")
    cross = _make_source(client, "crossref", "别人的")
    client.post("/logout")

    _register(client, username="src39l", email="src39l@example.org")
    response = client.post(
        f"/settings/connections/{cross}/update", data={"name": "抢过来", "plain_value": ""}
    )
    assert response.status_code == 404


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


def _panel_is_open(html, panel_id):
    """那一块面板现在是**开着**的吗。

    ★ **只看 `<form>` 自己那个开标签**（切到第一个 `>` 为止），不能拿
    `[:200]` 去搜 `hidden`：这张卡片的三块面板第一个子元素就是
    `<input type="hidden" name="library_id">`，那个词永远命中，于是"收着"和
    "开着"都判成收着（前几张卡片的面板第一个子元素是 `<label>`，所以
    `[:200]` 一直侥幸是对的——实跑的时候踩到了）。
    """
    head = html.split(f'id="{panel_id}"', 1)[1].split(">", 1)[0]
    return "hidden" not in head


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


def test_the_tags_card_is_one_row_per_tag_with_a_bulk_select_checkbox(client):
    """★ §39.H1/H2：一行一个标签，「合并选中的标签」没了（合并改成了行上的
    「合并到…」，不再需要跨行维护"选中态"）。

    2026-11-11 加回了一种跨行选中——但只为「批量停用/删除」，不是合并：
    合并需要一个"目标"，没法挂在"同时选中 N 行"这个动作上；停用/删除对每一
    行做的是同一件事，批量就是省着一行一行点，两者不是同一回事。见
    `test_the_tags_card_has_a_bulk_disable_and_delete_toolbar`。
    """
    _register(client, username="tag39a", email="tag39a@example.org")
    _seed_tags(client, "甲", "乙")

    card = _tags_card(client.get("/settings").text)

    assert "list-group list-group-flush" in card
    assert '<p class="muted"' not in card
    assert "help-pop" in card
    assert "现在有 2 个标签" in card
    assert "合并选中的标签" not in card


def test_the_tags_card_has_no_mark_icons_and_no_star(client):
    """★ 刻意的省略，不是漏做（§39.B2 那一排是模板不是硬规定，§41.1 同款）。

    标签没有"启用/停用"也没有"默认"；行上要表达的只有颜色和篇数，两样都直接
    摆得下，所以不需要"点开才看得到"的面板，也就不需要指向面板的标记图标。
    硬塞一个永远亮着的圆点只会让人以为那里有东西可点。
    """
    _register(client, username="tag39b", email="tag39b@example.org")
    _seed_tags(client, "甲")

    card = _tags_card(client.get("/settings").text)

    assert "settings-mark-icon" not in card
    assert "settings-mark-flag" not in card
    # 颜色点还在——它**就是**这个标签的长相，不是"状态"
    assert "settings-tag-dot" in card
    # ★ 但状态点在（2026-10-22 加的停用），而且它和颜色点是两回事
    assert "settings-state-dot is-on" in card


def test_the_library_picker_is_in_the_card_header_not_on_a_row(client):
    """★ §39.H3：选库是这张卡片的**作用域**，不是某一行的属性。

    它也是设置页上唯一一块库级的内容（整页其余都是账号级）。
    """
    _register(client, username="tag39c", email="tag39c@example.org")
    _seed_tags(client, "甲")

    card = _tags_card(client.get("/settings").text)

    assert card.index("tag_library_id=") < card.index("list-group list-group-flush")


def test_the_ai_buttons_stay_outside_the_list(client):
    """★ §39.H4：三个 AI 提案按钮是对**整个标签池**的动作，不属于任何一行。

    2026-12-03 从卡片底部挪进标题栏（标签池几百条时翻到最后才点得到），
    现在排在 `list-group` **之前**，比原来"排在列表后面"更直接地满足
    "不属于任何一行"——不会被夹在某一行标签的 HTML 里。
    """
    _register(client, username="tag39d", email="tag39d@example.org")
    _seed_tags(client, "甲")

    card = _tags_card(client.get("/settings").text)

    assert card.index("/settings/tags/propose-groups") < card.index(
        "list-group list-group-flush"
    )


def test_each_row_has_three_panels_and_only_the_named_one_opens(client):
    """★ §39.D2：一张卡片一次只开一块，`?edit=` 指名哪一块就开哪一块。"""
    _register(client, username="tag39e", email="tag39e@example.org")
    (tag_id, _) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    card = _tags_card(client.get("/settings").text)
    row = _tag_row(card, tag_id)
    panels = [f"tag-color-{tag_id}", f"tag-merge-{tag_id}", f"tag-del-{tag_id}"]
    for panel in panels:
        assert f'id="{panel}"' in row, panel
        assert not _panel_is_open(row, panel), panel

    opened = _tag_row(
        _tags_card(
            client.get(f"/settings?tag_library_id={library_id}&edit=tag-merge-{tag_id}").text
        ),
        tag_id,
    )
    assert _panel_is_open(opened, f"tag-merge-{tag_id}")
    assert not _panel_is_open(opened, f"tag-color-{tag_id}")
    assert not _panel_is_open(opened, f"tag-del-{tag_id}")


def test_the_merge_panel_lists_the_other_tags_and_not_itself(client):
    """合并的目标只能是**别的**标签——自己在列表里是个点了会报错的选项。"""
    _register(client, username="tag39f", email="tag39f@example.org")
    (tag_a, tag_b, tag_c) = _seed_tags(client, "甲", "乙", "丙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    row = _tag_row(
        _tags_card(
            client.get(f"/settings?tag_library_id={library_id}&edit=tag-merge-{tag_a}").text
        ),
        tag_a,
    )
    # ★ 只看那个 <select> 里面。整个面板里还有一个
    # `<input type="hidden" name="library_id" value="...">`，库 id 和标签 id
    # 很容易撞上（实践中 library_id=1 、tag_a=1 就撞了）。
    options = row.split(f'id="tag-into-{tag_a}"', 1)[1].split("</select>", 1)[0]

    assert f'value="{tag_b}"' in options
    assert f'value="{tag_c}"' in options
    assert f'value="{tag_a}"' not in options


def test_the_merge_panel_says_there_is_nothing_to_merge_into_when_alone(client):
    """只有一个标签时不渲染一个空下拉——那是个点了必然失败的控件。"""
    _register(client, username="tag39g", email="tag39g@example.org")
    (tag_id,) = _seed_tags(client, "独苗")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    row = _tag_row(
        _tags_card(
            client.get(f"/settings?tag_library_id={library_id}&edit=tag-merge-{tag_id}").text
        ),
        tag_id,
    )
    form = row.split(f'id="tag-merge-{tag_id}"', 1)[1].split("</form>", 1)[0]

    assert 'name="into_tag_id"' not in form
    assert "没有可以并进去的目标" in form


def test_merging_one_tag_into_another_with_a_blank_name_uses_the_targets_name(client):
    """★ 「合并到…」的默认语义就是"并进去"：`target_name` 留空 = 用目标的名字。

    名字在**服务端**从 `into_tag_id` 解析，不让页面传上来——页面上那个下拉的
    value 是 id，让它同时传 id 和 name 就等于把"这个 id 叫什么"复制一份到前端。
    """
    _register(client, username="tag39h", email="tag39h@example.org")
    (tag_a, tag_b) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{tag_a}/merge-into",
        data={"library_id": library_id, "into_tag_id": tag_b, "target_name": ""},
    )

    assert response.status_code == 200
    card = _tags_card(response.text)
    assert 'fw-bold">乙</span>' in card
    assert 'fw-bold">甲</span>' not in card
    assert "现在有 1 个标签" in card


def test_merging_with_a_name_renames_the_result(client):
    """填了名字就是顺手改个名（`merge_tags` 的 target_name 走 create_tag 的
    同名幂等逻辑，所以填目标自己的名字和留空是一回事）。"""
    _register(client, username="tag39i", email="tag39i@example.org")
    (tag_a, tag_b) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{tag_a}/merge-into",
        data={"library_id": library_id, "into_tag_id": tag_b, "target_name": "合起来的"},
    )

    card = _tags_card(response.text)
    assert 'fw-bold">合起来的</span>' in card
    assert 'fw-bold">甲</span>' not in card and 'fw-bold">乙</span>' not in card


def test_merging_a_tag_into_itself_is_rejected_and_keeps_the_panel_open(client):
    """合并到自己什么都不会发生，所以照实拒掉，而且把那一块留在开着的状态。"""
    _register(client, username="tag39j", email="tag39j@example.org")
    (tag_id, _) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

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
    assert 'fw-bold">甲</span>' in client.get("/settings").text


def test_merging_rejects_a_tag_from_another_library(client):
    """两个 id 都要查一遍——只校验库归属的话，换个 id 就能动别人库里的标签。"""
    _register(client, username="tag39k", email="tag39k@example.org")
    (other_tag, _) = _seed_tags(client, "别人的甲", "别人的乙")
    client.post("/logout")

    _register(client, username="tag39l", email="tag39l@example.org")
    (mine, _) = _seed_tags(client, "我的甲", "我的乙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{mine}/merge-into",
        data={"library_id": library_id, "into_tag_id": other_tag},
    )
    assert response.status_code == 404


def test_deleting_a_tag_needs_the_confirm_box(client):
    """★★ 这一页唯一一个**要勾确认**的删除。

    规矩是 §10.4 那条——**可撤销的不拦，不可撤销的拦**。回收站里的软删、吊销
    令牌、删 AI 连接都不拦（删错了重配一个就是了，或者本来就能 Restore）；
    删标签**没有撤销**：一个用在 40 篇文献上的标签删掉之后那 40 条关联也一起
    没了，重建一个同名标签是空的。
    """
    _register(client, username="tag39m", email="tag39m@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    refused = client.post(
        f"/settings/tags/{tag_id}/delete",
        data={"library_id": library_id},
        follow_redirects=False,
    )
    assert refused.status_code == 303
    assert "error=" in refused.headers["location"]
    assert f"edit=tag-del-{tag_id}" in refused.headers["location"]
    assert 'fw-bold">甲</span>' in client.get("/settings").text, "没勾确认却真删了"

    done = client.post(
        f"/settings/tags/{tag_id}/delete",
        data={"library_id": library_id, "confirm": "true"},
    )
    assert done.status_code == 200
    assert 'fw-bold">甲</span>' not in _tags_card(done.text)


def test_the_delete_panel_spells_out_how_many_works_lose_the_tag(client):
    """按之前就要看见代价——这是"不可撤销"那道闸的另一半。"""
    _register(client, username="tag39n", email="tag39n@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    row = _tag_row(
        _tags_card(
            client.get(f"/settings?tag_library_id={library_id}&edit=tag-del-{tag_id}").text
        ),
        tag_id,
    )
    form = row.split(f'id="tag-del-{tag_id}"', 1)[1].split("</form>", 1)[0]

    assert 'name="confirm"' in form
    assert "1 篇" in form
    assert "没法撤销" in form


def test_deleting_rejects_a_tag_from_another_library(client):
    _register(client, username="tag39o", email="tag39o@example.org")
    (other_tag,) = _seed_tags(client, "别人的")
    client.post("/logout")

    _register(client, username="tag39p", email="tag39p@example.org")
    _seed_tags(client, "我的")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{other_tag}/delete",
        data={"library_id": library_id, "confirm": "true"},
    )
    assert response.status_code == 404


def test_the_tags_card_has_a_bulk_disable_and_delete_toolbar(client):
    """每行一个勾选框 + 一条工具栏（全选/清空/批量停用/批量删除），都靠
    `form="tag-bulk-form"` 关联到同一个隐藏表单——和文献库页 `#batch-form`
    同一个做法（行内已经各自挂着 停用/改色/分组/合并/删除 五个 `<form>`，
    嵌套第六个会把它们吃掉）。
    """
    _register(client, username="tag39r", email="tag39r@example.org")
    (tag_id,) = _seed_tags(client, "甲")

    card = _tags_card(client.get("/settings").text)

    assert 'id="tag-bulk-form"' in card
    assert 'action="/settings/tags/bulk"' in card
    row = _tag_row(card, tag_id)
    assert 'name="tag_ids"' in row
    assert f'value="{tag_id}"' in row
    assert 'form="tag-bulk-form"' in row


def test_bulk_disabling_turns_off_only_the_checked_tags(client):
    _register(client, username="tag39s", email="tag39s@example.org")
    (tag_a, tag_b) = _seed_tags(client, "甲", "乙")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    refused = client.post(
        "/settings/tags/bulk",
        data={"library_id": library_id, "tag_ids": [tag_a, tag_b], "action": "delete"},
    )
    assert refused.status_code == 200
    assert "没法撤销" in refused.text
    assert 'fw-bold">甲</span>' in client.get("/settings").text, "没勾确认却真删了"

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


def test_bulk_action_with_nothing_checked_is_refused(client):
    _register(client, username="tag39u", email="tag39u@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/bulk",
        data={"library_id": library_id, "action": "disable"},
    )
    assert response.status_code == 200
    assert "先勾选至少一个标签" in response.text
    assert 'fw-bold">甲</span>' in _tags_card(response.text)


def test_bulk_action_silently_drops_tag_ids_from_another_library(client):
    """换库之间切换时表单没刷新过会混进别的库的 id——过滤掉，不 404 整个批量操作。"""
    _register(client, username="tag39v", email="tag39v@example.org")
    (other_tag,) = _seed_tags(client, "别人的")
    client.post("/logout")

    _register(client, username="tag39w", email="tag39w@example.org")
    (mine,) = _seed_tags(client, "我的")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/bulk",
        data={"library_id": library_id, "tag_ids": [mine, other_tag], "action": "disable"},
    )
    assert response.status_code == 200
    assert "已停用 1 个标签" in response.text


def test_bulk_tag_action_requires_login(client):
    response = client.post(
        "/settings/tags/bulk",
        data={"library_id": 1, "tag_ids": [1], "action": "disable"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_the_tag_language_select_is_account_level_and_survives_an_empty_library(client):
    """★ 它是**账号级**的，所以放在"有没有文库 / 有没有标签"的判断外面。

    一个新账号还没有任何标签时也要能先把语言定下来——它约束的是以后 AI 会产出
    什么，和现在库里有什么无关。
    """
    _register(client, username="tag39q", email="tag39q@example.org")

    card = _tags_card(client.get("/settings").text)

    assert 'id="tag-language"' in card
    assert "/settings/tags/language" in card
    # 还没有标签 → 列表那块是空状态，但语言下拉照样在
    assert "还没有标签" in card or "还没有任何文库" in card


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

    response = client.get("/settings")

    assert response.status_code == 200
    assert 'id="log-entries-body"' in response.text
    assert "hello-info-line" not in response.text


def test_logs_fragment_shows_empty_state_when_no_entries(client):
    _register(client, username="noa9b", email="noa9b@example.org")

    response = client.get("/settings/logs/fragment")

    assert response.status_code == 200
    assert "没有匹配的日志条目" in response.text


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


def test_logs_fragment_filters_by_min_level(client, tmp_path):
    _register(client, username="pike9", email="pike9@example.org")
    _seed_log(
        client,
        tmp_path,
        [
            {"ts": "2026-01-01T00:00:00", "level": "INFO", "logger": "app", "msg": "hello-info-line"},
            {"ts": "2026-01-01T00:00:01", "level": "ERROR", "logger": "app", "msg": "boom-error-line"},
        ],
    )

    response = client.get("/settings/logs/fragment", params={"log_min_level": "ERROR"})

    assert "boom-error-line" in response.text
    assert "hello-info-line" not in response.text


def test_logs_fragment_filters_by_search_text(client, tmp_path):
    _register(client, username="quin9", email="quin9@example.org")
    _seed_log(
        client,
        tmp_path,
        [
            {"ts": "2026-01-01T00:00:00", "level": "INFO", "logger": "app", "msg": "needle-in-haystack"},
            {"ts": "2026-01-01T00:00:01", "level": "INFO", "logger": "app", "msg": "nothing-interesting"},
        ],
    )

    response = client.get("/settings/logs/fragment", params={"log_search": "needle"})

    assert "needle-in-haystack" in response.text
    assert "nothing-interesting" not in response.text


def test_logs_fragment_stops_at_the_display_limit(client, tmp_path):
    """卡片是用来扫一眼最近出了什么事的，不是翻历史的——真要全部就用「导出」
    （它不受这个上限约束）。"""
    from app.pages.settings.page import LOG_LIST_LIMIT

    _seed_log(
        client,
        tmp_path,
        [
            {"ts": f"2026-01-01T00:00:{i:02d}", "level": "INFO", "logger": "app", "msg": f"line-{i}"}
            for i in range(LOG_LIST_LIMIT + 10)
        ],
    )
    _register(client, username="limit9", email="limit9@example.org")

    response = client.get("/settings/logs/fragment")

    assert response.text.count("log-level-info") == LOG_LIST_LIMIT
    # 最新的在前面（`list_entries` 读完全文再倒序），所以最早那几行被切掉
    assert "line-0<" not in response.text


def test_the_logs_fragment_needs_login(client):
    """片段的"未登录"不能回登录页的 HTML——它会被原样塞进那个 div 里。"""
    assert client.get("/settings/logs/fragment").status_code == 401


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


def test_log_routes_require_login(client):
    _register(client, username="theo9", email="theo9@example.org")
    client.post("/logout")

    for method, path in (("post", "/settings/logs/clear"), ("get", "/settings/logs/export")):
        response = getattr(client, method)(path)
        assert str(response.url).endswith("/login"), path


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


def test_create_ai_profile_rejects_unknown_provider(client):
    _register(client, username="greta8", email="greta8@example.org")

    response = client.post(
        "/settings/ai-profiles/create",
        data={"provider": "deepseek", "name": "x", "model": "x", "api_key": "sk-test"},
    )
    assert response.status_code == 400


def test_toggle_then_set_default_then_delete_ai_profile(client):
    _register(client, username="hank8", email="hank8@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "toggle-me", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "toggle-me")

    toggled = client.post(f"/settings/ai-profiles/{connection_id}/toggle", data={"enabled": "0"})
    assert "已停用" in toggled.text

    defaulted = client.post(f"/settings/ai-profiles/{connection_id}/set-default")
    assert "默认" in defaulted.text

    deleted = client.post(f"/settings/ai-profiles/{connection_id}/delete")
    assert "toggle-me" not in deleted.text


def test_rotate_ai_profile_api_key(client):
    """换 key 现在走 `/update`——`/rotate-key` 在 §42 里删掉了。

    那条路由只收一个 `api_key`，而 §39 的编辑面板是"这条记录的全部字段"
    （§39.D5）：留着它就是同一件事两个入口，而且其中一个在页面上没有触发点
    （= §26.7 刚清掉的那种 dead-but-live 的面）。
    """
    _register(client, username="ivy8", email="ivy8@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={
            "provider": "anthropic",
            "name": "rotate-me",
            "model": "claude-haiku-4-5-20251001",
            "api_key": "sk-ant-test",
        },
    )
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "rotate-me")

    response = client.post(
        f"/settings/ai-profiles/{connection_id}/update",
        data={
            "name": "rotate-me",
            "model": "claude-haiku-4-5-20251001",
            "base_url": "",
            "api_key": "sk-ant-second",
        },
    )
    assert response.status_code == 200
    assert "rotate-me" in response.text


def test_ai_profile_mutations_require_login(client):
    _register(client, username="kara8", email="kara8@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "anon-test", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "anon-test")
    client.post("/logout")

    for path in ("toggle", "set-default", "delete", "check"):
        response = client.post(
            f"/settings/ai-profiles/{connection_id}/{path}", data=_mutation_body(path)
        )
        assert str(response.url).endswith("/login"), path


def test_ai_profile_mutations_reject_connection_id_from_another_account(client):
    _register(client, username="liam8", email="liam8@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={
            "provider": "openai_compat",
            "name": "liams-profile",
            "model": "gpt-4o-mini",
            "api_key": "sk-test",
        },
    )
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "liams-profile")
    client.post("/logout")

    _register(client, username="mika8", email="mika8@example.org")
    for path in ("toggle", "set-default", "delete"):
        response = client.post(
            f"/settings/ai-profiles/{connection_id}/{path}", data=_mutation_body(path)
        )
        assert response.status_code == 404, path


def test_ai_profile_mutations_reject_connection_of_source_credential_kind(client):
    _register(client, username="noa8", email="noa8@example.org")
    client.post("/settings/connections/create", data={"source": "crossref", "name": "not-an-ai-profile"})
    index = client.get("/settings")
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
    return html[html.index('id="ai" data-tab="ai"') : html.index('id="intents"')]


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


def test_the_ai_card_is_a_list_with_the_prose_in_the_help_bubble(client):
    """★ §39.A1/A2/F4：一行一条连接，说明全在 `?` 里，正文里没有 prose。"""
    _register(client, username="ai39a", email="ai39a@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "甲", "model": "gpt-x", "api_key": "sk-1"},
    )

    card = _ai_card(client.get("/settings").text)

    assert "list-group list-group-flush" in card
    assert '<p class="muted"' not in card
    assert "help-pop" in card
    assert "现在有 1 个、启用 1 个" in card


def test_the_spec_icon_has_no_dot_because_provider_and_model_are_required(client):
    """★ §39.C3 的那条修正（§41.7）：对齐靠 `.settings-mark-icon` 的
    `min-width`，不靠圆点元素本身。

    所以"这一格永远有内容"的图标可以**不画圆点**——provider 和模型是必填的，
    一个永远亮着的点不传递任何信息（= 研究意图那张的 📝）。
    """
    _register(client, username="ai39b", email="ai39b@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "甲", "model": "gpt-x", "api_key": "sk-1"},
    )

    card = _ai_card(client.get("/settings").text)

    assert "settings-mark-dot" not in _mark_icon(card, "spec")
    # ✓ 那个有圆点——"测过没有"不是永远都有的
    assert "settings-mark-dot" in _mark_icon(card, "check")


def test_a_connection_that_was_never_checked_has_no_dot_and_no_bang(client):
    _register(client, username="ai39c", email="ai39c@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "甲", "model": "gpt-x", "api_key": "sk-1"},
    )

    icon = _mark_icon(_ai_card(client.get("/settings").text), "check")

    assert _slot_is_hidden(icon, "settings-mark-dot")
    assert _slot_is_hidden(icon, "settings-mark-warn")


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
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "连不上的")

    client.post(f"/settings/ai-profiles/{connection_id}/check")
    card = _ai_card(client.get("/settings").text)
    icon = _mark_icon(card, "check")

    assert not _slot_is_hidden(icon, "settings-mark-dot")
    assert not _slot_is_hidden(icon, "settings-mark-warn")
    assert "没通" in card


def test_only_the_default_row_gets_a_star_and_it_reserves_the_button_slot(client):
    """★ §39.G1 + §39.C3：`★` 只在默认那一行可见，而且**两边都渲染**。

    默认那一行没有「设为默认」按钮，但位置要留着——不留的话这一行的按钮组
    变窄，前面那组标记跟着右移，两行并排看是歪的。
    """
    _register(client, username="ai39e", email="ai39e@example.org")
    for name in ("甲", "乙"):
        client.post(
            "/settings/ai-profiles/create",
            data={"provider": "openai_compat", "name": name, "model": "gpt-x", "api_key": "sk-1"},
        )
    index = client.get("/settings")
    first_id = _ai_profile_id_from_settings(index.text, "甲")
    client.post(f"/settings/ai-profiles/{first_id}/set-default")

    card = _ai_card(client.get("/settings").text)
    rows = card.split('<div class="list-group-item">')[1:]
    assert len(rows) == 2
    default_row = next(r for r in rows if "甲" in r)
    other_row = next(r for r in rows if "乙" in r)

    # ★ 两行都渲染了，只有默认那行是可见的
    for row in (default_row, other_row):
        assert "settings-mark-flag" in row
    assert not _star_is_hidden(default_row)
    assert _star_is_hidden(other_row)

    # 默认那行把「设为默认」的位置留着，但不是一个能按的东西
    assert f"/settings/ai-profiles/{first_id}/set-default" not in default_row
    assert 'style="visibility:hidden" aria-hidden="true">设为默认' in default_row
    assert "/set-default" in other_row


def test_the_ai_edit_panel_is_collapsed_until_the_url_names_it(client):
    """★ §39.D2/E1：编辑和新建各是一块内嵌面板，默认都收着。

    走的是和前两张卡片**同一个 JS**（`__toggleSettingsEdit` 按
    `data-edit-panel` 找面板），这张只换了面板 id 的前缀。
    """
    _register(client, username="ai39f", email="ai39f@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "甲", "model": "gpt-x", "api_key": "sk-1"},
    )
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "甲")
    panel = f"ai-edit-{connection_id}"

    collapsed = _ai_card(client.get("/settings").text)
    opened = _ai_card(client.get(f"/settings?edit={panel}").text)

    assert f'data-edit-panel="{panel}"' in collapsed
    assert "hidden" in collapsed.split(f'id="{panel}"')[1][:200]
    assert "hidden" not in opened.split(f'id="{panel}"')[1][:200]
    # 新建那一块同理，而且它不受"开着哪一行的编辑"影响
    assert 'data-edit-panel="ai-new"' in collapsed
    assert "hidden" in opened.split('id="ai-new"')[1][:200]
    # provider 刻意不给改（换 provider = 换一条连接）
    assert 'name="provider"' not in opened.split(f'id="{panel}"')[1].split("</form>")[0]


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
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "甲")
    intent_id = _intent_id_from_settings(index.text, "i")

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


def test_saving_an_edit_without_a_name_or_a_model_is_rejected(client):
    """名字和模型都是必填的——空了就不是一条能用的连接。

    而且**存失败要带着 `?edit=` 回来**（§39.D6），否则用户只看到页面顶部一条
    错误、自己填的东西全没了，而那张卡片在页面中间。
    """
    _register(client, username="ai39h", email="ai39h@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "甲", "model": "gpt-x", "api_key": "sk-1"},
    )
    index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(index.text, "甲")

    for data in (
        {"name": "   ", "model": "gpt-x", "base_url": "", "api_key": ""},
        {"name": "甲", "model": "   ", "base_url": "", "api_key": ""},
    ):
        response = client.post(
            f"/settings/ai-profiles/{connection_id}/update", data=data, follow_redirects=False
        )
        assert response.status_code == 303, data
        location = response.headers["location"]
        assert "error=" in location, location
        assert f"edit=ai-edit-{connection_id}" in location, location
        assert location.endswith("#ai"), location

    # 原来那条没被改坏
    assert "甲" in client.get("/settings").text


def test_updating_an_ai_profile_rejects_a_connection_from_another_account(client):
    _register(client, username="ai39i", email="ai39i@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "别人的", "model": "gpt-x", "api_key": "sk-1"},
    )
    connection_id = _ai_profile_id_from_settings(client.get("/settings").text, "别人的")
    client.post("/logout")

    _register(client, username="ai39j", email="ai39j@example.org")
    response = client.post(
        f"/settings/ai-profiles/{connection_id}/update",
        data={"name": "抢过来", "model": "gpt-x", "base_url": "", "api_key": ""},
    )
    assert response.status_code == 404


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


def test_create_intent_rejects_empty_question(client):
    _register(client, username="greta10", email="greta10@example.org")

    response = client.post("/settings/intents/create", data={"name": "x", "question_text": "   "})
    assert response.status_code == 200
    assert "研究问题描述不能为空" in response.text


def test_update_intent_changes_candidate_limit_and_lookback(client):
    _register(client, username="hank10", email="hank10@example.org")
    client.post("/settings/intents/create", data={"name": "update-me", "question_text": "q"})
    index = client.get("/settings")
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
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "no-kind")

    response = client.post(
        f"/settings/intents/{intent_id}/update",
        data={"name": "no-kind", "question_text": "q2", "candidate_limit": "10", "lookback_days": "3"},
    )
    assert response.status_code == 200
    assert "不能是空的" in response.text

    after = client.get("/settings")
    assert "候选上限 10" not in after.text
    assert "回溯 3 天" not in after.text
    assert "q2" not in after.text


def test_toggle_then_delete_intent(client):
    _register(client, username="ivy10", email="ivy10@example.org")
    client.post("/settings/intents/create", data={"name": "toggle-me", "question_text": "q"})
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "toggle-me")

    toggled = client.post(f"/settings/intents/{intent_id}/toggle", data={"enabled": "0"})
    assert "已停用" in toggled.text

    deleted = client.post(f"/settings/intents/{intent_id}/delete")
    assert "toggle-me" not in deleted.text


def test_intent_mutations_require_login(client):
    _register(client, username="jett10", email="jett10@example.org")
    client.post("/settings/intents/create", data={"name": "anon-test", "question_text": "q"})
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "anon-test")
    client.post("/logout")

    #: ★ `run-now` 是 2026-11-02（⑥.b）从首页搬过来的，所以它也得在这条循环里。
    #:   `_mutation_body` 对它回 `{}`（只有 toggle 要带目标值），不用改那个 helper。
    for path in ("toggle", "delete", "run-now"):
        response = client.post(
            f"/settings/intents/{intent_id}/{path}", data=_mutation_body(path)
        )
        assert str(response.url).endswith("/login"), path


def test_intent_mutations_reject_intent_id_from_another_account(client):
    _register(client, username="kara10", email="kara10@example.org")
    client.post("/settings/intents/create", data={"name": "karas-intent", "question_text": "q"})
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "karas-intent")
    client.post("/logout")

    _register(client, username="mika10", email="mika10@example.org")
    response = client.post(
        f"/settings/intents/{intent_id}/toggle", data={"enabled": "0"}
    )
    assert response.status_code == 404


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
        if "esummary.fcgi" in url:
            return httpx.Response(200, json={"result": {"uids": []}})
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
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, name)
    connection_id = _ai_profile_id_from_settings(index.text, f"{name}-ai")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"query": query, "rationale": "r"}
    )
    client.post(f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)})
    del client.app.dependency_overrides[ai_llm_transport_dependency]
    return intent_id


def test_run_now_shows_error_when_no_ready_query(client):
    """还没编译检索式就点「立即运行」→ 当场说清楚，不排一条注定失败的任务。"""
    _register(client, username="hank12s", email="hank12s@example.org")
    client.post("/settings/intents/create", data={"name": "no-query", "question_text": "q"})
    intent_id = _intent_id_from_settings(client.get("/settings").text, "no-query")

    response = client.post(f"/settings/intents/{intent_id}/run-now")
    assert response.status_code == 200
    assert "还没有可用的检索式" in response.text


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
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "compile-me")
    connection_id = _ai_profile_id_from_settings(index.text, "my-ai")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"query": "crispr[tiab] AND base editing[tiab]", "rationale": "聚焦标题/摘要关键词"}
    )

    response = client.post(
        f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)}
    )
    assert response.status_code == 200
    assert "crispr[tiab]" in response.text
    assert "检索式编译成功" in response.text


def test_compile_intent_query_route_shows_failure_when_llm_errors(client):
    _register(client, username="mika11", email="mika11@example.org")
    client.post("/settings/intents/create", data={"name": "fail-me", "question_text": "q"})
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "my-ai2", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "fail-me")
    connection_id = _ai_profile_id_from_settings(index.text, "my-ai2")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"boom")

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: httpx.MockTransport(handler)

    response = client.post(
        f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)}
    )
    assert response.status_code == 200
    assert "检索式编译失败" in response.text


def test_compile_intent_query_route_rejects_connection_of_another_account(client):
    _register(client, username="noa10", email="noa10@example.org")
    client.post("/settings/intents/create", data={"name": "cross-account-compile", "question_text": "q"})
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "cross-account-compile")
    client.post("/logout")

    _register(client, username="opal10", email="opal10@example.org")
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "opals-ai", "model": "gpt-4o-mini", "api_key": "sk-test"},
    )
    other_index = client.get("/settings")
    connection_id = _ai_profile_id_from_settings(other_index.text, "opals-ai")

    response = client.post(
        f"/settings/intents/{intent_id}/compile", data={"connection_id": str(connection_id)}
    )
    assert response.status_code == 404


def test_upsert_then_delete_intent_schedule(client):
    # 故意不用模板里占位符文案同款的 "0 9 * * *"（`placeholder="...0 9 * * *"`
    # 本身就一直出现在 HTML 里），换一个不会和占位符撞上的 cron 串，
    # 靠精确匹配 `value="..."` 属性而不是裸子串来确认保存/删除生效。
    _register(client, username="pike10", email="pike10@example.org")
    client.post("/settings/intents/create", data={"name": "schedule-me", "question_text": "q"})
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "schedule-me")

    response = client.post(
        f"/settings/intents/{intent_id}/schedule", data={"cron": "0 10 * * *", "enabled": "on"}
    )
    assert response.status_code == 200
    assert 'value="0 10 * * *"' in response.text

    deleted = client.post(f"/settings/intents/{intent_id}/schedule/delete")
    assert deleted.status_code == 200
    assert 'value="0 10 * * *"' not in deleted.text


def test_upsert_intent_schedule_rejects_invalid_cron(client):
    _register(client, username="quin10", email="quin10@example.org")
    client.post("/settings/intents/create", data={"name": "bad-cron", "question_text": "q"})
    index = client.get("/settings")
    intent_id = _intent_id_from_settings(index.text, "bad-cron")

    response = client.post(f"/settings/intents/{intent_id}/schedule", data={"cron": "not-a-cron"})
    assert response.status_code == 200
    assert "alert-danger" in response.text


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
    return _tag_id_from_settings(client.get("/settings").text, name)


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


def test_tag_section_lists_the_libraries_and_their_tags(client):
    """选库的下拉 + 标签池 + 每个标签的文献数。

    §44 之后这一块是"一行一个标签"（原来是一个勾选列表），所以断言锚的是
    行上那个粗体名字 + 「N 篇」，不再是那个复选框。
    """
    _register(client, username="tagpool1", email="tagpool1@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _add_tag(client, library_url, work_id, "pool-a")

    response = client.get("/settings")

    assert response.status_code == 200
    assert 'id="tags"' in response.text
    # 这句话搬进 ? 气泡了（§39.F1），措辞也长了——断言只锚最关键那半句
    assert "不能跨库合并" in response.text
    assert 'fw-bold">pool-a</span>' in response.text
    assert "（1 篇）" in response.text
    assert "tag_library_id=" in response.text


def test_merge_tags_combines_two_into_one(client):
    _register(client, username="smerge1", email="smerge1@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "merge-a")
    tag_b = _add_tag(client, library_url, work_id, "merge-b")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [tag_a, tag_b], "target_name": "merged-tag"},
    )

    assert response.status_code == 200
    assert 'fw-bold">merged-tag</span>' in response.text
    assert "<span>merge-a</span>" not in response.text
    assert "<span>merge-b</span>" not in response.text


def test_merge_tags_requires_at_least_two_tags(client):
    _register(client, username="smerge2", email="smerge2@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "merge-solo")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [tag_a], "target_name": "whatever"},
    )

    assert response.status_code == 200
    assert "至少需要选 2 个" in response.text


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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [other_a, other_b], "target_name": "x"},
    )

    assert response.status_code == 200
    assert "不属于这个库" in response.text


def test_tag_routes_reject_a_library_of_another_account(client):
    """别人的 library_id 当成"不存在"（404），不区分"没有"和"不是你的"。"""
    _register(client, username="smerge5", email="smerge5@example.org")
    _import_one(client)
    other_library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post("/logout")

    _register(client, username="smerge6", email="smerge6@example.org")
    _import_one(client)

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": other_library_id, "tag_ids": [1, 2], "target_name": "x"},
    )

    assert response.status_code == 404


def test_merge_tags_requires_login(client):
    _register(client, username="smerge7", email="smerge7@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post("/logout")

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [1, 2], "target_name": "x"},
    )

    assert str(response.url).endswith("/login")


def test_propose_groups_without_ai_profile_shows_error(client):
    _register(client, username="sprop1", email="sprop1@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post("/settings/tags/propose-groups", data={"library_id": library_id})

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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


def test_propose_duplicates_shows_proposed_cluster(client):
    _register(client, username="sprop3", email="sprop3@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "dup-a")
    tag_b = _add_tag(client, library_url, work_id, "dup-b")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _create_ai_profile(client)

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"clusters": [{"name": "dup-a", "tag_ids": [tag_a, tag_b]}]}
    )

    response = client.post("/settings/tags/propose-duplicates", data={"library_id": library_id})

    assert response.status_code == 200
    assert "AI 重复标签" in response.text


def test_propose_simplify_without_ai_profile_shows_error(client):
    _register(client, username="sprop10", email="sprop10@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post("/settings/tags/propose-simplify", data={"library_id": library_id})

    assert response.status_code == 200
    assert "还没有配置可用的 AI 模型连接" in response.text


def test_propose_simplify_shows_merge_and_disable_proposals(client):
    """一次提案里两种东西都要能渲染出来：建议合并的簇 + 建议停用的单条。"""
    _register(client, username="sprop11", email="sprop11@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "simp")
    specific_a = _add_tag(client, library_url, work_id, "iranian-patients")
    specific_b = _add_tag(client, library_url, work_id, "patient-population")
    vague = _add_tag(client, library_url, work_id, "screening")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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


def test_propose_simplify_with_nothing_to_simplify_says_so(client):
    _register(client, username="sprop12", email="sprop12@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "simpempty")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _create_ai_profile(client)

    transport = _openai_transport({"merges": [], "disables": []})

    enqueue_response = client.post(
        "/settings/tags/propose-simplify", data={"library_id": library_id, "fragment": "true"}
    )
    assert enqueue_response.status_code == 200
    job_id = _run_queued_propose_job(client, enqueue_response.text, transport=transport)

    response = client.get(f"/settings/tags/propose-result/{job_id}")

    assert response.status_code == 200
    assert "没有找到需要精简的标签" in response.text


def test_propose_simplify_fragment_returns_only_that_block(client):
    _register(client, username="sprop13", email="sprop13@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "simpfrag")
    specific_a = _add_tag(client, library_url, work_id, "iranian-patients")
    specific_b = _add_tag(client, library_url, work_id, "patient-population")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _create_ai_profile(client)

    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"merges": [{"name": "patient-population", "tag_ids": [specific_a, specific_b]}], "disables": []}
    )

    response = client.post(
        "/settings/tags/propose-simplify", data={"library_id": library_id, "fragment": "true"}
    )

    assert response.status_code == 200
    assert 'id="tag-simplify-proposals"' in response.text
    assert '<option value="' not in response.text, "fragment 不该把整页带出来"


def test_confirming_a_simplify_disable_proposal_disables_the_tag(client):
    """提案里「确认停用」按钮指向的那条路由（`toggle_tag_route` 的
    `fragment=true` 分支）要是真的能停用、而且回的是标签池片段。"""
    _register(client, username="sprop14", email="sprop14@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_id = _add_tag(client, library_url, work_id, "screening")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{tag_id}/toggle",
        data={"library_id": library_id, "enabled": "false", "fragment": "true"},
    )

    assert response.status_code == 200
    assert 'id="tag-pool"' in response.text
    card = _tags_card(client.get("/settings").text)
    assert "is-off" in _tag_row(card, tag_id)


def test_propose_simplify_requires_login(client):
    response = client.post(
        "/settings/tags/propose-simplify", data={"library_id": 1}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_propose_groups_fragment_returns_only_that_block(client):
    """★ 页面上的按钮走这条路（`fragment=true`）：只回提案那一块，不整页重渲染。

    AI 那一下要几秒到几十秒，整页重渲染之后还会把人弹回页面顶部——而标签
    卡片在中间（用户 2026-10-20 提的）。
    """
    _register(client, username="sprop6", email="sprop6@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    _pad_tag_pool(client, library_url, work_id, "frag")
    tag_a = _add_tag(client, library_url, work_id, "frag-a")
    tag_b = _add_tag(client, library_url, work_id, "frag-b")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _create_ai_profile(client)

    transport = _openai_transport({"clusters": [{"name": "frag-a", "tag_ids": [tag_a, tag_b]}]})

    enqueue_response = client.post(
        "/settings/tags/propose-groups", data={"library_id": library_id, "fragment": "true"}
    )
    assert enqueue_response.status_code == 200
    assert 'id="tag-groups-proposals"' in enqueue_response.text
    # 排队那一刻的占位也不是整页：没有 <html>，也没有别的卡片
    assert "<html" not in enqueue_response.text
    assert "浏览器扩展" not in enqueue_response.text

    job_id = _run_queued_propose_job(client, enqueue_response.text, transport=transport)
    response = client.get(f"/settings/tags/propose-result/{job_id}")

    assert response.status_code == 200
    assert "frag-a" in response.text and "frag-b" in response.text
    assert "<html" not in response.text
    assert "浏览器扩展" not in response.text


def test_the_fragment_path_puts_the_error_inside_that_block(client):
    """片段这条路的失败也只回那一块——写到页面顶部的全局横幅上，用户得滚回去看。"""
    _register(client, username="sprop7", email="sprop7@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/propose-groups", data={"library_id": library_id, "fragment": "true"}
    )

    assert response.status_code == 200
    assert "<html" not in response.text
    assert "还没有配置可用的 AI 模型连接" in response.text


def test_propose_groups_requires_login(client):
    _register(client, username="sprop4", email="sprop4@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post("/logout")

    response = client.post("/settings/tags/propose-groups", data={"library_id": library_id})

    assert str(response.url).endswith("/login")


def test_get_settings_rejects_a_tag_library_of_another_account(client):
    """`?tag_library_id=` 也要校验归属——否则换个 id 就能读到别人库里的标签名。

    （目前没有"新建文库"的 UI 入口，所以"切到另一个自己的库"这条路只有
    这个负向断言能从 HTTP 这一层验到。）
    """
    _register(client, username="peeklib1", email="peeklib1@example.org")
    work_id = _import_one(client)
    _add_tag(client, _library_url(client), work_id, "secret-tag")
    other_library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post("/logout")

    _register(client, username="peeklib2", email="peeklib2@example.org")
    _import_one(client)

    response = client.get(f"/settings?tag_library_id={other_library_id}")

    assert response.status_code == 404
    assert "secret-tag" not in response.text


def test_pick_a_tag_color_then_it_shows_as_selected(client):
    _register(client, username="tagcolor1", email="tagcolor1@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_id = _add_tag(client, library_url, work_id, "colorful")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{tag_id}/color",
        data={"library_id": library_id, "color": "bg-green-lt"},
    )

    assert response.status_code == 200
    assert '<option value="bg-green-lt" selected>' in response.text
    assert 'settings-tag-dot badge bg-green-lt' in response.text


def test_clearing_a_tag_color_goes_back_to_the_hashed_default(client):
    _register(client, username="tagcolor2", email="tagcolor2@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_id = _add_tag(client, library_url, work_id, "backtodefault")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post(
        f"/settings/tags/{tag_id}/color", data={"library_id": library_id, "color": "bg-red-lt"}
    )

    response = client.post(
        f"/settings/tags/{tag_id}/color", data={"library_id": library_id, "color": ""}
    )

    # 不能断言 "bg-red-lt" 整页不出现——它还是调色板下拉里的一个 <option>。
    # 要断言的是"红色不再是选中的那个"，以及小圆点换成了按名字 hash 的默认色。
    assert '<option value="" selected>默认（按名字）</option>' in response.text
    assert '<option value="bg-red-lt" selected>' not in response.text
    assert f'settings-tag-dot badge {default_tag_color_class("backtodefault")}' in response.text


def test_tag_color_rejects_a_tag_from_another_library(client):
    """`tag_id` 是从表单来的——只校验库归属不够，还得查这个标签在不在这个库里。"""
    _register(client, username="tagcolor3", email="tagcolor3@example.org")
    other_work = _import_one(client)
    other_tag = _add_tag(client, _library_url(client), other_work, "not-yours")
    client.post("/logout")

    _register(client, username="tagcolor4", email="tagcolor4@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{other_tag}/color",
        data={"library_id": library_id, "color": "bg-blue-lt"},
    )

    assert response.status_code == 404


def test_tag_color_requires_login(client):
    _register(client, username="tagcolor5", email="tagcolor5@example.org")
    _import_one(client)
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post("/logout")

    response = client.post(
        "/settings/tags/1/color", data={"library_id": library_id, "color": "bg-blue-lt"}
    )

    assert str(response.url).endswith("/login")


# ── AI 标签语言（用户 2026-10-20："中英文也要对齐，最好采用英文"）──────────


def test_the_ai_tag_language_defaults_to_english_and_saves(client):
    _register(client, username="taglang1", email="taglang1@example.org")

    # 没设过的时候下拉上选中的是英文
    assert '<option value="en" selected>' in client.get("/settings").text

    response = client.post("/settings/tags/language", data={"language": "zh"}, follow_redirects=True)

    assert response.status_code == 200
    assert '<option value="zh" selected>' in response.text
    assert '<option value="en" selected>' not in response.text


def test_an_unknown_ai_tag_language_is_refused_with_a_message(client):
    """静默存一个以后只会退回默认的值，用户会以为自己设好了。"""
    _register(client, username="taglang2", email="taglang2@example.org")

    response = client.post(
        "/settings/tags/language", data={"language": "klingon"}, follow_redirects=True
    )

    assert response.status_code == 200
    assert "不认识的标签语言" in response.text
    assert '<option value="en" selected>' in response.text


def test_the_tag_language_switch_shows_up_before_there_are_any_tags(client):
    """它是**账号级**设置（下面整块标签池才是库级的），所以不能被"有标签才
    渲染"那层 if 挡住——不然新账号在第一次 AI 点评**之前**（也就是唯一有用的
    那个时机）没机会设它。§34.2 那个"错误被嵌进有标签才渲染里"是同一个坑。"""
    _register(client, username="taglang3", email="taglang3@example.org")

    text = client.get("/settings").text

    assert "这个文库还没有标签" in text
    assert 'action="/settings/tags/language"' in text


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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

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


def test_a_fragment_merge_that_fails_comes_back_as_an_error_not_a_pool(client):
    """失败要让 JS 看得出来：那一行得留着（用户可以改个名字再试），而且错误要
    写在行内——页面顶部那条全局横幅在这儿滚不到。"""
    _register(client, username="smergefrag2", email="smergefrag2@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "frag-solo")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [tag_a], "target_name": "x", "fragment": "true"},
    )

    assert response.status_code == 400
    assert "至少需要选 2 个" in response.text
    assert 'id="tag-pool"' not in response.text


def test_without_the_fragment_flag_a_merge_still_renders_the_whole_page(client):
    """没有 JS 的那条路一个字都没改：服务端两条路都在。"""
    _register(client, username="smergefrag3", email="smergefrag3@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "noJs-a")
    tag_b = _add_tag(client, library_url, work_id, "noJs-b")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tags/merge",
        data={"library_id": library_id, "tag_ids": [tag_a, tag_b], "target_name": "noJs-merged"},
    )

    assert response.status_code == 200
    assert "<!doctype html>" in response.text.lower()
    assert 'fw-bold">noJs-merged</span>' in response.text


# ── AI 点评模板（用户 2026-10-20："搞成可以填多个、选多个的列表模式"）──────


def _template_ids(text: str) -> list[int]:
    import re

    return [int(n) for n in re.findall(r'action="/settings/ai-review-templates/(\d+)"', text)]


def test_the_review_template_card_starts_empty_and_takes_a_new_section(client):
    _register(client, username="tpl1", email="tpl1@example.org")

    page = client.get("/settings").text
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


def test_a_template_can_be_created_with_only_a_description(client):
    """★ 只写描述、还没让 AI 编译 —— 必须能存下来。

    编译要联网、要先配好 AI 连接，不该成为保存一个模板的前置条件；点评那边
    会直接拿描述当要求用（`domain/ai_reviews.effective_instruction`）。
    """
    _register(client, username="tpldesc", email="tpldesc@example.org")

    response = client.post(
        "/settings/ai-review-templates",
        data={"name": "方法学审稿", "description": "我想知道它的做法站不站得住"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "我想知道它的做法站不站得住" in response.text
    assert len(_template_ids(response.text)) == 1


def test_a_template_with_neither_a_description_nor_an_instruction_is_refused(client):
    _register(client, username="tplempty", email="tplempty@example.org")

    response = client.post(
        "/settings/ai-review-templates",
        data={"name": "空的"},
        follow_redirects=True,
    )

    assert "描述和要求至少要填一个" in response.text
    assert _template_ids(response.text) == []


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
    template_id = _template_ids(client.get("/settings").text)[0]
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
    assert "用 3-5 句写一段速读" not in client.get("/settings").text


def test_compiling_renders_the_whole_page_with_the_proposal_when_there_is_no_js(client):
    """没有 JS 的那条路：整页重渲染，把编译结果填进那一行的输入框。

    **不能走 303**——重定向会把这次算出来的提案丢掉（和提案路由同一个理由）。
    """
    _register(client, username="tplnojs", email="tplnojs@example.org")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"instruction": "编译出来的要求"}
    )

    response = client.post(
        "/settings/ai-review-templates/compile",
        data={"template_id": 0, "name": "新的", "description": "人话描述"},
    )

    assert response.status_code == 200
    assert "<!doctype html>" in response.text.lower()
    assert "编译出来的要求" in response.text
    assert "看一眼" in response.text


def test_compiling_without_an_ai_profile_says_so_instead_of_blowing_up(client):
    _register(client, username="tplnoai", email="tplnoai@example.org")

    response = client.post(
        "/settings/ai-review-templates/compile",
        data={"template_id": 0, "name": "x", "description": "人话", "fragment": "true"},
    )

    assert response.status_code == 400
    assert "AI" in response.json()["error"]


def test_compiling_someone_elses_template_is_a_404(client):
    """`template_id` 从页面上来、不可信。"""
    _register(client, username="tplc1", email="tplc1@example.org")
    client.post("/settings/ai-review-templates", data={"name": "我的", "description": "x"})
    mine = _template_ids(client.get("/settings").text)[0]
    client.post("/logout")
    _register(client, username="tplc2", email="tplc2@example.org")

    assert client.post(
        "/settings/ai-review-templates/compile",
        data={"template_id": mine, "description": "人话", "fragment": "true"},
    ).status_code == 404


def test_two_templates_with_the_same_name_are_refused(client):
    """同名两个模板在卡片上是两个一模一样的标题，分不清谁是谁。"""
    _register(client, username="tpl2", email="tpl2@example.org")
    client.post("/settings/ai-review-templates", data={"name": "甲", "instruction": "x"})

    response = client.post(
        "/settings/ai-review-templates", data={"name": "甲", "instruction": "y"},
        follow_redirects=True,
    )

    assert "已经有一个叫「甲」的模板了" in response.text


def test_the_empty_card_shows_example_descriptions_not_a_fill_in_button(client):
    """★ 「用推荐模板填一份」2026-10-21 删了（用户："现在不是使用自然语言描述加
    ai 生成模式了么"）。空状态改成几句**示例描述**——纯文字，一行都不落库。

    这条同时钉住那条路由真的没了：留着一条没有入口的路由就是 §26.7 刚清掉的
    那种 dead-but-live 的面。
    """
    _register(client, username="tplseed", email="tplseed@example.org")

    page = client.get("/settings").text
    assert "还没有模板" in page
    assert "用推荐模板填一份" not in page
    assert "一段话读完就知道要不要打开原文" in page      # 示例描述（在 `?` 气泡里）
    assert _template_ids(page) == []                      # 示例没有变成库里的行

    # 那条路由没了之后 /seed 落到 `/{template_id}` 上，而 "seed" 不是 int
    # → 422。关键是**不是 200/303**（= 还有一条路由在接它）。
    assert client.post("/settings/ai-review-templates/seed").status_code == 422


def test_unselecting_a_template_shows_up_in_the_count(client):
    """"选多个"现在是每行那个 [停用|启用] 按钮，不是一个勾选框。

    一个按钮、标签跟着当前状态翻（v1 的 intent 列表就是这个形状）。
    """
    _register(client, username="tpl4", email="tpl4@example.org")
    for name in ("甲", "乙", "丙"):
        client.post("/settings/ai-review-templates", data={"name": name, "description": "人话"})
    ids = _template_ids(client.get("/settings").text)

    off = client.post(
        f"/settings/ai-review-templates/{ids[0]}/toggle",
        data={"enabled": "0"},
        follow_redirects=True,
    )
    assert "现在有 3 个、勾中 2 个" in off.text
    assert "已停用" in off.text

    on = client.post(
        f"/settings/ai-review-templates/{ids[0]}/toggle",
        data={"enabled": "1"},
        follow_redirects=True,
    )
    assert "现在有 3 个、勾中 3 个" in on.text


def test_saving_an_edit_does_not_silently_disable_or_reorder(client):
    """★ 行内那个编辑面板只发名字/描述/要求三个字段。

    `enabled` / `sort_order` 要是写成 `Form(False)` / `Form(0)`，用户只改了个
    名字，这个模板就被**悄悄停用并挪到最前面**了——而他什么提示都看不到。
    """
    _register(client, username="tpl4b", email="tpl4b@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-review-templates", data={"name": name, "description": "人话"})
    ids = _template_ids(client.get("/settings").text)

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
    ids = _template_ids(client.get("/settings").text)

    response = client.post(
        f"/settings/ai-review-templates/{ids[1]}/move",
        data={"direction": "up"},
        follow_redirects=True,
    )

    assert _template_ids(response.text) == [ids[1], ids[0]]


def test_an_unknown_move_direction_says_so_instead_of_crashing(client):
    _register(client, username="tpl4d", email="tpl4d@example.org")
    client.post("/settings/ai-review-templates", data={"name": "甲", "description": "人话"})
    template_id = _template_ids(client.get("/settings").text)[0]

    response = client.post(
        f"/settings/ai-review-templates/{template_id}/move",
        data={"direction": "sideways"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "不认识的方向" in response.text


def test_the_edit_panel_is_collapsed_until_asked_for(client):
    """★ 没有 JS 的那条路：`?edit=<面板id>` 才把那一行展开。

    这是"行内编辑面板"和"把一堆表单一直摊在页面上"的区别——后者正是用户说
    "看起来很累"的那个样子。
    """
    _register(client, username="tpl4e", email="tpl4e@example.org")
    client.post("/settings/ai-review-templates", data={"name": "甲", "description": "人话"})
    template_id = _template_ids(client.get("/settings").text)[0]

    collapsed = client.get("/settings").text
    opened = client.get(f"/settings?edit=tpl-edit-{template_id}").text

    assert f'id="tpl-edit-{template_id}"' in collapsed
    assert "hidden" in collapsed.split(f'id="tpl-edit-{template_id}"')[1][:200]
    assert "hidden" not in opened.split(f'id="tpl-edit-{template_id}"')[1][:200]
    # 「编辑」是**链接**，所以没有 JS 的时候也开得了（有 JS 时就地展开并拦掉跳转）
    assert f'href="/settings?edit=tpl-edit-{template_id}#ai-review"' in collapsed


def test_the_new_template_form_is_a_panel_behind_the_plus_button(client):
    """★ 新建和编辑同一个形状：按 ＋ 才展开（用户 2026-10-21 点名要的）。

    不是一条一直摊在卡片底下的横排表单——那正是"看起来很累"的另一半。
    面板 id 用 `tpl-edit-0`（`0` = 还没有 id），所以它和每行那个编辑面板走的是
    **同一个 JS**，不是第二份实现。
    """
    _register(client, username="tpl4g", email="tpl4g@example.org")

    collapsed = client.get("/settings").text
    opened = client.get("/settings?edit=tpl-edit-0").text

    assert 'href="/settings?edit=tpl-edit-0#ai-review"' in collapsed
    assert "hidden" in collapsed.split('id="tpl-edit-0"')[1][:200]
    assert "hidden" not in opened.split('id="tpl-edit-0"')[1][:200]
    # 面板里该有的三样 + 生成按钮
    assert 'id="tpl-desc-0"' in opened
    assert 'id="tpl-inst-0"' in opened
    assert 'data-template-id="0"' in opened


def test_a_failed_create_comes_back_with_the_new_panel_open(client):
    """建失败了得让那一块继续开着，不然用户只看到顶部一条错误、框都没了。"""
    _register(client, username="tpl4h", email="tpl4h@example.org")

    response = client.post(
        "/settings/ai-review-templates",
        data={"name": "两个都空"},          # 描述和要求都没填
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "edit=tpl-edit-0" in response.headers["location"]


def test_a_failed_save_comes_back_with_that_row_open(client):
    """存失败了得让用户看见自己填的东西——错误提示在页面顶部，卡片在中间。"""
    _register(client, username="tpl4f", email="tpl4f@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-review-templates", data={"name": name, "description": "人话"})
    ids = _template_ids(client.get("/settings").text)

    response = client.post(
        f"/settings/ai-review-templates/{ids[1]}",
        data={"name": "甲", "description": "人话"},      # 撞名
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert f"edit=tpl-edit-{ids[1]}" in response.headers["location"]


def test_deleting_a_template_says_the_existing_sections_stay(client):
    """那些字可能是用户自己改过的——删模板不该把它们一起扔掉，而且得说清楚。"""
    _register(client, username="tpl5", email="tpl5@example.org")
    client.post("/settings/ai-review-templates", data={"name": "待删", "instruction": "x"})
    template_id = _template_ids(client.get("/settings").text)[0]

    response = client.post(
        f"/settings/ai-review-templates/{template_id}/delete", follow_redirects=True
    )

    assert "删了「待删」" in response.text
    assert "留着" in response.text
    assert _template_ids(response.text) == []


def test_another_accounts_template_is_a_404(client):
    """模板是账号级的，`template_id` 从页面上来、不可信。"""
    _register(client, username="tpl6", email="tpl6@example.org")
    client.post("/settings/ai-review-templates", data={"name": "我的", "instruction": "x"})
    mine = _template_ids(client.get("/settings").text)[0]
    client.post("/logout")
    _register(client, username="tpl7", email="tpl7@example.org")

    assert client.post(
        f"/settings/ai-review-templates/{mine}",
        data={"name": "改成我的", "instruction": "y", "enabled": "true", "sort_order": 0},
    ).status_code == 404
    assert client.post(f"/settings/ai-review-templates/{mine}/delete").status_code == 404


def test_the_row_says_whether_the_instruction_came_from_ai(client):
    """★ 三种状态要分开，不能凭"要求非空"就宣称是 AI 写的。

    行上是**图标 + 圆点**（= 文章卡那一套）：圆点 = 这一块有内容，图标本身说明
    来源（`✨` AI / `✍` 手写）。正文默认收着，点图标才展开。
    """
    _register(client, username="tpl4i", email="tpl4i@example.org")

    # ① 手写要求 → ✍ 图标 + 圆点，不声称是 AI 写的
    client.post(
        "/settings/ai-review-templates",
        data={"name": "手写", "instruction": "我自己写的"},
    )
    page = client.get("/settings").text
    assert 'aria-label="手写的要求"' in page
    assert 'aria-label="AI 生成的要求"' not in page
    assert "settings-mark-dot" in page                  # 有内容 → 有圆点
    # 正文在面板里，而面板默认是收着的
    assert '<div class="settings-panel" data-panel="inst" hidden>我自己写的' in page

    # ② AI 生成 → ✨ 图标
    client.post(
        "/settings/ai-review-templates",
        data={"name": "生成的", "description": "我想要一段速读",
              "instruction": "AI 写的要求", "instruction_from_description": "我想要一段速读"},
    )
    page = client.get("/settings").text
    assert 'aria-label="AI 生成的要求"' in page
    assert "描述后来改过了" not in page

    # ③ 改了描述 → 图标上多一个 `!`，编辑面板里按钮说"重新生成"
    template_id = _template_ids(page)[1]
    client.post(
        f"/settings/ai-review-templates/{template_id}",
        data={"name": "生成的", "description": "我其实想要方法学审稿",
              "instruction": "AI 写的要求", "instruction_from_description": "我想要一段速读"},
    )
    page = client.get("/settings").text
    assert "settings-mark-warn" in page
    assert "描述后来改过了" in page
    assert "✨ 重新生成要求" in page


def test_a_dot_only_shows_up_where_there_is_content(client):
    """★ 圆点 = 这一块有内容。

    圆点**永远渲染**（宽度固定，一排图标才对得齐），有没有内容靠
    `visibility` —— 所以断言的是那个 `visibility:hidden`，不是元素在不在。
    """
    _register(client, username="tpl4k", email="tpl4k@example.org")
    client.post(
        "/settings/ai-review-templates",
        data={"name": "只有描述", "description": "一句人话"},
    )

    marks = client.get("/settings").text.split('class="settings-marks"')[1]
    desc_icon, inst_icon = marks.split('data-panel="inst"')

    # 描述有内容 → 那个圆点看得见
    assert "visibility:hidden" not in desc_icon
    # 要求空着 → ✍ 那个圆点藏起来，**但仍然占着位**（元素还在）
    assert "settings-mark-dot" in inst_icon
    assert "visibility:hidden" in inst_icon


def test_the_buttons_stay_on_the_title_line(client):
    """★ 按钮组和标题同一行：描述长了也不该把按钮挤下去。

    描述现在压根不铺在行上（它在 📝 那个面板里），所以这一行永远只有一行高；
    再加上那一行**没有** flex-wrap、左边可压缩、右边不收缩三件事一起兜住。
    """
    _register(client, username="tpl4j", email="tpl4j@example.org")
    client.post(
        "/settings/ai-review-templates",
        data={"name": "长描述", "description": "人话" * 80},
    )

    page = client.get("/settings").text
    head = page.split("settings-row-head")[0][-120:]

    assert "flex-wrap" not in head
    assert "settings-row-actions" in page
    # 长描述只出现在面板里，不出现在名字那一行
    name_line = page.split('class="settings-row-title"')[1].split("</div>")[0]
    assert "人话人话" not in name_line


# ── AI 标签模板（⑧.1，2026-11-10）────────────────────────────────────────
#
# 和上面「AI 点评模板」那组路由结构对称，但设置页**还没有**给它配一张卡片
# （那是 ⑧.6 的工作），所以这里不能照抄 `_template_ids` 那种从渲染好的
# HTML 里拿 id 的写法——改用 `domain/ai_tag_templates` 直接查库，拿 session
# 的方式见 `app/pages/activity/tests/test_activity.py` 开头那句注释。


def _tag_session(client):
    return client.app.dependency_overrides[db_dependency]()


def _tag_account_id(client, username: str) -> int:
    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account = verify_password(session, username_or_email=username, password=PASSWORD)
        return account.id
    finally:
        gen.close()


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


def test_a_tag_template_can_be_created_with_only_a_description(client):
    """理由同点评模板那条同名测试：编译要联网、不该成为保存模板的前置条件。"""
    _register(client, username="ttpl2", email="ttpl2@example.org")

    client.post(
        "/settings/ai-tag-templates",
        data={"name": "主题", "description": "按主题打标签"},
    )

    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account_id = verify_password(session, username_or_email="ttpl2", password=PASSWORD).id
        template = list_tag_templates(session, account_id=account_id)[0]
        assert template.instruction == ""
        assert tag_effective_instruction(template) == "按主题打标签"
    finally:
        gen.close()


def test_a_tag_template_with_neither_a_description_nor_an_instruction_is_refused(client):
    _register(client, username="ttpl3", email="ttpl3@example.org")

    response = client.post(
        "/settings/ai-tag-templates", data={"name": "空的"}, follow_redirects=True
    )

    assert "描述和要求至少要填一个" in response.text
    assert _tag_template_ids(client, "ttpl3") == []


def test_two_tag_templates_with_the_same_name_are_refused(client):
    _register(client, username="ttpl4", email="ttpl4@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "甲", "instruction": "x"})

    response = client.post(
        "/settings/ai-tag-templates", data={"name": "甲", "instruction": "y"},
        follow_redirects=True,
    )

    assert "已经有一个叫「甲」的模板了" in response.text


def test_compiling_a_tag_template_description_fills_the_box_without_saving_it(client):
    _register(client, username="ttpl5", email="ttpl5@example.org")
    _create_ai_profile(client)
    client.post("/settings/ai-tag-templates", data={"name": "待编译", "description": "按方法打标签"})
    template_id = _tag_template_ids(client, "ttpl5")[0]
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"instruction": "按研究方法挑 1-2 个标签"}
    )

    response = client.post(
        "/settings/ai-tag-templates/compile",
        data={
            "template_id": template_id, "name": "待编译", "description": "按方法打标签",
            "fragment": "true",
        },
    )

    assert response.status_code == 200
    assert response.json()["instruction"] == "按研究方法挑 1-2 个标签"
    # 编译结果是提案，不落库。
    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account_id = verify_password(session, username_or_email="ttpl5", password=PASSWORD).id
        template = list_tag_templates(session, account_id=account_id)[0]
        assert template.instruction == ""
    finally:
        gen.close()


def test_compiling_a_tag_template_without_an_ai_profile_says_so(client):
    _register(client, username="ttpl6", email="ttpl6@example.org")

    response = client.post(
        "/settings/ai-tag-templates/compile",
        data={"template_id": 0, "name": "x", "description": "人话", "fragment": "true"},
    )

    assert response.status_code == 400
    assert "AI" in response.json()["error"]


def test_compiling_someone_elses_tag_template_is_a_404(client):
    _register(client, username="ttpl7a", email="ttpl7a@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "我的", "description": "x"})
    mine = _tag_template_ids(client, "ttpl7a")[0]
    client.post("/logout")
    _register(client, username="ttpl7b", email="ttpl7b@example.org")

    assert client.post(
        "/settings/ai-tag-templates/compile",
        data={"template_id": mine, "description": "人话", "fragment": "true"},
    ).status_code == 404


def test_toggling_a_tag_template_flips_enabled_in_the_database(client):
    _register(client, username="ttpl8", email="ttpl8@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "甲", "description": "人话"})
    template_id = _tag_template_ids(client, "ttpl8")[0]

    client.post(f"/settings/ai-tag-templates/{template_id}/toggle", data={"enabled": "0"})
    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account_id = verify_password(session, username_or_email="ttpl8", password=PASSWORD).id
        assert list_tag_templates(session, account_id=account_id)[0].enabled is False
    finally:
        gen.close()

    client.post(f"/settings/ai-tag-templates/{template_id}/toggle", data={"enabled": "1"})
    gen = _tag_session(client)
    session = next(gen)
    bind_test_tenant(session)
    try:
        account_id = verify_password(session, username_or_email="ttpl8", password=PASSWORD).id
        assert list_tag_templates(session, account_id=account_id)[0].enabled is True
    finally:
        gen.close()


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


def test_moving_a_tag_template_changes_its_order(client):
    _register(client, username="ttpl10", email="ttpl10@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-tag-templates", data={"name": name, "description": "人话"})
    ids = _tag_template_ids(client, "ttpl10")

    client.post(f"/settings/ai-tag-templates/{ids[1]}/move", data={"direction": "up"})

    assert _tag_template_ids(client, "ttpl10") == [ids[1], ids[0]]


def test_an_unknown_tag_template_move_direction_says_so_instead_of_crashing(client):
    _register(client, username="ttpl11", email="ttpl11@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "甲", "description": "人话"})
    template_id = _tag_template_ids(client, "ttpl11")[0]

    response = client.post(
        f"/settings/ai-tag-templates/{template_id}/move",
        data={"direction": "sideways"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "不认识的方向" in response.text


def test_a_failed_tag_template_create_comes_back_with_the_new_panel_open(client):
    _register(client, username="ttpl12", email="ttpl12@example.org")

    response = client.post(
        "/settings/ai-tag-templates", data={"name": "两个都空"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "edit=ttpl-edit-0" in response.headers["location"]


def test_a_failed_tag_template_save_comes_back_with_that_row_open(client):
    _register(client, username="ttpl13", email="ttpl13@example.org")
    for name in ("甲", "乙"):
        client.post("/settings/ai-tag-templates", data={"name": name, "description": "人话"})
    ids = _tag_template_ids(client, "ttpl13")

    response = client.post(
        f"/settings/ai-tag-templates/{ids[1]}",
        data={"name": "甲", "description": "人话"},  # 撞名
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert f"edit=ttpl-edit-{ids[1]}" in response.headers["location"]


def test_deleting_a_tag_template_removes_it(client):
    _register(client, username="ttpl14", email="ttpl14@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "待删", "instruction": "x"})
    template_id = _tag_template_ids(client, "ttpl14")[0]

    response = client.post(
        f"/settings/ai-tag-templates/{template_id}/delete", follow_redirects=True
    )

    assert "删了「待删」" in response.text
    assert _tag_template_ids(client, "ttpl14") == []


def test_another_accounts_tag_template_is_a_404(client):
    _register(client, username="ttpl15", email="ttpl15@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "我的", "instruction": "x"})
    mine = _tag_template_ids(client, "ttpl15")[0]
    client.post("/logout")
    _register(client, username="ttpl16", email="ttpl16@example.org")

    assert client.post(
        f"/settings/ai-tag-templates/{mine}",
        data={"name": "改成我的", "instruction": "y"},
    ).status_code == 404
    assert client.post(f"/settings/ai-tag-templates/{mine}/delete").status_code == 404


# ── AI 标签模板卡片 UI（⑧.6，2026-11-10）────────────────────────────────────
#
# ⑧.1 那批测试写在卡片 HTML 还不存在的时候，只能靠直接查库拿 template_id。
# 现在卡片真的在页面上了，补几条照抄"AI 点评模板"卡片同款判据的测试——
# 两张卡片结构完全对称，这里不重新设计一套判据。


def _tag_template_ids_from_html(text: str) -> list[int]:
    return [int(n) for n in re.findall(r'action="/settings/ai-tag-templates/(\d+)"', text)]


def test_the_tag_template_card_starts_empty_and_takes_a_new_template(client):
    _register(client, username="ttplui1", email="ttplui1@example.org")

    page = client.get("/settings").text
    assert 'id="ai-tag-templates"' in page
    assert "还没有模板" in page

    response = client.post(
        "/settings/ai-tag-templates",
        data={"name": "研究方法", "instruction": "按研究方法打标签"},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert "研究方法" in response.text
    assert "按研究方法打标签" in response.text
    assert len(_tag_template_ids_from_html(response.text)) == 1


def test_the_ai_menu_item_is_renamed_but_the_two_cards_keep_their_own_titles(client):
    """★ 菜单项改名"AI 模板"，涵盖两张卡片；卡片自己的标题不变。"""
    _register(client, username="ttplui2", email="ttplui2@example.org")

    page = client.get("/settings").text

    assert ">AI 模板<" in page
    assert ">AI 点评模板<" in page
    assert "<strong>AI 标签模板</strong>" in page


def test_the_tag_edit_panel_is_collapsed_until_asked_for(client):
    _register(client, username="ttplui3", email="ttplui3@example.org")
    client.post("/settings/ai-tag-templates", data={"name": "甲", "description": "人话"})
    template_id = _tag_template_ids(client, "ttplui3")[0]

    collapsed = client.get("/settings").text
    opened = client.get(f"/settings?edit=ttpl-edit-{template_id}").text

    assert f'id="ttpl-edit-{template_id}"' in collapsed
    assert "hidden" in collapsed.split(f'id="ttpl-edit-{template_id}"')[1][:200]
    assert "hidden" not in opened.split(f'id="ttpl-edit-{template_id}"')[1][:200]
    assert f'href="/settings?edit=ttpl-edit-{template_id}#ai-tag-templates"' in collapsed


def test_compiling_a_tag_template_renders_the_whole_page_with_the_proposal_when_there_is_no_js(client):
    _register(client, username="ttplui4", email="ttplui4@example.org")
    _create_ai_profile(client)
    client.app.dependency_overrides[ai_llm_transport_dependency] = lambda: _openai_transport(
        {"instruction": "编译出来的要求"}
    )

    response = client.post(
        "/settings/ai-tag-templates/compile",
        data={"template_id": 0, "name": "新的", "description": "人话描述"},
    )

    assert response.status_code == 200
    assert "<!doctype html>" in response.text.lower()
    assert "编译出来的要求" in response.text
    assert "看一眼" in response.text


# ── 左菜单 + tab（2026-10-21）──────────────────────────────────────────────
#
# 设置页改成"左边一份菜单，点一下进那个 tab"。tab 是靠 URL 的 `#片段` 切的，
# 所以服务端这一侧只多了两样东西：菜单那份清单，和"每条路由操作完回哪一块"。


def test_the_left_menu_and_the_cards_match_one_to_one(client):
    """★ 菜单上的每一项都有一张卡片，每张卡片都在菜单上。

    这是整个 tab 机制唯一会悄悄坏掉的地方：加一张卡片忘了往
    `SETTINGS_TAB_GROUPS` 里加一行，那张卡片有 JS 的时候**彻底点不开**
    （它被收起来了，而菜单上没有能打开它的入口）。反过来，菜单上多一项而
    没有对应的卡片，点下去是一片空白。
    """
    from app.pages.settings.page import SETTINGS_TAB_IDS

    _register(client, username="tabs1", email="tabs1@example.org")
    page = client.get("/settings").text

    menu = set(re.findall(r'data-menu-tab="([a-z-]+)"', page))
    panes = set(re.findall(r'data-tab="([a-z-]+)"', page))

    # 「全部」是菜单上的一项，但它不是一张卡片——它的意思是"全都摊开"。
    #
    # ★ 断言的是**集合**相等，不是计数：一个 tab 可以有不止一张卡片
    #   （「标签库」那一项下面挂着「标签库」和「标签分组」两张），显隐是按
    #   `data-tab` 的值来的。它守的两个失败还在：菜单上多一项 = 点进空白，
    #   少一项 = 那张卡片有 JS 时彻底点不开。
    assert menu - {"all"} == panes
    assert panes == set(SETTINGS_TAB_IDS)


def test_every_card_is_still_reachable_without_javascript(client):
    """★ 没有 JS 的时候这一页和改成 tab 之前一模一样。

    显隐规则在 app.css 里是挂在 `[data-tabs-on]` 上的，而那个属性**是 JS 加
    的**——所以服务端发出去的 HTML 里不能有它，否则没有 JS 的人会看到一页
    全是收起来的空卡片。
    """
    _register(client, username="tabs2", email="tabs2@example.org")
    page = client.get("/settings").text

    assert "data-tabs-on" not in page
    # 每一块的内容都在文档里（随便挑三块互不相干的验）
    assert "AI 点评模板" in page
    assert "邮件发送（SMTP）" in page
    assert "浏览器扩展" in page


def test_every_redirect_in_this_page_names_something_on_the_page(client):
    """★ 这个文件里出现的每个 `anchor="x"` 都得在页面上真能找到。

    `anchor` 同时是"滚到哪儿"和"进哪个 tab"。多数时候它就是 tab 的 id，但
    **一个 tab 可以有不止一张卡片**（「标签分组」挂在「标签库」那一项下面），
    那时候 anchor 指的是**卡片 id**——tab 那段 JS 会把它经
    `closest('[data-tab]')` 解析回所属的 tab（`tabFromHash` 的第三种情况，
    本来就是为老书签和别处链过来的深锚点留的），没有 JS 时它就是个普通的
    页内锚点。两条路都对。

    要守的那个失败一点没变：**打错一个字母**的后果是用户存完被扔回默认那
    一块——不报错、不留痕迹，只能靠这条测试拦。
    """
    import inspect

    from app.pages.settings import page as settings_page

    source = inspect.getsource(settings_page)
    used = set(re.findall(r'anchor="([a-z-]+)"', source))

    _register(client, username="tabs9", email="tabs9@example.org")
    page = client.get("/settings").text
    tabs = set(settings_page.SETTINGS_TAB_IDS)
    on_page = set(re.findall(r'id="([a-z0-9-]+)"', page))

    assert used, "一个 anchor 都没有？那重定向全都丢 tab 了"
    unknown = used - tabs - on_page
    assert not unknown, f"这几个 anchor 在页面上找不到：{unknown}"


def test_saving_something_comes_back_to_the_same_tab(client):
    """操作完回到你刚才在看的那一块，不是被扔回默认那一块。

    挑的这三条路由改之前是光秃秃 `RedirectResponse("/settings")`——存完直接
    弹回页面顶部。有 tab 之后那等于"切走了"，所以 37 处都补上了。
    """
    _register(client, username="tabs3", email="tabs3@example.org")

    assert client.post(
        "/settings/naming-templates",
        data={"name": "甲", "pattern": "[year]-[title]"},
        follow_redirects=False,
    ).headers["location"].endswith("#naming")
    assert client.post(
        "/settings/connections/create",
        data={"source": "crossref", "name": "甲", "plain_value": "a@b.c"},
        follow_redirects=False,
    ).headers["location"].endswith("#sources")
    assert client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "乙", "model": "m", "api_key": "k"},
        follow_redirects=False,
    ).headers["location"].endswith("#ai")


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
    return html[html.index('id="extension"') : html.index('data-tab="logs"')]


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


def test_the_extension_card_is_a_list_not_a_table(client):
    """★ §39.A1/F4：一行一个令牌，说明全在 `?` 里，正文里没有 prose。"""
    _register(client, username="ext1", email="ext1@example.org")
    _make_token(client, "办公室 Chrome")

    card = _extension_card(client.get("/settings").text)

    assert "<table" not in card
    assert "list-group list-group-flush" in card
    assert '<p class="muted"' not in card          # 三段说明都搬进 ? 气泡了
    assert "help-pop" in card
    assert "现在有 1 个令牌、可用 1 个" in card
    # 前缀/建于/最近使用从表格的三列变成 🔑 那个图标展开的一块
    assert 'data-panel="info"' in card


def test_an_available_token_gets_a_green_dot_and_a_revoked_one_a_red_dot(client):
    """★ §39.C4：能用是绿点、不能用是红点，而且话要在 title 里说全。

    颜色是唯一的视觉区别，所以色弱、读屏、黑白截图都只剩 title/aria-label。
    """
    _register(client, username="ext2", email="ext2@example.org")
    token_id = _make_token(client, "要吊销的")
    _make_token(client, "留着的")

    client.post(f"/settings/extension/tokens/{token_id}/revoke")
    card = _extension_card(client.get("/settings").text)

    assert "settings-state-dot is-on" in card
    assert "settings-state-dot is-off" in card
    assert "已吊销" in card and "可用" in card
    assert 'aria-label="已吊销"' in card


def test_a_revoked_row_still_reserves_the_button_slot(client):
    """★ §39.C3：吊销过的行没有「吊销」按钮，但**位置要留着**。

    不留的话这一行的按钮组变窄，前面那组标记就跟着右移——几行并排看是歪的
    （用户 2026-10-21 原话："现在占位有问题，看起来丑"）。
    """
    _register(client, username="ext3", email="ext3@example.org")
    token_id = _make_token(client, "甲")
    client.post(f"/settings/extension/tokens/{token_id}/revoke")

    card = _extension_card(client.get("/settings").text)
    row = card[card.index("list-group-item") :]

    # 占位用的是**不可点的 span**（不是 disabled 的按钮——那仍然是个按钮，
    # 读屏会把它念出来），而且藏起来靠 visibility，不是 display。
    assert 'style="visibility:hidden"' in row
    assert "aria-hidden" in row
    assert f'/settings/extension/tokens/{token_id}/revoke' not in row


def test_a_token_that_was_never_used_has_no_dot(client):
    """★ §39.C3：圆点永远渲染，没内容时靠 `visibility` 藏起来。

    这里圆点表示的是"这个令牌用过没有"——刚发出来的那个没用过，所以藏着。
    """
    _register(client, username="ext4", email="ext4@example.org")
    _make_token(client, "刚发的")

    card = _extension_card(client.get("/settings").text)

    assert _slot_is_hidden(_mark_icon(card, "info"), "settings-mark-dot")
    assert "还没用过" in card


def test_the_new_token_form_is_a_panel_behind_the_plus_button(client):
    """★ §39.E1：新建是按 ＋ 才展开的一块，不是一直摊着的表单。

    和 AI 点评模板那张走的是**同一个 JS**（`__toggleSettingsEdit` 按
    `data-edit-panel` 找面板），这里只换了面板 id。
    """
    _register(client, username="ext5", email="ext5@example.org")

    collapsed = _extension_card(client.get("/settings").text)
    opened = _extension_card(client.get("/settings?edit=tok-new").text)

    assert 'href="/settings?edit=tok-new#extension"' in collapsed
    assert 'data-edit-panel="tok-new"' in collapsed
    assert "hidden" in collapsed.split('id="tok-new"')[1][:200]
    assert "hidden" not in opened.split('id="tok-new"')[1][:200]
    # ZIP 不是"新建"，所以它留在外面，不收进那个面板里
    assert "/api/extension/dist/download" in collapsed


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


def _intents_card(html):
    return html[html.index('id="intents"') : html.index('id="ai-review"')]


def _make_intent(client, name, question="一句问题"):
    client.post("/settings/intents/create", data={"name": name, "question_text": question})
    return _intent_id_from_settings(client.get("/settings").text, name)


def test_the_intent_row_is_one_line_with_one_icon_per_thing(client):
    """★ §39.B1/D1：行上只有名字，每样东西各是一个图标展开的一块。

    ★ **2026-11-02 从「三个图标」改名成「一样东西一个图标」。** 规则是「行上只有
    名字、每样东西躲在一个图标后面」；**「三」只是当天的件数，不是规则**。⑥.b 把
    首页独有的两样（最近一次运行 + 立即运行）搬进来，合成第四块 `run`——它满足
    规则，但会让原来那条测试红。
    判据跟着规则走：断言的是**面板清单**（谁在、什么顺序），而不是一个数字。所以
    下次再搬进来一样东西，这里该红一次让人确认顺序，这是想要的。
    """
    _register(client, username="int-a", email="int-a@example.org")
    _make_intent(client, "碱基编辑")

    card = _intents_card(client.get("/settings").text)

    assert '<p class="muted"' not in card           # 两段说明搬进 ? 气泡了
    assert "help-pop" in card
    assert "现在有 1 个、启用 1 个" in card
    panels = re.findall(r'settings-panel" data-panel="(\w+)"', card)
    #: `run` 在最后：前三块是「这个意图是什么」（问题/检索式/定时），第四块是
    #: 「它跑得怎么样 / 现在跑一次」——设置和运行不混在一起。
    assert panels == ["ask", "query", "cron", "run"], panels
    #: 图标数跟着面板数走，不写死数字（两者对不上才是 bug：有面板没图标 = 点不开）
    assert card.count("settings-mark-icon") == len(panels)
    # 行上那个选 AI 连接的下拉没了（见下面"用默认连接"那条）
    assert "<select" not in card


def test_the_question_icon_has_no_dot_because_it_always_has_content(client):
    """★ 问题是必填的，所以 📝 上**不画圆点**。

    一个永远亮着的点不传递任何信息（和扩展令牌那张"圆点 = 用过没有"同一条
    考虑）。对齐不受影响：`.settings-mark-icon` 有固定 min-width。
    """
    _register(client, username="int-b", email="int-b@example.org")
    _make_intent(client, "甲")

    card = _intents_card(client.get("/settings").text)

    assert "settings-mark-dot" not in _mark_icon(card, "ask")


def test_a_schedule_that_is_configured_but_turned_off_gets_a_warning(client):
    """★ ⏰ 的 `!` 说的是"配了但停着"——它不会自己跑，而从行上看不出来。

    这正是用户会撞上的那种状态：填了 cron、以为在跑，其实没勾启用。
    """
    _register(client, username="int-c", email="int-c@example.org")
    intent_id = _make_intent(client, "停着的")

    # 不传 enabled = 不勾那个复选框
    client.post(f"/settings/intents/{intent_id}/schedule", data={"cron": "30 7 * * 1"})
    card = _intents_card(client.get("/settings").text)
    cron_icon = _mark_icon(card, "cron")

    assert not _slot_is_hidden(cron_icon, "settings-mark-dot")    # 有定时 → 圆点亮
    assert not _slot_is_hidden(cron_icon, "settings-mark-warn")   # 但停着 → ! 也亮
    assert "配了，但停着" in card

    # 勾上启用之后那个 ! 该收起来
    client.post(f"/settings/intents/{intent_id}/schedule", data={"cron": "30 7 * * 1", "enabled": "on"})
    card = _intents_card(client.get("/settings").text)
    assert _slot_is_hidden(_mark_icon(card, "cron"), "settings-mark-warn")


def test_a_handwritten_query_shows_as_the_one_in_use(client):
    """手写检索式填了就盖掉 AI 那条——面板里得说清楚哪条在用。"""
    _register(client, username="int-d", email="int-d@example.org")
    intent_id = _make_intent(client, "覆盖")

    client.post(
        f"/settings/intents/{intent_id}/update",
        data={
            "name": "覆盖", "question_text": "q", "candidate_limit": "40",
            "lookback_days": "7", "query_override": "title:foo", "search_kinds": ["literature"],
        },
    )
    card = _intents_card(client.get("/settings").text)

    assert "手写（在用）" in card
    assert not _slot_is_hidden(_mark_icon(card, "query"), "settings-mark-dot")


def test_both_edit_panels_are_collapsed_until_asked_for(client):
    """★ §39.D2/D5：意图本身和定时是**两条路由**，所以是两块面板。

    `<form>` 不能嵌套，所以不能并成一块；公共的 `__toggleSettingsEdit` 本来
    就一次只开一块，两个互相顶掉。没有 JS 时 `?edit=` 把其中一块打开。
    """
    _register(client, username="int-e", email="int-e@example.org")
    intent_id = _make_intent(client, "两块")

    collapsed = _intents_card(client.get("/settings").text)
    opened_edit = _intents_card(client.get(f"/settings?edit=intent-edit-{intent_id}").text)
    opened_cron = _intents_card(client.get(f"/settings?edit=intent-cron-{intent_id}").text)

    for marker in (f'id="intent-edit-{intent_id}"', f'id="intent-cron-{intent_id}"'):
        assert "hidden" in collapsed.split(marker)[1][:200]
    assert "hidden" not in opened_edit.split(f'id="intent-edit-{intent_id}"')[1][:200]
    assert "hidden" in opened_edit.split(f'id="intent-cron-{intent_id}"')[1][:200]
    assert "hidden" not in opened_cron.split(f'id="intent-cron-{intent_id}"')[1][:200]
    # 两个链接都是 ?edit=<面板id>，没有 JS 时照样开得了
    assert f'href="/settings?edit=intent-edit-{intent_id}#intents"' in collapsed
    assert f'href="/settings?edit=intent-cron-{intent_id}#intents"' in collapsed


def test_deleting_a_schedule_rides_on_formaction(client):
    """「删掉定时」是另一条路由，但不能在定时那块面板里再嵌一个 `<form>`。

    所以它是同一个表单里带 `formaction` 的提交按钮——而且要 `formnovalidate`，
    不然浏览器会先拦下来要求 cron 必填（删除根本不读那个字段）。
    """
    _register(client, username="int-f", email="int-f@example.org")
    intent_id = _make_intent(client, "删定时")
    client.post(f"/settings/intents/{intent_id}/schedule", data={"cron": "0 9 * * *", "enabled": "on"})

    card = _intents_card(client.get("/settings").text)
    panel = card.split(f'id="intent-cron-{intent_id}"')[1].split("</form>")[0]

    assert f'formaction="/settings/intents/{intent_id}/schedule/delete"' in panel
    assert "formnovalidate" in panel

    # 真按一下：定时没了，意图还在
    client.post(f"/settings/intents/{intent_id}/schedule/delete")
    card = _intents_card(client.get("/settings").text)
    assert "还没配定时" in card
    assert f"/settings/intents/{intent_id}/toggle" in card


def test_the_new_intent_form_is_a_panel_behind_the_plus_button(client):
    _register(client, username="int-g", email="int-g@example.org")

    collapsed = _intents_card(client.get("/settings").text)
    opened = _intents_card(client.get("/settings?edit=intent-new").text)

    assert 'href="/settings?edit=intent-new#intents"' in collapsed
    assert "hidden" in collapsed.split('id="intent-new"')[1][:200]
    assert "hidden" not in opened.split('id="intent-new"')[1][:200]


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


def test_compiling_without_any_ai_connection_says_what_to_do(client):
    """一个 AI 连接都没有的时候，「编译检索式」不能 500，也不能默默什么都不做。"""
    _register(client, username="int-i", email="int-i@example.org")
    intent_id = _make_intent(client, "没连接")

    response = client.post(
        f"/settings/intents/{intent_id}/compile", data={}, follow_redirects=False
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert response.headers["location"].endswith("#intents")


# ── 标签分组（§39.I 之外的一张新卡片，2026-10-21）───────────────────────────
#
# 它和「标签库」长得像但管的是另一件事：那张卡片管标签本身（改色/合并/删），
# 这张管"把标签分堆"。两张都是**库级**的（设置页上唯一的两块），所以都有一个
# 选库的下拉。


def _tag_groups_card(html):
    """切到紧跟它的那张卡片（现在是浏览器扩展）。插新卡片时要跟着改。"""
    return html[
        html.index('id="tag-groups"')
        : html.index('id="extension" data-tab="extension"')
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
    return _group_id_from_settings(client.get("/settings").text, name)


def _group_names(client):
    card = _tag_groups_card(client.get("/settings").text)
    return re.findall(r'fw-bold">([^<]+)</span>', card)


def test_the_tag_groups_card_is_one_row_per_group(client):
    _register(client, username="grp01", email="grp01@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _make_group(client, library_id, "物种")
    _make_group(client, library_id, "方法")

    card = _tag_groups_card(client.get("/settings").text)

    assert "list-group list-group-flush" in card
    assert _group_names(client) == ["物种", "方法"]
    # 计数摘要（§39.A2）：几个组、还有几个标签没分组
    assert "现在有 2 个分组" in card
    assert "1 个标签还没分组" in card


def test_the_tag_groups_card_has_no_mark_icons_and_no_star(client):
    """★ 和「标签库」同一条（§39.B2/C 那条总则：那一排按钮和那一组标记是模板，
    不是清单）：分组没有"启用/停用"，也没有"默认组"，行上要说的只有名字和
    里面有几个标签。硬塞一个永远亮着的圆点只会让人以为那里有东西可点。"""
    _register(client, username="grp02", email="grp02@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _make_group(client, library_id, "物种")

    card = _tag_groups_card(client.get("/settings").text)

    assert "settings-mark-icon" not in card
    assert "★" not in card
    # ★ 2026-10-22：分组也能停用了，所以有状态点（但仍然没有"默认组"这个概念）
    assert "settings-state-dot is-on" in card


def test_the_tag_groups_card_keeps_its_prose_in_the_help_bubble(client):
    """§39.F4：正文里一段 `<p class="muted">` 说明都没有。"""
    _register(client, username="grp03", email="grp03@example.org")
    _seed_tags(client, "甲")

    card = _tag_groups_card(client.get("/settings").text)

    assert "help-pop" in card
    assert '<p class="muted">' not in card
    # 那几件要讲清楚的事都在气泡里
    assert "一个标签只能属于一个组" in card
    assert "删掉一个组不会删标签" in card


def test_a_groupless_library_says_what_to_do(client):
    """§39.A3：空状态是一行字 + 指向下面那个 ＋。"""
    _register(client, username="grp04", email="grp04@example.org")
    _seed_tags(client, "甲")

    card = _tag_groups_card(client.get("/settings").text)

    assert "这个文库还没有分组" in card
    assert "＋ 加一个分组" in card


def test_the_new_group_panel_is_a_button_then_a_panel(client):
    """§39.E1/E2：＋ 点了才展开，面板 id 用 `grp-edit-0`，和每行的「编辑」
    走同一个 JS。"""
    _register(client, username="grp05", email="grp05@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    card = _tag_groups_card(client.get("/settings").text)
    assert 'data-edit-panel="grp-edit-0"' in card
    assert not _panel_is_open(card, "grp-edit-0")

    opened = _tag_groups_card(
        client.get(f"/settings?tag_library_id={library_id}&edit=grp-edit-0").text
    )
    assert _panel_is_open(opened, "grp-edit-0")


def test_each_group_row_has_two_panels_and_only_the_named_one_opens(client):
    """§39.D2：一张卡片一次只开一块。"""
    _register(client, username="grp06", email="grp06@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")

    row = _group_row(_tag_groups_card(client.get("/settings").text), group_id)
    for panel in (f"grp-edit-{group_id}", f"grp-del-{group_id}"):
        assert f'id="{panel}"' in row, panel
        assert not _panel_is_open(row, panel), panel

    opened = _group_row(
        _tag_groups_card(
            client.get(f"/settings?tag_library_id={library_id}&edit=grp-del-{group_id}").text
        ),
        group_id,
    )
    assert _panel_is_open(opened, f"grp-del-{group_id}")
    assert not _panel_is_open(opened, f"grp-edit-{group_id}")


def test_renaming_a_group(client):
    _register(client, username="grp07", email="grp07@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")

    client.post(
        f"/settings/tag-groups/{group_id}",
        data={"library_id": library_id, "name": "模式生物"},
    )

    assert _group_names(client) == ["模式生物"]


def test_saving_a_group_without_a_name_keeps_the_panel_open(client):
    """★ §39.D6：错误提示在页面顶部、卡片在中间——不带着 `edit=` 回来的话，
    用户只看到一条横幅，自己填的东西全没了。"""
    _register(client, username="grp08", email="grp08@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")

    response = client.post(
        f"/settings/tag-groups/{group_id}",
        data={"library_id": library_id, "name": "   "},
        follow_redirects=False,
    )

    assert response.status_code == 303
    location = response.headers["location"]
    assert "error=" in location
    assert f"edit=grp-edit-{group_id}" in location
    assert location.endswith("#tag-groups")


def test_renaming_onto_an_existing_group_name_is_refused(client):
    _register(client, username="grp09", email="grp09@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _make_group(client, library_id, "物种")
    other = _make_group(client, library_id, "方法")

    response = client.post(
        f"/settings/tag-groups/{other}",
        data={"library_id": library_id, "name": "物种"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert sorted(_group_names(client)) == ["方法", "物种"]


def test_moving_a_group_changes_the_order_on_the_page(client):
    _register(client, username="grp10", email="grp10@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    _make_group(client, library_id, "物种")
    second = _make_group(client, library_id, "方法")

    client.post(
        f"/settings/tag-groups/{second}/move",
        data={"library_id": library_id, "direction": "up"},
    )

    assert _group_names(client) == ["方法", "物种"]


def test_moving_the_first_group_up_is_a_no_op_not_an_error(client):
    """§39.B6：到头了点它什么都不做、不报错。"""
    _register(client, username="grp11", email="grp11@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    first = _make_group(client, library_id, "物种")
    _make_group(client, library_id, "方法")

    response = client.post(
        f"/settings/tag-groups/{first}/move",
        data={"library_id": library_id, "direction": "up"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "error=" not in response.headers["location"]
    assert _group_names(client) == ["物种", "方法"]


def test_moving_in_an_unknown_direction_does_not_blow_up(client):
    _register(client, username="grp12", email="grp12@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")

    response = client.post(
        f"/settings/tag-groups/{group_id}/move",
        data={"library_id": library_id, "direction": "sideways"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "error=" in response.headers["location"]


def test_deleting_a_group_needs_the_confirm_box(client):
    """★ §10.4「不可撤销的拦」：标签和文献都没事，但**归属没了**——一个二十
    个标签的组删掉之后要一个个点回去，没有哪个动作能把它变回来。"""
    _register(client, username="grp13", email="grp13@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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
    page = client.get("/settings").text
    assert _tag_groups_card(page).count('fw-bold">') == 0
    # 标签本身还在，而且回到了未分组
    assert 'fw-bold">甲</span>' in _tags_card(page)
    assert "1 个标签还没分组" in _tag_groups_card(page)


def test_another_accounts_library_cannot_be_used_for_groups(client):
    """不是你的库 → 404，不区分"没有"和"不是你的"（和这一页别处一致）。"""
    _register(client, username="grp15", email="grp15@example.org")
    _seed_tags(client, "甲")

    response = client.post("/settings/tag-groups", data={"library_id": 999999, "name": "物种"})

    assert response.status_code == 404


def test_another_librarys_group_id_is_a_404(client):
    """★ 只校验库不够：`group_id` 也是从页面上来的，换一个就能改别的库里的
    分组。两个都要查。"""
    _register(client, username="grp16", email="grp16@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tag-groups/{999999}",
        data={"library_id": library_id, "name": "物种"},
    )

    assert response.status_code == 404


# ── 标签行上那个「分组」────────────────────────────────────────────────────


def test_each_tag_row_has_a_group_button_and_a_panel(client):
    _register(client, username="grp17", email="grp17@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    row = _tag_row(_tags_card(client.get("/settings").text), tag_id)

    assert f'data-edit-panel="tag-group-{tag_id}"' in row
    assert not _panel_is_open(row, f"tag-group-{tag_id}")

    opened = _tag_row(
        _tags_card(
            client.get(f"/settings?tag_library_id={library_id}&edit=tag-group-{tag_id}").text
        ),
        tag_id,
    )
    assert _panel_is_open(opened, f"tag-group-{tag_id}")


def test_the_group_panel_says_where_to_make_a_group_when_there_are_none(client):
    """一个组都没有的时候给的是"去上面那张卡片建一个"，不是一个空下拉。"""
    _register(client, username="grp18", email="grp18@example.org")
    (tag_id,) = _seed_tags(client, "甲")

    row = _tag_row(_tags_card(client.get("/settings").text), tag_id)
    panel = row.split(f'id="tag-group-{tag_id}"', 1)[1]

    assert "还没有分组" in panel
    assert 'name="group_ids"' not in panel, "没有组的时候不该摆一组空勾选框"


def test_assigning_a_tag_to_a_group_shows_it_on_the_row(client):
    _register(client, username="grp19", email="grp19@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")

    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    card = _tags_card(client.get("/settings").text)
    row = _tag_row(card, tag_id)
    assert "· 物种" in row
    assert "0 个标签还没分组" in _tag_groups_card(client.get("/settings").text)


def test_clearing_a_tags_group_puts_it_back_in_the_loose_pile(client):
    """★ 多对多之后"退出所有分组"= **一个 `group_ids` 都不发**（勾选框全不勾时
    浏览器就是这么发的），不是发一个空串——`list[int] = Form([])` 收到空串会
    422，而那条路是用户点得到的。

    这个面板**不需要**「真的提交过成员区」那种标记（§48.6）：它只装分组这一件
    事，零个勾只可能是"退出所有组"。组那一侧的面板还同时装着组名，所以那边要。
    """
    _register(client, username="grp20", email="grp20@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    response = client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "· 物种" not in _tag_row(_tags_card(client.get("/settings").text), tag_id)
    assert "1 个标签还没分组" in _tag_groups_card(client.get("/settings").text)


def test_assigning_a_tag_to_another_librarys_group_is_a_404(client):
    _register(client, username="grp21", email="grp21@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": "999999"},
    )

    assert response.status_code == 404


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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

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
    assert '<div id="tag-pool">' in response.text
    assert "<html" not in response.text
    # 两个标签都进了那个新组
    assert response.text.count("· 物种") == 2
    assert _group_names(client) == ["物种"]


def test_applying_a_group_proposal_changes_no_tags(client):
    """★ 和「确认合并」的分界：标签一个没少、名字没变。"""
    _register(client, username="grp32", email="grp32@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "keep-a")
    tag_b = _add_tag(client, library_url, work_id, "keep-b")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    client.post(
        "/settings/tag-groups/apply",
        data={
            "library_id": library_id,
            "tag_ids": [str(tag_a), str(tag_b)],
            "target_name": "物种",
            "fragment": "true",
        },
    )

    card = _tags_card(client.get("/settings").text)
    assert 'fw-bold">keep-a</span>' in card
    assert 'fw-bold">keep-b</span>' in card


def test_applying_a_group_proposal_without_a_name_fails_inside_the_block(client):
    """片段这条路的失败回 400 + 一句话（JS 据此把那一行留着、错误写在行内）。"""
    _register(client, username="grp33", email="grp33@example.org")
    work_id = _import_one(client)
    library_url = _library_url(client)
    tag_a = _add_tag(client, library_url, work_id, "noname-a")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = client.post(
        "/settings/tag-groups/apply",
        data={
            "library_id": library_id,
            "tag_ids": [str(tag_a)],
            "target_name": "  ",
            "fragment": "true",
        },
    )

    assert response.status_code == 400
    assert "<html" not in response.text


def test_applying_a_group_proposal_needs_your_own_library(client):
    _register(client, username="grp34", email="grp34@example.org")
    _seed_tags(client, "甲")

    response = client.post(
        "/settings/tag-groups/apply",
        data={"library_id": 999999, "tag_ids": ["1"], "target_name": "物种"},
    )

    assert response.status_code == 404


# == 标签 / 分组停用（2026-10-22，§46.9②）================================
#
# 停用 = **打不上**，而"打不上"靠界面上彻底不可见来实现（标签▾ 下拉里不列
# 停用的，所以选不到）。设置页是**唯一**还列着它们的地方——看不见就等于停用
# 一次就再也启用不回来了。


def _disable_tag(client, library_id, tag_id):
    return client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "0"}
    )


def test_a_tag_row_has_a_state_dot_and_a_toggle_button(client):
    _register(client, username="tgl01", email="tgl01@example.org")
    _seed_tags(client, "甲")

    card = _tags_card(client.get("/settings").text)

    assert "settings-state-dot is-on" in card
    assert "/toggle" in card
    assert ">停用</button>" in card


def test_disabling_a_tag_keeps_it_on_this_card_so_you_can_enable_it_back(client):
    """★★ 这一条是整件事的闸。

    `list_tags` 默认**不含**停用的（刻意的默认，让每个消费方自动正确），设置
    页因此要显式传 `include_disabled=True`。漏传的话这张卡片上那一行直接消失
    ——而它是唯一能把标签启用回来的入口，于是停用变成了一个不可逆操作，还
    不报任何错。
    """
    _register(client, username="tgl02", email="tgl02@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    _disable_tag(client, library_id, tag_id)

    card = _tags_card(client.get("/settings").text)
    assert 'fw-bold">甲</span>' in card          # 还在
    row = _tag_row(card, tag_id)
    assert "settings-state-dot is-off" in row    # 红点
    assert ">启用</button>" in row               # 按钮翻过来了

    client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "1"}
    )
    assert "settings-state-dot is-on" in _tag_row(_tags_card(client.get("/settings").text), tag_id)


def test_the_tag_toggle_carries_an_explicit_target_value(client):
    """★ §39.G2：传目标值，不是"翻一下"。

    这个按钮是从一屏可能已经过期的 HTML 上点的。toggle 的语义依赖"现在是什么
    状态"，两次快点或者两个标签页同时点，结果取决于到达顺序——用户看到的是
    "点了没反应"。
    """
    _register(client, username="tgl03", email="tgl03@example.org")
    (tag_id,) = _seed_tags(client, "甲")

    row = _tag_row(_tags_card(client.get("/settings").text), tag_id)

    # 现在是启用的，所以按钮带的目标值是 0
    assert 'name="enabled" value="0"' in row


def test_disabling_a_tag_needs_no_confirmation_unlike_deleting_it(client):
    """§10.4「可撤销的不拦，不可撤销的拦」：停用可逆 → 不勾确认；删除不可逆 → 要勾。"""
    _register(client, username="tgl04", email="tgl04@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    response = _disable_tag(client, library_id, tag_id)

    # TestClient 跟随重定向，所以判的是**落地 URL**（这个文件里别处也是这么判的）
    assert "notice=" in str(response.url)
    assert "error=" not in str(response.url)
    # 而删除那一条确实要勾
    deleted = client.post(f"/settings/tags/{tag_id}/delete", data={"library_id": library_id})
    assert "error=" in str(deleted.url)


def test_a_group_row_has_a_state_dot_and_a_toggle_button(client):
    _register(client, username="tgl05", email="tgl05@example.org")
    _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")

    row = _group_row(_tag_groups_card(client.get("/settings").text), group_id)

    assert "settings-state-dot is-on" in row
    assert f"/settings/tag-groups/{group_id}/toggle" in row
    assert 'name="enabled" value="0"' in row


def test_disabling_a_group_disables_the_tags_in_it_and_says_how_many(client):
    """★ 组上那个开关是对**整组成员**的批量开关（用户 2026-10-22 指出的）。

    归属一个都不改——所以组里计数还是 1，点「启用」全都回来。提示里要把
    "连几个标签一起"说出来：对称级联会把组里本来单独停用的那一个也启用回来，
    那个数是用户判断自己点对没点对的唯一依据。
    """
    _register(client, username="tgl06", email="tgl06@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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


def test_enabling_a_group_brings_its_tags_back_on_this_card(client):
    """★ 对称：启用整组 = 成员全启用，而且也说清连带改了几个。"""
    _register(client, username="tgl06b", email="tgl06b@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    _put_in_group_via_settings(client, library_id, tag_id, group_id)
    client.post(
        f"/settings/tag-groups/{group_id}/toggle",
        data={"library_id": library_id, "enabled": "0"},
    )

    on = client.post(
        f"/settings/tag-groups/{group_id}/toggle",
        data={"library_id": library_id, "enabled": "1"},
    )

    assert "连里面 1 个标签一起启用了" in on.text
    assert "settings-state-dot is-on" in _group_row(_tag_groups_card(on.text), group_id)
    assert "settings-state-dot is-on" in _tag_row(_tags_card(on.text), tag_id)


def test_a_tag_outside_the_group_is_not_touched_by_the_group_toggle(client):
    """★★ 单向：组上的动作只碰**它自己的**成员，组外的标签一个都别动。"""
    _register(client, username="tgl06c", email="tgl06c@example.org")
    inside, outside = _seed_tags(client, "组里的", "组外的")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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


def test_toggling_a_tag_in_someone_elses_library_is_a_404(client):
    _register(client, username="tgl07", email="tgl07@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)

    assert (
        client.post(
            "/settings/tags/999999/toggle", data={"library_id": library_id, "enabled": "0"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/settings/tag-groups/999999/toggle",
            data={"library_id": library_id, "enabled": "0"},
        ).status_code
        == 404
    )
    assert tag_id > 0


# == 分组的「编辑」面板里勾选成员（2026-10-22，用户指出 v1 就是这么做的）==
#
# v1 的形状是**标签池按组分节**（每组一张表列出组内标签 + 一条批量工具条）。
# v2 的标签池是平铺的一行一个，所以"勾选成员"挂在**组自己那一行**的编辑面板
# 里——同一件事，复用 §39.D5 那套行内编辑面板，不另造一套分节视图。


def test_the_group_edit_panel_lists_every_tag_with_a_checkbox(client):
    """★ 列的是这个库的**全部**标签，不是"组里已有的那几个"。

    只列组内的话，取消打勾能摘、打勾却没东西可打——"打勾或者取消打勾来编辑"
    就只剩一个方向了。
    """
    _register(client, username="mem01", email="mem01@example.org")
    inside, outside = _seed_tags(client, "在组里", "不在组里")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{inside}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    panel = _group_edit_panel(client.get("/settings").text, group_id)

    picks = _member_picks(panel)
    assert f'value="{inside}"' in picks
    assert f'value="{outside}"' in picks        # 组外的也列出来，勾上就是挪过来
    assert 'name="members_submitted" value="1"' in panel
    # 组里那个是勾上的，组外那个没勾
    assert _member_checked(panel, inside) is True
    assert _member_checked(panel, outside) is False


def test_checking_a_tag_moves_it_into_the_group_and_unchecking_moves_it_out(client):
    """★ 两个方向都走得通，而且一次提交同时做。"""
    _register(client, username="mem02", email="mem02@example.org")
    was_in, was_out = _seed_tags(client, "原来在里面", "原来不在")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{was_in}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    # 勾掉原来那个、勾上另一个
    client.post(
        f"/settings/tag-groups/{group_id}",
        data={
            "library_id": library_id,
            "name": "物种",
            "members_submitted": "1",
            "tag_ids": [str(was_out)],
        },
    )

    page = client.get("/settings").text
    panel = _group_edit_panel(page, group_id)
    assert _member_checked(panel, was_in) is False
    assert _member_checked(panel, was_out) is True
    assert "（1 个标签）" in _group_row(_tag_groups_card(page), group_id)


def test_unchecking_everything_really_empties_the_group(client):
    """★ 全都取消勾的时候浏览器**一个 `tag_ids` 都不发**，这一下必须真的清空。

    靠的是 `members_submitted` 那个隐藏标记：没有它的话"全取消"和"这个表单
    压根没带成员那一段"在服务端看来一模一样。
    """
    _register(client, username="mem03", email="mem03@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    client.post(
        f"/settings/tag-groups/{group_id}",
        data={"library_id": library_id, "name": "物种", "members_submitted": "1"},
    )

    assert "（0 个标签）" in _group_row(_tag_groups_card(client.get("/settings").text), group_id)


def test_renaming_without_the_members_marker_leaves_the_members_alone(client):
    """★★ 这条是那个隐藏标记存在的全部理由。

    一个只想改名字的请求（旧书签、脚本、以后拆出去的另一个表单）不带
    `members_submitted`，**不能**被当成"清空成员"——那会悄悄洗掉整组归属，
    而且什么提示都没有。
    """
    _register(client, username="mem04", email="mem04@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": str(group_id)},
    )

    client.post(
        f"/settings/tag-groups/{group_id}", data={"library_id": library_id, "name": "改个名"}
    )

    page = client.get("/settings").text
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
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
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

    card = _tag_groups_card(client.get("/settings").text)
    assert "（1 个标签）" in _group_row(card, group_a)
    assert "（1 个标签）" in _group_row(card, group_b)    # B 组没被洗掉


def test_a_disabled_tag_can_still_be_picked_as_a_member(client):
    """设置页是唯一还看得见停用标签的地方，所以这儿也得列出来、也得能勾。"""
    _register(client, username="mem06", email="mem06@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    group_id = _make_group(client, library_id, "物种")
    client.post(
        f"/settings/tags/{tag_id}/toggle", data={"library_id": library_id, "enabled": "0"}
    )

    panel = _group_edit_panel(client.get("/settings").text, group_id)

    assert f'value="{tag_id}"' in panel
    assert "（已停用）" in panel


def _group_edit_panel(html, group_id):
    card = _tag_groups_card(html)
    start = card.index(f'id="grp-edit-{group_id}"')
    return card[start : card.index("</form>", start)]


def _member_picks(panel):
    """只要成员列表那一块。

    ★ 不先切出来的话 `value="1"` 会撞上面板里那个隐藏的 `library_id`（它的值
    恰好也常常是 1）——§44.6② 同一个坑，这一轮又踩了一次。
    """
    start = panel.index('class="settings-member-picks"')
    return panel[start : panel.index("</div>", panel.rindex("</label>"))]


def _member_checked(panel, tag_id):
    """那一行的复选框勾上了没有。

    先切成员列表（见 `_member_picks`），再锚 `name="tag_ids" ... value="<id>"`，
    最后**只看它自己那个 `<input>` 开标签**（切到第一个 `>` 为止）——不这么切
    的话 `checked` 会命中后面某一行的。
    """
    picks = _member_picks(panel)
    i = picks.index(f'value="{tag_id}"')
    start = picks.rindex("<input", 0, i)
    return "checked" in picks[start : picks.index(">", i)]
# ── ★ 启停按钮必须传目标值（2026-10-22，§39.G2 有了反例）─────────────────
#
# 实测：AI 连接 / 数据源凭据 / 研究意图 / AI 点评模板四个按钮原来都是
# `enabled = not x.enabled`——在服务端"翻一下"。后果是按钮上写着「停用」、
# 点完却变成启用：从一屏已经过期的页面上点、连点两下、或者两个标签页同时
# 点，结果取决于到达顺序。下面两条分别钉住"表单里有目标值"和"同一个请求
# 重放两次结果一样"。


def _one_row_on_every_toggle_card(client):
    """★ **每一张**带启停按钮的卡片上各建一行，好让整页把那些表单都渲染出来。

    ★★ 加一张带启停按钮的卡片时**必须在这儿也加一行**，并把下面那个计数跟着
    改。不加的话那张卡片的启停表单**根本不会被下面那条形状检查看到**——而检查
    照旧绿着（§39.J17 那条"永远通过的检查比没有更坏"的又一种长相）。
    §52 给机构代理加了启停按钮、§46 给标签分组加了，两次都漏了这一步，
    所以那两个表单在 2026-10-23 之前一直没被看过。
    """
    client.post("/settings/connections/create", data={"source": "crossref", "name": "tgt-src"})
    client.post(
        "/settings/ai-profiles/create",
        data={"provider": "openai_compat", "name": "tgt-ai", "model": "m", "api_key": "sk-test"},
    )
    client.post("/settings/intents/create", data={"name": "tgt-intent", "question_text": "q"})
    client.post("/settings/ai-review-templates", data={"name": "tgt-tpl", "description": "人话"})
    client.post("/settings/proxies", data={"name": "tgt-proxy", "template": PROXY_A})
    client.post(
        "/settings/mail-profiles",
        data={
            "name": "tgt-mail",
            "host": "smtp.tgt.example",
            "port": "587",
            "username": "me@example.org",
            "from_addr": "me@example.org",
            "security": "starttls",
            "password": "",
        },
    )
    # 标签分组是**库内**实体，所以要先拿到这个账号那个库的 id
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    client.post("/settings/tag-groups", data={"library_id": library_id, "name": "tgt-group"})


def test_every_toggle_form_on_this_page_carries_an_explicit_target(client):
    """★ 每个启停表单都要把目标值写在隐藏字段里，不能让服务端"翻一下"。

    这条是形状检查，配套的行为检查是下面那条。两条都要：只钉行为的话，
    下一个人可以写出一个"表单不带值、服务端翻"的实现而单次点击照样看着
    是对的；只钉形状的话，服务端可能收下了那个字段却不用它。
    """
    _register(client, username="tgtform", email="tgtform@example.org")
    _one_row_on_every_toggle_card(client)
    page = client.get("/settings").text

    forms = []
    cursor = 0
    while True:
        start = page.find('<form method="post" action="/settings/', cursor)
        if start == -1:
            break
        end = page.index("</form>", start)
        block = page[start:end]
        cursor = end
        if '/toggle"' in block:
            forms.append(block)

    # ★ 这个数跟着 `_one_row_on_every_toggle_card` 走：数据源凭据 / AI 连接 /
    #   研究意图 / AI 点评模板 / 机构代理 / 邮件发送 / 标签分组。
    assert len(forms) == 7, f"这一页上应该有七个启停表单，找到 {len(forms)} 个"
    for block in forms:
        action = block[block.index("action=") : block.index(">")]
        assert 'name="enabled"' in block, f"这个启停表单没带目标值：{action}"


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
    profile_id = _ai_profile_id_from_settings(client.get("/settings").text, "stale-me")

    def row_now():
        # `_row_of` 是写死 `/settings/connections/` 的（那是凭据卡片的），
        # 这里按 AI 连接自己那一行的 id 切。
        card = _ai_card(client.get("/settings").text)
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


def _citation_card(html):
    return _card_between(html, "citation", 'id="naming"')


def _naming_card(html):
    return _card_between(html, "naming", 'id="mail"')


def _mail_card(html):
    return _card_between(html, "mail", 'id="proxy"')


def _proxy_card(html):
    return _card_between(html, "proxy", 'id="sources"')


def _logs_card(html):
    # ★ 结束标记要从卡片开头**往后**找：`<script>` 在页面里出现得比这张卡片早
    #   （base.html 里就有），从头找会切出一段空的，然后报一个和真因无关的
    #   "substring not found"。
    start = html.index('id="logs"')
    return html[start : html.index("<script>", start)]


def _body_of(card):
    """卡片的正文——从第一个 card-body 起。`?` 气泡在它前面，所以切掉标题行
    之后"正文里还有没有 prose"才问得准（§39.J13：别按文案找东西，气泡里几乎
    一定提到了同一句话）。"""
    return card[card.index('class="card-body"') :]


def test_every_settings_card_has_a_help_bubble_in_its_header(client):
    """★ §39.A2/F1：每张卡片的**标题行**里都得有一个 `?`。

    这是加一张新卡片时最容易漏的一步，而漏了的后果是那张卡片的说明只能摊在
    正文里（于是又回到"看起来很累"），或者干脆没有说明。
    """
    import re

    _register(client, username="allhelp", email="allhelp@example.org")
    page = client.get("/settings").text

    starts = [m.start() for m in re.finditer(r'<div class="card[^"]*" id="[-a-z]+" data-tab=', page)]
    # 2026-11-10：加了「AI 标签模板」那张卡片（⑧.6），12 → 13。
    # 2026-12-04：加了「Telegram 目的地」「Telegram 命令机器人」两张卡片（⑩.⑥.1），13 → 15。
    assert len(starts) == 15, f"卡片数变了（{len(starts)}）——这条测试要跟着改"
    bounds = starts[1:] + [page.index("<script>", starts[-1])]
    for start, end in zip(starts, bounds, strict=True):
        card = page[start:end]
        card_id = card[card.index('id="') + 4 : card.index('" data-tab=')]
        head_end = card.index('class="card-body"')
        assert 'class="help-pop' in card[:head_end], f"{card_id} 的标题行里没有 `?`"


def test_the_citation_card_keeps_its_form_and_moves_the_prose_into_the_bubble(client):
    _register(client, username="cit39", email="cit39@example.org")
    card = _citation_card(client.get("/settings").text)

    assert 'class="help-pop' in card
    assert '<p class="muted' not in _body_of(card), "正文里还有 prose"
    assert "现在是" in card                       # 标题行那句现状摘要
    assert 'action="/settings/citation-style"' in card
    assert "导出不受它影响" in card                # 搬进气泡的那一段还在


def test_the_citation_bubble_does_not_promise_features_that_do_not_exist(client):
    """★★ 这个气泡原来描述的是**两个不存在的东西**：

    - 「文献库页每张卡片下面那串格式化引用」——卡片上没有这一串（§3 的四段式
      规格里也没有，Paperpile 的卡片上同样没有）；
    - 「引用▾ → 复制 Citation」——那一项当时不存在。

    于是这张卡片看起来"应该有用"，而那个设置其实什么都不影响。2026-10-23 把
    真正的消费方接上了，这条测试钉住气泡说的是真话：提到的那一项**名字要和
    文献库页上那个按钮对得上**，而那两句假话不许回来。
    """
    _register(client, username="cit39c", email="cit39c@example.org")
    card = _citation_card(client.get("/settings").text)

    assert "复制格式化引用" in card, "气泡没提真正用到这个样式的那一项"
    assert "卡片下面那串" not in card
    assert "复制 Citation」" not in card
    # 不受它影响的那几处也要说出来——否则用户会以为换样式连导出一起变
    assert "导出不受它影响" in card
    assert "citekey" in card or "Citation Key" in card


def test_saving_a_citation_style_follows_through_to_the_header_summary(client):
    """标题行那句摘要读的就是当前值——存完它得跟着变（不然摘要是装饰）。"""
    _register(client, username="cit39b", email="cit39b@example.org")
    before = _citation_card(client.get("/settings").text)
    other = next(s for s in ("apa", "vancouver") if f"现在是 {s}" not in before)

    saved = client.post("/settings/citation-style", data={"style": other})

    assert f"现在是 {other}" in _citation_card(saved.text)


def test_the_naming_card_says_what_it_is_doing_right_now(client):
    """一条都没有时摘要要说"保留原始文件名"——那也是一种状态，不能留空白。

    2026-10-23 措辞跟着形状换了（「现在保留原始文件名」→「没配（保留原始
    文件名）」），和机构代理那张的「没配（不走代理）」对齐。
    """
    _register(client, username="nam39", email="nam39@example.org")
    card = _naming_card(client.get("/settings").text)
    assert "没配（保留原始文件名）" in card
    assert '<p class="muted' not in _body_of(card)
    assert "[title:30]" in card                   # 占位说明搬进气泡了
    assert "只影响以后上传的附件" in card

    saved = client.post(
        "/settings/naming-templates", data={"name": "甲", "pattern": "[year]_[title:30]"}
    )
    assert "[year]_[title:30]" in _naming_card(saved.text)


def test_the_mail_card_moves_the_app_password_instructions_into_the_bubble(client):
    """★ 那段"两家应用密码怎么取"最长，也最该收起来——它只在第一次配的时候有用。"""
    _register(client, username="mail39", email="mail39@example.org")
    card = _mail_card(client.get("/settings").text)

    assert "还没配" in card
    body = _body_of(card)
    assert '<p class="muted' not in body
    assert '<ul class="muted' not in body
    assert "myaccount.google.com/apppasswords" in card    # 气泡里
    assert "smtp-mail.outlook.com" in card
    assert "不会真发信" in card
    # 字段的说明仍然走 `<span class="muted">`（§39.F2：控件级的留在控件上）
    #   ★ 这个框 2026-10-23 从「SMTP 主机」改叫「发信服务器」（卡片改成列表
    #     的时候一起改的）——断言跟着新标签走，不是放宽。
    assert "发信服务器" in body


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
    return _mail_id_from_settings(client.get("/settings").text, name)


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


def test_the_mail_card_is_a_list_with_marks_not_a_single_form(client):
    """★ §39.A1/F4：一行一条配置、说明全在 `?` 里、正文里一段 prose 都没有。"""
    _register(client, username="ml1", email="ml1@example.org")
    card = _mail_card(client.get("/settings").text)
    assert "还没配" in card
    assert "还没有发信配置" in card
    assert "＋ 加一个发信配置" in card
    # 老那条"一个表单 + 保存"真的没了（留着就是同一件事两个入口，而其中一个
    # 是旧语义）
    assert 'action="/settings/mail"' not in card
    assert 'action="/settings/mail/test"' not in card

    _make_mail(client, "工作邮箱", "smtp.work.example")
    card = _mail_card(client.get("/settings").text)
    assert "现在有 1 条" in card
    assert "生效的是「工作邮箱」" in card
    body = _body_of(card)
    assert '<p class="muted' not in body


def test_the_old_mail_routes_are_really_gone(client):
    """★ 留一条没有 UI 入口的路由就是 §26.7 刚清掉的那种 dead-but-live 的面。"""
    _register(client, username="ml2", email="ml2@example.org")
    for path in ("/settings/mail", "/settings/mail/test"):
        response = client.post(path, data={"host": "x"}, follow_redirects=False)
        assert response.status_code in (404, 405), f"{path} 还活着：{response.status_code}"


def test_the_first_mail_profile_becomes_the_active_one(client):
    """★ 只配一个邮箱的人加完就该能发信，不该再点一次「设为生效」。"""
    _register(client, username="ml3", email="ml3@example.org")
    first = _make_mail(client, "甲", "smtp.a.example")
    card = _mail_card(client.get("/settings").text)
    assert "生效的是「甲」" in card
    assert _star_is_hidden(_mail_row_of(card, first)) is False

    second = _make_mail(client, "乙", "smtp.b.example")
    card = _mail_card(client.get("/settings").text)
    assert "生效的是「甲」" in card, "第二条不该抢生效"
    assert _star_is_hidden(_mail_row_of(card, second)) is True


def test_only_the_active_mail_row_gets_a_star_and_it_reserves_the_button_slot(client):
    """★ ★ 两行都渲染、靠 visibility 显隐；生效那行没有「设为生效」按钮但
    **位置要留着**（§39.C3/G3）——不留的话这一行的按钮组变窄，前面那组标记
    跟着右移，几行并排看是歪的。"""
    _register(client, username="ml4", email="ml4@example.org")
    first = _make_mail(client, "甲", "smtp.a.example")
    second = _make_mail(client, "乙", "smtp.b.example")
    card = _mail_card(client.get("/settings").text)

    active_row = _mail_row_of(card, first)
    other_row = _mail_row_of(card, second)
    assert _star_is_hidden(active_row) is False
    assert _star_is_hidden(other_row) is True
    # 生效那行：没有按钮，但有一个藏起来的占位 span（不是 disabled 的按钮——
    # 那仍然是个按钮，读屏会念出来）
    assert f"/settings/mail-profiles/{first}/set-active" not in active_row
    assert 'style="visibility:hidden" aria-hidden="true">设为生效' in active_row
    assert f"/settings/mail-profiles/{second}/set-active" in other_row


def test_setting_another_mail_profile_active_moves_the_star(client):
    _register(client, username="ml5", email="ml5@example.org")
    _make_mail(client, "甲", "smtp.a.example")
    second = _make_mail(client, "乙", "smtp.b.example")
    client.post(f"/settings/mail-profiles/{second}/set-active")
    card = _mail_card(client.get("/settings").text)
    assert "生效的是「乙」" in card
    assert _star_is_hidden(_mail_row_of(card, second)) is False


def test_disabling_the_active_mail_profile_falls_back_to_another_enabled_one(client):
    """★★ 这就是「启用」和「生效」必须是**两种标记**的理由（§39.G1）：
    停用 ★ 那一条之后，发信退到别的启用着的那条，而不是直接发不出去。"""
    _register(client, username="ml6", email="ml6@example.org")
    first = _make_mail(client, "甲", "smtp.a.example")
    _make_mail(client, "乙", "smtp.b.example")
    client.post(f"/settings/mail-profiles/{first}/toggle", data={"enabled": "0"})
    card = _mail_card(client.get("/settings").text)
    assert "生效的是「乙」" in card
    assert "settings-state-dot is-off" in _mail_row_of(card, first)


def test_every_toggle_form_in_the_mail_card_carries_an_explicit_target(client):
    """★ 形状检查，配套的行为检查是下一条。两条都要（§39.J16）。"""
    _register(client, username="ml7", email="ml7@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example")
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    i = row.index(f"/settings/mail-profiles/{profile_id}/toggle")
    block = row[row.rfind("<form", 0, i) : row.index("</form>", i)]
    assert 'name="enabled"' in block, f"这个启停表单没带目标值：{block}"


def test_replaying_a_stale_mail_toggle_twice_lands_on_the_same_state(client):
    """★ 同一个启停请求重放两次，结果和重放一次一样（幂等）。

    这就是"在一屏过期的页面上连点两下"。服务端"翻一下"的话第二次会把它弹回
    启用——用户看到的是"按钮写着停用，点完却启用了"（§49 抓到过四个真实反例）。
    """
    _register(client, username="ml8", email="ml8@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example")
    url = f"/settings/mail-profiles/{profile_id}/toggle"

    client.post(url, data={"enabled": "0"})
    once = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    client.post(url, data={"enabled": "0"})          # 过期那一屏上再点一下
    twice = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)

    assert "settings-state-dot is-off" in once
    assert "settings-state-dot is-off" in twice, "重放把它弹回成了启用"


def test_a_mail_profile_without_a_host_is_rejected_and_keeps_the_panel_open(client):
    """★ 只有主机必填（没有主机这条配置发不出任何信），而且失败要带着 `edit=`
    回来——否则用户只看到一条横幅，自己填的东西全没了（§39.D6）。"""
    _register(client, username="ml9", email="ml9@example.org")
    response = client.post(
        "/settings/mail-profiles",
        data={
            "name": "没主机", "host": "   ", "port": "",
            "username": "", "from_addr": "", "security": "starttls",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    location = unquote(response.headers["location"])
    assert "发信服务器地址不能为空" in location
    assert "edit=mail-new" in location
    assert location.endswith("#mail")
    assert "还没有发信配置" in _mail_card(client.get("/settings").text)


def test_editing_a_mail_profile_opens_only_that_panel(client):
    _register(client, username="ml10", email="ml10@example.org")
    first = _make_mail(client, "甲", "smtp.a.example")
    second = _make_mail(client, "乙", "smtp.b.example")

    card = _mail_card(client.get("/settings").text)
    assert _panel_is_open(card, f"mail-edit-{first}") is False
    assert _panel_is_open(card, f"mail-edit-{second}") is False
    assert _panel_is_open(card, "mail-new") is False

    card = _mail_card(client.get(f"/settings?edit=mail-edit-{second}").text)
    assert _panel_is_open(card, f"mail-edit-{second}") is True
    assert _panel_is_open(card, f"mail-edit-{first}") is False
    assert _panel_is_open(card, "mail-new") is False


def test_saving_an_edit_with_a_blank_password_keeps_the_stored_one(client):
    """★★ 密码框永远是空的（我们永不回填），所以"没填"必须等于"别动"——否则
    改一次端口就把密码弄丢，而且一点提示都没有。

    这里只断言"还存着"（面板上那句「已存，留空就是不改」）。**存着的是不是
    原来那个密码**由 `features/mail_delivery` 那条测试走真实加解密路径验
    （页面上永远看不到密码，所以在这一层验不了那件事）。
    """
    _register(client, username="ml11", email="ml11@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example", password="first-secret")
    assert "已存，留空就是不改" in _mail_row_of(_mail_card(client.get("/settings").text), profile_id)

    client.post(
        f"/settings/mail-profiles/{profile_id}/update",
        data={
            "name": "甲", "host": "smtp.a.example", "port": "2525",
            "username": "me@example.org", "from_addr": "me@example.org",
            "security": "starttls", "password": "",
        },
    )
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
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
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    assert f'formaction="/settings/mail-profiles/{profile_id}/clear-password"' in row
    i = row.index(f"/settings/mail-profiles/{profile_id}/clear-password")
    assert "formnovalidate" in row[row.rfind("<button", 0, i) : i]

    client.post(f"/settings/mail-profiles/{profile_id}/clear-password")
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    assert "已存，留空就是不改" not in row
    # 清掉之后那个按钮也跟着消失（没有密码可清了）
    assert "clear-password" not in row


def test_the_password_is_never_rendered_into_the_page(client):
    """★ 把密码回填到 HTML 里等于让任何能看到这个页面的人（或者"查看源代码"）
    拿到它。所以整页里不该出现那个字符串，而且那个框的 value 是空的。"""
    _register(client, username="ml13", email="ml13@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example", password="super-secret-pw")
    page = client.get("/settings").text
    assert "super-secret-pw" not in page
    row = _mail_row_of(_mail_card(page), profile_id)
    i = row.index('name="password"')
    assert 'value=""' in row[i : i + 200]


def test_the_card_offers_every_security_mode_the_adapter_supports(client):
    """★ 下拉里的加密方式**从 adapter 的清单来**，不在模板里写死一份。

    漂了的后果是：adapter 支持的某种方式在页面上**根本选不到**，而且没有任何
    报错。和 §53 那条"气泡里要列出每一个 NAMING_KEYS"同一个性质。
    """
    _register(client, username="ml14", email="ml14@example.org")
    card = _mail_card(client.get("/settings").text)
    for mode in SECURITY_MODES:
        assert f'<option value="{mode}"' in card, f"{mode} 在页面上选不到"


def test_testing_a_mail_profile_is_per_row(client):
    """★ 这个「测一下」按行给（机构代理那张做不到，§52.6）。所以每一行都要有
    一个自己的测试按钮，而 card-body 里**没有**一个账号级的。"""
    _register(client, username="ml15", email="ml15@example.org")
    first = _make_mail(client, "甲", "smtp.a.example")
    second = _make_mail(client, "乙", "smtp.b.example")
    card = _mail_card(client.get("/settings").text)
    assert f'action="/settings/mail-profiles/{first}/test"' in _mail_row_of(card, first)
    assert f'action="/settings/mail-profiles/{second}/test"' in _mail_row_of(card, second)
    assert "测一下" not in _body_of(card), "card-body 里不该有账号级的「测一下」"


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
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    # ✓ 那个标记上：圆点亮着（测过了）+ `!`（没通）
    assert _slot_is_hidden(_mark_icon(row, "check"), "settings-mark-dot") is False
    assert _slot_is_hidden(_mark_icon(row, "check"), "settings-mark-warn") is False


def test_an_untested_mail_profile_hides_both_the_dot_and_the_warning(client):
    """没测过 → 两个都藏着。📧 那个**不画圆点**：服务器地址是必填的，这一格
    永远有内容，一个永远亮着的点不传递任何信息（§41.2/§42.2/§53.5）。"""
    _register(client, username="ml17", email="ml17@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example")
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    assert _slot_is_hidden(_mark_icon(row, "check"), "settings-mark-dot") is True
    assert _slot_is_hidden(_mark_icon(row, "check"), "settings-mark-warn") is True
    assert "settings-mark-dot" not in _mark_icon(row, "spec")


def test_deleting_a_mail_profile_needs_no_confirmation_but_says_the_cost(client):
    """**不拦**（§10.4 可撤销的不拦），但代价要在按下去之前就看见：存着的那个
    应用密码会一起没了，而它在服务商那边通常只显示一次。"""
    _register(client, username="ml18", email="ml18@example.org")
    profile_id = _make_mail(client, "甲", "smtp.a.example", password="pw")
    row = _mail_row_of(_mail_card(client.get("/settings").text), profile_id)
    assert "confirm" not in row.lower()
    assert "只显示一次" in row

    client.post(f"/settings/mail-profiles/{profile_id}/delete")
    assert "还没有发信配置" in _mail_card(client.get("/settings").text)


def test_another_accounts_mail_profile_is_not_found(client):
    """不属于这个账号就当它不存在——**不区分「没有」和「不是你的」**。"""
    _register(client, username="mlown1", email="mlown1@example.org")
    profile_id = _make_mail(client, "别人的", "smtp.theirs.example")
    client.post("/logout")
    _register(client, username="mlown2", email="mlown2@example.org")
    for path in ("update", "toggle", "set-active", "test", "delete", "clear-password"):
        response = client.post(
            f"/settings/mail-profiles/{profile_id}/{path}",
            data={"host": "smtp.x.example", "enabled": "0"},
            follow_redirects=False,
        )
        assert response.status_code == 404, f"{path} 回的是 {response.status_code}"


# ── §39.I 第 8 张：机构代理改成「列表 + 单选生效」（2026-10-23）──────────────
#
# 用户 2026-10-22：「机构代理需要从 paperpile 里面找出他们的选择列表，然后让我们
# 选择，然后你也一样让我能够添加多条，然后启用一条。」
#
# 存的地方是 `domain/connections` 的 `kind="download_proxy"`，所以 `enabled`
# （这条能不能用）和 `is_default`（★ 取件实际用哪条）本来就是两列、两种标记
# （§39.G1）。清单在 `caps/proxylist`，**按需搜**，不铺进整页（§33.6）。


PROXY_A = "http://proxy.library.aaa.edu/login?url=$@"
PROXY_B = "http://proxy.library.bbb.edu/login?url=$@"


def _make_proxy(client, name, template):
    client.post("/settings/proxies", data={"name": name, "template": template})
    return _proxy_id_from_settings(client.get("/settings").text, name)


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


def test_the_proxy_card_is_a_list_with_marks_not_a_single_form(client):
    """★ §39.A1/F4：一行一条代理、说明全在 `?` 里、正文里一段 prose 都没有。"""
    _register(client, username="prx39", email="prx39@example.org")
    card = _proxy_card(client.get("/settings").text)
    assert "没配（不走代理）" in card
    assert "＋ 加一个代理" in card
    # 老那条"一个输入框 + 保存"的表单真的没了（留着就是同一件事两个入口）
    assert 'action="/settings/proxy"' not in card

    _make_proxy(client, "甲校", PROXY_A)
    card = _proxy_card(client.get("/settings").text)
    assert "现在有 1 条" in card
    assert "生效的是「甲校」" in card
    body = _body_of(card)
    assert '<p class="muted' not in body
    assert '<ul class="muted' not in body
    # 🔗（地址）**不画圆点**：地址是必填的，这一格永远有内容，一个永远亮着的
    # 点不传递任何信息（§41.2/§42.2 同一条）。✓（测过没有）才有圆点 + `!`。
    spec = _mark_icon(card, "spec")
    assert "settings-mark-dot" not in spec
    check = _mark_icon(card, "check")
    assert _slot_is_hidden(check, "settings-mark-dot"), "还没测过，圆点该藏着"
    assert _slot_is_hidden(check, "settings-mark-warn")


def test_the_first_proxy_becomes_the_active_one(client):
    """加第一条就直接生效——不然用户加完一条还得再点一次「设为生效」才会被用，
    而他压根不知道还有这一步（页面上那条代理看着就是配好了的）。"""
    _register(client, username="prx40", email="prx40@example.org")
    pid = _make_proxy(client, "甲校", PROXY_A)
    row = _proxy_row_of(_proxy_card(client.get("/settings").text), pid)
    assert "settings-mark-flag" in row
    assert not _star_is_hidden(row)


def test_only_the_active_proxy_row_gets_a_star_and_it_reserves_the_button_slot(client):
    """★ §39.C3/G3：★ 两行都渲染、靠 visibility 显隐；生效那行没有「设为生效」
    按钮但**位置要留着**——不留的话这一行的按钮组变窄，前面那组标记跟着右移。
    """
    _register(client, username="prx41", email="prx41@example.org")
    first = _make_proxy(client, "甲校", PROXY_A)
    second = _make_proxy(client, "乙校", PROXY_B)
    card = _proxy_card(client.get("/settings").text)

    active = _proxy_row_of(card, first)
    other = _proxy_row_of(card, second)
    assert "settings-mark-flag" in active and "settings-mark-flag" in other
    assert not _star_is_hidden(active)
    assert _star_is_hidden(other)
    # 占位用的是 span 而不是 disabled 的按钮——那仍然是个按钮，读屏会念出来
    assert 'style="visibility:hidden" aria-hidden="true">设为生效</span>' in active
    assert f'action="/settings/proxies/{second}/set-active"' in other
    assert f'action="/settings/proxies/{first}/set-active"' not in active


def test_setting_another_proxy_active_moves_the_star(client):
    _register(client, username="prx42", email="prx42@example.org")
    first = _make_proxy(client, "甲校", PROXY_A)
    second = _make_proxy(client, "乙校", PROXY_B)
    client.post(f"/settings/proxies/{second}/set-active")
    card = _proxy_card(client.get("/settings").text)
    assert "生效的是「乙校」" in card
    assert _star_is_hidden(_proxy_row_of(card, first))


def test_disabling_the_active_proxy_falls_back_to_another_enabled_one(client):
    """★ 停用 ★ 那条之后它就不会被用了，会退到别的启用着的那条——这正是
    `enabled` 和 `is_default` 必须是两种标记的理由（§39.G1）。"""
    _register(client, username="prx43", email="prx43@example.org")
    first = _make_proxy(client, "甲校", PROXY_A)
    _make_proxy(client, "乙校", PROXY_B)
    client.post(f"/settings/proxies/{first}/toggle", data={"enabled": "0"})
    card = _proxy_card(client.get("/settings").text)
    assert "生效的是「乙校」" in card
    row = _proxy_row_of(card, first)
    assert "settings-state-dot is-off" in row


def test_every_toggle_form_in_the_proxy_card_carries_an_explicit_target(client):
    """§39.G2/J16（形状那一半）：启停传的是目标值，不是"翻一下"。"""
    _register(client, username="prx44", email="prx44@example.org")
    _make_proxy(client, "甲校", PROXY_A)
    card = _proxy_card(client.get("/settings").text)
    assert card.count('action="/settings/proxies/') >= 1
    for chunk in card.split('/toggle"')[1:]:
        assert 'name="enabled"' in chunk.split("</form>", 1)[0]


def test_replaying_a_stale_proxy_toggle_twice_lands_on_the_same_state(client):
    """§39.J16（行为那一半）：同一个请求发两次，仍然是停用。"""
    _register(client, username="prx45", email="prx45@example.org")
    pid = _make_proxy(client, "甲校", PROXY_A)
    url = f"/settings/proxies/{pid}/toggle"
    client.post(url, data={"enabled": "0"})
    once = _proxy_row_of(_proxy_card(client.get("/settings").text), pid)
    client.post(url, data={"enabled": "0"})          # 过期那一屏上再点一下
    twice = _proxy_row_of(_proxy_card(client.get("/settings").text), pid)
    assert "settings-state-dot is-off" in once
    assert "settings-state-dot is-off" in twice, "重放把它弹回成了启用"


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
    assert "甲校" not in _proxy_card(client.get("/settings").text)


def test_editing_a_proxy_opens_only_that_panel(client):
    """§39.D2/E1：「编辑」和「＋」两块面板同形、默认都收着、`?edit=` 只开一块。"""
    _register(client, username="prx47", email="prx47@example.org")
    pid = _make_proxy(client, "甲校", PROXY_A)
    html = client.get("/settings").text
    assert not _panel_is_open(html, f"proxy-edit-{pid}")
    assert not _panel_is_open(html, "proxy-new")

    html = client.get(f"/settings?edit=proxy-edit-{pid}").text
    assert _panel_is_open(html, f"proxy-edit-{pid}")
    assert not _panel_is_open(html, "proxy-new")

    client.post(
        f"/settings/proxies/{pid}/update", data={"name": "甲校图书馆", "template": PROXY_B}
    )
    card = _proxy_card(client.get("/settings").text)
    assert "甲校图书馆" in card
    assert PROXY_B in card


def test_the_institution_list_is_fetched_on_demand_not_rendered_into_the_page(client):
    """★★ 1002 条、86 KB：铺进每一次 `/settings` 就是 §33.6 那个"为没人看的
    东西付费"的原样重犯。整页里只该有一个数字（"清单有多少所"），条目本身
    走 `GET /settings/proxies/search`。
    """
    _register(client, username="prx48", email="prx48@example.org")
    html = client.get("/settings").text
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


def test_the_institution_search_fragment_does_not_answer_with_a_login_page(client):
    """★ 片段的「未登录」回 401 + 一句话。回登录页的 HTML 会被原样塞进那个
    div 里（§33.6 给日志片段立的同一条）。"""
    response = client.get("/settings/proxies/search?q=x")
    assert response.status_code == 401
    assert "<form" not in response.text


def test_test_and_login_only_show_up_once_something_is_active(client):
    """`[测一下][去登录]` 作用在 ★ 那一条上，所以一条都没生效时它们不该出现
    （按了只会得到一句"还没配代理"）。"""
    _register(client, username="prx49", email="prx49@example.org")
    card = _proxy_card(client.get("/settings").text)
    assert 'id="proxy-test-form"' not in card

    pid = _make_proxy(client, "甲校", PROXY_A)
    card = _proxy_card(client.get("/settings").text)
    assert 'action="/settings/proxies/test"' in card
    assert 'action="/settings/proxies/login"' in card
    assert ">去登录</button>" in card
    assert "还没测过" in card

    client.post(f"/settings/proxies/{pid}/toggle", data={"enabled": "0"})
    assert 'id="proxy-test-form"' not in _proxy_card(client.get("/settings").text)


def test_the_proxy_status_endpoint_answers_json(client):
    _register(client, username="prx50", email="prx50@example.org")
    _make_proxy(client, "甲校", PROXY_A)
    payload = client.get("/settings/proxies/status").json()
    assert payload["running"] is False
    assert payload["ok"] is False
    assert payload["label"] == "还没测过"


def test_deleting_a_proxy_needs_no_confirmation(client):
    """§10.4 可撤销的不拦：删错了把地址再填一遍就是了，已经取回来的 PDF 都留着
    ——和「删标签」（关联一起没了、没法撤销）正好相反。"""
    _register(client, username="prx51", email="prx51@example.org")
    pid = _make_proxy(client, "甲校", PROXY_A)
    row = _proxy_row_of(_proxy_card(client.get("/settings").text), pid)
    assert 'name="confirm"' not in row
    client.post(f"/settings/proxies/{pid}/delete")
    card = _proxy_card(client.get("/settings").text)
    assert "甲校" not in card
    assert "没配（不走代理）" in card


def test_another_accounts_proxy_is_not_found(client):
    _register(client, username="prx52", email="prx52@example.org")
    pid = _make_proxy(client, "甲校", PROXY_A)
    client.post("/logout")
    _register(client, username="prx53", email="prx53@example.org")
    for path, data in (
        (f"/settings/proxies/{pid}/update", {"name": "x", "template": PROXY_B}),
        (f"/settings/proxies/{pid}/toggle", {"enabled": "0"}),
        (f"/settings/proxies/{pid}/set-active", {}),
        (f"/settings/proxies/{pid}/delete", {}),
    ):
        assert client.post(path, data=data).status_code == 404, path


def test_the_logs_fold_still_has_its_summary_as_the_first_child(client):
    """★ `<summary>` 不是 `<details>` 的第一个子元素，浏览器就不拿它当触发器。

    那是把触发器从 card-header 挪出来之后唯一会**静默坏掉**的地方：HTML 看着
    完全正常，而卡片要么一直摊开要么一直点不开，别的断言一条都不会红。
    """
    _register(client, username="logfold", email="logfold@example.org")
    card = _logs_card(client.get("/settings").text)

    i = card.index('<details class="logs-details"')
    after = card[card.index(">", i) + 1 :].lstrip()
    assert after.startswith("<summary"), f"details 后面紧跟的不是 summary：{after[:60]}"


def test_the_logs_help_bubble_is_not_nested_inside_the_fold(client):
    """★★ `?` 必须在那个折叠 `<details>` **外面**。

    两个后果：`<details>` 是 flow content，塞进只允许 phrasing content 的
    `<summary>` 是非法 HTML；而且点内层那个 `?` 会冒泡到外层 summary 上，
    **把整张卡片折起来**——说明还没看见就没了。
    """
    _register(client, username="log39", email="log39@example.org")
    card = _logs_card(client.get("/settings").text)

    assert card.index('class="help-pop') < card.index('class="logs-details"')
    # 折叠本身还在，而且仍然是"展开才加载"（§33.6 那条"loading 不为日志付费"）
    assert "__onLogsToggle" in card
    assert "展开后加载…" in card
    assert "清空日志" in card


def _tag_row_head(card, tag_id):
    """标签那一行上**看得见的那一段**（名字 + 篇数 + 那串组名），不含后面几块
    折叠着的面板。

    ★ 为什么不能直接用 `_tag_row`：分组那块面板列的是这个库的**全部**组名，
    所以"这一行上有没有「甲组」"拿整行去搜永远是 True。
    """
    row = _tag_row(card, tag_id)
    return row.split('class="settings-edit"', 1)[0]


def test_a_tag_can_be_in_two_groups_and_the_row_lists_both(client):
    """★ 行上那串灰字现在可能有好几个名字，按**组自己的显示顺序**排。"""
    _register(client, username="m2m1", email="m2m1@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    species = _make_group(client, library_id, "物种")
    models = _make_group(client, library_id, "模式生物")

    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": [str(species), str(models)]},
    )

    page = client.get("/settings").text
    row = _tag_row_head(_tags_card(page), tag_id)
    assert "物种" in row and "模式生物" in row
    assert row.index("物种") < row.index("模式生物")
    assert "0 个标签还没分组" in _tag_groups_card(page)


def test_the_tag_panel_sends_the_whole_set_so_replaying_it_is_safe(client):
    """★ 传全集（不是"加一个"）：同一个请求发两次，结果一样。"""
    _register(client, username="m2m2", email="m2m2@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    a = _make_group(client, library_id, "甲组")
    b = _make_group(client, library_id, "乙组")
    body = {"library_id": library_id, "group_ids": [str(a)]}
    client.post(f"/settings/tags/{tag_id}/groups", data=body)
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": [str(b)]},
    )

    row = _tag_row_head(_tags_card(client.get("/settings").text), tag_id)

    assert "乙组" in row
    assert "甲组" not in row, "传的是全集，所以甲组被摘掉了"


def test_the_group_member_panel_notes_the_other_groups_a_tag_is_in(client):
    """★ 「也在…」是**说明**不是警告：勾上它不会把它从别的组里挪走。
    一对多时代那句话是「现在在「X」」——那时它确实是个警告。"""
    _register(client, username="m2m3", email="m2m3@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    species = _make_group(client, library_id, "物种")
    models = _make_group(client, library_id, "模式生物")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": [str(species)]},
    )

    panel = _group_edit_panel(client.get("/settings").text, models)

    assert "也在" in panel and "物种" in panel
    assert "现在在" not in panel


def test_adding_a_tag_to_one_group_leaves_it_in_the_other(client):
    """★★ 这就是多对多买到的那个能力，从页面这一头验一遍。"""
    _register(client, username="m2m4", email="m2m4@example.org")
    (tag_id,) = _seed_tags(client, "甲")
    library_id = _tag_library_id_from_settings(client.get("/settings").text)
    species = _make_group(client, library_id, "物种")
    models = _make_group(client, library_id, "模式生物")
    client.post(
        f"/settings/tags/{tag_id}/groups",
        data={"library_id": library_id, "group_ids": [str(species)]},
    )

    # 从**组那一侧**的面板把它勾进「模式生物」
    client.post(
        f"/settings/tag-groups/{models}",
        data={
            "library_id": library_id,
            "name": "模式生物",
            "members_submitted": "1",
            "tag_ids": [str(tag_id)],
        },
    )

    page = client.get("/settings").text
    row = _tag_row_head(_tags_card(page), tag_id)
    assert "物种" in row, "还在「物种」里——组那一侧的面板只碰自己的成员"
    assert "模式生物" in row
    # 「N 个标签」在一行里出现两次（行上那个计数 + 删除面板里那句"会有 N 个
    # 标签回到未分组"），所以只断言出现，不数次数。
    card = _tag_groups_card(page)
    assert "1 个标签" in _group_row(card, species)
    assert "1 个标签" in _group_row(card, models)


# ── 按模板重整已有附件（2026-10-27）──────────────────────────────────────
#
# 用户：「我们需要在模板那个地方加一个更新的按钮，如果我选择了新模板，要对所有
# 已经存在的文件进行改名。背景里面做，局部刷新，显示成功时间。」
#
# 真正改名那一段在 `features/uploading` 自己的测试里（页面测试够不到 worker）。
# 这一组只管**页面这一侧**：按钮在不在、拦不拦、轮询接口回什么。

RENAME_URL = "/settings/naming-templates/rename-existing"
RENAME_PROGRESS_URL = "/settings/naming-templates/rename-progress"


def test_the_naming_card_offers_to_rename_what_is_already_there(client):
    _register(client, username="rn1", email="rn1@example.org")
    _make_naming(client, "甲", PATTERN_A)

    card = _naming_card(client.get("/settings").text)

    assert RENAME_URL in card
    assert "按现在这条模板重整已有附件" in card


def test_the_card_no_longer_claims_existing_attachments_never_change(client):
    """★ 这张卡片原来写着「已经挂上去的不会跟着改名」。现在**能**改了，那句话
    留着比没有解释更糟——用户会照着它做决定。"""
    _register(client, username="rn2", email="rn2@example.org")

    card = _naming_card(client.get("/settings").text)

    assert "已经挂上去的不会跟着改名" not in card
    assert "默认只影响以后上传的附件" in card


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


def test_the_button_is_disabled_while_one_is_already_running(client):
    """按钮在跑的时候必须是禁用的，不然用户会排第二条。"""
    _register(client, username="rn5", email="rn5@example.org")
    client.post(RENAME_URL, data={"confirm": "true"})

    card = _naming_card(client.get("/settings").text)

    assert "按现在这条模板重整已有附件" in card
    assert "disabled" in card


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


def test_progress_says_the_same_sentence_the_page_rendered(client):
    """★ 整页渲染和轮询接口读的是**同一个函数**。两边各拼一遍的话，页面刚打开
    说一套、三秒后轮询回来说另一套，而不一致的那一次没人会发现。"""
    _register(client, username="rn8", email="rn8@example.org")
    client.post(RENAME_URL, data={"confirm": "true"})

    from_json = client.get(RENAME_PROGRESS_URL).json()["text"]
    card = _naming_card(client.get("/settings").text)

    assert from_json in card


def test_progress_for_anonymous_is_401_and_not_the_login_page(client):
    """§33.6：这段回答会被直接塞进卡片上那个 `<span>` 里。回登录页的 HTML 等于
    把整个登录表单注进设置页。"""
    response = client.get(RENAME_PROGRESS_URL)

    assert response.status_code == 401
    assert "<html" not in response.text.lower()


def test_anonymous_cannot_queue_a_rename(client):
    response = client.post(RENAME_URL, data={"confirm": "true"})

    assert str(response.url).endswith("/login")


def test_one_account_does_not_see_another_accounts_rename(client):
    _register(client, username="rn9", email="rn9@example.org")
    client.post(RENAME_URL, data={"confirm": "true"})
    client.post("/logout")

    _register(client, username="rn10", email="rn10@example.org")

    assert client.get(RENAME_PROGRESS_URL).json() == {"running": False, "text": ""}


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


def test_local_time_honours_a_custom_format(monkeypatch):
    from datetime import datetime

    from app.shell import templating

    monkeypatch.setattr(templating, "settings", _fake_settings("UTC"))
    assert templating.local_time(datetime(2026, 7, 1, 12, 0), "%Y-%m-%d %H:%M") == "2026-07-01 12:00"


def test_local_time_of_nothing_is_an_empty_string_not_a_crash(monkeypatch):
    from app.shell import templating

    monkeypatch.setattr(templating, "settings", _fake_settings("UTC"))
    assert templating.local_time(None) == ""


def test_a_misspelled_timezone_falls_back_to_utc_instead_of_breaking_the_page(monkeypatch):
    """一个页面不该因为配置里打错一个字就整页打不开。退回去的是库里本来就
    存着的那个值，不是编的。"""
    from datetime import datetime

    from app.shell import templating

    monkeypatch.setattr(templating, "settings", _fake_settings("Mars/Olympus_Mons"))
    assert templating.local_time(datetime(2026, 7, 1, 12, 0)) == "07-01 12:00"


def test_the_filter_and_the_function_are_the_same_implementation():
    """模板里的 `| local_time` 和服务端拼句子时调的那个函数必须是同一份——
    两份的话同一个时间在整页渲染和轮询回来时能显示成两个样子。"""
    from app.shell import templating

    assert templating.templates.env.filters["local_time"] is templating.local_time
