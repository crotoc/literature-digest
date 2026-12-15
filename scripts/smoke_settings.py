#!/usr/bin/env python
"""把设置页上**每一个控件**真的按一遍，对着跑着的服务端。

## 为什么要有这个

pytest 覆盖得到路由，但覆盖不到"这一页上的按钮连起来还能不能用"：
- 模板里的内联 JS pytest 完全看不见；
- 一个控件的值被另一个控件读走（SMTP 的「测一下」说通了、真发信才炸，§33.3）；
- 改了 `page.py` 没重启服务（§23.4）。

2026-10-20 用户两次按到坏的东西之后要求的："你要把 setting 里面的每个功能都实际
试一下，别让我每次按了之后有问题。"——所以这是个**可重复跑**的脚本，不是一次性
手点。改完设置页跑一遍，比再让人当测试员便宜得多。

## 跑法

    .venv/bin/python scripts/smoke_settings.py [http://localhost:18002]

它会注册一个带时间戳的一次性账号，在那个账号下按完所有按钮——**不碰任何已有
账号的数据**。代价是库里会多一个废账号（这个项目本来就有一串 `*smoke*` 账号，
是既有做法）。

## ★ 按钮的 URL 和字段必须对着模板核，别凭记忆写

第一版就写错两个：扩展 ZIP 的路径（它挂在 `/api/extension/dist/download`，不在
`/settings/` 下）、以及「编译检索式」要带的 `connection_id`（页面上那是个下拉）。
两个都报成了"按了有问题"，而页面本身是对的——**一个会假报警的冒烟脚本比没有更坏**。
加一个控件时：先 `grep` 模板里那个 `<form action=...>` 和它里面的 `name=`，再写断言。

## 需要外部服务的那几个

AI 连接的「测一下」、SMTP 的「测一下」、意图的「编译」、AI 标签提案——这些真的
会去连外部服务。脚本故意只给**假凭据**，断言的是"**优雅失败**"：回一个人能看懂
的错误，而不是 500 或者挂住。真凭据下通不通不是这个脚本能回答的（那要你自己的
密钥），但"填错了会不会把页面弄崩"正是它该回答的。
"""

from __future__ import annotations

import re
import sys
import time
from urllib.parse import unquote

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:18002"
PASSWORD = "SmokeSettings2026!"

RESULTS: list[tuple[bool, str, str]] = []


def check(label: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append((bool(condition), label, detail))
    print(("  ok   " if condition else "  FAIL ") + label + (f" — {detail}" if detail else ""))
    return bool(condition)


def post(client: httpx.Client, path: str, data=None, *, files=None, expect=303) -> httpx.Response:
    """按一个按钮，把响应原样交回去，**不自己断言状态码**。

    `expect` 这个形参留着只是因为调用点在用它表达意图（`expect=None` =
    "这条路由该已经没了，随便什么码都行"）；真正的断言在 `pressed()` 里。
    """
    response = client.post(BASE + path, data=data or {}, files=files, follow_redirects=False)
    return response


def inst_icon_of(html: str, template_id) -> str:
    """某一行的 ✍/✨ 图标那一小段 HTML。

    标记在 DOM 里排在这一行的「编辑」链接**前面**，所以按那条链接切开、再取前面
    最后一个 `data-panel="inst"`。**不能直接 `split(...)[1]`** —— 那拿到的是
    第一行的图标，断言会对着一个毫不相关的模板做（踩过）。
    """
    before = html.split(f"edit=tpl-edit-{template_id}#ai-review")[0]
    return before.rsplit('data-panel="inst"', 1)[1].split("</button>")[0]


def warn_is_hidden(html: str, template_id) -> bool:
    """那一行的 `!` 角标现在是**藏着**的吗。

    角标永远渲染（固定占位，见 §39.C3），显隐靠 `style="visibility:hidden"`。
    判定要**只看那个元素自己的属性**：按固定字符数去截会把属性截断（`[:40]`
    刚好切在 `visibilit` 上，踩过），而整段里那个圆点也可能带着同样的 style。
    """
    icon = inst_icon_of(html, template_id)
    attrs = icon.split("settings-mark-warn", 1)[1].split(">", 1)[0]
    return "visibility:hidden" in attrs


def extension_card(html: str) -> str:
    """扩展令牌那张卡片的那一段 HTML。

    按 tab 的 `data-tab` 切——卡片在 DOM 里的先后是固定的（菜单是独立一份
    列表，顺序和它无关），扩展后面紧跟着日志。
    """
    return html[html.index('id="extension"') : html.index('data-tab="logs"')]


def intents_card(html: str) -> str:
    return html[html.index('id="intents"') : html.index('id="ai-review"')]


def tags_card(html: str) -> str:
    # 切到紧跟它的那张卡片（现在是「标签分组」）。插新卡片时要跟着改——
    # 不改的话下一张卡片的内容会被当成这一张的（2026-10-21 踩过）。
    return html[html.index('id="tags" data-tab="tags"') : html.index('id="tag-groups"')]


def tag_groups_card(html: str) -> str:
    """切到紧跟它的那张卡片（现在是浏览器扩展）。插新卡片时要跟着改。"""
    return html[
        html.index('id="tag-groups"')
        : html.index('id="extension" data-tab="extension"')
    ]


def group_row(card: str, group_id) -> str:
    anchor = f"/settings/tag-groups/{group_id}"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def tag_row(card: str, tag_id) -> str:
    anchor = f"/settings/tags/{tag_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def proxy_id_of(client, name: str) -> int:
    """从设置页上读出那条代理的 id：名字后面紧跟着它自己的 proxies/{id}/ 路径。"""
    import re as _re

    card = proxy_card(settings_html(client))
    i = card.index(name)
    match = _re.search(r"proxies/(\d+)/", card[i:])
    assert match is not None, card[i : i + 300]
    return int(match.group(1))


def proxy_card(html: str) -> str:
    """切到紧跟它的那张卡片（现在是数据源凭据）。插新卡片时要跟着改（§46.10 J14）。"""
    return html[html.index('id="proxy" data-tab="proxy"') : html.index('id="sources"')]


def proxy_row(card: str, proxy_id) -> str:
    """★ 按**那一行自己的 id** 切，不按名字（§50.8 J12：切片辅助带着它只对
    哪张卡片有效的前提，所以机构代理有自己这一份，不复用 `row_of`——那个写死
    了 connections 的路径）。"""
    anchor = f"/settings/proxies/{proxy_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def panel_open(html: str, panel_id: str) -> bool:
    """那一块面板现在是**开着**的吗。

    ★ **只看 `<form>` 自己那个开标签**（切到第一个 `>` 为止），不能拿
    `[:200]` 去搜 `hidden`：标签库那三块面板的第一个子元素就是
    `<input type="hidden" name="library_id">`，那个词永远命中，于是"收着"和
    "开着"都判成收着（别的卡片面板第一个子元素是 `<label>`，所以 `[:200]`
    一直侥幸是对的——实跑时踩到了）。
    """
    head = html.split(f'id="{panel_id}"', 1)[1].split(">", 1)[0]
    return "hidden" not in head


def citation_card(html: str) -> str:
    """切出「引用样式」那张卡片。

    边界锚在**紧跟它的下一张卡片**上，所以在它两边插新卡片要来改这里（§46.10 J14）。
    """
    i = html.index('id="citation"')
    j = html.find('<div class="card mb-3"', i)
    return html[i : j if j != -1 else len(html)]


def naming_card(html: str) -> str:
    """切到紧跟它的那张卡片（现在是邮件发送）。插新卡片时要跟着改（§46.10 J14）。

    `id="naming"` 带上闭引号才行：卡片里还有 `id="naming-name-0"` 这种输入框 id。
    """
    return html[html.index('id="naming" data-tab="naming"') : html.index('id="mail"')]


def naming_row(card: str, template_id) -> str:
    """★ 按**那一行自己的 id** 切，不按名字（§50.8 J12）。"""
    anchor = f"/settings/naming-templates/{template_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def naming_id_of(client, name: str) -> int:
    import re as _re

    card = naming_card(settings_html(client))
    i = card.index(name)
    match = _re.search(r"naming-templates/(\d+)/", card[i:])
    assert match is not None, card[i : i + 300]
    return int(match.group(1))


def mail_card(html: str) -> str:
    """切到紧跟它的那张卡片（现在是机构代理）。插新卡片时要跟着改（§46.10 J14）。"""
    return html[html.index('id="mail" data-tab="mail"') : html.index('id="proxy"')]


def mail_row(card: str, profile_id) -> str:
    """★ 按**那一行自己的 id** 切，不按名字（§50.8 J12）。"""
    anchor = f"/settings/mail-profiles/{profile_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def mail_id_of(client, name: str) -> int:
    """★ 锚在**那一行的粗体名字**上：标题栏那句摘要里也会出现「生效的是「甲」」，
    裸 index() 会先命中它（§39.J13）。"""
    import re as _re

    card = mail_card(settings_html(client))
    i = card.index(f'fw-bold">{name}</span>')
    match = _re.search(r"mail-profiles/(\d+)/", card[i:])
    assert match is not None, card[i : i + 300]
    return int(match.group(1))


def sources_card(html: str) -> str:
    return html[html.index('id="sources" data-tab="sources"') : html.index('id="ai" data-tab="ai"')]


def row_of(card: str, connection_id) -> str:
    """★ 按**那一行自己的 id** 切，不按名字——同名的两行会把 split() 骗走
    （实跑时被残留的同名行骗过一次，"清空 mailto 没生效"是假报警）。"""
    anchor = f"/settings/connections/{connection_id}/"
    i = card.index(anchor)
    start = card.rfind('<div class="list-group-item">', 0, i)
    nxt = card.find('<div class="list-group-item">', i)
    return card[start : nxt if nxt != -1 else len(card)]


def ai_card(html: str) -> str:
    # `id="ai"` 这个前缀也会命中 `id="ai-review"`，所以连 data-tab 一起当锚点。
    return html[html.index('id="ai" data-tab="ai"') : html.index('id="intents"')]


def flag_is_hidden(row: str) -> bool:
    """这一行的 `★`（默认标记）是藏着的吗。

    和圆点同一条规矩（§39.C3）：两行都渲染，显隐靠 `visibility`——不这么做的话
    这一格的宽度一行一个样，几行并排看是歪的。
    """
    assert "settings-mark-flag" in row
    return "visibility:hidden" in row.split("settings-mark-flag", 1)[1].split(">", 1)[0]


def mark_icon(card: str, panel: str) -> str:
    """某一行上那个图标按钮的 HTML。

    ★ **不能只按 `data-panel="x"` 切**：面板区（`.settings-row-main`）在 DOM 里
    排在按钮组（`.settings-row-actions`）前面，而两者的 `data-panel` 值一模一样
    ——那样切出来的是面板 div，不是按钮。所以连 class 一起当锚点。
    （扩展令牌那张卡片一行里只有一个图标，按 `data-panel` 切是**碰巧**能过的，
    换成一行三个图标的研究意图立刻就错。）
    """
    head = f'class="settings-mark-icon" data-panel="{panel}"'
    assert head in card, panel
    return card.split(head, 1)[1].split("</button>", 1)[0]


def slot_is_hidden(icon: str, cls: str) -> bool:
    """图标上那个圆点 / `!` 现在是**藏着**的吗。

    它们永远渲染、显隐靠 `visibility`（§39.C3），所以判定要**只看那个元素自己
    的属性**：按固定字符数去截会把属性截断（踩过，`[:40]` 刚好切在 `visibilit`
    上）。
    """
    assert cls in icon, cls
    return "visibility:hidden" in icon.split(cls, 1)[1].split(">", 1)[0]


def settings_html(client: httpx.Client, query: str = "") -> str:
    response = client.get(BASE + "/settings" + query, follow_redirects=True)
    assert response.status_code == 200, response.status_code
    return response.text


def pressed(
    client: httpx.Client, label: str, path: str, data=None, *, expect=(303,), files=None
) -> httpx.Response:
    """按一下并断言状态码。**不接受 5xx**——那就是"按了之后有问题"。"""
    response = post(client, path, data, files=files)
    check(f"{label}  [{path}]", response.status_code in expect,
          f"回了 {response.status_code}，期望 {expect}")
    return response


def main() -> int:
    stamp = int(time.time())
    username = f"smokeset{stamp}"
    with httpx.Client(timeout=90.0, follow_redirects=False) as client:
        print(f"== 注册一次性账号 {username} ==")
        r = client.post(BASE + "/register", data={
            "username": username, "email": f"{username}@example.org",
            "password": PASSWORD, "confirm_password": PASSWORD,
        })
        if r.status_code not in (303, 200):
            print(f"注册失败：{r.status_code}")
            return 1

        html = settings_html(client)
        check("设置页能打开", "设置" in html)

        library_id = None
        m = re.search(r'name="library_id" value="(\d+)"', html)
        if m:
            library_id = m.group(1)

        # ── 0. 左菜单 + tab ──────────────────────────────────────────
        print("== 左菜单 + tab ==")
        menu = set(re.findall(r'data-menu-tab="([a-z-]+)"', html))
        panes = set(re.findall(r'data-tab="([a-z-]+)"', html))
        check("★ 菜单项和卡片一一对得上（多一项=点进空白，少一项=那张卡片点不开）",
              menu - {"all"} == panes,
              f"菜单独有 {menu - {'all'} - panes}，卡片独有 {panes - menu}")
        check("菜单上有「全部」（Ctrl-F 找东西时把所有分区摊开）", "all" in menu)
        check("★ 服务端发出去的 HTML 里没有 data-tabs-on（那个属性是 JS 加的，"
              "所以没有 JS 的时候所有卡片照旧全露着）", "data-tabs-on" not in html)
        check("默认进哪一块说清楚了", 'data-default-tab="' in html)
        for name in ("AI 点评模板", "邮件发送（SMTP）", "浏览器扩展", "日志"):
            check(f"「{name}」那一块的内容在文档里", name in html)

        # ── 1. 引用样式 ───────────────────────────────────────────────
        print("== 引用样式 ==")
        for style in ("apa", "vancouver"):
            pressed(client, f"保存引用样式 {style}", "/settings/citation-style", {"style": style})
            # ★ 要看哪一个 selected，不能只看这个词在不在页面上：两个样式作为
            #   <option> 的 value **本来就一直都在**，那条断言永远通过（§39.J17）。
            card = citation_card(settings_html(client))
            picked = re.search(r'<option value="([a-z]+)"[^>]*selected', card)
            check(f"★ {style} 真的存下来了（回填成 selected，不是默默忽略）",
                  f'value="{style}" selected' in card,
                  f"页面上选中的是 {picked.group(1) if picked else '（一个都没选中）'}")
        card = citation_card(settings_html(client))
        check("★ 气泡里点名了唯一那个消费方（§55），而不是承诺不存在的功能",
              "复制格式化引用" in card)
        pressed(client, "样式改回 apa", "/settings/citation-style", {"style": "apa"})

        # ── 2. 附件命名模板（列表 + 一条生效，§39.G）──────────────────
        print("== 附件命名模板 ==")
        card = naming_card(settings_html(client))
        check("空状态说清楚了现在是什么行为", "没配（保留原始文件名）" in card)
        check("＋ 是个按钮，后面跟着一块面板（§39.E1）", "＋ 加一个命名模板" in card)
        check("★ 老那条「一个输入框 + 保存」的表单真的没了（同一件事别留两个入口）",
              'action="/settings/attachment-naming"' not in card and 'name="template"' not in card)
        r = post(client, "/settings/attachment-naming", {"template": "[year]"})
        check("★ 老路由真的没了（404/405，不是 200/303）",
              r.status_code in (404, 405), f"回了 {r.status_code}")

        pressed(client, "加第一条命名模板", "/settings/naming-templates",
                {"name": "按作者年份", "pattern": "[firstauthor]_[year]_[title:30]"})
        first_naming = naming_id_of(client, "按作者年份")
        card = naming_card(settings_html(client))
        check("★ 第一条直接生效（不然用户加完还得再点一次「设为生效」，而他不知道）",
              "现在有 1 条" in card and "生效的是「按作者年份」" in card)
        row = naming_row(card, first_naming)
        check("★ 生效那行的 ★ 是亮的", not flag_is_hidden(row))
        check("★ 这张卡片**没有**绿点/红点（表上没有 enabled——"
              "「能不能用」和「是不是现在用的那条」是同一个问题）",
              "settings-state-dot" not in row and "/toggle" not in row)
        check("★ 📝 不画圆点（pattern 必填，这一格永远有内容，§41.2）",
              "settings-mark-dot" not in mark_icon(card, "pattern"))
        check("★ 每条模板都给出它在示例文献上长出来的样子（几条可以横着比）",
              "chen_2026" in card, "preview_naming 的结果不在卡片上")
        check("占位清单在气泡里（一处定义在 caps/bibformats）",
              "<code>[journalfull]</code>" in card and "<code>[authors]</code>" in card)

        pressed(client, "加第二条命名模板", "/settings/naming-templates",
                {"name": "按期刊", "pattern": "[YEAR]-[journal]"})
        second_naming = naming_id_of(client, "按期刊")
        card = naming_card(settings_html(client))
        check("★ 第二条不抢生效", "生效的是「按作者年份」" in card
              and flag_is_hidden(naming_row(card, second_naming)))
        check("★ 生效那行没有「设为生效」按钮但位置留着（§39.C3/G3），"
              "而且占位用的是 span 不是 disabled 的按钮",
              'style="visibility:hidden" aria-hidden="true">设为生效</span>'
              in naming_row(card, first_naming))

        pressed(client, "设为生效", f"/settings/naming-templates/{second_naming}/set-active")
        card = naming_card(settings_html(client))
        check("★ ★ 跟着挪过去了", "生效的是「按期刊」" in card
              and flag_is_hidden(naming_row(card, first_naming)))

        pressed(client, "改一条命名模板", f"/settings/naming-templates/{first_naming}/update",
                {"name": "按作者年份（改过）", "pattern": "[firstauthor]_[year]"})
        card = naming_card(settings_html(client))
        check("改好了", "按作者年份（改过）" in card)
        check("★ 存一次编辑不会悄悄把生效那条换掉（§42.3②）", "生效的是「按期刊」" in card)

        bad = post(client, "/settings/naming-templates",
                   {"name": "坏的", "pattern": "[doi]_[year]"})
        check("★ 写错占位在**保存这一刻**就被拒（不是等几天后上传时才发现）",
              bad.status_code == 303 and "edit=naming-new" in bad.headers.get("location", ""),
              f"回了 {bad.status_code}：{bad.headers.get('location', '')[:120]}")
        check("被拒的那条没落下来", "坏的" not in naming_card(settings_html(client)))
        blank = post(client, "/settings/naming-templates", {"name": "空的", "pattern": "  "})
        check("空 pattern 被拒", blank.status_code == 303
              and "edit=naming-new" in blank.headers.get("location", ""))
        dup = post(client, "/settings/naming-templates",
                   {"name": "按期刊", "pattern": "[year]"})
        check("撞名被拒", dup.status_code == 303
              and "naming" in dup.headers.get("location", ""))

        html = settings_html(client)
        check("编辑面板默认收着", not panel_open(html, f"naming-edit-{first_naming}")
              and not panel_open(html, "naming-new"))
        opened = settings_html(client, f"?edit=naming-edit-{first_naming}")
        check("★ ?edit= 只把指定那一块打开",
              panel_open(opened, f"naming-edit-{first_naming}")
              and not panel_open(opened, "naming-new"))

        pressed(client, "取消生效", "/settings/naming-templates/clear-active")
        card = naming_card(settings_html(client))
        check("★ 一条都不生效 = 保留原始文件名，而两条模板都还在",
              "一条都没生效（保留原始文件名）" in card
              and "按期刊" in card and "按作者年份（改过）" in card)
        check("没有生效的那条时「取消生效」自己也不出现", "clear-active" not in card)

        row = naming_row(naming_card(settings_html(client)), second_naming)
        check("★ 删一条**不要勾确认**（§10.4 可撤销的不拦；已上传的附件不会改名）",
              "confirm" not in row)
        pressed(client, "删掉这条命名模板",
                f"/settings/naming-templates/{second_naming}/delete")
        check("删掉了", "按期刊" not in naming_card(settings_html(client)))
        pressed(client, "删掉另一条",
                f"/settings/naming-templates/{first_naming}/delete")
        check("回到空状态", "没配（保留原始文件名）" in naming_card(settings_html(client)))
        gone = post(client, "/settings/naming-templates/999999/delete")
        check("别人的/不存在的 id → 404", gone.status_code == 404, f"回了 {gone.status_code}")

        # ── 3. 邮件发送（SMTP）：§39 的列表形状（2026-10-23）──────────
        #
        # 用户 2026-10-22：「邮件发送也是一样，都按照一个逻辑。」存的地方本来
        # 就是 `domain/connections` 的 kind="smtp"，所以零数据迁移。
        # 和机构代理那张唯一的结构性差别：**「测一下」按行给**（§52.6）。
        print("== 邮件发送（SMTP）==")
        MAIL_BASE = {
            "port": "587", "security": "starttls",
            "username": "smoke@example.org", "from_addr": "smoke@example.org",
        }
        card = mail_card(settings_html(client))
        check("空状态说了下一步", "＋ 加一个发信配置" in card and "还没有发信配置" in card)
        check("★ 老那条单值表单真的没了",
              'action="/settings/mail"' not in card and 'action="/settings/mail/test"' not in card)
        check("★ 说明全在 ? 气泡里，正文一段 prose 都没有",
              '<p class="muted' not in card[card.index('class="card-body"'):])

        pressed(client, "加第一条发信配置", "/settings/mail-profiles",
                dict(MAIL_BASE, name="工作邮箱", host="smtp.invalid.example",
                     password="not-a-real-password"))
        page = settings_html(client)
        card = mail_card(page)
        check("计数摘要说了生效的是哪条", "现在有 1 条" in card and "生效的是「工作邮箱」" in card)
        check("★ 第一条自动生效", not flag_is_hidden(card))
        check("★ 密码不回填到页面上（整页里都没有）", "not-a-real-password" not in page)
        mid_a = mail_id_of(client, "工作邮箱")
        row = mail_row(card, mid_a)
        i = row.index('name="password"')
        check("★ 密码框的 value 是空的", 'value=""' in row[i : i + 200])
        check("面板里说了密码已存", "已存，留空就是不改" in row)
        icon = mark_icon(row, "spec")
        check("📧 不画圆点（服务器必填，这一格永远有内容）", "settings-mark-dot" not in icon)
        icon = mark_icon(row, "check")
        check("✓ 还没测过：圆点和 ! 都藏着",
              slot_is_hidden(icon, "settings-mark-dot") and slot_is_hidden(icon, "settings-mark-warn"))
        check("★ 「测一下」按行给，card-body 里没有账号级的那个",
              f'action="/settings/mail-profiles/{mid_a}/test"' in row
              and "测一下" not in card[card.index('class="card-body"'):])

        # ★ 下拉里的加密方式**从 adapter 的清单来**，不在模板里写死一份。
        #   漂了的后果是某种方式在页面上根本选不到，而且没有任何报错。
        for mode in ("starttls", "ssl", "none"):
            check(f"加密方式 {mode} 在页面上选得到", f'<option value="{mode}"' in card)

        r = post(client, "/settings/mail-profiles", dict(MAIL_BASE, name="没主机", host="   "))
        check("★ 主机为空被拒、而且带着 edit= 回来（§39.D6）",
              r.status_code == 303 and "error=" in r.headers.get("location", "")
              and "edit=mail-new" in r.headers.get("location", ""),
              f"{r.status_code} {r.headers.get('location', '')[:90]}")

        pressed(client, "加第二条发信配置", "/settings/mail-profiles",
                dict(MAIL_BASE, name="私人邮箱", host="smtp.other.example", password="pw2"))
        mid_b = mail_id_of(client, "私人邮箱")
        card = mail_card(settings_html(client))
        check("第二条不抢生效", "生效的是「工作邮箱」" in card)
        check("★ 只有生效那行可见、另一行也渲染（§39.C3）",
              not flag_is_hidden(mail_row(card, mid_a)) and flag_is_hidden(mail_row(card, mid_b)))
        check("★ 生效那行没有「设为生效」按钮但留着位置（§39.G3）",
              'style="visibility:hidden" aria-hidden="true">设为生效</span>' in mail_row(card, mid_a))

        pressed(client, "把第二条设为生效", f"/settings/mail-profiles/{mid_b}/set-active", {})
        card = mail_card(settings_html(client))
        check("★ ★ 跟着挪过去了", "生效的是「私人邮箱」" in card and flag_is_hidden(mail_row(card, mid_a)))

        pressed(client, "停用生效那条", f"/settings/mail-profiles/{mid_b}/toggle", {"enabled": "0"})
        card = mail_card(settings_html(client))
        check("★ 停用生效那条会退到别的启用着的（enabled 和 ★ 是两件事）",
              "生效的是「工作邮箱」" in card and "settings-state-dot is-off" in mail_row(card, mid_b))
        pressed(client, "★★ 过期屏幕重放：同一个停用请求再发一次",
                f"/settings/mail-profiles/{mid_b}/toggle", {"enabled": "0"})
        check("★★ 重放之后仍然是停用（传目标值，不是翻一下）",
              "settings-state-dot is-off" in mail_row(mail_card(settings_html(client)), mid_b))
        pressed(client, "启用回来", f"/settings/mail-profiles/{mid_b}/toggle", {"enabled": "1"})

        check("编辑面板默认收着",
              not panel_open(settings_html(client), f"mail-edit-{mid_a}")
              and not panel_open(settings_html(client), "mail-new"))
        opened = settings_html(client, f"?edit=mail-edit-{mid_a}")
        check("★ ?edit= 只把指定那一块打开",
              panel_open(opened, f"mail-edit-{mid_a}") and not panel_open(opened, "mail-new"))

        # ★★ 密码框永远是空的，所以"没填"必须等于"别动"——否则改一次端口就把
        #    密码弄丢，而且一点提示都没有。
        pressed(client, "改端口但不填密码", f"/settings/mail-profiles/{mid_a}/update",
                dict(MAIL_BASE, name="工作邮箱", host="smtp.invalid.example",
                     port="465", security="ssl", password=""))
        row = mail_row(mail_card(settings_html(client)), mid_a)
        check("★★ 改端口没把密码弄丢", "已存，留空就是不改" in row and "465" in row)

        # ★★ 「我没打算改」和「我要清掉」在那个永远空着的框里长得一模一样，
        #    所以「清掉」必须是一个独立的、明确按下去的动作。
        check("★ 「清掉密码」是同一个表单里带 formaction 的按钮",
              f'formaction="/settings/mail-profiles/{mid_a}/clear-password"' in row)
        i = row.index(f"/settings/mail-profiles/{mid_a}/clear-password")
        check("★ 而且带 formnovalidate（不然浏览器会先要求「发信服务器」必填）",
              "formnovalidate" in row[row.rfind("<button", 0, i) : i])
        pressed(client, "清掉密码", f"/settings/mail-profiles/{mid_a}/clear-password", {})
        row = mail_row(mail_card(settings_html(client)), mid_a)
        check("清掉之后面板不再说已存，那个按钮也跟着消失",
              "已存，留空就是不改" not in row and "clear-password" not in row)

        # ★ 测不通是"这次没测通"，不是页面坏了。`127.0.0.1:1` 本机立刻
        #   connection refused——不走 DNS、不碰外网，确定性的也是快的（§42.5）。
        pressed(client, "加一条指向本机的，用来测失败那条路", "/settings/mail-profiles",
                dict(MAIL_BASE, name="测失败", host="127.0.0.1", port="1",
                     security="none", password=""))
        mid_c = mail_id_of(client, "测失败")
        r = pressed(client, "按行测一下（该优雅失败）",
                    f"/settings/mail-profiles/{mid_c}/test", {}, expect=(303,))
        check("★ 测不通回的是 303 带人话原因，不是 500",
              "error=" in r.headers.get("location", ""),
              f"{r.status_code} {r.headers.get('location', '')[:90]}")
        card = mail_card(settings_html(client))
        icon = mark_icon(mail_row(card, mid_c), "check")
        check("★ 测过没通：圆点亮着、! 也亮着",
              not slot_is_hidden(icon, "settings-mark-dot")
              and not slot_is_hidden(icon, "settings-mark-warn"))
        check("★ 只记在那一行上（另一行还是没测过）",
              slot_is_hidden(mark_icon(mail_row(card, mid_a), "check"), "settings-mark-dot"))

        check("★ 老的 /settings/mail 真的没了",
              post(client, "/settings/mail", {"host": "x"}).status_code in (404, 405),
              f"回了 {post(client, '/settings/mail', {'host': 'x'}).status_code}")
        check("★ 老的 /settings/mail/test 真的没了",
              post(client, "/settings/mail/test", {}).status_code in (404, 405))
        r = post(client, f"/settings/mail-profiles/{mid_a + 10000}/delete", {})
        check("别人的/不存在的 profile_id → 404", r.status_code == 404, f"回了 {r.status_code}")

        row = mail_row(mail_card(settings_html(client)), mid_b)
        check("删一条**不要勾确认**（§10.4 可撤销的不拦），但代价写在按钮上",
              'name="confirm"' not in row and "只显示一次" in row)
        for mid in (mid_a, mid_b, mid_c):
            pressed(client, f"删掉发信配置 {mid}", f"/settings/mail-profiles/{mid}/delete", {})
        check("删干净了，回到空状态", "还没有发信配置" in mail_card(settings_html(client)))

        # ── 4. 机构代理（§39 的列表形状，2026-10-23）────────────────
        print("== 机构代理 ==")
        PROXY_A = "http://proxy.library.aaa.edu/login?url=$@"
        PROXY_B = "http://proxy.library.bbb.edu/login?url=$@"
        card = proxy_card(settings_html(client))
        check("空状态说了下一步", "＋ 加一个代理" in card and "没配（不走代理）" in card)
        check("★ 老那条单值表单真的没了", 'action="/settings/proxy"' not in card)
        check("一条都没生效时不出「测一下」", 'id="proxy-test-form"' not in card)

        # ★ 清单是**按需搜**的：1002 条、86 KB，铺进整页就是 §33.6 那个
        #   "为没人看的东西付费"的原样重犯。
        check("★ 整页里没有清单条目", 'class="proxy-pick"' not in settings_html(client))
        r = client.get(BASE + "/settings/proxies/search", params={"q": "vanderbilt"})
        check("搜清单回片段  [/settings/proxies/search]",
              r.status_code == 200 and 'class="proxy-pick"' in r.text,
              f"回了 {r.status_code}")
        r = client.get(BASE + "/settings/proxies/search", params={"q": "zzqqxx"})
        check("清单里没有就照实说，不是空白", "zzqqxx" in r.text and 'class="proxy-pick"' not in r.text)
        r = client.get(BASE + "/settings/proxies/search")
        check("空查询是浏览（给几条看）", 'class="proxy-pick"' in r.text)

        pressed(client, "加第一条代理", "/settings/proxies", {"name": "甲校", "template": PROXY_A})
        card = proxy_card(settings_html(client))
        check("计数摘要说了生效的是哪条", "现在有 1 条" in card and "生效的是「甲校」" in card)
        check("★ 第一条自动生效", not flag_is_hidden(card))
        icon = mark_icon(card, "spec")
        check("🔗 不画圆点（地址必填，这一格永远有内容）", "settings-mark-dot" not in icon)
        icon = mark_icon(card, "check")
        check("✓ 还没测过：圆点和 ! 都藏着",
              slot_is_hidden(icon, "settings-mark-dot") and slot_is_hidden(icon, "settings-mark-warn"))
        check("生效之后才出「测一下」「去登录」",
              'action="/settings/proxies/test"' in card and ">去登录</a>" in card)

        r = post(client, "/settings/proxies", {"name": "坏的", "template": "http://p.example.org/login?url="})
        check("★ 地址里没有 $@ 被拒、而且带着 edit= 回来（§39.D6）",
              r.status_code == 303 and "error=" in r.headers.get("location", "")
              and "edit=proxy-new" in r.headers.get("location", ""),
              f"{r.status_code} {r.headers.get('location', '')[:90]}")

        pid_a = proxy_id_of(client, "甲校")
        pressed(client, "加第二条代理", "/settings/proxies", {"name": "乙校", "template": PROXY_B})
        pid_b = proxy_id_of(client, "乙校")
        card = proxy_card(settings_html(client))
        check("★ 只有生效那行可见、另一行也渲染（§39.C3）",
              not flag_is_hidden(proxy_row(card, pid_a)) and flag_is_hidden(proxy_row(card, pid_b)))
        check("★ 生效那行没有「设为生效」按钮但留着位置（§39.G3）",
              'style="visibility:hidden" aria-hidden="true">设为生效</span>' in proxy_row(card, pid_a))

        pressed(client, "把第二条设为生效", f"/settings/proxies/{pid_b}/set-active", {})
        card = proxy_card(settings_html(client))
        check("★ 跟着挪过去了", "生效的是「乙校」" in card and flag_is_hidden(proxy_row(card, pid_a)))

        pressed(client, "停用生效那条", f"/settings/proxies/{pid_b}/toggle", {"enabled": "0"})
        card = proxy_card(settings_html(client))
        check("★ 停用生效那条会退到别的启用着的（enabled 和 ★ 是两件事）",
              "生效的是「甲校」" in card and "settings-state-dot is-off" in proxy_row(card, pid_b))
        pressed(client, "★★ 过期屏幕重放：同一个停用请求再发一次",
                f"/settings/proxies/{pid_b}/toggle", {"enabled": "0"})
        check("★★ 重放之后仍然是停用（传目标值，不是翻一下）",
              "settings-state-dot is-off" in proxy_row(proxy_card(settings_html(client)), pid_b))
        pressed(client, "启用回来", f"/settings/proxies/{pid_b}/toggle", {"enabled": "1"})

        check("编辑面板默认收着", not panel_open(settings_html(client), f"proxy-edit-{pid_a}"))
        check("?edit= 把它打开",
              panel_open(settings_html(client, f"?edit=proxy-edit-{pid_a}"), f"proxy-edit-{pid_a}"))
        pressed(client, "改名 + 换地址", f"/settings/proxies/{pid_a}/update",
                {"name": "甲校图书馆", "template": PROXY_B})
        check("改完回填了", "甲校图书馆" in proxy_card(settings_html(client)))

        pressed(client, "代理测一下（交给扩展，这里只看能不能发起）", "/settings/proxies/test", {})
        r = client.get(BASE + "/settings/proxies/status")
        check("代理状态接口回 JSON  [/settings/proxies/status]",
              r.status_code == 200 and isinstance(r.json(), dict), f"{r.status_code} {r.text[:80]}")
        check("★ 老的 /settings/proxy/status 真的没了",
              client.get(BASE + "/settings/proxy/status").status_code in (404, 405),
              f"回了 {client.get(BASE + '/settings/proxy/status').status_code}")
        r = post(client, "/settings/proxy", {"template": PROXY_A})
        check("★ 老的 /settings/proxy 真的没了", r.status_code in (404, 405), f"回了 {r.status_code}")

        r = post(client, f"/settings/proxies/{pid_a + 10000}/delete", {})
        check("别人的/不存在的 proxy_id → 404", r.status_code == 404, f"回了 {r.status_code}")
        card = proxy_card(settings_html(client))
        check("删一条代理不要勾确认（§10.4 可撤销的不拦）",
              'name="confirm"' not in proxy_row(card, pid_a))
        pressed(client, "删掉这两条", f"/settings/proxies/{pid_a}/delete", {})
        pressed(client, "删掉第二条", f"/settings/proxies/{pid_b}/delete", {})
        check("删干净了", "没配（不走代理）" in proxy_card(settings_html(client)))

        # ── 5. 数据源凭据 ────────────────────────────────────────────
        print("== 数据源凭据（Crossref / PubMed）==")
        pressed(client, "新建数据源凭据", "/settings/connections/create",
                {"source": "crossref", "name": "smoke-crossref", "mailto": "smoke@example.org",
                 "api_key": ""})
        page = settings_html(client)
        ids = re.findall(r"/settings/connections/(\d+)/toggle", page)
        conn_id = ids[-1] if ids else None
        # ★ **两个 source 都要造**：它们的形状不对称（crossref 只有 mailto、
        # pubmed 只有加密的 api_key），只造一条的话另一边的分支一个字都没渲染
        # 过——而那正好是这张卡片和第 3 张 AI 连接的差别所在。
        pressed(client, "新建 PubMed 凭据", "/settings/connections/create",
                {"source": "pubmed", "name": "smoke-pubmed", "mailto": "",
                 "api_key": "fake-ncbi-key"})
        page = settings_html(client)
        ids2 = re.findall(r"/settings/connections/(\d+)/toggle", page)
        pm_id = ids2[-1] if len(ids2) > 1 else None
        if check("新建出来的凭据在页面上（crossref + pubmed 两条）",
                 conn_id is not None and pm_id is not None and pm_id != conn_id):
            card = sources_card(page)
            check("★ 说明收进 ? 气泡了（正文里没有 prose）",
                  "help-pop" in card and '<p class="muted"' not in card)
            check("计数摘要出来了", "现在有 2 个、启用 2 个" in card)
            check("★ 行上那个内联的「更换 key」输入框没了（§39.B1：一行就是一行）",
                  'placeholder="新 API key"' not in card)
            check("★ API key 不回填到页面上", "fake-ncbi-key" not in card)
            check("mailto 回填了（它是明文、看得见，和 key 正好相反）",
                  "smoke@example.org" in card)
            check("★ ⚙ 不画圆点（来源必填，永远有内容）",
                  "settings-mark-dot" not in mark_icon(card, "spec"))
            check("★ 还没测过 → ✓ 的圆点和 ! 都藏着",
                  slot_is_hidden(mark_icon(card, "check"), "settings-mark-dot")
                  and slot_is_hidden(mark_icon(card, "check"), "settings-mark-warn"))

            # ★ 编辑面板按 source 只渲染属于自己的那个字段
            cr_form = row_of(card, conn_id).split('class="settings-edit"', 1)[1].split("</form>", 1)[0]
            pm_form = row_of(card, pm_id).split('class="settings-edit"', 1)[1].split("</form>", 1)[0]
            check("★ crossref 那行的编辑面板只有 mailto",
                  'name="mailto"' in cr_form and 'name="api_key"' not in cr_form)
            check("★ pubmed 那行的编辑面板只有 api_key",
                  'name="api_key"' in pm_form and 'name="mailto"' not in pm_form)
            check("★ source 不给改（换 source = 换一条凭据）", 'name="source"' not in cr_form)

            # ★ toggle 按**两次**：标签写着"停用/启用"却只按一次的话，这个连接
            # 会停在**停用**上，而标签是假的（§41.5② 那个坑）。
            pressed(client, "停用", f"/settings/connections/{conn_id}/toggle", {"enabled": "0"})
            check("停用 → 红点",
                  "settings-state-dot is-off" in row_of(sources_card(settings_html(client)), conn_id))
            pressed(client, "启用回来", f"/settings/connections/{conn_id}/toggle", {"enabled": "1"})
            check("启用回来 → 绿点",
                  "settings-state-dot is-on" in row_of(sources_card(settings_html(client)), conn_id))

            pressed(client, "设为默认", f"/settings/connections/{conn_id}/set-default", {})
            card = sources_card(settings_html(client))
            check("★ 默认那行 ★ 可见、没有「设为默认」按钮但位置留着（§39.C3）",
                  "visibility:hidden" not in
                  row_of(card, conn_id).split("settings-mark-flag", 1)[1].split(">", 1)[0]
                  and 'style="visibility:hidden" aria-hidden="true">设为默认' in row_of(card, conn_id))
            # ★★ 这张卡片和 AI 那张最大的差别：★ 是按 (账号, kind) 存的，整张卡片
            # 只有一个；而消费方是**按 source 各自挑**的。给 crossref 设了默认，
            # pubmed 那行既没有 ★ 也没被动过。
            check("★★ 整张卡片只有一个可见的 ★（给 crossref 设默认不碰 pubmed）",
                  "visibility:hidden" in
                  row_of(card, pm_id).split("settings-mark-flag", 1)[1].split(">", 1)[0]
                  and "settings-state-dot is-on" in row_of(card, pm_id))
            bubble = card.split("help-pop-panel", 1)[1].split("</details>", 1)[0]
            check("★ 这件事说不出来只能写进 ?（页面上表达不了）",
                  "整张卡片只有一个" in bubble and "各自挑" in bubble and "不影响" in bubble)

            # ★★ 核心不对称：mailto 清空 = 去掉它；api_key 留空 = 别动它。
            # 规则跟着"这个字段回填得回来吗"走。
            pressed(client, "crossref 清空 mailto", f"/settings/connections/{conn_id}/update",
                    {"name": "smoke-crossref", "mailto": ""})
            row = row_of(sources_card(settings_html(client)), conn_id)
            check("★★ mailto 清空了就是去掉它（明文、看得见）",
                  "smoke@example.org" not in row and "没填" in row)
            pressed(client, "crossref 填回 mailto", f"/settings/connections/{conn_id}/update",
                    {"name": "smoke-crossref", "mailto": "smoke@example.org"})

            pressed(client, "pubmed 改名、key 留空", f"/settings/connections/{pm_id}/update",
                    {"name": "smoke-pubmed-2", "api_key": ""})
            row = row_of(sources_card(settings_html(client)), pm_id)
            check("★★ key 留空 = 别动它（否则改个名字就把 key 弄丢了）",
                  "smoke-pubmed-2" in row and "配好了" in row)
            pressed(client, "pubmed 真换一次 key", f"/settings/connections/{pm_id}/update",
                    {"name": "smoke-pubmed-2", "api_key": "fake-ncbi-key-2"})

            # 填了不属于这个 source 的字段 → 照实拒掉，不默默忽略
            for label, pid, data in (
                ("crossref 收到 api_key", conn_id, {"name": "smoke-crossref", "api_key": "x"}),
                ("pubmed 收到 mailto", pm_id, {"name": "smoke-pubmed-2", "mailto": "x@y.z"}),
            ):
                r = post(client, f"/settings/connections/{pid}/update", data)
                said = unquote(r.headers.get("location", ""))
                check(f"★ {label} 被拒（不是默默忽略）",
                      r.status_code == 303 and "没有" in said, f"{r.status_code} {said[:120]}")

            r = post(client, f"/settings/connections/{pm_id}/rotate-key", {"api_key": "x"},
                     expect=None)
            check("★ 老的 /rotate-key 真的没了（不是 200/303）",
                  r.status_code in (404, 405), r.status_code)

            # 空名字被拒，而且带着 edit= 回来（§39.D6）
            r = post(client, f"/settings/connections/{conn_id}/update", {"name": "  "})
            said = unquote(r.headers.get("location", ""))
            check("★ 空名字被拒，而且带着 edit= 回来（那一块还开着）",
                  r.status_code == 303 and "error=" in said
                  and f"edit=src-edit-{conn_id}" in said, f"{r.status_code} {said[:140]}")

            # 编辑面板：默认收着，?edit= 才开（和前三张卡片同一个 JS）
            panel = f"src-edit-{conn_id}"
            check("★ 编辑面板默认收着",
                  "hidden" in sources_card(settings_html(client)).split(f'id="{panel}"')[1][:200])
            opened = sources_card(settings_html(client, query=f"?edit={panel}"))
            check(f"★ ?edit={panel} 把那一块打开了",
                  "hidden" not in opened.split(f'id="{panel}"')[1][:200])
            check("★ ＋ 是按钮后面的一块面板（§39.E1），而且两个字段都标了哪个对哪个",
                  'data-edit-panel="src-new"' in opened
                  and "只有 Crossref" in opened and "只有 PubMed" in opened)

            pressed(client, "测一下（真打 Crossref）", f"/settings/connections/{conn_id}/check", {})
            pressed(client, "删除 crossref 凭据", f"/settings/connections/{conn_id}/delete", {})
            pressed(client, "删除 pubmed 凭据", f"/settings/connections/{pm_id}/delete", {})
            page = settings_html(client)
            check("删掉之后页面上没有了",
                  f"/settings/connections/{conn_id}/toggle" not in page
                  and f"/settings/connections/{pm_id}/toggle" not in page)

        # ── 6. AI 模型连接 ───────────────────────────────────────────
        print("== AI 模型连接 ==")
        pressed(client, "新建 AI 连接", "/settings/ai-profiles/create",
                {"name": "smoke-ai", "provider": "openai_compat", "model": "gpt-x",
                 "base_url": "https://api.invalid.example", "api_key": "sk-fake"})
        page = settings_html(client)
        ai_ids = re.findall(r"/settings/ai-profiles/(\d+)/toggle", page)
        ai_id = ai_ids[-1] if ai_ids else None
        if check("新建出来的 AI 连接在页面上", ai_id is not None):
            card = ai_card(page)
            check("★ API key 不回填到页面上", "sk-fake" not in card)
            check("★ 说明收进 ? 气泡了（正文里没有 prose）",
                  "help-pop" in card and '<p class="muted"' not in card)
            check("计数摘要出来了", "现在有 1 个、启用 1 个" in card)
            check("★ ⚙ 不画圆点（provider/模型必填，永远有内容）",
                  "settings-mark-dot" not in mark_icon(card, "spec"))
            check("★ 还没测过 → ✓ 的圆点和 ! 都藏着",
                  slot_is_hidden(mark_icon(card, "check"), "settings-mark-dot")
                  and slot_is_hidden(mark_icon(card, "check"), "settings-mark-warn"))
            check("启用中 → 绿点", "settings-state-dot is-on" in card)

            # ★ toggle 要按**两次**。标签原来写着"停用/启用"但只按一次，于是这
            # 个连接停在**停用**上——而 `default_ai_profile_id` 只看启用的那几
            # 个，后面"编译意图（用默认连接）"就走进了"一个可用的 AI 连接都没
            # 有"那条分支，断言跟着假报警。
            # 一个会假报警的冒烟脚本比没有更坏：按两次，标签才是真的，而且停用
            # 和启用两条路都走到了。
            pressed(client, "停用", f"/settings/ai-profiles/{ai_id}/toggle", {"enabled": "0"})
            check("停用 → 红点", "settings-state-dot is-off" in ai_card(settings_html(client)))
            pressed(client, "启用回来", f"/settings/ai-profiles/{ai_id}/toggle", {"enabled": "1"})

            pressed(client, "设为默认", f"/settings/ai-profiles/{ai_id}/set-default", {})
            card = ai_card(settings_html(client))
            check("★ 默认那行 ★ 可见", not flag_is_hidden(card))
            check("★ 默认那行没有「设为默认」按钮，但位置留着（§39.C3）",
                  f"/settings/ai-profiles/{ai_id}/set-default" not in card
                  and 'style="visibility:hidden" aria-hidden="true">设为默认' in card)

            # 再加一条（非默认）：验 ★ 只在默认那行可见、另一行把它藏着
            pressed(client, "再加一条 AI 连接", "/settings/ai-profiles/create",
                    {"name": "smoke-ai-2", "provider": "anthropic", "model": "claude-x",
                     "api_key": "sk-fake2"})
            card = ai_card(settings_html(client))
            rows = card.split('<div class="list-group-item">')[1:]
            if check("两行都在", len(rows) == 2, len(rows)):
                row1 = next(r for r in rows if "smoke-ai-2" not in r)
                row2 = next(r for r in rows if "smoke-ai-2" in r)
                check("★ ★ 只在默认那行可见，另一行渲染了但藏着",
                      not flag_is_hidden(row1) and flag_is_hidden(row2))
                check("★ 非默认那行有「设为默认」按钮", "/set-default" in row2)
            ai_id2 = re.findall(r"/settings/ai-profiles/(\d+)/toggle", card)[-1]
            pressed(client, "删掉第二条（留默认那条给后面的意图用）",
                    f"/settings/ai-profiles/{ai_id2}/delete", {})

            # 编辑面板：默认收着，`?edit=` 才开（和前两张卡片同一个 JS）
            panel = f"ai-edit-{ai_id}"
            check("★ 编辑面板默认收着",
                  "hidden" in ai_card(settings_html(client)).split(f'id="{panel}"')[1][:200])
            opened = ai_card(settings_html(client, query=f"?edit={panel}"))
            check(f"★ ?edit={panel} 把那一块打开了",
                  "hidden" not in opened.split(f'id="{panel}"')[1][:200])
            check("★ provider 不给改（换 provider = 换一条连接）",
                  'name="provider"' not in opened.split(f'id="{panel}"')[1].split("</form>")[0])

            # ★ 换 key 现在走 /update（/rotate-key 已经删了）。key 留空 = 别动它
            pressed(client, "存编辑（改名 + 改模型，key 留空）",
                    f"/settings/ai-profiles/{ai_id}/update",
                    {"name": "smoke-ai-2nd", "model": "gpt-y", "base_url":
                     "https://api.invalid.example", "api_key": ""})
            card = ai_card(settings_html(client))
            check("改名生效了", "smoke-ai-2nd" in card)
            check("★ 存编辑没有悄悄停用它、也没有把它从默认上摘下来（§39.G2/§38.3）",
                  "settings-state-dot is-on" in card and not flag_is_hidden(card))
            check("★ key 还是不回填", "sk-fake" not in card)

            pressed(client, "换 key（走 /update，不是已经删掉的 /rotate-key）",
                    f"/settings/ai-profiles/{ai_id}/update",
                    {"name": "smoke-ai-2nd", "model": "gpt-y", "base_url":
                     "https://api.invalid.example", "api_key": "sk-fake3"})

            r = post(client, f"/settings/ai-profiles/{ai_id}/rotate-key", {"api_key": "x"},
                     expect=None)
            check("★ 老的 /rotate-key 真的没了（不是 200/303）",
                  r.status_code in (404, 405), r.status_code)

            # 空名字 / 空模型被拒，而且要带着 edit= 回来（§39.D6）：错误提示在
            # 页面顶部、卡片在中间，不留着那一块用户填的东西就全没了。
            for label, data in (
                ("空名字", {"name": "   ", "model": "gpt-y", "base_url": "", "api_key": ""}),
                ("空模型", {"name": "smoke-ai-2nd", "model": "  ", "base_url": "", "api_key": ""}),
            ):
                r = post(client, f"/settings/ai-profiles/{ai_id}/update", data)
                said = unquote(r.headers.get("location", ""))
                check(f"★ {label}被拒，而且带着 edit= 回来（那一块还开着）",
                      r.status_code == 303 and "error=" in said and f"edit={panel}" in said,
                      f"{r.status_code} {said[:140]}")

            # 假端点 → 该优雅失败，而且行上要看得出来
            pressed(client, "测一下（假端点 → 该优雅失败）",
                    f"/settings/ai-profiles/{ai_id}/check", {})
            icon = mark_icon(ai_card(settings_html(client)), "check")
            check("★ 测失败 → ✓ 上圆点和 ! 都亮了",
                  not slot_is_hidden(icon, "settings-mark-dot")
                  and not slot_is_hidden(icon, "settings-mark-warn"))

            # 后面"编译意图"要用账号默认那个连接，所以把名字/端点恢复成一条
            # 启用着的默认连接（它仍然是假 key，编译那一下断言的是优雅失败）
            pressed(client, "恢复成 smoke-ai", f"/settings/ai-profiles/{ai_id}/update",
                    {"name": "smoke-ai", "model": "gpt-x", "base_url":
                     "https://api.invalid.example", "api_key": "sk-fake"})

        # ── 7. 意图（AI 检索提示） ───────────────────────────────────
        print("== 意图 ==")
        pressed(client, "新建意图", "/settings/intents/create",
                {"name": "smoke-intent", "question_text": "找一些关于冒烟测试的文献",
                 "lookback_days": "30", "candidate_limit": "20"})
        page = settings_html(client)
        intent_ids = re.findall(r"/settings/intents/(\d+)/toggle", page)
        intent_id = intent_ids[-1] if intent_ids else None
        if check("新建出来的意图在页面上", intent_id is not None):
            card = intents_card(page)
            check("★ 说明收进 ? 气泡了（正文里没有 prose）",
                  "help-pop" in card and '<p class="muted"' not in card)
            check("计数摘要出来了", "现在有 1 个、启用 1 个" in card)
            check("★ 一行三个图标（问题 / 检索式 / 定时）",
                  card.count("settings-mark-icon") == 3, card.count("settings-mark-icon"))
            check("★ 问题那个图标不画圆点（必填，永远有内容，一个永远亮的点没有信息量）",
                  "settings-mark-dot" not in mark_icon(card, "ask"))
            check("★ 还没编译 → 检索式那个圆点藏着",
                  slot_is_hidden(mark_icon(card, "query"), "settings-mark-dot"))
            check("★ 行上那个选 AI 连接的下拉没了（改成用账号默认那个连接）",
                  "<select" not in card)
            check("启用中 → 绿点", "settings-state-dot is-on" in card)

            pressed(client, "改意图", f"/settings/intents/{intent_id}/update",
                    {"name": "smoke-intent-2", "question_text": "改过的问题",
                     "lookback_days": "60", "candidate_limit": "10",
                     "query_override": "title:smoke"})
            card = intents_card(settings_html(client))
            check("改动生效了", "smoke-intent-2" in card)
            check("★ 手写检索式填了 → 面板里说它在用，圆点亮了",
                  "手写（在用）" in card
                  and not slot_is_hidden(mark_icon(card, "query"), "settings-mark-dot"))

            pressed(client, "停用意图", f"/settings/intents/{intent_id}/toggle", {"enabled": "0"})
            check("停用 → 红点", "settings-state-dot is-off" in intents_card(settings_html(client)))
            pressed(client, "启用回来", f"/settings/intents/{intent_id}/toggle", {"enabled": "1"})

            # 不带 connection_id——这正是页面上那个按钮现在发的请求（用账号
            # 默认那个 AI 连接）。假 key，所以断言的是"优雅失败"。
            # ★ 有手写检索式时 `compile_intent_query` **短路**：直接落一条
            # ready 版本装那条手写的，**不调 LLM**（见
            # features/query_planner/service.py 开头那段）。所以这一下是成功的
            # ——第一版断言写成"该失败"，结果是断言错了，不是页面错了。
            r = post(client, f"/settings/intents/{intent_id}/compile", {})
            said = unquote(r.headers.get("location", ""))
            check(f"编译意图（有手写检索式 → 短路，不调 LLM）  [/settings/intents/{intent_id}/compile]",
                  r.status_code == 303 and "编译成功" in said, f"{r.status_code} {said[:120]}")
            check("★ 短路成功 → 行上那个 ! 不该出现",
                  slot_is_hidden(mark_icon(intents_card(settings_html(client)), "query"),
                                 "settings-mark-warn"))

            # 清掉手写检索式，再编译一次——这回真去打那个假端点，该优雅失败
            pressed(client, "清掉手写检索式", f"/settings/intents/{intent_id}/update",
                    {"name": "smoke-intent-2", "question_text": "改过的问题",
                     "lookback_days": "60", "candidate_limit": "10", "query_override": ""})
            r = post(client, f"/settings/intents/{intent_id}/compile", {})
            said = unquote(r.headers.get("location", ""))
            check("编译意图（不带 connection_id，用默认连接；假端点 → 该优雅失败）"
                  f"  [/settings/intents/{intent_id}/compile]",
                  r.status_code == 303 and "编译失败" in said, f"{r.status_code} {said[:120]}")
            check("★ 编译失败之后行上那个 ! 看得见",
                  not slot_is_hidden(mark_icon(intents_card(settings_html(client)), "query"),
                                     "settings-mark-warn"))

            pressed(client, "加定时（不勾启用）", f"/settings/intents/{intent_id}/schedule",
                    {"cron": "0 9 * * 1"})
            card = intents_card(settings_html(client))
            check("★ 定时配了但停着 → 圆点亮 + ! 也亮（它不会自己跑，行上看不出来）",
                  not slot_is_hidden(mark_icon(card, "cron"), "settings-mark-dot")
                  and not slot_is_hidden(mark_icon(card, "cron"), "settings-mark-warn"))
            pressed(client, "勾上启用", f"/settings/intents/{intent_id}/schedule",
                    {"cron": "0 9 * * 1", "enabled": "on"})
            check("★ 勾上之后那个 ! 收起来了",
                  slot_is_hidden(mark_icon(intents_card(settings_html(client)), "cron"),
                                 "settings-mark-warn"))

            card = intents_card(settings_html(client))
            check("★ 两块编辑面板默认都收着（意图本身 / 定时，是两条路由）",
                  all("hidden" in card.split(f'id="{pid}-{intent_id}"')[1][:200]
                      for pid in ("intent-edit", "intent-cron")))
            opened = intents_card(client.get(f"{BASE}/settings?edit=intent-cron-{intent_id}").text)
            check("★ ?edit=intent-cron-<id> 只把定时那一块展开",
                  "hidden" not in opened.split(f'id="intent-cron-{intent_id}"')[1][:200]
                  and "hidden" in opened.split(f'id="intent-edit-{intent_id}"')[1][:200])
            check("★ 「删掉定时」靠 formaction（面板里不能再嵌一个 form）",
                  f'formaction="/settings/intents/{intent_id}/schedule/delete"' in card
                  and "formnovalidate" in card)
            check("★ ＋ 是 ?edit=intent-new 的链接（没 JS 也开得了）",
                  "edit=intent-new" in card)
            check("★ 新建那一块默认收着", "hidden" in card.split('id="intent-new"')[1][:200])

            pressed(client, "删定时", f"/settings/intents/{intent_id}/schedule/delete", {})
            check("定时没了", "还没配定时" in intents_card(settings_html(client)))
            pressed(client, "删意图", f"/settings/intents/{intent_id}/delete", {})
            check("删掉之后页面上没有了",
                  f"/settings/intents/{intent_id}/toggle" not in settings_html(client))

        # ── 8. 浏览器扩展令牌 ───────────────────────────────────────
        print("== 浏览器扩展 ==")
        html = settings_html(client)
        card = extension_card(html)
        check("★ 说明收进 ? 气泡了（正文里没有 prose）",
              "help-pop" in card and '<p class="muted"' not in card)
        check("★ 不再是一张表格（§39.A1：一行一个令牌）",
              "<table" not in card and "list-group list-group-flush" in card)
        check("★ 新建那一块默认收着", "hidden" in card.split('id="tok-new"')[1][:200])
        check("★ ＋ 是 ?edit=tok-new 的链接（没 JS 也开得了）",
              'href="/settings?edit=tok-new#extension"' in card)
        opened = extension_card(client.get(f"{BASE}/settings?edit=tok-new").text)
        check("★ ?edit=tok-new 把新建那一块展开",
              "hidden" not in opened.split('id="tok-new"')[1][:200])

        r = post(client, "/settings/extension/tokens/create", {"name": "smoke-token"})
        check("生成令牌（原地渲染，不重定向）  [/settings/extension/tokens/create]",
              r.status_code == 200, f"回了 {r.status_code}")
        check("★ 明文令牌只在这一次给出来", "ldx_" in r.text or "令牌" in r.text)
        card = extension_card(r.text)
        check("★ 明文摆在列表上面（它这一刻是整页最要紧的东西）",
              card.index("alert-success") < card.index("list-group list-group-flush"))
        card = extension_card(settings_html(client))
        check("计数摘要出来了", "现在有 1 个令牌、可用 1 个" in card)
        check("可用 → 绿点", "settings-state-dot is-on" in card)
        check("★ 刚发的令牌没用过 → 圆点藏着（占位还留着，§39.C3）",
              slot_is_hidden(mark_icon(card, "info"), "settings-mark-dot"),
              card.count("settings-mark-dot"))

        token_ids = re.findall(r"/settings/extension/tokens/(\d+)/revoke", card)
        if check("令牌在列表里", bool(token_ids)):
            r = post(client, f"/settings/extension/tokens/{token_ids[-1]}/revoke", {})
            check("吊销令牌  [/settings/extension/tokens/<id>/revoke]",
                  r.status_code == 303, f"回了 {r.status_code}")
            check("★ 吊销完回到这张卡片（不是弹回页面顶部）",
                  r.headers.get("location", "").endswith("#extension"),
                  r.headers.get("location"))
            card = extension_card(settings_html(client))
            check("已吊销 → 红点", "settings-state-dot is-off" in card)
            check("★ 吊销过的行把「吊销」那个位置留着（不留的话标记会右移，看着是歪的）",
                  'style="visibility:hidden"' in card and "aria-hidden" in card)
            check("吊销过的行上没有能再点的吊销按钮",
                  f"/settings/extension/tokens/{token_ids[-1]}/revoke" not in card)
            check("计数摘要跟着变", "现在有 1 个令牌、可用 0 个" in card)
        # 这条链接在设置页上，但路由挂在 app/api/extension 下（扩展是"第二个
        # 客户端"，§13.1），路径是 /api/extension/dist/download。
        r = client.get(BASE + "/api/extension/dist/download", follow_redirects=False)
        check("扩展 ZIP 能下  [/api/extension/dist/download]",
              r.status_code == 200 and r.headers.get("content-type", "").startswith("application/zip"),
              f"{r.status_code} {r.headers.get('content-type')}")

        # ── 9. 日志 ──────────────────────────────────────────────────
        print("== 日志 ==")
        r = client.get(BASE + "/settings/logs/fragment")
        check("日志片段  [/settings/logs/fragment]",
              r.status_code == 200 and "<html" not in r.text, f"{r.status_code}")
        r = client.get(BASE + "/settings/logs/fragment?log_min_level=ERROR&log_search=zzz")
        check("日志片段带筛选", r.status_code == 200)
        r = client.get(BASE + "/settings/logs/export?log_min_level=ERROR")
        check("导出日志  [/settings/logs/export]", r.status_code == 200, f"{r.status_code}")
        check("★ 整页里没有日志条目（不然 loading 又在为它付费）",
              "log-level-info" not in settings_html(client))

        # ── 10. 标签库 ───────────────────────────────────────────────
        print("== 标签库 ==")
        # 先导一条文献、打两个标签（标签是库内实体，设置页只管标签池本身）
        # 2026-10-27：导入搬到了文库底下（`/l/<slug>-<id>/import`），导到哪个
        # 库由 URL 回答。所以先拿到库地址，再往它底下 POST。
        lib = client.get(BASE + "/library", follow_redirects=True)
        library_url = str(lib.url).replace(BASE, "")
        # 导入走后台任务：分析 → 确认 → 入库，所以 worker 得在跑
        imports = BASE + library_url + "imports"
        one = f"{imports}/{client.post(imports).json()['token']}"
        client.post(one + "/analyse", json={"source": "none", "format": "ris", "text":
            "TY  - JOUR\nTI  - Smoke Settings Paper\nAU  - Smoke, Test\nPY  - 2024///\nER  -\n"})
        for wanted in ("ready", "done"):
            for _ in range(60):
                if client.get(one).json()["state"] == wanted:
                    break
                time.sleep(0.5)
            if wanted == "ready":
                client.post(one + "/start", json={})
        lib = client.get(BASE + library_url, follow_redirects=True)
        work_ids = re.findall(r'class="work-select[^"]*"[^>]*value="(\d+)"', lib.text)
        if check("导进来一条文献", bool(work_ids)):
            work_id = work_ids[0]
            for name in ("smoke-tag-a", "smoke-tag-b"):
                client.post(BASE + f"{library_url}works/{work_id}/tags/add",
                            data={"name": name}, follow_redirects=True)
            page = settings_html(client)
            m = re.search(r'name="library_id" value="(\d+)"', page)
            library_id = m.group(1) if m else library_id
            tag_ids = re.findall(r"/settings/tags/(\d+)/color", page)
            check("标签出现在设置页的标签池里", len(tag_ids) >= 2, f"找到 {len(tag_ids)} 个")
            card = tags_card(page)
            check("★ 说明收进 ? 气泡了（正文里没有 prose）",
                  "help-pop" in card and '<p class="muted"' not in card)
            check("计数摘要出来了", "现在有 2 个标签" in card)
            check("★ 跨行的勾选态没了（原来是勾两个 + 一个合并按钮）",
                  'name="tag_ids"' not in card and "合并选中的标签" not in card)
            # 标签有启停了（2026-10-22），所以**有**状态点和一个启停按钮；
            # 但仍然没有标记图标（没有"点开才看得到"的面板）、也没有 ★
            # （没有"默认标签"这个概念）。
            check("★ 每个标签都有绿点/红点 + 一个启停按钮",
                  card.count("settings-state-dot") >= len(tag_ids)
                  and "/toggle" in card)
            check("★ 没有标记图标、也没有 ★（标签没有要点开的面板，也没有默认标签）",
                  "settings-mark-icon" not in card and "settings-mark-flag" not in card)
            check("颜色点还在（它就是这个标签的长相，不是状态）",
                  "settings-tag-dot" in card)
            check("★ 选库下拉在 card-header 里（这是卡片的作用域，不是某一行的属性）",
                  card.index("tag_library_id=") < card.index("list-group list-group-flush"))
            check("★ AI 那两个按钮在 list-group 外面（对整个标签池的动作）",
                  card.index("/settings/tags/propose-groups")
                  > card.rindex("list-group list-group-flush"))

            if len(tag_ids) >= 2:
                # 三块面板默认都收着，`?edit=` 指名哪一块开哪一块
                row = tag_row(card, tag_ids[0])
                panels = [f"tag-{k}-{tag_ids[0]}" for k in ("color", "merge", "del")]
                check("★ 一行三块面板，默认都收着",
                      all(f'id="{p}"' in row for p in panels)
                      and not any(panel_open(row, p) for p in panels))
                opened = tag_row(
                    tags_card(settings_html(
                        client, query=f"?tag_library_id={library_id}&edit=tag-merge-{tag_ids[0]}")),
                    tag_ids[0])
                check("★ ?edit=tag-merge 只开那一块，另两块还收着",
                      panel_open(opened, f"tag-merge-{tag_ids[0]}")
                      and not panel_open(opened, f"tag-color-{tag_ids[0]}")
                      and not panel_open(opened, f"tag-del-{tag_ids[0]}"))
                opts = opened.split(f'id="tag-into-{tag_ids[0]}"', 1)[1].split("</select>", 1)[0]
                check("★ 合并的目标列表里没有自己",
                      f'value="{tag_ids[1]}"' in opts and f'value="{tag_ids[0]}"' not in opts)

                pressed(client, "改标签颜色", f"/settings/tags/{tag_ids[0]}/color",
                        {"library_id": library_id, "color": "bg-purple-lt"})
                check("颜色存下来了", "bg-purple-lt" in settings_html(client))
                pressed(client, "清空标签颜色", f"/settings/tags/{tag_ids[0]}/color",
                        {"library_id": library_id, "color": ""})

                # ★ 删除是这一页**唯一要勾确认**的那个（§10.4：可撤销的不拦，
                #   不可撤销的拦）。先验"不勾不删"，再真删。
                r = post(client, f"/settings/tags/{tag_ids[1]}/delete",
                         {"library_id": library_id})
                said = unquote(r.headers.get("location", ""))
                check("★ 不勾确认框就不删（而且带着 edit= 回来）",
                      r.status_code == 303 and "error=" in said
                      and f"edit=tag-del-{tag_ids[1]}" in said, f"{r.status_code} {said[:110]}")
                check("★ 真的没删掉", f"/settings/tags/{tag_ids[1]}/color" in settings_html(client))
                pressed(client, "勾了确认再删", f"/settings/tags/{tag_ids[1]}/delete",
                        {"library_id": library_id, "confirm": "true"})
                check("★ 这回删掉了",
                      f"/settings/tags/{tag_ids[1]}/color" not in settings_html(client))

                # 行级「合并到…」：再打两个标签，把一个并进另一个
                for name in ("smoke-tag-c", "smoke-tag-d"):
                    client.post(BASE + f"{library_url}works/{work_id}/tags/add",
                                data={"name": name}, follow_redirects=True)
                page = settings_html(client)
                ids2 = re.findall(r"/settings/tags/(\d+)/color", page)
                if check("又打了两个标签", len(ids2) >= 2, f"{len(ids2)} 个"):
                    src_id, dst_id = ids2[-2], ids2[-1]
                    r = post(client, f"/settings/tags/{src_id}/merge-into",
                             {"library_id": library_id, "into_tag_id": src_id})
                    said = unquote(r.headers.get("location", ""))
                    check("★ 合并到自己被拒（而且带着 edit= 回来）",
                          r.status_code == 303 and "error=" in said
                          and f"edit=tag-merge-{src_id}" in said, f"{r.status_code} {said[:110]}")
                    pressed(client, "合并到…（留空 = 用目标的名字）",
                            f"/settings/tags/{src_id}/merge-into",
                            {"library_id": library_id, "into_tag_id": dst_id, "target_name": ""})
                    page = settings_html(client)
                    check("★ 源标签没了、目标还在",
                          f"/settings/tags/{src_id}/color" not in page
                          and f"/settings/tags/{dst_id}/color" in page)

                pressed(client, "合并标签（只选一个 → 该报错不该崩）", "/settings/tags/merge",
                        {"library_id": library_id, "tag_ids": [tag_ids[0]], "target_name": "x"})
                page = settings_html(client)
                remaining = re.findall(r"/settings/tags/(\d+)/color", page)
                pressed(client, "合并标签（N 个，AI 提案走的那条路由）", "/settings/tags/merge",
                        {"library_id": library_id, "tag_ids": remaining[:2],
                         "target_name": "smoke-merged"})
                check("合并生效了", "smoke-merged" in settings_html(client))
            for label, path in (("AI 建议分组（片段）", "/settings/tags/propose-groups"),
                                ("AI 找重复（片段）", "/settings/tags/propose-duplicates")):
                r = post(client, path, {"library_id": library_id, "fragment": "true"})
                check(f"{label}  [{path}]",
                      r.status_code == 200 and "<html" not in r.text, f"{r.status_code}")
            for label, path in (("AI 建议分组（整页，没 JS 那条路）", "/settings/tags/propose-groups"),):
                r = post(client, path, {"library_id": library_id})
                check(f"{label}  [{path}]", r.status_code == 200, f"{r.status_code}")
            r = post(client, "/settings/tags/propose-groups",
                     {"library_id": "999999", "fragment": "true"})
            check("★ 别人的 library_id → 404，不是 500", r.status_code == 404, f"{r.status_code}")

        # ── 10a. 标签分组 ────────────────────────────────────────────
        print("== 标签分组 ==")
        page = settings_html(client)
        gcard = tag_groups_card(page)
        check("★ 说明收进 ? 气泡了（正文里没有 prose）",
              'class="help-pop' in gcard and '<p class="muted">' not in gcard)
        check("空状态说还没有分组 + 指向那个 ＋",
              "这个文库还没有分组" in gcard and "＋ 加一个分组" in gcard)
        check("★ 没有标记图标、也没有 ★（分组没有要点开的面板，也没有默认组）",
              "settings-mark-icon" not in gcard and "★" not in gcard)
        check("新建那一块默认收着", not panel_open(gcard, "grp-edit-0"))
        # 这一条要等下面真建出一个分组之后才断言得了——空状态上一行都没有，
        # 所以"没有状态点"是永远成立的（= 一条永远通过的检查）。
        opened = tag_groups_card(settings_html(client, query="?edit=grp-edit-0"))
        check("?edit=grp-edit-0 把它打开", panel_open(opened, "grp-edit-0"))

        gid = None
        if library_id:
            pressed(client, "加一个分组", "/settings/tag-groups",
                    {"library_id": library_id, "name": "smoke-物种"})
            pressed(client, "再加一个分组", "/settings/tag-groups",
                    {"library_id": library_id, "name": "smoke-方法"})
            page = settings_html(client)
            gcard = tag_groups_card(page)
            ids = re.findall(r"/settings/tag-groups/(\d+)/move", gcard)
            if check("两个分组都在", len(ids) == 2, f"找到 {len(ids)} 个"):
                gid, gid2 = ids
                check("计数摘要出来了", "现在有 2 个分组" in gcard)
                check("顺序就是建的顺序",
                      gcard.index("smoke-物种") < gcard.index("smoke-方法"))
                check("★ 每个分组都有绿点/红点 + 一个启停按钮",
                      gcard.count("settings-state-dot") >= 2
                      and f"/settings/tag-groups/{gid}/toggle" in gcard)

                # 一行两块面板，`?edit=` 指名哪一块开哪一块
                row = group_row(gcard, gid)
                check("一行两块面板、默认都收着",
                      not panel_open(row, f"grp-edit-{gid}")
                      and not panel_open(row, f"grp-del-{gid}"))
                row = group_row(tag_groups_card(
                    settings_html(client, query=f"?edit=grp-del-{gid}")), gid)
                check("?edit= 只开指定那一块",
                      panel_open(row, f"grp-del-{gid}")
                      and not panel_open(row, f"grp-edit-{gid}"))

                # 改名
                pressed(client, "改分组名", f"/settings/tag-groups/{gid}",
                        {"library_id": library_id, "name": "smoke-模式生物"})
                check("改名生效了", "smoke-模式生物" in settings_html(client))

                # 空名字被拒，而且那一行还开着（§39.D6）
                r = post(client, f"/settings/tag-groups/{gid}",
                         {"library_id": library_id, "name": "  "})
                said = unquote(r.headers.get("location", ""))
                check("★ 空名字被拒、带着 edit= 回来",
                      r.status_code == 303 and "error=" in said
                      and f"edit=grp-edit-{gid}" in said, f"{r.status_code} {said[:110]}")

                # 撞名被拒
                r = post(client, f"/settings/tag-groups/{gid2}",
                         {"library_id": library_id, "name": "smoke-模式生物"})
                check("★ 撞名被拒（303 带 error，不是 500）",
                      r.status_code == 303 and "error=" in unquote(r.headers.get("location", "")),
                      f"{r.status_code}")

                # 调序：下移 / 上移 / 到头了幂等 / 不认识的方向
                pressed(client, "下移一位", f"/settings/tag-groups/{gid}/move",
                        {"library_id": library_id, "direction": "down"})
                gcard = tag_groups_card(settings_html(client))
                check("★ 下移真的换了位置",
                      gcard.index("smoke-方法") < gcard.index("smoke-模式生物"))
                pressed(client, "上移回来", f"/settings/tag-groups/{gid}/move",
                        {"library_id": library_id, "direction": "up"})
                gcard = tag_groups_card(settings_html(client))
                check("上移回来恢复原序",
                      gcard.index("smoke-模式生物") < gcard.index("smoke-方法"))
                r = post(client, f"/settings/tag-groups/{gid}/move",
                         {"library_id": library_id, "direction": "up"})
                check("★ 已经在最上面还点上移（幂等，不该报错）",
                      r.status_code == 303 and "error=" not in r.headers.get("location", ""),
                      f"{r.status_code}")
                r = post(client, f"/settings/tag-groups/{gid}/move",
                         {"library_id": library_id, "direction": "sideways"})
                check("★ 不认识的方向被拒（303 带 error，不是 500）",
                      r.status_code == 303 and "error=" in unquote(r.headers.get("location", "")),
                      f"{r.status_code}")

                # 标签行上那个「分组」：指派 → 行上出现灰字，清空 → 回未分组
                tids = re.findall(r"/settings/tags/(\d+)/color", settings_html(client))
                if check("标签池里还有标签可指派", bool(tids), f"{len(tids)} 个"):
                    tid = tids[0]
                    row = tag_row(tags_card(settings_html(client)), tid)
                    check("标签行上有「分组」那块面板",
                          f'data-edit-panel="tag-group-{tid}"' in row
                          and not panel_open(row, f"tag-group-{tid}"))
                    pressed(client, "把一个标签放进分组", f"/settings/tags/{tid}/groups",
                            {"library_id": library_id, "group_ids": gid})
                    page = settings_html(client)
                    check("★ 行上出现了组名",
                          "· smoke-模式生物" in tag_row(tags_card(page), tid))
                    check("未分组计数跟着减了",
                          "个标签还没分组" in tag_groups_card(page))
                    # ★ 多对多（2026-10-22）：那块面板是复选框，而且**传全集**
                    row = tag_row(tags_card(page), tid)
                    check("★ 是 name=\"group_ids\" 的复选框，不是单选下拉",
                          'name="group_ids"' in row and 'name="group_id"' not in row)
                    # ★ 一个标签同时属于两个组：行上两个名字都在
                    pressed(client, "同时放进两个分组", f"/settings/tags/{tid}/groups",
                            {"library_id": library_id, "group_ids": [gid, gid2]})
                    head = tag_row(tags_card(settings_html(client)), tid).split(
                        'class="settings-edit"', 1)[0]
                    check("★ 行上两个组名都在",
                          "smoke-模式生物" in head and "smoke-方法" in head, head[-120:])
                    # ★ "退出所有分组" = **一个 group_ids 都不发**（勾选框全不勾
                    # 时浏览器就是这么发的）。发一个空串会 422，而那条路是用户
                    # 点得到的——所以这里不能图省事发空串。
                    pressed(client, "★ 退出所有分组（不发 group_ids，不是 422）",
                            f"/settings/tags/{tid}/groups",
                            {"library_id": library_id})
                    check("行上那句灰字没了",
                          "· smoke-模式生物"
                          not in tag_row(tags_card(settings_html(client)), tid))
                    r = post(client, f"/settings/tags/{tid}/groups",
                             {"library_id": library_id, "group_ids": "999999"})
                    check("★ 别人的 group_id → 404，不是 500",
                          r.status_code == 404, f"{r.status_code}")

                    # AI 提案点「确认分组」走的那条（片段回标签池那一块）
                    r = post(client, "/settings/tag-groups/apply",
                             {"library_id": library_id, "tag_ids": [tid],
                              "target_name": "smoke-来自提案", "fragment": "true"})
                    check("★ 确认分组回的是标签池那一块（不是整页）",
                          r.status_code == 200 and '<div id="tag-pool">' in r.text
                          and "<html" not in r.text, f"{r.status_code}")
                    check("提案建出来的组和手建的一样是普通分组",
                          "smoke-来自提案" in tag_groups_card(settings_html(client)))
                    r = post(client, "/settings/tag-groups/apply",
                             {"library_id": library_id, "tag_ids": [tid],
                              "target_name": "  ", "fragment": "true"})
                    check("★ 没名字的提案回 400 + 一句话（不是整页、不是 500）",
                          r.status_code == 400 and "<html" not in r.text, f"{r.status_code}")

                # 删除：不勾确认不删，勾了才删、而且标签留着
                r = post(client, f"/settings/tag-groups/{gid}/delete",
                         {"library_id": library_id})
                said = unquote(r.headers.get("location", ""))
                check("★ 删分组不勾确认就不删（带着 edit= 回来）",
                      r.status_code == 303 and "error=" in said
                      and f"edit=grp-del-{gid}" in said, f"{r.status_code} {said[:110]}")
                check("真的没删掉", "smoke-模式生物" in tag_groups_card(settings_html(client)))
                before_tags = len(re.findall(r"/settings/tags/(\d+)/color", settings_html(client)))
                pressed(client, "勾了确认再删", f"/settings/tag-groups/{gid}/delete",
                        {"library_id": library_id, "confirm": "true"})
                page = settings_html(client)
                check("删掉了", "smoke-模式生物" not in tag_groups_card(page))
                check("★ 删组不删标签",
                      len(re.findall(r"/settings/tags/(\d+)/color", page)) == before_tags,
                      f"{before_tags} → {len(re.findall(r'/settings/tags/(\d+)/color', page))}")

        r = post(client, "/settings/tag-groups", {"library_id": "999999", "name": "x"})
        check("★ 别人的 library_id → 404，不是 500", r.status_code == 404, f"{r.status_code}")

        # ── 10b. AI 点评模板（一行 = 一个模板，建多条、选多条）──────────
        # 空状态：给的是几句**示例描述（纯文字）**，不是「用推荐模板填一份」按钮
        # ——那个和它背后那套 DEFAULT_TEMPLATES / 第一次点评自动填，2026-10-21
        # 一起删了（用户："现在不是使用自然语言描述加 ai 生成模式了么"）。
        html = settings_html(client)
        check("空状态说还没有模板", "还没有模板" in html)
        check("★ 说明文字收进了 `?` 气泡（不再铺在卡片正文里）",
              'class="help-pop' in html and "help-pop-panel" in html)
        check("★ 「用推荐模板填一份」已经没了", "用推荐模板填一份" not in html)
        check("空状态给了示例描述", "一段话读完就知道要不要打开原文" in html)
        r = post(client, "/settings/ai-review-templates/seed", {})
        # 那条路由没了之后 /seed 落到 `/{template_id}` 上，"seed" 不是 int → 422。
        # 关键是**不是 200/303**（= 还有一条路由在接它）。
        check("★ seed 这条路由真的没了", r.status_code == 422, f"{r.status_code}")

        default_names = ["速读卡", "方法学审稿", "对我的用处"]
        for name in default_names:
            pressed(client, f"建模板「{name}」", "/settings/ai-review-templates",
                    {"name": name, "description": f"我想要一段{name}"})
        check("三个模板都在", all(name in settings_html(client) for name in default_names))
        check("描述回填了", "我想要一段速读卡" in settings_html(client))
        check("计数出来了", "现在有 3 个、勾中 3 个" in settings_html(client))

        pressed(client, "加一个模板", "/settings/ai-review-templates",
                {"name": "冒烟测试模板", "instruction": "随便写一句"})
        check("加完是 4 个", "现在有 4 个、勾中 4 个" in settings_html(client))

        # 只填描述、不填要求：也必须能存下来（点评时拿描述当要求用）
        pressed(client, "只填描述加一个模板", "/settings/ai-review-templates",
                {"name": "只有描述的模板", "description": "我想要一段只有结论的点评"})
        check("★ 只填描述也存下来了", "我想要一段只有结论的点评" in settings_html(client))

        # 两个都空：拒（303 带 error，不是 500）
        r = post(client, "/settings/ai-review-templates", {"name": "两个都空"})
        check("★ 描述和要求都空被拒", r.status_code == 303
              and "error=" in r.headers.get("location", ""), f"{r.status_code}")

        # 同名再加一次：要被拒，而且是"带 error 的 303"不是 500
        r = post(client, "/settings/ai-review-templates",
                 {"name": "冒烟测试模板", "instruction": "x"})
        check("★ 同名模板被拒（303 带 error，不是 500）",
              r.status_code == 303 and "error=" in r.headers.get("location", ""),
              f"{r.status_code}")

        # ★ **上限从页面上读，不写死**。`MAX_TEMPLATES` 是会动的产品数字
        # （§36 是 12、§37 降到 6、§38 又回到 12），写死的话每次改都要来修这个
        # 脚本——而一个会因为改了个数字就假报警的冒烟脚本比没有更坏。
        cap = int(re.search(r"最多 (\d+) 个", settings_html(client)).group(1))
        now = int(re.search(r"现在有 (\d+) 个", settings_html(client)).group(1))
        for n in range(now + 1, cap + 1):
            pressed(client, f"加到第 {n} 个", "/settings/ai-review-templates",
                    {"name": f"第 {n} 个", "instruction": "x"})
        check(f"加到上限（{cap} 个）",
              f"现在有 {cap} 个、勾中 {cap} 个" in settings_html(client))
        r = post(client, "/settings/ai-review-templates",
                 {"name": "超上限的那一个", "instruction": "x"})
        check("★ 超上限被拒，不是 500", r.status_code == 303
              and "error=" in r.headers.get("location", ""), f"{r.status_code}")

        # 新建是**按 ＋ 才展开的那一块**（面板 id = tpl-edit-0），不是一条一直
        # 摊在卡片底下的横排表单。
        html = settings_html(client)
        check("★ 新建那一块默认收着", "hidden" in html.split('id="tpl-edit-0"')[1][:200])
        check("★ ＋ 是 ?edit=tpl-edit-0 的链接（没 JS 也开得了）",
              'href="/settings?edit=tpl-edit-0#ai-review"' in html)
        opened = client.get(f"{BASE}/settings?edit=tpl-edit-0").text
        check("★ ?edit=tpl-edit-0 把新建那一块展开",
              "hidden" not in opened.split('id="tpl-edit-0"')[1][:200])
        r = post(client, "/settings/ai-review-templates", {"name": "建失败的"})
        check("★ 建失败了那一块还开着", "edit=tpl-edit-0" in r.headers.get("location", ""),
              r.headers.get("location", ""))

        template_ids = re.findall(r'action="/settings/ai-review-templates/(\d+)"',
                                  settings_html(client))
        check("页面上能拿到模板 id", bool(template_ids))
        if template_ids:
            first_id = template_ids[0]
            last_id = template_ids[-1]
            # 启停现在是一个按钮（标签跟着状态翻），不是一个勾选框。
            pressed(client, "停用一个模板",
                    f"/settings/ai-review-templates/{first_id}/toggle",
                    {"enabled": "0"})
            check("停用后计数变了",
                  f"现在有 {cap} 个、勾中 {cap - 1} 个" in settings_html(client))
            # 启用/停用是一个绿点/红点，颜色是唯一的视觉区别，所以
            # title/aria-label 必须把话说全——这里断言的就是那两样。
            html = settings_html(client)
            check("行上出现红点（已停用）", "settings-state-dot is-off" in html)
            check("红点有说明文字（色弱/读屏/黑白截图只剩这个）", "已停用" in html)
            pressed(client, "启用回来",
                    f"/settings/ai-review-templates/{first_id}/toggle",
                    {"enabled": "1"})
            html = settings_html(client)
            check(f"启用回来之后又是 {cap}",
                  f"现在有 {cap} 个、勾中 {cap} 个" in html)
            check("绿点回来了", "settings-state-dot is-on" in html)

            # ★ 行内编辑面板只发名字/描述/要求三个字段。要是 `enabled` /
            # `sort_order` 写成 Form(False)/Form(0)，这一下会把它悄悄停用并挪到
            # 最前面——用户只改了个名字，什么提示都没有。
            pressed(client, "改一个模板（只发三个字段）",
                    f"/settings/ai-review-templates/{first_id}",
                    {"name": default_names[0], "description": "改过的描述",
                     "instruction": "用一句话说结论"})
            after_edit = settings_html(client)
            check("★ 存编辑没有悄悄停用它",
                  f"现在有 {cap} 个、勾中 {cap} 个" in after_edit)
            check("★ 存编辑没有悄悄把它挪到最前面",
                  re.findall(r'action="/settings/ai-review-templates/(\d+)"',
                             after_edit) == template_ids)

            # 调顺序：⇅ 两个按钮，一个表单靠 name=direction 区分
            pressed(client, "下移一位", f"/settings/ai-review-templates/{first_id}/move",
                    {"direction": "down"})
            moved = re.findall(r'action="/settings/ai-review-templates/(\d+)"',
                               settings_html(client))
            check("★ 下移真的换了位置", moved[0] == template_ids[1])
            pressed(client, "上移回来", f"/settings/ai-review-templates/{first_id}/move",
                    {"direction": "up"})
            check("上移回来恢复原序",
                  re.findall(r'action="/settings/ai-review-templates/(\d+)"',
                             settings_html(client)) == template_ids)
            pressed(client, "已经在最上面还点上移（幂等，不该报错）",
                    f"/settings/ai-review-templates/{first_id}/move", {"direction": "up"})
            r = post(client, f"/settings/ai-review-templates/{first_id}/move",
                     {"direction": "sideways"})
            check("★ 不认识的方向被拒（303 带 error，不是 500）",
                  r.status_code == 303 and "error=" in r.headers.get("location", ""),
                  f"{r.status_code}")

            # 把要求清空、只留描述：合法（校验的是改完之后那一对）
            pressed(client, "清掉要求只留描述", f"/settings/ai-review-templates/{first_id}",
                    {"name": default_names[0], "description": "只留描述试试",
                     "instruction": ""})
            check("★ 清掉要求只留描述是合法的", "只留描述试试" in settings_html(client))
            r = post(client, f"/settings/ai-review-templates/{first_id}",
                     {"name": default_names[0], "description": "", "instruction": ""})
            check("★ 两个都清空被拒", r.status_code == 303
                  and "error=" in r.headers.get("location", ""), f"{r.status_code}")
            check("★ 存失败了那一行还开着（错误提示在页面顶部，卡片在中间）",
                  f"edit=tpl-edit-{first_id}" in r.headers.get("location", ""),
                  r.headers.get("location", ""))

            # 行内编辑面板默认是收起的；`?edit=` 才展开（没 JS 那条路）
            collapsed = settings_html(client)
            opened = client.get(f"{BASE}/settings?edit=tpl-edit-{first_id}").text
            marker = f'id="tpl-edit-{first_id}"'
            check("★ 编辑面板默认收起",
                  "hidden" in collapsed.split(marker)[1][:200])
            check("★ ?edit= 把那一行展开",
                  "hidden" not in opened.split(marker)[1][:200])

            pressed(client, "删掉一个模板", f"/settings/ai-review-templates/{last_id}/delete", {})
            check(f"删完是 {cap - 1} 个",
                  f"现在有 {cap - 1} 个、勾中 {cap - 1} 个" in settings_html(client))
            r = post(client, "/settings/ai-review-templates/999999/delete", {})
            check("★ 别人/不存在的模板 → 404，不是 500", r.status_code == 404, f"{r.status_code}")

            # 「用 AI 写要求」：这个账号没配 AI 连接，所以验的是**优雅失败**
            # （一句人能看懂的话 + 400），不是 500 也不是挂住。
            r = post(client, "/settings/ai-review-templates/compile",
                     {"template_id": first_id, "name": default_names[0],
                      "description": "我想要一段速读", "fragment": "true"})
            check("★ 编译：没配 AI 连接 → 400 + 一句话，不是 500",
                  r.status_code == 400 and "AI" in r.text, f"{r.status_code} {r.text[:80]}")
            r = post(client, "/settings/ai-review-templates/compile",
                     {"template_id": "0", "name": "x", "description": "  ",
                      "fragment": "true"})
            check("编译：描述是空的也不能 500", r.status_code == 400, f"{r.status_code}")
            r = post(client, "/settings/ai-review-templates/compile",
                     {"template_id": "999999", "description": "人话", "fragment": "true"})
            check("★ 编译别人/不存在的模板 → 404", r.status_code == 404, f"{r.status_code}")

        # 要求是谁写的：✍ = 手写，✨ = AI 生成，圆点 = 这一块有内容
        check("★ 手写的要求挂 ✍ 不挂 ✨", 'aria-label="手写的要求"' in html)
        check("★ 没有 AI 生成过就不该说是 AI 写的",
              'aria-label="AI 生成的要求"' not in html)
        # 上面已经加到上限了，先腾一个位子再建这条测来源标记的。
        html = settings_html(client)
        spare = re.findall(r'action="/settings/ai-review-templates/(\d+)"', html)[-1]
        pressed(client, "腾一个位子", f"/settings/ai-review-templates/{spare}/delete", {})
        pressed(client, "存一条「AI 生成」的要求", "/settings/ai-review-templates",
                {"name": "AI 写的", "description": "我想要一段速读",
                 "instruction": "AI 生成的要求", "instruction_from_description": "我想要一段速读"})
        html = settings_html(client)
        check("★ AI 生成的要求挂 ✨", 'aria-label="AI 生成的要求"' in html)
        check("内容圆点出来了", "settings-mark-dot" in html)
        # 名字别叫 `ai_id`——那是 **AI 连接**的 id，最后一节要用它去删连接。
        ai_tpl_id = re.findall(r'action="/settings/ai-review-templates/(\d+)"', html)[-1]
        pressed(client, "改描述（让那段要求过期）", f"/settings/ai-review-templates/{ai_tpl_id}",
                {"name": "AI 写的", "description": "我其实想要方法学审稿",
                 "instruction": "AI 生成的要求", "instruction_from_description": "我想要一段速读"})
        html = settings_html(client)
        check("★ 描述改了 → 图标上那个 ! 看得见", not warn_is_hidden(html, ai_tpl_id))
        check("★ 按钮改口叫「重新生成」", "✨ 重新生成要求" in html)
        pressed(client, "手改要求（来源清空）", f"/settings/ai-review-templates/{ai_tpl_id}",
                {"name": "AI 写的", "description": "我其实想要方法学审稿",
                 "instruction": "我自己改过了", "instruction_from_description": ""})
        html = settings_html(client)
        check("★ 手改过之后不再声称是 AI 写的",
              'aria-label="AI 生成的要求"' not in html)
        check("★ 手改过之后那个 ! 也收起来了", warn_is_hidden(html, ai_tpl_id))
        pressed(client, "删掉这条测试用的", f"/settings/ai-review-templates/{ai_tpl_id}/delete", {})

        # ── 10c. AI 标签语言 ─────────────────────────────────────────
        check("默认选中英文", '<option value="en" selected>' in settings_html(client))
        pressed(client, "标签语言改中文", "/settings/tags/language", {"language": "zh"})
        check("改成中文了", '<option value="zh" selected>' in settings_html(client))
        r = post(client, "/settings/tags/language", {"language": "klingon"})
        check("★ 不认识的语言被拒（303 带 error，不是存进去）",
              r.status_code == 303 and "error=" in r.headers.get("location", ""),
              f"{r.status_code}")
        pressed(client, "标签语言改回英文", "/settings/tags/language", {"language": "en"})

        # ── 11. AI 连接删掉（放最后，前面几项要用它） ────────────────
        if ai_id:
            pressed(client, "删除 AI 连接", f"/settings/ai-profiles/{ai_id}/delete", {})

        # ── 12. 清日志放最后（它会清掉上面所有操作留下的日志） ──────
        pressed(client, "清空日志", "/settings/logs/clear", {})

    failed = [r for r in RESULTS if not r[0]]
    print(f"\n==== {len(RESULTS) - len(failed)} / {len(RESULTS)} 通过 ====")
    for _, label, detail in failed:
        print(f"  FAIL {label} — {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
