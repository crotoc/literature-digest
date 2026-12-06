"""domain/tags 的业务逻辑：库内扁平标签池 + work↔tag 多对多关联 + 批量操作
用的三态聚合。

本模块不认识 `domain.works.Work`（跨 domain，见 models.py 的说明）——涉及
work 的函数只收发裸 `work_id: int`。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 domain/accounts/service.py 的同一段说明。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from domain.tags.models import Tag, TagGroup, TagGroupMember, WorkTag
from infra.errors import AppError, NotFound

TAG_STATES = frozenset({"all", "some", "none"})

#: 一条 work↔tag 关联的来源。`manual` = 人在页面上打的，`ai` = AI 点评产出
#: 的，`unknown` = 没记（加 `origin` 这一列之前就存在的行，见 models.py）。
#:
#: **新动作只写前两个**；`unknown` 只有一条合法来路：合并/复制文献时从一条
#: 旧关联**继承**下来。继承的时候不许它往下传的话，只剩写成 manual（一次合并
#: 就把"我不知道"变成"人贴的"——正是回填时拒绝做的那个谎）或者给继承开一个
#: 特例分支，两个都更糟。
TAG_ORIGINS = frozenset({"manual", "ai", "unknown"})

#: "这个标签停用了，打不上"那句话。**一处定义**：`add_tag_to_work` 逐条打的时候
#: 要说它，`features/organizing.bulk_add_tag` 在批量开跑**之前**那次一次性校验
#: 也要说它（那次拦在前面是为了不留下一个"10 篇全失败"的 job）。两边各写一句的
#: 话，改了一处用户就会看到两种说法。
TAG_DISABLED_HINT = "标签「{name}」已停用——先去设置页的「标签库」里启用它，再打上"


def canonical_tag_key(name: str) -> str:
    """比对两个标签名"是不是同一个写法"用的键：小写 + 把空格/下划线/连字符
    都当成同一个东西。`Single Cell` / `single-cell` / `single_cell` 同键。

    ★ 2026-10-26 从 `features/ai_enrichment` 搬到这一层。搬家的理由不是
    "domain 听起来更合适"，而是**第二个消费方出现了**：导入 Zotero 的
    `keywords=` 也要回答同一个问题「库里已经有一个只差大小写的标签吗」，
    而 features 之间禁止互相 import——留在原处就只能抄一份，然后两份慢慢
    长歪，而歪掉的那次没人会发现。

    ★ 这个键**不是标签的身份**：`Tag.name` 的唯一性仍然是大小写敏感的精确
    匹配（`create_tag` 的幂等靠 `Tag.name == name`）。这个函数只回答"算不算
    同一个写法"，由调用方决定对齐到哪一个——用户 2026-10-20 反馈的
    「`单细胞` 和 `single-cell` 算成了两个」治的就是这一层。
    """
    return re.sub(r"[\s_-]+", "", name.casefold())


def canonical_tag_key_aliases(name: str) -> tuple[str, ...]:
    """`canonical_tag_key` 之上再认一下单复数——AI 打标签 / Zotero 关键词都
    会出现同一个词的单复数两种写法（`biomarker` / `biomarkers`），而
    `canonical_tag_key` 刻意只管大小写/空格/连字符，不处理这个。

    只处理结尾加/去掉一个 `s` 或 `es` 这两种最朴素的规则变化，不做词形还原——
    那需要 NLP，这里宁可漏判（比如 `analysis`/`analyses` 这种不规则变化）
    也不乱并（比如把两个结尾恰好都是 s 的不同词凑到一起）。

    ★ 用法和 `canonical_tag_key` 不一样：那个函数回答"这两个名字是不是同一个
    写法"，这个函数回答"**索引**一个已有标签的时候，还应该多认哪几个变体"——
    调用方拿一个标签的名字算出它的全部 alias，分别当 key 存进索引表，查表时
    仍然只用候选名字自己的 `canonical_tag_key`（不用再展开候选词的 alias），
    就能两个方向都对齐上。
    """
    key = canonical_tag_key(name)
    aliases = {key}
    if key.endswith("es"):
        aliases.add(key[:-2])
    if key.endswith("s"):
        aliases.add(key[:-1])
    aliases.add(key + "s")
    return tuple(aliases)


# ── 异常 ─────────────────────────────────────────────────────────────────


class TagNotFound(NotFound):
    code = "tag_not_found"


class TagDisabled(AppError):
    """这个标签被停用了，所以打不上。

    **为什么是拒绝而不是"打上去顺手把它启用回来"**（用户 2026-10-22 定的）：
    停用的含义只有一个——"别用它"。自动启用等于让一个不起眼的操作悄悄改掉
    一条设置，而且还得再解释"除了手动打的时候"。

    正常路径上压根走不到这里（停用的标签不出现在标签▾ 下拉里，用户的原话是
    "你都从那个 tag 菜单隐藏了，我自然就没法打了"）。会走到的是过期的表单、
    脚本、以及"按名字新建"那条路撞上一个同名的停用标签（`create_tag` 的同名
    幂等会把那个停用的还回来）。这时候**静默成功是最坏的结果**：关联建上了，
    而 pill 是藏着的，用户看到的是"点了没反应"。
    """

    code = "tag_disabled"


class TagGroupDisabled(AppError):
    """这个分组被停用了，所以不能往里放标签、也不能按它筛选。

    和 `TagDisabled` 同一条理由：停用的组不出现在下拉里也不出现在侧栏上，
    走到这里的只能是过期的表单或者一条老 URL，照实说比静默成功好。
    """

    code = "tag_group_disabled"


class TagGroupNotFound(NotFound):
    code = "tag_group_not_found"


class TagNameTaken(AppError):
    status_code = 409
    code = "tag_name_taken"


class WorkTagNotFound(NotFound):
    code = "work_tag_not_found"


# ── DTO ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TagDTO:
    id: int
    library_id: int
    name: str
    sort_order: int
    color: str
    # 这个标签属于哪些组**不在这个 DTO 上**：多对多之后它是一个关系，
    # 不是标签的一个属性。要的时候用 `tag_group_ids`（单个）或者
    # `list_tag_group_ids`（整库一次查完）——放进 DTO 就等于给每一次
    # `list_tags` 都挂一个 N+1。
    #: False = 停用。界面上彻底不可见、而且打不上，但关联都还在（启用即重现）。
    enabled: bool
    created_at: datetime


@dataclass(frozen=True)
class TagGroupDTO:
    id: int
    library_id: int
    name: str
    sort_order: int
    #: False = 停用。侧栏里不再按它分堆，而且**连它的成员一起停用**（§50）；
    #: 成员关系一条都不动，启用回来就全回来了。
    enabled: bool
    created_at: datetime


@dataclass(frozen=True)
class WorkTagDTO:
    id: int
    library_id: int
    work_id: int
    tag_id: int
    origin: str  # "manual" | "ai" | "unknown"（最后一个只存在于旧行）
    created_at: datetime


@dataclass(frozen=True)
class TagStateDTO:
    tag: TagDTO
    state: str  # "all" | "some" | "none"


def _tag_dto(row: Tag) -> TagDTO:
    return TagDTO(
        id=row.id,
        library_id=row.library_id,
        name=row.name,
        sort_order=row.sort_order,
        color=row.color or "",
        enabled=row.enabled,
        created_at=row.created_at,
    )


def _tag_group_dto(row: TagGroup) -> TagGroupDTO:
    return TagGroupDTO(
        id=row.id,
        library_id=row.library_id,
        name=row.name,
        sort_order=row.sort_order,
        enabled=row.enabled,
        created_at=row.created_at,
    )


def _work_tag_dto(row: WorkTag) -> WorkTagDTO:
    return WorkTagDTO(
        id=row.id,
        library_id=row.library_id,
        work_id=row.work_id,
        tag_id=row.tag_id,
        origin=row.origin or "manual",
        created_at=row.created_at,
    )


def _get_tag_row(db: Session, tag_id: int) -> Tag:
    row = db.get(Tag, tag_id)
    if row is None:
        raise TagNotFound(f"标签不存在：{tag_id}")
    return row


# ── 标签分组 ─────────────────────────────────────────────────────────────


def _get_group_row(db: Session, group_id: int) -> TagGroup:
    row = db.get(TagGroup, group_id)
    if row is None:
        raise TagGroupNotFound(f"标签分组不存在：{group_id}")
    return row


def create_tag_group(db: Session, *, library_id: int, name: str) -> TagGroupDTO:
    """新建一个分组。同名（库内）重复创建**是幂等的**，直接返回已有那个。

    和 `create_tag` 同一个理由：AI 分组提案落地时是"建一个叫 X 的组再把这几个
    标签放进去"，已经有同名组的时候正确行为是复用它，不是报错也不是建第二个。
    新组追加到排序末尾。
    """
    name = name.strip()
    if not name:
        raise ValueError("分组名不能为空")

    existing = db.scalar(
        select(TagGroup).where(TagGroup.library_id == library_id, TagGroup.name == name)
    )
    if existing is not None:
        return _tag_group_dto(existing)

    max_sort_order = db.scalar(
        select(TagGroup.sort_order)
        .where(TagGroup.library_id == library_id)
        .order_by(TagGroup.sort_order.desc())
    )
    row = TagGroup(
        library_id=library_id,
        name=name,
        sort_order=0 if max_sort_order is None else max_sort_order + 1,
    )
    db.add(row)
    db.flush()
    return _tag_group_dto(row)


def rename_tag_group(db: Session, group_id: int, name: str) -> TagGroupDTO:
    name = name.strip()
    if not name:
        raise ValueError("分组名不能为空")

    row = _get_group_row(db, group_id)
    if name != row.name:
        collision = db.scalar(
            select(TagGroup).where(TagGroup.library_id == row.library_id, TagGroup.name == name)
        )
        if collision is not None:
            raise TagNameTaken(f"这个库里已经有一个叫「{name}」的分组了")
        row.name = name
        db.flush()
    return _tag_group_dto(row)


def delete_tag_group(db: Session, group_id: int) -> int:
    """删掉一个分组。**它里面的标签不删**，只是退出这个组。

    返回退出这个组的标签数（页面拿它写提示）。和
    `domain/ai_reviews.delete_template` 不删已生成的小节是同一条：删一个容器
    不该把装在里面的东西一起扔掉。标签和文献的关联更是一点没碰。

    多对多之后这个数是"**退出了这个组**的标签数"，不是"回到未分组的标签数"
    ——它们可能还属于别的组。页面上那句提示要跟着这么说，不然一个同属三个组
    的标签会被说成"回到未分组了"。
    """
    row = _get_group_row(db, group_id)
    links = list(db.scalars(select(TagGroupMember).where(TagGroupMember.group_id == group_id)))
    for link in links:
        db.delete(link)
    db.delete(row)
    db.flush()
    return len(links)


def list_tag_groups(
    db: Session, *, library_id: int, include_disabled: bool = False
) -> list[TagGroupDTO]:
    """★ **默认不给停用的那些**（同 `list_tags`）：停用一个组 = 侧栏上不再按它
    分堆。它的成员因此也跟着停用（§50 那条级联），而侧栏判的是"不属于任何
    **已知**组"——所以万一还有谁是启用的，它会落回「未分组」那一堆而不是
    凭空消失。

    `include_disabled=True` 只给设置页那张卡片（那儿才有"启用回来"的按钮）。

    按 `(sort_order, id)` 排。带上 id 是为了有**稳定次序**——`sort_order`
    撞上的时候（手填过、或者 move 之前）只按它排，两次查询的相对顺序由数据库
    自己决定（同 `domain/works.list_works` 那条）。
    """
    stmt = select(TagGroup).where(TagGroup.library_id == library_id)
    if not include_disabled:
        stmt = stmt.where(TagGroup.enabled)
    rows = db.scalars(stmt.order_by(TagGroup.sort_order, TagGroup.id))
    return [_tag_group_dto(row) for row in rows]


def get_tag_group(db: Session, group_id: int) -> TagGroupDTO:
    """按组筛选那条路要它：`features/library_browse` 得先问一句"这个组是不是
    这个库的"，形状和它已经在用的 `get_tag`/`get_folder` 一致（那边也是先拿
    一条再比 `library_id`）。不加这个的话库边界检查就得在那边自己 import
    `_get_group_row`——而带下划线的东西不在 contract 上。
    """
    return _tag_group_dto(_get_group_row(db, group_id))


def move_tag_group(db: Session, group_id: int, *, direction: str) -> list[TagGroupDTO]:
    """把一个分组上移/下移一位。已经在头/尾了就什么都不做（**幂等，不报错**）。

    ★ **整列重新编号，不是和邻居交换 `sort_order`**：那两个数很容易撞上（新建
    都追加到同一号段），交换两个相等的数**什么都不会发生**——用户点了按钮却
    一动不动是最糟的那种"没反应"。和 `domain/ai_reviews.move_template` 同一条。
    """
    if direction not in ("up", "down"):
        raise ValueError(f"不认识的方向：{direction}")

    row = _get_group_row(db, group_id)
    ordered = list(
        db.scalars(
            select(TagGroup)
            .where(TagGroup.library_id == row.library_id)
            .order_by(TagGroup.sort_order, TagGroup.id)
        )
    )
    index = [g.id for g in ordered].index(group_id)
    target = index - 1 if direction == "up" else index + 1
    if 0 <= target < len(ordered):
        ordered[index], ordered[target] = ordered[target], ordered[index]
    for position, group in enumerate(ordered):
        group.sort_order = position
    db.flush()
    return [_tag_group_dto(g) for g in ordered]


def _member_row(db: Session, tag_id: int, group_id: int) -> TagGroupMember | None:
    return db.scalar(
        select(TagGroupMember).where(
            TagGroupMember.tag_id == tag_id, TagGroupMember.group_id == group_id
        )
    )


def _check_same_library(db: Session, tag_id: int, group_id: int) -> None:
    tag = _get_tag_row(db, tag_id)
    group = _get_group_row(db, group_id)
    if group.library_id != tag.library_id:
        raise ValueError("标签和分组不在同一个库里")


def tag_group_ids(db: Session, tag_id: int) -> tuple[int, ...]:
    """这一个标签属于哪些组，按组的显示顺序。

    标签不存在时抛 `TagNotFound`——"它属于哪些组"对一个不存在的标签没有答案，
    回空元组会把"没分组"和"没有这个标签"混成一个。
    """
    _get_tag_row(db, tag_id)
    rows = db.execute(
        select(TagGroupMember.group_id)
        .join(TagGroup, TagGroup.id == TagGroupMember.group_id)
        .where(TagGroupMember.tag_id == tag_id)
        .order_by(TagGroup.sort_order, TagGroup.id)
    )
    return tuple(row[0] for row in rows)


def list_tag_group_ids(db: Session, *, library_id: int) -> dict[int, tuple[int, ...]]:
    """整个库的「标签 → 它属于哪些组」，**一条查询**。

    页面上那几处（标签池里每一行后面那串组名、每一行的「分组」勾选面板）都要
    这个。一个标签一次查的话就是 N+1，而标签池是整页渲染的一部分。

    不属于任何组的标签**不在返回的字典里**（调用方用 `.get(tag_id, ())`）：
    给每个标签塞一个空元组只是让字典变大。
    """
    rows = db.execute(
        select(TagGroupMember.tag_id, TagGroupMember.group_id)
        .join(TagGroup, TagGroup.id == TagGroupMember.group_id)
        .where(TagGroup.library_id == library_id)
        .order_by(TagGroup.sort_order, TagGroup.id)
    )
    out: dict[int, list[int]] = {}
    for tag_id, group_id in rows:
        out.setdefault(tag_id, []).append(group_id)
    return {tag_id: tuple(groups) for tag_id, groups in out.items()}


def list_group_member_ids(db: Session, *, library_id: int) -> dict[int, tuple[int, ...]]:
    """反过来那一面：「分组 → 它有哪些标签」，按标签的显示顺序，**一条查询**。

    侧栏按组分堆、设置页那个「这个组里有哪些标签」勾选面板、和组那一行的
    「（N 个标签）」都读它。

    **停用的标签也在里面**：这个函数回答的是"成员关系有哪些"。要不要显示停用的
    那几个是各处自己的事（设置页要显示，侧栏不要）——在这儿滤掉的话，设置页就
    看不到自己刚停用的那个标签还在组里，于是没法把它摘出去。
    """
    rows = db.execute(
        select(TagGroupMember.group_id, TagGroupMember.tag_id)
        .join(TagGroup, TagGroup.id == TagGroupMember.group_id)
        .join(Tag, Tag.id == TagGroupMember.tag_id)
        .where(TagGroup.library_id == library_id)
        .order_by(Tag.sort_order, Tag.id)
    )
    out: dict[int, list[int]] = {}
    for group_id, tag_id in rows:
        out.setdefault(group_id, []).append(tag_id)
    return {group_id: tuple(tags) for group_id, tags in out.items()}


def add_tag_to_group(db: Session, tag_id: int, *, group_id: int) -> None:
    """把一个标签加进一个组。**幂等**（已经在里面了就什么都不做）。

    幂等不是图方便：AI 分组提案落地、和用户在两个地方各勾一次，都会走到这儿，
    而"已经在这个组里"正是想要的结果。
    """
    _check_same_library(db, tag_id, group_id)
    if _member_row(db, tag_id, group_id) is None:
        db.add(TagGroupMember(tag_id=tag_id, group_id=group_id))
        db.flush()


def remove_tag_from_group(db: Session, tag_id: int, *, group_id: int) -> None:
    """把一个标签从一个组里摘出去。**幂等**（本来就不在里面就什么都不做）。

    摘的是**成员关系**，标签本身和它身上的文献关联一点没碰。
    """
    link = _member_row(db, tag_id, group_id)
    if link is not None:
        db.delete(link)
        db.flush()


def set_tag_groups(db: Session, tag_id: int, *, group_ids: Sequence[int]) -> tuple[int, ...]:
    """把这一个标签的归属**整个换成**给定的那几个组（给页面上那个勾选面板用）。

    **显式赋值，不是加一个/减一个**（同 `set_tag_color` / `set_work_starred`）：
    这是从一屏可能已经过期的 HTML 上勾的，"加一个"的语义依赖"现在有哪些"，
    两次提交的结果就取决于到达顺序。传全集之后同一个请求重放多少次都一样。

    空列表 = 退出所有组（回到未分组）。返回处理之后它属于哪些组。
    """
    tag = _get_tag_row(db, tag_id)
    wanted: list[int] = []
    for group_id in group_ids:
        group = _get_group_row(db, group_id)
        if group.library_id != tag.library_id:
            raise ValueError("标签和分组不在同一个库里")
        if group_id not in wanted:
            wanted.append(group_id)

    for link in db.scalars(select(TagGroupMember).where(TagGroupMember.tag_id == tag_id)):
        if link.group_id not in wanted:
            db.delete(link)
    for group_id in wanted:
        if _member_row(db, tag_id, group_id) is None:
            db.add(TagGroupMember(tag_id=tag_id, group_id=group_id))
    db.flush()
    return tag_group_ids(db, tag_id)


def set_group_members(db: Session, group_id: int, *, tag_ids: Sequence[int]) -> tuple[int, int]:
    """把这一个组的成员**整个换成**给定的那几个标签（给组的编辑面板用）。

    返回 `(加进来几个, 摘出去几个)`——页面拿它写提示。

    和 `set_tag_groups` 是同一件事的两个方向，各自对着一个页面上的勾选面板。
    两个都是**传全集**，理由同上。**只碰这个组的成员关系**：一个标签还属于
    别的哪些组，这儿一条都不动（多对多之后这是必须说清的——一对多时代"把它
    放进 A"顺带就把它从 B 里挪走了，现在不会了）。
    """
    group = _get_group_row(db, group_id)
    wanted: list[int] = []
    for tag_id in tag_ids:
        tag = _get_tag_row(db, tag_id)
        if tag.library_id != group.library_id:
            raise ValueError("标签和分组不在同一个库里")
        if tag_id not in wanted:
            wanted.append(tag_id)

    removed = 0
    for link in db.scalars(select(TagGroupMember).where(TagGroupMember.group_id == group_id)):
        if link.tag_id not in wanted:
            db.delete(link)
            removed += 1
    added = 0
    for tag_id in wanted:
        if _member_row(db, tag_id, group_id) is None:
            db.add(TagGroupMember(tag_id=tag_id, group_id=group_id))
            added += 1
    db.flush()
    return added, removed


# ── 标签 ─────────────────────────────────────────────────────────────────


def create_tag(db: Session, *, library_id: int, name: str, color: str = "") -> TagDTO:
    """新建一个标签。同名（库内，大小写敏感）重复创建是幂等的，直接返回
    已有那个标签——这是"顺手新建标签再打上"这个 UI 流程需要的行为：用户不需
    要先查一遍标签池是否已经存在同名标签。新标签追加到排序末尾。
    """
    name = name.strip()
    if not name:
        raise ValueError("标签名不能为空")

    existing = db.scalar(select(Tag).where(Tag.library_id == library_id, Tag.name == name))
    if existing is not None:
        return _tag_dto(existing)

    max_sort_order = db.scalar(
        select(Tag.sort_order).where(Tag.library_id == library_id).order_by(Tag.sort_order.desc())
    )
    next_sort_order = 0 if max_sort_order is None else max_sort_order + 1

    row = Tag(library_id=library_id, name=name, sort_order=next_sort_order, color=color)
    db.add(row)
    db.flush()
    return _tag_dto(row)


def get_tag(db: Session, tag_id: int) -> TagDTO:
    return _tag_dto(_get_tag_row(db, tag_id))


def rename_tag(db: Session, tag_id: int, name: str) -> TagDTO:
    name = name.strip()
    if not name:
        raise ValueError("标签名不能为空")

    row = _get_tag_row(db, tag_id)
    if name != row.name:
        collision = db.scalar(select(Tag).where(Tag.library_id == row.library_id, Tag.name == name))
        if collision is not None:
            raise TagNameTaken(f"标签名已被占用：{name!r}")
        row.name = name
        db.flush()
    return _tag_dto(row)


def delete_tag(db: Session, tag_id: int) -> None:
    """删除一个标签——连同它在 `work_tags` 里的全部关联一起删，不碰任何
    work 本身。
    """
    row = _get_tag_row(db, tag_id)
    for link in db.scalars(select(WorkTag).where(WorkTag.tag_id == tag_id)):
        db.delete(link)
    db.delete(row)
    db.flush()


def list_tags(db: Session, *, library_id: int, include_disabled: bool = False) -> list[TagDTO]:
    """★ **默认不给停用的那些。**

    停用的含义是"界面上彻底不可见"，而这个函数是侧栏、标签▾ 下拉、AI 对齐
    写法、AI 提案池的共同来源——**默认排除**等于那条规则只有一个住处，每个
    调用方自动是对的。反过来（默认包含、各调用方自己过滤）就是把同一个判断
    抄五遍，漏一处就是"停用了还看得见"。

    `include_disabled=True` 的正当用途只有两类，都是**管理**而不是**使用**：
    - 设置页的「标签库」那张卡片（那儿才有"启用回来"这个按钮）；
    - 要整列重排这种需要全量的操作（`reorder_tags` 不支持只传一个子集，少传
      一个就等于把停用的标签从排序里挤掉）。
    """
    stmt = select(Tag).where(Tag.library_id == library_id)
    if not include_disabled:
        stmt = stmt.where(Tag.enabled)
    return [_tag_dto(row) for row in db.scalars(stmt.order_by(Tag.sort_order))]



def set_tag_enabled(db: Session, tag_id: int, *, enabled: bool) -> TagDTO:
    """停用/启用一个标签。**传目标值，不是"翻一下"。**

    这个按钮是从一屏可能已经过期的 HTML 上点的（§39.G2 / `set_work_starred`
    同一条）：toggle 的语义依赖"现在是什么状态"，于是两次快点、或者两个标签
    页同时点，结果取决于到达顺序——用户看到的是"点了没反应"。

    幂等：本来就是这个状态时什么都不做。**不勾确认**（§10.4：可撤销的不拦），
    和删标签正好相反。
    """
    row = _get_tag_row(db, tag_id)
    if row.enabled != enabled:
        row.enabled = enabled
        db.flush()
    return _tag_dto(row)


def set_tag_group_enabled(
    db: Session, group_id: int, *, enabled: bool
) -> tuple[TagGroupDTO, int]:
    """停用/启用一个分组，**连它当前的成员一起**。传目标值、幂等、不勾确认。

    返回 `(分组, 跟着改了几个标签)`——上层要靠那个数把代价说出来。

    ★ 分组是长在标签上面的一层「超功能」，**这个函数是那一层唯一会往下写的
    地方**，而它写的是 `Tag.enabled` 本身，不是另立一条"组关了所以成员也算
    关了"的规则。两件事因此分得很干净：

    * **读**（这个标签还能不能用）：只问 `Tag.enabled`，一个字都不问它所属
      的组。所以组被停用、被删掉、甚至 `group_id` 指向一条已经不存在的组，
      标签照样能用、照样在侧栏里列出来（落到「未分组」那一堆）。
      **分组这一层坏掉带不坏标签。**
    * **写**（组上那个开关）：点一下 = 对当前成员各做一次显式赋值。所以
      "能不能用"只有一个住处，组停用之后标签那一行的红点说的是实话。

    **不做"读时继承"**（`能用 = tag.enabled and group.enabled`）的四条理由：
    ① 状态会有两个住处；② 组停用之后成员的 `enabled` 还写着 1，标签那一行的
    绿点在说瞎话；③ 删掉组之后那些标签会凭空复活（没人点过启用）；
    ④ 每一处"这个标签能不能用"都要 join 一次组表，分组一有问题就把标签筛没了
    ——那正是"组坏了影响标签"。

    **对称**：停用组 = 成员全停用，启用组 = 成员全启用。代价是组里本来被单独
    停用的那一个会跟着启用回来，所以上层的提示里要说"连 N 个标签一起"。

    **只作用于点那一下的成员**：后来才挪进这个组的标签不受那一次点击影响——
    组上的开关是**一个动作**，不是一条持续生效的规则。成员关系一条都不改，
    所以归属原样。

    ★ 多对多之后这条规则有一个要说清的后果：一个标签同时属于 A 和 B 时，
    **停用 A 会把它停用**，于是从 B 的角度看它的一个成员消失了。没有为此加
    第二条规则（比如"只停用那些只属于这个组的"）——那就是同一件事的第二个
    住处，而且"为什么这个标签没跟着停"更难解释。代价由上层那句"连里面 N 个
    标签一起停用了"兜住：数字说出来了，用户看得见。
    """
    row = _get_group_row(db, group_id)
    if row.enabled != enabled:
        row.enabled = enabled
    changed = 0
    members = db.scalars(
        select(Tag)
        .join(TagGroupMember, TagGroupMember.tag_id == Tag.id)
        .where(TagGroupMember.group_id == group_id)
    )
    for tag in members:
        if tag.enabled != enabled:
            tag.enabled = enabled
            changed += 1
    db.flush()
    return _tag_group_dto(row), changed


def set_tag_color(db: Session, tag_id: int, *, color: str) -> TagDTO:
    """改一个标签的颜色。空串 = 回到按名字 hash 出来的默认配色。

    **显式赋值，不是循环切换**：颜色是从一屏可能已经过期的 HTML 上选的，
    "下一个颜色"的语义依赖"现在是什么颜色"，两次快速点击结果就取决于到达顺序
    （和 `domain.works.set_work_starred` 同一个理由）。

    不校验具体色值：本模块不认识任何 CSS。合法性是展示层的事——那边有一张
    色名表，拿不认识的值就退回默认配色，不会把页面弄坏。
    """
    row = db.get(Tag, tag_id)
    if row is None:
        raise TagNotFound(f"标签不存在：{tag_id}")
    row.color = color.strip()
    db.flush()
    return _tag_dto(row)


def reorder_tags(db: Session, *, library_id: int, tag_ids_in_order: list[int]) -> list[TagDTO]:
    """侧栏拖拽排序。必须传入该库**全部**标签的 id（顺序即新的排序），不支
    持只重排一个子集——否则没传的那些标签该插在哪里是没有定义的，宁可拒绝
    也不要猜。
    """
    existing_ids = set(db.scalars(select(Tag.id).where(Tag.library_id == library_id)))
    if set(tag_ids_in_order) != existing_ids:
        raise ValueError("tag_ids_in_order 必须正好是该库全部标签的 id，不能多也不能少")

    for index, tag_id in enumerate(tag_ids_in_order):
        row = db.get(Tag, tag_id)
        row.sort_order = index
    db.flush()
    return list_tags(db, library_id=library_id)


# ── work ↔ tag 关联 ──────────────────────────────────────────────────────


def add_tag_to_work(
    db: Session,
    *,
    library_id: int,
    work_id: int,
    tag_id: int,
    origin: str = "manual",
    allow_disabled: bool = False,
) -> WorkTagDTO:
    """给一篇文献打标签。同一对 `(work_id, tag_id)` 重复打是幂等的。

    `origin` 记这次打标签是谁的意思（`TAG_ORIGINS`）。默认 `"manual"`——绝大
    多数调用方都是人在页面上的动作，**只有 AI 那条路要显式传 `"ai"`**；
    合并/复制文献那几条路把原来那条关联的 origin 原样传进来（先用
    `list_work_tags` 读出来），所以这里也收 `"unknown"`。

    **停用的标签打不上**，抛 `TagDisabled`（AI 那条路要在调这里之前就跳过，
    见 `features/ai_enrichment._align_tags`）。

    ★ `allow_disabled=True` 是给**搬一条已有的关联**用的，不是一个"绕过检查"
    的开关：合并标签、合并两篇文献、复制一篇文献这三条路搬的是库里**已经存在**
    的关联，拒掉它们只会静默丢数据（和 `origin` 必须继承是同一件事，§45.4）。
    "打不上"管的是**新声明**——用户或 AI 现在要给这篇贴上这个标签。

    **重复打的时候 origin 只升不降：人的意思盖过 AI 的，反过来不行。**
    AI 贴过的标签用户又自己贴了一次 → 变成 manual（他明确要这个标签，以后
    "撤掉 AI 加的"就不该把它摘走）；人贴过的标签 AI 再产出一次 → 还是
    manual。不这么定的话，一次 AI 点评就能把用户自己打的标签"认领"成 AI 的，
    然后被批量撤销顺手删掉——而那是不可撤销的。
    """
    if origin not in TAG_ORIGINS:
        raise ValueError(f"不认识的标签来源：{origin}")
    tag = _get_tag_row(db, tag_id)
    if tag.library_id != library_id:
        raise ValueError("tag_id 不属于这个库")
    # ★ 停用的标签打不上（见 TagDisabled）。放在幂等判断**之前**：已经打过的
    # 那条关联也不该被当成"打成功了"——它的 pill 现在是藏着的。
    if not tag.enabled and not allow_disabled:
        raise TagDisabled(TAG_DISABLED_HINT.format(name=tag.name))

    existing = db.scalar(select(WorkTag).where(WorkTag.work_id == work_id, WorkTag.tag_id == tag_id))
    if existing is not None:
        if origin == "manual" and existing.origin != "manual":
            existing.origin = "manual"
            db.flush()
        return _work_tag_dto(existing)

    row = WorkTag(library_id=library_id, work_id=work_id, tag_id=tag_id, origin=origin)
    db.add(row)
    db.flush()
    return _work_tag_dto(row)


def remove_tag_from_work(db: Session, *, work_id: int, tag_id: int) -> None:
    """摘掉一条 work↔tag 关联。

    ★ **AI 贴的标签被拒绝时，顺手判断要不要把标签本身也丢掉**：这条关联
    是 `origin="ai"`、而且摘掉之后这个标签在全库再没有别的文献在用，就把
    标签本身一起删掉——不进标签库，以后也不会在下拉/建议里出现。这是"审
    AI 的建议、不要就是真的不要"该有的样子，和手动标签摘关联、标签本身
    保留是两条不同的规则（手动标签是自己选的，不是在审一条被拒绝的提案）。
    `origin="ai"` 全仓只有两处会写（`features.ai_enrichment` 的
    `review_work`/`tag_work`），所以这条判断不会误伤手动标签，也不影响
    批量"撤销 AI 标签"那个按钮（它走的是另一个函数
    `remove_ai_tags_from_work`，故意保留标签本身当安全网，没有改）。
    """
    row = db.scalar(select(WorkTag).where(WorkTag.work_id == work_id, WorkTag.tag_id == tag_id))
    if row is None:
        raise WorkTagNotFound(f"文献 {work_id} 没有打标签 {tag_id}")
    origin = row.origin
    db.delete(row)
    db.flush()
    if origin == "ai":
        still_used = db.scalar(select(WorkTag.id).where(WorkTag.tag_id == tag_id).limit(1))
        if still_used is None:
            delete_tag(db, tag_id)


def list_tags_for_work(db: Session, work_id: int, *, include_disabled: bool = False) -> list[TagDTO]:
    """★ **默认不给停用的那些**（同 `list_tags`）——卡片上那些 pill 就是从这儿
    来的，而停用要连 pill 一起藏。

    ⚠️ **"搬关联"的调用方必须传 `include_disabled=True`**：合并两篇文献、复制
    一篇文献、彻底删除前清关联，都是在搬/清 `work_tags` 上的行，漏掉停用的那
    几条就是**静默丢数据**——而停用的全部意义就是"关联都还在，启用就回来"。
    现在有三处这样的调用方，各自都带着这个参数并写了理由。
    """
    tag_ids = db.scalars(select(WorkTag.tag_id).where(WorkTag.work_id == work_id)).all()
    if not tag_ids:
        return []
    stmt = select(Tag).where(Tag.id.in_(tag_ids))
    if not include_disabled:
        stmt = stmt.where(Tag.enabled)
    return [_tag_dto(row) for row in db.scalars(stmt.order_by(Tag.sort_order))]


def list_work_tags(db: Session, work_id: int) -> list[WorkTagDTO]:
    """这篇文献的全部关联行（**带 `origin`**）。

    和 `list_tags_for_work` 是两件事：那个回答"这篇有哪些标签"（给展示用，
    返回 TagDTO、按 sort_order 排），这个回答"这些标签分别是谁贴的"。合并
    文献 / 复制文献 / 合并标签那三条路要用它把 origin **继承**过去——不继承
    的话，AI 找重复合并一次就能把一批 AI 标签洗成 manual，而那正是"撤掉 AI
    加的"要能找到的东西。
    """
    rows = db.scalars(select(WorkTag).where(WorkTag.work_id == work_id).order_by(WorkTag.tag_id))
    return [_work_tag_dto(row) for row in rows]


def list_work_ids_for_tag(db: Session, tag_id: int) -> list[int]:
    """只返回裸 `work_id`——同 `domain/folders.list_work_ids_in_folder`，
    本模块不认识 `domain.works`，展开成完整文献记录是调用方的工作。
    """
    rows = db.scalars(select(WorkTag.work_id).where(WorkTag.tag_id == tag_id).order_by(WorkTag.created_at))
    return list(rows)


def count_works_by_tag(db: Session, *, library_id: int) -> dict[int, int]:
    """整个库的「标签 → 挂了多少篇文献」，**一条查询**。

    和 `list_tag_group_ids`/`list_group_member_ids` 同一个理由：标签池是整页
    渲染的一部分，一个标签一次 `len(list_work_ids_for_tag(...))` 就是 N+1——
    标签多的库（几百条）这样跑一次设置页/文献库页就是几百条往返，是实测
    撞到的真实卡顿来源，不是假设。

    一篇文献没挂的标签**不在返回的字典里**（调用方用 `.get(tag.id, 0)`）。
    """
    rows = db.execute(
        select(WorkTag.tag_id, func.count(WorkTag.id))
        .where(WorkTag.library_id == library_id)
        .group_by(WorkTag.tag_id)
    )
    return {tag_id: count for tag_id, count in rows}


def list_work_ids_for_group(db: Session, group_id: int) -> list[int]:
    """这个分组里**任意一个**标签标过的全部 `work_id`。

    ★ **组内是并集（OR），和 `tag_ids` 的交集（AND）正好相反。** 这不是实现
    上的随意选择，是这两件事问的问题本来就不同：勾两个标签问的是"同时满足
    这两个条件的那几篇"，而点一个叫「物种」的组问的是"关于任何一个物种的
    文献"——组内取交集的话，一篇文献要同时被 mouse 和 rat 标过才算，几乎
    永远是空的，那个组标题就成了一个点了没反应的东西。

    一条查询（join 到成员关系表上），不是"逐个标签各查一次再求并集"——后者
    是组里有几个标签就几次查询，而这件事在每次渲染列表页时都要为每个组做
    一遍（侧栏那个计数）。

    组不存在时返回空列表，不抛：这个函数回答的是"这个组里的标签标过哪些
    文献"，而"这个组在不在、是不是你的"是调用方先用 `get_tag_group` 问过的
    另一个问题（同 `list_work_ids_for_tag`）。

    **组里停用的那几个标签不算**：侧栏那个计数要等于"点它会得到几篇"，而
    停用的标签在侧栏上压根不显示。
    """
    rows = db.scalars(
        select(WorkTag.work_id)
        .join(Tag, Tag.id == WorkTag.tag_id)
        .join(TagGroupMember, TagGroupMember.tag_id == Tag.id)
        .where(TagGroupMember.group_id == group_id, Tag.enabled)
        .distinct()
    )
    return sorted(rows)


def list_work_ids_with_any_tag(db: Session, *, library_id: int) -> set[int]:
    """这个库里打了至少一个标签的全部 `work_id`，不分是哪个标签——给
    `features/library_browse` 的筛选分面（Has label / No label）用。

    ★ **停用的标签不算。** 一篇文献身上只剩停用的标签时，卡片上一个 pill 都
    看不见——这时候把它数成"有标签"会让分面和屏幕上的东西互相矛盾（"有标签
    的 5 篇"点进去，有一篇上面什么都没有）。停用的含义是"界面上彻底不可见"，
    这里也是界面。
    """
    rows = db.scalars(
        select(WorkTag.work_id)
        .join(Tag, Tag.id == WorkTag.tag_id)
        .where(WorkTag.library_id == library_id, Tag.enabled)
        .distinct()
    )
    return set(rows)


def list_work_ids_with_ai_tags(db: Session, *, library_id: int) -> set[int]:
    """这个库里**有 AI 贴的标签**的全部 `work_id`——给筛选分面用。

    只认 `origin == "ai"`。`unknown`（加这一列之前的旧行）**不算**：那些行里
    确实可能有 AI 贴的，但分不出是哪几条，算进来等于把用户手打的也说成是 AI
    的。宁可少算。

    **停用的标签也不算**（同 `list_work_ids_with_any_tag`）：卡片上那个 ✨
    是跟着 pill 走的，pill 藏了这一篇在分面里就不该还算"AI 标过"。
    """
    rows = db.scalars(
        select(WorkTag.work_id)
        .join(Tag, Tag.id == WorkTag.tag_id)
        .where(WorkTag.library_id == library_id, WorkTag.origin == "ai", Tag.enabled)
        .distinct()
    )
    return set(rows)


def remove_ai_tags_from_work(db: Session, *, work_id: int) -> list[int]:
    """把这篇文献上 AI 贴的标签全摘掉，返回被摘掉的那些 `tag_id`。

    只摘 `origin == "ai"`，所以人手打的、以及 `unknown` 那些旧行都不动——
    这个动作不可撤销，宁可少摘也不能摘掉用户自己打的。

    摘的是**关联**，不是删标签：标签本身留在标签池里（它可能还贴在别的文献
    上，而且用户可能还想自己用它）。
    """
    rows = list(db.scalars(select(WorkTag).where(WorkTag.work_id == work_id, WorkTag.origin == "ai")))
    removed = [row.tag_id for row in rows]
    for row in rows:
        db.delete(row)
    if rows:
        db.flush()
    return removed


# ── 三态聚合（批量打标签 UI 用） ───────────────────────────────────────────


def aggregate_states(db: Session, *, library_id: int, work_ids: list[int]) -> list[TagStateDTO]:
    """给一组被选中的文献，算出库里**每一个**标签相对这组文献的三态：

    - "all"：这组文献全部都打了这个标签
    - "some"：只有部分打了（UI 画成"部分勾选"的中间态方框）
    - "none"：一个都没打

    这正是侧栏/卡片批量打标签对话框要的那个"不确定态复选框"的数据来源。
    `work_ids` 为空时所有标签都是 "none"（没有文献可比较，谈不上"全部"）。

    **停用的标签不在里面**——它走 `list_tags` 的默认值，而这正是"停用了就打不
    上"在界面上的落地：标签▾ 那个下拉里没有它，用户自然选不到（用户 2026-10-22
    的原话："你都从那个 tag 菜单隐藏了，我自然就没法打了"）。
    """
    tags = list_tags(db, library_id=library_id)
    if not work_ids:
        return [TagStateDTO(tag=tag, state="none") for tag in tags]

    work_id_set = set(work_ids)
    total = len(work_id_set)

    counts: dict[int, int] = {}
    rows = db.scalars(select(WorkTag.tag_id).where(WorkTag.work_id.in_(work_id_set)))
    for tag_id in rows:
        counts[tag_id] = counts.get(tag_id, 0) + 1

    states = []
    for tag in tags:
        count = counts.get(tag.id, 0)
        if count == 0:
            state = "none"
        elif count == total:
            state = "all"
        else:
            state = "some"
        states.append(TagStateDTO(tag=tag, state=state))
    return states
