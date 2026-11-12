"""domain/folders 的业务逻辑：可嵌套文件夹 + work↔folder 多对多关联。

本模块不认识 `domain.works.Work` 这张表（跨 domain，见 models.py 的说明）——
涉及 work 的函数只收发裸 `work_id: int`，从不 import `domain.works`。校验
"这个 work_id 真的存在"是调用方（`features/organizing`）的职责，和
`domain/libraries.add_member(account_id=...)` 信任调用方已经验证过账号存在
是同一个约定。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定见 domain/accounts/service.py 的同一段说明。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from domain.folders.models import Folder, WorkFolder
from infra.errors import AppError, NotFound

_UNSET = object()


# ── 异常 ─────────────────────────────────────────────────────────────────


class FolderNotFound(NotFound):
    code = "folder_not_found"


class WorkFolderNotFound(NotFound):
    code = "work_folder_not_found"


class InvalidFolderPath(AppError):
    """按完整路径找文件夹时，**那条路径本身写坏了**（有空的一段）。

    和 `FolderNotFound` 分开，因为它们是两个问题的答案：这个说"你给的字符串
    不是一条合法路径"，那个说"这条合法路径在这个库里指不到东西"。共用一个
    异常类型的代价是具体的——API 层原来对 `a//b` 回的是 404「找不到」，而
    404 会让人回去翻文件夹列表，病根却在那个字符串上。
    """


class AmbiguousFolderPath(AppError):
    """同一个父节点下有两个同名子文件夹，这条路径指不到唯一一个。

    数据库上**没有**唯一约束（`folders` 只有 id/library_id/parent_folder_id/
    name/created_at），所以这是真能发生的状态，不是不可能分支。此时宁可报错
    也不挑一个：挑错了意味着一批文献进了另一个文件夹，而请求是成功返回的。
    """

    code = "ambiguous_folder_path"


class FolderCycle(AppError):
    """把一个文件夹移到它自己的子孙下面——会在树里造出一个环，拒绝。"""

    status_code = 409
    code = "folder_cycle"


# ── DTO ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FolderDTO:
    id: int
    library_id: int
    parent_folder_id: int | None
    name: str
    created_at: datetime


@dataclass(frozen=True)
class WorkFolderDTO:
    id: int
    library_id: int
    work_id: int
    folder_id: int
    created_at: datetime


def _folder_dto(row: Folder) -> FolderDTO:
    return FolderDTO(
        id=row.id,
        library_id=row.library_id,
        parent_folder_id=row.parent_folder_id,
        name=row.name,
        created_at=row.created_at,
    )


def _work_folder_dto(row: WorkFolder) -> WorkFolderDTO:
    return WorkFolderDTO(
        id=row.id,
        library_id=row.library_id,
        work_id=row.work_id,
        folder_id=row.folder_id,
        created_at=row.created_at,
    )


def _get_folder_row(db: Session, folder_id: int) -> Folder:
    row = db.get(Folder, folder_id)
    if row is None:
        raise FolderNotFound(f"文件夹不存在：{folder_id}")
    return row


def _is_ancestor_or_self(db: Session, candidate_id: int, target_id: int) -> bool:
    """`candidate_id` 是不是 `target_id` 本身，或者是它的某一级祖先——
    `move_folder` 靠这个判断"新父节点在不在要移动的那棵子树里面"（环检测）。
    """
    node_id: int | None = candidate_id
    while node_id is not None:
        if node_id == target_id:
            return True
        node_id = db.scalar(select(Folder.parent_folder_id).where(Folder.id == node_id))
    return False


# ── 文件夹 ───────────────────────────────────────────────────────────────


def create_folder(
    db: Session, *, library_id: int, name: str, parent_folder_id: int | None = None
) -> FolderDTO:
    name = name.strip()
    if not name:
        raise ValueError("文件夹名不能为空")

    if parent_folder_id is not None:
        parent = _get_folder_row(db, parent_folder_id)
        if parent.library_id != library_id:
            raise ValueError("parent_folder_id 属于另一个库")

    row = Folder(library_id=library_id, parent_folder_id=parent_folder_id, name=name)
    db.add(row)
    db.flush()
    return _folder_dto(row)


def get_folder(db: Session, folder_id: int) -> FolderDTO:
    return _folder_dto(_get_folder_row(db, folder_id))


def rename_folder(db: Session, folder_id: int, name: str) -> FolderDTO:
    name = name.strip()
    if not name:
        raise ValueError("文件夹名不能为空")

    row = _get_folder_row(db, folder_id)
    row.name = name
    db.flush()
    return _folder_dto(row)


def move_folder(db: Session, folder_id: int, new_parent_folder_id: int | None) -> FolderDTO:
    """把一个文件夹挪到另一个父节点下（`None` = 挪到根）。拒绝把它挪进自己
    或自己的子孙——那会在树里造出一个环。
    """
    row = _get_folder_row(db, folder_id)

    if new_parent_folder_id is not None:
        if new_parent_folder_id == folder_id or _is_ancestor_or_self(db, new_parent_folder_id, folder_id):
            raise FolderCycle(f"不能把文件夹 {folder_id} 移到它自己的子孙 {new_parent_folder_id} 下面")
        new_parent = _get_folder_row(db, new_parent_folder_id)
        if new_parent.library_id != row.library_id:
            raise ValueError("new_parent_folder_id 属于另一个库")

    row.parent_folder_id = new_parent_folder_id
    db.flush()
    return _folder_dto(row)


def _collect_subtree_ids_top_down(db: Session, folder_id: int) -> list[int]:
    order = []
    queue = [folder_id]
    while queue:
        current = queue.pop(0)
        order.append(current)
        children = db.scalars(select(Folder.id).where(Folder.parent_folder_id == current)).all()
        queue.extend(children)
    return order


def delete_folder(db: Session, folder_id: int) -> None:
    """删除一个文件夹——连同它的全部子文件夹（递归）一起删，但**不删任何
    work**，只清理 work↔folder 的关联行。子文件夹先删、父文件夹后删（自底向
    上），避免自引用 FK 在真实强校验的数据库上报错。
    """
    _get_folder_row(db, folder_id)  # 存在性校验

    subtree_ids = _collect_subtree_ids_top_down(db, folder_id)
    for fid in reversed(subtree_ids):
        for link in db.scalars(select(WorkFolder).where(WorkFolder.folder_id == fid)):
            db.delete(link)
        folder_row = db.get(Folder, fid)
        if folder_row is not None:
            db.delete(folder_row)
    db.flush()


def list_folders(db: Session, *, library_id: int, parent_folder_id: int | None = _UNSET) -> list[FolderDTO]:
    """`parent_folder_id` 不传 → 返回整个库的全部文件夹（扁平列表，调用方
    自己用 `parent_folder_id` 字段拼树）。传了（哪怕是 `None` 代表根层）→
    只返回该层的直接子文件夹。
    """
    stmt = select(Folder).where(Folder.library_id == library_id)
    if parent_folder_id is not _UNSET:
        stmt = stmt.where(Folder.parent_folder_id == parent_folder_id)
    stmt = stmt.order_by(Folder.name)
    return [_folder_dto(row) for row in db.scalars(stmt)]


PATH_SEPARATOR = "/"


def _split_folder_path(path: str) -> list[str]:
    """把一条完整路径切成逐级的名字。**「这条路径的写法合不合法」只有这一个住处。**

    `resolve_folder_path` 和 `ensure_folder_path` 都走它。原来这段校验在两个
    函数里各抄了一遍（连报错文案都是逐字相同的两份），而 `ensure_folder_path`
    的 docstring 已经写着"共用同一套路径校验"——说明当时就知道该共用，只是
    抄了。抄歪的那一次没人会发现（§58.4 的形状）。
    """
    segments = [seg.strip() for seg in path.split(PATH_SEPARATOR)]
    if not segments or any(not seg for seg in segments):
        raise InvalidFolderPath(f"文件夹路径不合法：{path!r}（不能有空的一段）")
    return segments


def _unique_child(
    db: Session,
    *,
    library_id: int,
    parent_folder_id: int | None,
    segment: str,
    walked: list[str],
) -> tuple[FolderDTO | None, list[FolderDTO]]:
    """逐级下行的那一步：那一级里叫 `segment` 的子文件夹，恰好一个就给它，
    一个都没有就给 `None`。第二项是那一级的全部子文件夹，给调用方拼
    「那一级实际有哪些」用。

    **同名兄弟怎么办只有这一个住处**：`AmbiguousFolderPath` 在这里抛，所以
    "找" 和 "按需建" 两条路对这一档的处理不可能长歪——两条路真正不一样的
    只有「那一级没有」那一个分支（报错 vs 新建）。
    """
    children = list_folders(db, library_id=library_id, parent_folder_id=parent_folder_id)
    matches = [child for child in children if child.name == segment]
    if len(matches) > 1:
        where = PATH_SEPARATOR.join(walked) or "根目录"
        ids = "、".join(str(child.id) for child in matches)
        raise AmbiguousFolderPath(
            f"{where} 下有 {len(matches)} 个都叫 {segment!r} 的文件夹（id: {ids}），"
            f"这条路径指不到唯一一个——改用 folder_id"
        )
    return (matches[0] if matches else None), children


def resolve_folder_path(db: Session, *, library_id: int, path: str) -> FolderDTO:
    """按**从文库根开始的完整路径**找一个文件夹，比如 `"f2/f1"`。

    ★ 完整路径，不是"在树里找一个叫这个名字的"。服务器上是 `f2/f1` 时传
    `"f1"` **算不匹配**——因为"树里哪儿有个叫 f1 的"这个问题可以有多个答案，
    而调用方要的是一个确定的文件夹。逐级下行只有一个答案（或者没有）。

    Raises:
        InvalidFolderPath: 这条路径本身写坏了（有空的一段）。
        FolderNotFound: 某一级没有这个名字的子文件夹。错误信息里带上**那一级
            实际有哪些**，否则用户只知道"没找到"、不知道自己错在第几段。
        AmbiguousFolderPath: 某一级有两个同名子文件夹（库表上没有唯一约束，
            这是真能发生的）。

    名字里带 `/` 的文件夹用这条路**指不到**——`/` 是分隔符，而 PubMed 式的
    转义写法这里没有定义。那种情况下调用方传 `folder_id`。
    """
    parent_id: int | None = None
    current: FolderDTO | None = None
    walked: list[str] = []
    for segment in _split_folder_path(path):
        current, children = _unique_child(
            db, library_id=library_id, parent_folder_id=parent_id, segment=segment, walked=walked
        )
        if current is None:
            where = PATH_SEPARATOR.join(walked) or "根目录"
            available = "、".join(child.name for child in children) or "（空）"
            raise FolderNotFound(f"{where} 下没有叫 {segment!r} 的文件夹。那一级有：{available}")
        walked.append(segment)
        parent_id = current.id
    assert current is not None  # 路径非空（_split_folder_path 保证），循环至少走一轮
    return current


def ensure_folder_path(db: Session, *, library_id: int, path: str) -> tuple[FolderDTO, bool]:
    """按完整路径找文件夹，**缺的那几级就建出来**。返回 `(文件夹, 这次有没有新建)`。

    和 `resolve_folder_path` 共用 `_split_folder_path`（路径写法）和
    `_unique_child`（逐级下行 + 同名兄弟）——"这条路径指到哪"只有一个住处，
    这里只是把「那一级没有」从报错换成新建。

    `created` 这个布尔值要回给调用方：路径打错一个字母时，这个函数会**悄悄
    建出一个新文件夹**，而"找到了"和"刚建的"在返回值里长得一模一样。调用方
    （API 响应、界面提示）必须能把这个区别说出来，否则 291 篇文献进了一个
    叫 `brwon` 的新文件夹，而请求是成功返回的。

    Raises:
        InvalidFolderPath: 这条路径本身写坏了（有空的一段）。**这一档不新建**
            ——写坏的路径里没有一个"该建成什么样"的答案。
        AmbiguousFolderPath: 某一级有两个同名子文件夹。**这一档仍然报错，
            不会新建**——指不到唯一一个的时候，新建第三个只会让它更糟。
    """
    parent_id: int | None = None
    current: FolderDTO | None = None
    created = False
    walked: list[str] = []
    for segment in _split_folder_path(path):
        current, _ = _unique_child(
            db, library_id=library_id, parent_folder_id=parent_id, segment=segment, walked=walked
        )
        if current is None:
            current = create_folder(
                db, library_id=library_id, name=segment, parent_folder_id=parent_id
            )
            created = True
        walked.append(segment)
        parent_id = current.id
    assert current is not None  # 路径非空（_split_folder_path 保证），循环至少走一轮
    return current, created


def list_folder_paths(db: Session, *, library_id: int) -> list[tuple[FolderDTO, str]]:
    """这个库里每个文件夹和它的**完整路径**，按路径排序。

    存在的理由：`folder` 参数收的是完整路径，那调用方总得有办法知道**有哪些
    路径可填**。否则"用路径不用 id"只是把一个猜不出来的数字换成一个猜不出来
    的字符串。

    一次 `list_folders` 读完，路径在内存里拼（和 `flatten_tree` 一样纯内存）
    ——不是逐个调 `folder_path_of`，那是每个文件夹 O(深度) 次查询。
    """
    folders = list_folders(db, library_id=library_id)
    by_id = {folder.id: folder for folder in folders}
    out: list[tuple[FolderDTO, str]] = []
    for folder in folders:
        segments = [folder.name]
        current = folder.parent_folder_id
        seen = {folder.id}
        while current is not None and current in by_id and current not in seen:
            seen.add(current)
            parent = by_id[current]
            segments.append(parent.name)
            current = parent.parent_folder_id
        out.append((folder, PATH_SEPARATOR.join(reversed(segments))))
    out.sort(key=lambda pair: pair[1])
    return out


def folder_path_of(db: Session, folder_id: int) -> str:
    """反过来：一个文件夹的完整路径。`resolve_folder_path` 的逆，用来在报错
    和 API 响应里把 id 说成人能记住的样子（用户 2026-10-28：「id 如果是数字
    没法记住」）。"""
    segments: list[str] = []
    current: int | None = folder_id
    seen: set[int] = set()
    while current is not None:
        if current in seen:  # 理论上 move_folder 的 FolderCycle 已经挡住了
            raise FolderCycle(f"文件夹 {folder_id} 的祖先链成环")
        seen.add(current)
        row = _get_folder_row(db, current)
        segments.append(row.name)
        current = row.parent_folder_id
    return PATH_SEPARATOR.join(reversed(segments))


# ── work ↔ folder 关联 ───────────────────────────────────────────────────


def add_work_to_folder(db: Session, *, library_id: int, work_id: int, folder_id: int) -> WorkFolderDTO:
    """把一篇文献加入一个文件夹。同一对 `(work_id, folder_id)` 重复加是幂
    等的，直接返回已有行，不重复插入、不报错。
    """
    folder = _get_folder_row(db, folder_id)
    if folder.library_id != library_id:
        raise ValueError("folder_id 不属于这个库")

    existing = db.scalar(
        select(WorkFolder).where(WorkFolder.work_id == work_id, WorkFolder.folder_id == folder_id)
    )
    if existing is not None:
        return _work_folder_dto(existing)

    row = WorkFolder(library_id=library_id, work_id=work_id, folder_id=folder_id)
    db.add(row)
    db.flush()
    return _work_folder_dto(row)


def remove_work_from_folder(db: Session, *, work_id: int, folder_id: int) -> None:
    row = db.scalar(
        select(WorkFolder).where(WorkFolder.work_id == work_id, WorkFolder.folder_id == folder_id)
    )
    if row is None:
        raise WorkFolderNotFound(f"文献 {work_id} 不在文件夹 {folder_id} 里")
    db.delete(row)
    db.flush()


def list_folders_for_work(db: Session, work_id: int) -> list[FolderDTO]:
    folder_ids = db.scalars(select(WorkFolder.folder_id).where(WorkFolder.work_id == work_id)).all()
    if not folder_ids:
        return []
    rows = db.scalars(select(Folder).where(Folder.id.in_(folder_ids)).order_by(Folder.name))
    return [_folder_dto(row) for row in rows]


def list_work_ids_in_folder(db: Session, folder_id: int) -> list[int]:
    """只返回裸 `work_id`，不返回 `WorkDTO`——本模块不认识 `domain.works`，
    把 id 展开成完整文献记录是调用方（`library_browse`）的工作。
    """
    rows = db.scalars(
        select(WorkFolder.work_id).where(WorkFolder.folder_id == folder_id).order_by(WorkFolder.created_at)
    )
    return list(rows)


def list_work_ids_with_any_folder(db: Session, *, library_id: int) -> set[int]:
    """这个库里至少在一个文件夹里的全部 `work_id`，不分是哪个文件夹——给
    `features/library_browse` 的筛选分面（Is in folder / Not in folder）用。"""
    rows = db.scalars(select(WorkFolder.work_id).where(WorkFolder.library_id == library_id).distinct())
    return set(rows)


def flatten_tree(folders: list[FolderDTO]) -> list[tuple[FolderDTO, int]]:
    """按父子关系拼成一份"父节点后面紧跟它的子节点"的缩进扁平列表，调用方
    按 `depth` 加缩进渲染，不需要递归 Jinja 宏。纯内存操作，不开表——原来是
    原来是那个独立文件夹管理页的私有助手（2026-10-26 已删），文献库左侧栏的文件夹树也要同一
    套排序/缩进逻辑，挪到这里两边都能 import。
    """
    children_by_parent: dict[int | None, list[FolderDTO]] = {}
    for folder in folders:
        children_by_parent.setdefault(folder.parent_folder_id, []).append(folder)
    for siblings in children_by_parent.values():
        siblings.sort(key=lambda f: f.name)

    ordered: list[tuple[FolderDTO, int]] = []

    def visit(parent_id: int | None, depth: int) -> None:
        for folder in children_by_parent.get(parent_id, []):
            ordered.append((folder, depth))
            visit(folder.id, depth + 1)

    visit(None, 0)
    return ordered
