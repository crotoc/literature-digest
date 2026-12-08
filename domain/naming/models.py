"""domain/naming 的 ORM 模型：附件命名模板。

**一行 = 一条命名模板**（名字 + 一条方括号 pattern），一个账号可以有多条，
**最多一条生效**（`is_active`）。一条都不生效就是"保留上传时的原始文件名"
——那是这个功能原来的默认值，现在它是列表里的一个合法状态，不是一个空字符串。

**为什么不是 `domain/connections` 的又一个 `kind`**：命名模板不是"连接"
（没有外部端点、没有凭据、没有"连通吗"这回事）。往那个 `kind` 列上塞一个
不是连接的东西，就是把一张表当万能表用——而那张表回答的问题是"这个账号有哪些
对外连接"（§45.0 的尺子：一张表回答恰好一个问题）。

**为什么不留在 `domain/settings`**：那是 key → 一个值。用户要的是"添加多条，
然后启用一条"（2026-10-22），一个 key 装不下一张列表。

**为什么没有 `enabled`**：`enabled`（这条能不能用）和 `is_active`（用的是哪条）
在这张表上是**同一个问题**——一条"启用着但没生效"的命名模板什么也不做，和
"没生效"没有任何区别。机构代理那边两列都要，是因为那边"生效"有退路（停用生效
那条会退到别的启用着的那条）；这里没有退路也不该有：退到"随便另一条"去给文件
改名，不是任何人想要的（§39.G1 讲的是两件事要两种标记，前提是真有两件事）。

**为什么没有 `sort_order`**：几条之间互不影响，顺序不改变任何行为，所以卡片上
也没有 ↑↓（§39.B2 那一排按钮是模板不是清单）。列表按 id = 加进来的顺序，
这是最不让人意外的那个。

只有本模块的 service.py 能 import 这里的东西。`account_id` 是跨 domain 的引用，
刻意不建数据库外键，约定见 `domain/libraries/README.md`。
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class NamingTemplate(Base):
    __tablename__ = "naming_templates"
    #: 同名两条在列表上分不清谁是谁，而"生效的是哪条"正是靠人看名字认的。
    __table_args__ = (UniqueConstraint("account_id", "name", name="uq_naming_template_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK

    #: 这条模板叫什么（"按作者年份" / "按期刊"）。给人认的，不参与渲染。
    name: Mapped[str] = mapped_column(String(200))
    #: 方括号 pattern，如 `[firstauthor]_[year]_[title:40]`。
    #:
    #: **本模块不校验它**：合法的占位有哪些取决于"上传时能填出哪些值"，那是
    #: `features/uploading` 的业务知识（它拿 `caps/bibformats.NAMING_KEYS` 当
    #: 白名单）。这里只管存一个字符串——和 `domain/connections` 存
    #: `config_json` 不懂里面是什么、由 `features/fulltext` 校验 `$@` 是同一个
    #: 分工。
    pattern: Mapped[str] = mapped_column(Text)

    #: `pattern` 给正文 PDF，这一条给其他附件（补充材料等）。空 = 其他附件保留原始文件名。
    other_pattern: Mapped[str] = mapped_column(Text, default="", server_default="")

    #: 生效的那一条。**一个账号最多一行是 True**（`set_active` 会把别的降下来）。
    #: 全是 False 是合法且有意义的状态 = 保留原始文件名。
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(insert_default=_utcnow, onupdate=_utcnow)
