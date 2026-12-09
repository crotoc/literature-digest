"""设置页的 tab 清单：左菜单画什么、每个 tab 的网址、老的 `#锚点` 属于哪个 tab。

放在 shell 是因为有两个页面模块要画同一份菜单：`app/pages/settings`（大部分 tab）和
`app/pages/backups`（「备份与迁移」这一个 tab），而页面模块之间不许互相 import。
布局模板是 `templates/settings_layout.html`。
"""

from __future__ import annotations

#: 分组只是为了让菜单扫得过来。每一项 = (tab id, 菜单文字)。
SETTINGS_TAB_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "AI",
        (
            ("ai", "AI 模型连接"),
            # 这一项下面两张卡片：点评模板（`#ai-review`）和标签模板（`#ai-tag-templates`）。
            ("ai-review", "AI 模板"),
            # 「标签库」+「标签分组」两张卡片，共用同一个"操作哪个库"的作用域。
            ("tags", "标签库"),
            ("intents", "研究意图"),
        ),
    ),
    (
        "取全文",
        (
            ("extension", "浏览器扩展"),
            ("proxy", "机构代理"),
            ("sources", "数据源凭据"),
        ),
    ),
    (
        "文献",
        (
            ("citation", "引用样式"),
            ("naming", "附件命名"),
        ),
    ),
    (
        "其他",
        (
            ("mail", "邮件发送"),
            ("telegram", "推送与 Telegram"),
            ("drives", "网盘"),
            ("backups", "备份与迁移"),
            ("logs", "日志"),
        ),
    ),
)

SETTINGS_TAB_IDS: tuple[str, ...] = tuple(
    tab_id for _, tabs in SETTINGS_TAB_GROUPS for tab_id, _ in tabs
)

DEFAULT_SETTINGS_TAB = SETTINGS_TAB_IDS[0]

#: 由别的页面模块渲染、有自己网址的 tab。
_OWN_URL = {"backups": "/backups", "drives": "/drives"}

#: 页面上的锚点（卡片 id）→ 它在哪个 tab。tab id 本身也是锚点。
ANCHOR_TABS: dict[str, str] = {
    **{tab_id: tab_id for tab_id in SETTINGS_TAB_IDS},
    "ai-tag-templates": "ai-review",
    "tag-groups": "tags",
    "telegram-bot": "telegram",
}


def tab_url(tab_id: str) -> str:
    return _OWN_URL.get(tab_id, f"/settings?tab={tab_id}")


def menu_context(active_tab: str) -> dict:
    """`settings_layout.html` 要的上下文。"""
    return {
        "active_nav": "settings",
        "active_tab": active_tab,
        "settings_tab_groups": SETTINGS_TAB_GROUPS,
        "settings_tab_url": tab_url,
        # 老链接只带 `#mail`（片段不发给服务端），浏览器端靠这张表跳到对的 tab
        "settings_anchor_urls": {anchor: tab_url(tab) for anchor, tab in ANCHOR_TABS.items()},
        "settings_anchor_tabs": ANCHOR_TABS,
    }
