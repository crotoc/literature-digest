"""标签颜色：一份调色板 + "自定义优先、否则按名字 hash"这条解析规则。

放 `app/shell` 而不是某一个页面里，因为**两个页面都要用它**：文献库页侧栏/卡片
上渲染颜色，设置页的「标签库」那一块让用户选颜色。而跨 page 模块 import 是架构
硬约束禁止的（`scripts/lint.sh` 规则 5 那一带），各抄一份必然漂——调色板一边加
了颜色另一边没加，用户在设置页选的色在文献库页就显示不出来。

不放 `caps/`：caps 是不认识任何上层概念的通用能力，而这里全是 Tabler 的 CSS
类名，是**展示层**的知识。也不放 `domain/tags`：那一层连 CSS 是什么都不该知道，
它只负责把用户选的字符串原样存下来（见 `domain/tags.set_tag_color` 的 docstring）。
"""

from __future__ import annotations

import zlib

#: 固定调色板，取 Tabler 自带的 `bg-*-lt` 徽标配色——和卡片上已经在用的
#: `bg-blue-lt`/`bg-green-lt` 是同一套，不引入新的样式语言。
TAG_COLOR_PALETTE = (
    "bg-blue-lt", "bg-green-lt", "bg-red-lt", "bg-orange-lt", "bg-yellow-lt",
    "bg-lime-lt", "bg-teal-lt", "bg-cyan-lt", "bg-purple-lt", "bg-pink-lt",
)

#: 给设置页的颜色选择器用：类名 → 中文色名。顺序和 `TAG_COLOR_PALETTE` 一致。
TAG_COLOR_LABELS = {
    "bg-blue-lt": "蓝", "bg-green-lt": "绿", "bg-red-lt": "红",
    "bg-orange-lt": "橙", "bg-yellow-lt": "黄", "bg-lime-lt": "青绿",
    "bg-teal-lt": "蓝绿", "bg-cyan-lt": "青", "bg-purple-lt": "紫",
    "bg-pink-lt": "粉",
}


def default_tag_color_class(name: str) -> str:
    """按标签名算一个**固定**的颜色——没自定义时用它。

    用 `crc32(name)` 而不是内置 `hash()`：后者的字符串哈希是跨进程随机化的
    （`PYTHONHASHSEED`），同一个标签名重启服务之后会跳色。
    """
    return TAG_COLOR_PALETTE[zlib.crc32(name.encode()) % len(TAG_COLOR_PALETTE)]


def tag_color_class(name: str, color: str = "") -> str:
    """这个标签该用哪个 CSS 类：自定义的优先，没有（或者不认识）就按名字 hash。

    **不认识的值一律退回默认配色**，不原样塞进 `class` 属性里：`domain/tags`
    刻意不校验色值（它不认识 CSS），所以拦在这里是唯一的一道。旧数据、手改过
    的数据库、以后从调色板里删掉的颜色，都会落到这条路上——页面不会因此坏掉，
    只是显示成默认色。
    """
    return color if color in TAG_COLOR_PALETTE else default_tag_color_class(name)
