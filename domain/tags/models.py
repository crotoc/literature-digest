"""domain/tags 的 ORM 模型：库内扁平标签池 + work↔tag 多对多关联。

只有本模块的 service.py 能 import 这里的东西。跨 domain 的引用（`library_id`、
`WorkTag.work_id`）刻意不建数据库外键，约定见
`domain/libraries/README.md`「`LibraryMember.account_id` 刻意不是数据库外键」
一节；`WorkTag.tag_id` 在本模块内部，是真 FK。
"""

from datetime import UTC, datetime

from sqlalchemy import Boolean, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from infra.db import Base


def _utcnow() -> datetime:
    """朴素（无 tzinfo）UTC 时间——原因见 domain/accounts/models.py 同名函数的
    docstring。"""
    return datetime.now(UTC).replace(tzinfo=None)


class TagGroup(Base):
    """库内的标签分桶。

    **一个标签可以属于多个组**（`TagGroupMember` 这张关系表），理由写在那个类
    上面。

    **刻意没有** `slug`（那是另一轮的事）和 `color`（颜色那一维归标签自己）。

    ★ 加 `enabled` 这一列推翻了 2026-10-21 写在这里的一条判断。原话是"'不用了'
    就是删掉它"，理由是删组不删标签。**那条理由不成立**：删组会把**成员关系**
    丢掉（组里二十个标签全回到未分组，要一个个点回去），所以它是不可逆的；而
    "这个桶我先不用了"需要一个可逆的表达。这正是 `Tag.enabled` 和删标签之间的
    同一个区别。
    """

    __tablename__ = "tag_groups"
    __table_args__ = (UniqueConstraint("library_id", "name", name="uq_tag_group_library_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    name: Mapped[str] = mapped_column(String(100))
    sort_order: Mapped[int] = mapped_column(default=0)
    # 这个分桶还在不在用。**停用 = 连它的成员一起停用**（§50）：点一下 = 对当前
    # 成员各写一次 `Tag.enabled`，成员关系**一条都不动**，启用回来就全回来了。
    #
    # ★ 方向是**单向**的：组上的动作往下写到 `Tag.enabled`，而"这个标签能不能用"
    # 从来不去问它所属的组（没有任何一处读 `Tag.enabled` 的代码 join 这张表）。
    # 所以分组这一层坏掉带不坏标签。整条理由见
    # `domain.tags.set_tag_group_enabled` 的 docstring。
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)


class Tag(Base):
    __tablename__ = "tags"
    __table_args__ = (UniqueConstraint("library_id", "name", name="uq_tag_library_name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    name: Mapped[str] = mapped_column(String(100))
    sort_order: Mapped[int] = mapped_column(default=0)
    # 自定义颜色。空串 = 没自定义，**这时候由展示层按 hash(name) 算一个固定
    # 配色**（E7 一直是这么渲染的，见 library/_sidebar.html）——所以这一列是
    # "覆盖默认"，不是"颜色的唯一来源"。存什么格式由展示层定（现在是
    # Tabler 的色名，比如 blue/green/red），domain 不校验具体色值：它不认识
    # 任何 CSS，校验了反而会在换主题时拦住合法的值。
    color: Mapped[str] = mapped_column(String(32), default="", server_default="")
    # 这个标签归哪些分桶 → 不在这张表上，在 `TagGroupMember`（2026-10-22 从
    # `group_id` 一个可空外键改过来的）。**这里刻意不留一个"主组"列**：那就是
    # 同一件事两个住处，而且两边必然漂。
    # 这个标签还在不在用。**停用 = 界面上彻底不可见**（标签▾ 下拉、侧栏、卡片
    # 上的 pill 全隐藏），但 `work_tags` 上那些关联**一条都不动**——启用回来
    # 就全回来了。所以这一列回答的是"我还用这个标签吗"，不是"这个标签存不
    # 存在"（后者是删除，不可逆；所以那个要勾确认而这个不用，§10.4）。
    #
    # 由此有一条必然的推论：**停用的标签打不上**。界面上选不到它（不在下拉
    # 里），而真走到后端的那几条路（过期的表单、脚本、按名字打的 `tag_name`
    # 撞上一个同名的停用标签）照实拒掉——关联建了而 pill 藏着的话，用户看到
    # 的是"点了没反应"。不自动启用：那等于让一个不起眼的操作改掉一条设置。
    #
    # 不建索引：`WHERE enabled = …` 只在标签池这个量级上跑（一个库几个到几十
    # 个标签），而且选择性很差（绝大多数是 True）。
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)



class TagGroupMember(Base):
    """标签 ↔ 分组的成员关系。**一个标签可以属于多个组。**

    ★ 2026-10-22 从 `tags.group_id`（一个可空外键）改成这张表。原来那个选择的
    理由是"能让侧栏变得能扫的是**划分**，每个标签恰好出现一次"——用户自己推翻了
    它（"你要补上多对多啊亲，这个很重要。我错误的拒绝了这个选择"）。一个可空外键
    表达不了多重归属，而两样都留着就是同一件事两个住处。

    **代价是真的，写在这儿免得以后被当成 bug：**

    * 侧栏里**同一个标签会在它所属的每个堆下各出现一次**。所以分组不再是一个
      划分，侧栏可能比不分组还长——这是多重归属的直接后果，不是渲染错了。
    * 「未分组」= **不属于任何一个已知组**（零条成员关系）。判据仍然是"已知"
      而不是"零条"：万一有一条指向已经删掉的组，那个标签要照样列出来而不是消失。
    * 停用一个组会把它的成员全停用，**包括同时属于别的组的那些**（§50 那条级联
      规则不变）。换来的是"能不能用"只有一个住处；代价是从组 B 的角度看，它的
      一个成员会因为组 A 被停用而消失——所以提示里必须把连带改了几个说出来。

    **刻意不带 `library_id`**（和 `work_tags` 不一样，那张表带）：两头都已经是
    库内实体，而且写入时校验过它们同库，所以再存一份是第三个副本——查"这个库的
    全部成员关系"join 一次 `tag_groups` 就够，那一下不会写错。
    """

    __tablename__ = "tag_group_members"
    __table_args__ = (UniqueConstraint("tag_id", "group_id", name="uq_tag_group_member"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"), index=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("tag_groups.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)

class WorkTag(Base):
    __tablename__ = "work_tags"
    __table_args__ = (UniqueConstraint("work_id", "tag_id", name="uq_work_tag"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    library_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用，刻意不建 FK
    work_id: Mapped[int] = mapped_column(index=True)  # 跨 domain 引用（domain.works），刻意不建 FK
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"), index=True)
    # 这次打标签是谁的意思：`manual` = 人在页面上打的，`ai` = AI 点评产出的。
    # 放在这张**关联表**上而不是 `tags` 上，是因为"谁贴的"是这一次贴标签的
    # 属性，不是标签本身的属性——同一个标签完全可以是人贴在 A 上、AI 贴在
    # B 上。（v1 把它放在 `PortalArticleTag` 上，这一点当初就是对的。）
    #
    # **`unknown` 只出现在 2026-10-21 加这一列之前就有的行上。** 那时候没记
    # 这件事，而 provenance 只记得下"某次 AI 点评跑过"、记不到单条关联，所以
    # 旧行回填成 unknown 而不是猜一个 manual——猜了就是替用户撒谎。新动作只
    # 写 manual/ai，unknown 唯一的合法来路是合并/复制文献时从旧行继承下来。
    #
    # 刻意**不建索引**：只有两三个取值，B-tree 筛不出东西；按来源查的那两个
    # getter 都先用已经有索引的 `library_id` / `work_id` 收窄。
    origin: Mapped[str] = mapped_column(String(16), default="manual", server_default="manual")
    created_at: Mapped[datetime] = mapped_column(insert_default=_utcnow)
