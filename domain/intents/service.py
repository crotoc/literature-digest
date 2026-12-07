"""domain/intents 的业务逻辑：研究意图的 CRUD + 查询编译版本 + 发现运行
记录 + 候选文献 + 跨轮去重标记。

本模块不认识 `domain.works`/`domain.jobs`/`adapters.sources`/
`adapters.llm` 的任何东西——`job_id` 只是裸 `int`，`source`/`source_id`
只是调用方约定的字符串，`query_json` 的内部结构（哪些 key、每个 source
的查询语法）完全由 `features/query_planner`/`features/discovery` 自己
解释，这里只负责存取。

本模块的函数全部接收调用方传入的 `Session`，自己不建 session、不 commit、
不 rollback——约定同 `domain/accounts/service.py`。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from domain.intents.models import (
    Candidate,
    DiscoveryRun,
    Intent,
    IntentDestination,
    IntentSeen,
    IntentVersion,
)
from infra.errors import NotFound

_UNSET = object()


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


# ── 异常 ─────────────────────────────────────────────────────────────────


class IntentNotFound(NotFound):
    code = "intent_not_found"


class IntentVersionNotFound(NotFound):
    code = "intent_version_not_found"


class DiscoveryRunNotFound(NotFound):
    code = "discovery_run_not_found"


# ── DTO ──────────────────────────────────────────────────────────────────


#: 这个 intent 可以挂哪几种"搜索类型"——具体每种类型对应哪几个数据源
#: 适配器、产出什么 `item_type`，是 `features/discovery` 的知识，这里只
#: 管"这是一个合法值吗"，和 `IntentVersion.source` 只认 `"ai"`/`"override"`
#: 同一条纪律。
SEARCH_KINDS = frozenset({"literature", "grant"})


def _parse_search_kinds(raw: str) -> tuple[str, ...]:
    return tuple(part for part in raw.split(",") if part)


def _serialize_search_kinds(kinds: Sequence[str]) -> str:
    return ",".join(kinds)


def _validate_search_kinds(kinds: Sequence[str]) -> tuple[str, ...]:
    deduped = tuple(dict.fromkeys(kinds))
    if not deduped:
        raise ValueError("search_kinds 不能是空的，至少要选一种")
    unknown = [k for k in deduped if k not in SEARCH_KINDS]
    if unknown:
        raise ValueError(f"search_kinds 只能是 {sorted(SEARCH_KINDS)} 之一，收到未知值 {unknown!r}")
    return deduped


@dataclass(frozen=True)
class IntentDTO:
    id: int
    account_id: int
    name: str
    question_text: str
    enabled: bool
    candidate_limit: int
    lookback_days: int
    query_override: str | None
    search_kinds: tuple[str, ...]
    telegram_thread_id: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class IntentVersionDTO:
    id: int
    intent_id: int
    query_json: dict
    source: str
    model: str | None
    status: str
    error: str | None
    created_at: datetime


@dataclass(frozen=True)
class DiscoveryRunDTO:
    id: int
    intent_id: int
    intent_version_id: int
    job_id: int
    status: str
    candidate_count: int
    new_candidate_count: int
    error: str | None
    started_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class CandidateDTO:
    id: int
    discovery_run_id: int
    intent_id: int
    source: str
    source_id: str
    title: str | None
    url: str | None
    payload: dict | None
    created_at: datetime


def _intent_dto(row: Intent) -> IntentDTO:
    return IntentDTO(
        id=row.id,
        account_id=row.account_id,
        name=row.name,
        question_text=row.question_text,
        enabled=row.enabled,
        candidate_limit=row.candidate_limit,
        lookback_days=row.lookback_days,
        query_override=row.query_override,
        search_kinds=_parse_search_kinds(row.search_kinds),
        telegram_thread_id=row.telegram_thread_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _version_dto(row: IntentVersion) -> IntentVersionDTO:
    return IntentVersionDTO(
        id=row.id,
        intent_id=row.intent_id,
        query_json=row.query_json,
        source=row.source,
        model=row.model,
        status=row.status,
        error=row.error,
        created_at=row.created_at,
    )


def _run_dto(row: DiscoveryRun) -> DiscoveryRunDTO:
    return DiscoveryRunDTO(
        id=row.id,
        intent_id=row.intent_id,
        intent_version_id=row.intent_version_id,
        job_id=row.job_id,
        status=row.status,
        candidate_count=row.candidate_count,
        new_candidate_count=row.new_candidate_count,
        error=row.error,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


def _candidate_dto(row: Candidate) -> CandidateDTO:
    return CandidateDTO(
        id=row.id,
        discovery_run_id=row.discovery_run_id,
        intent_id=row.intent_id,
        source=row.source,
        source_id=row.source_id,
        title=row.title,
        url=row.url,
        payload=row.payload_json,
        created_at=row.created_at,
    )


def _get_intent_row(db: Session, intent_id: int) -> Intent:
    row = db.get(Intent, intent_id)
    if row is None:
        raise IntentNotFound(f"研究意图不存在：{intent_id}")
    return row


def _get_run_row(db: Session, run_id: int) -> DiscoveryRun:
    row = db.get(DiscoveryRun, run_id)
    if row is None:
        raise DiscoveryRunNotFound(f"发现运行记录不存在：{run_id}")
    return row


# ── 研究意图 ─────────────────────────────────────────────────────────────


def create_intent(
    db: Session,
    *,
    account_id: int,
    name: str,
    question_text: str,
    candidate_limit: int = 40,
    lookback_days: int = 7,
    query_override: str | None = None,
    search_kinds: Sequence[str] = ("literature",),
) -> IntentDTO:
    name = name.strip()
    question_text = question_text.strip()
    if not name:
        raise ValueError("研究意图名称不能为空")
    if not question_text:
        raise ValueError("研究问题描述不能为空")
    if candidate_limit <= 0:
        raise ValueError("candidate_limit 必须大于 0")
    if lookback_days <= 0:
        raise ValueError("lookback_days 必须大于 0")
    search_kinds = _validate_search_kinds(search_kinds)
    existing = db.scalar(
        select(Intent.id).where(Intent.account_id == account_id, Intent.name == name)
    )
    if existing is not None:
        # `cmd=discover`/`cmd=mkintent` 按名字找意图（内部自增 id 记不住也
        # 抄不对）——重名会让"按名字找恰好一个"失效，所以这里拦在建的时候，
        # 不是留给查找那一刻去报"有歧义"。
        raise ValueError(f"已经有一个叫 {name!r} 的研究意图了，换一个名字")

    row = Intent(
        account_id=account_id,
        name=name,
        question_text=question_text,
        candidate_limit=candidate_limit,
        lookback_days=lookback_days,
        query_override=query_override.strip() if query_override else None,
        search_kinds=_serialize_search_kinds(search_kinds),
    )
    db.add(row)
    db.flush()
    return _intent_dto(row)


def get_intent(db: Session, intent_id: int) -> IntentDTO:
    return _intent_dto(_get_intent_row(db, intent_id))


def update_intent(
    db: Session,
    intent_id: int,
    *,
    name: str = _UNSET,
    question_text: str = _UNSET,
    enabled: bool = _UNSET,
    candidate_limit: int = _UNSET,
    lookback_days: int = _UNSET,
    query_override: str | None = _UNSET,
    search_kinds: Sequence[str] = _UNSET,
    telegram_thread_id: int | None = _UNSET,
) -> IntentDTO:
    row = _get_intent_row(db, intent_id)

    # ★ 先把全部要改的字段校验完、算出最终值，一个都不先写进 `row`——
    # 等全部校验通过了才在下面一次性赋值。原来是"校验一个字段就顺手赋值
    # 这个字段"，字段之间排了个固定顺序，后面字段校验失败时前面字段已经
    # 写进了 ORM 对象的内存属性（哪怕这次 `db.flush()` 永远不会走到）。
    # 真实撞到的后果：设置页表单一次提交整条意图的全部字段，`search_kinds`
    # 校验失败（比如复选框一个都没勾），但排在它前面的 `candidate_limit`/
    # `lookback_days` 已经改到了 `row` 上——这次请求后续任何一次查询触发
    # 的 autoflush（比如报错页面重新渲染意图列表那一下）会把这半条更新
    # 悄悄带进数据库，而调用方以为整条更新因为异常根本没发生。
    new_name = name.strip() if name is not _UNSET else _UNSET
    if new_name is not _UNSET and not new_name:
        raise ValueError("研究意图名称不能为空")
    new_question_text = question_text.strip() if question_text is not _UNSET else _UNSET
    if new_question_text is not _UNSET and not new_question_text:
        raise ValueError("研究问题描述不能为空")
    if candidate_limit is not _UNSET and candidate_limit <= 0:
        raise ValueError("candidate_limit 必须大于 0")
    if lookback_days is not _UNSET and lookback_days <= 0:
        raise ValueError("lookback_days 必须大于 0")
    new_search_kinds = (
        _serialize_search_kinds(_validate_search_kinds(search_kinds))
        if search_kinds is not _UNSET
        else _UNSET
    )

    if new_name is not _UNSET:
        row.name = new_name
    if new_question_text is not _UNSET:
        row.question_text = new_question_text
    if enabled is not _UNSET:
        row.enabled = enabled
    if candidate_limit is not _UNSET:
        row.candidate_limit = candidate_limit
    if lookback_days is not _UNSET:
        row.lookback_days = lookback_days
    if query_override is not _UNSET:
        row.query_override = query_override.strip() if query_override else None
    if new_search_kinds is not _UNSET:
        row.search_kinds = new_search_kinds
    if telegram_thread_id is not _UNSET:
        row.telegram_thread_id = telegram_thread_id
    db.flush()
    return _intent_dto(row)


def delete_intent(db: Session, intent_id: int) -> None:
    """删除一个研究意图，级联删掉它名下的全部版本/发现运行/候选/去重标记
    ——这些东西离开 intent 本身都没有意义，不像 `domain/works` 的软删那种
    "要保留历史"的场景。"""
    row = _get_intent_row(db, intent_id)
    run_ids = list(db.scalars(select(DiscoveryRun.id).where(DiscoveryRun.intent_id == intent_id)))
    for candidate in db.scalars(select(Candidate).where(Candidate.intent_id == intent_id)):
        db.delete(candidate)
    for seen in db.scalars(select(IntentSeen).where(IntentSeen.intent_id == intent_id)):
        db.delete(seen)
    if run_ids:
        for run in db.scalars(select(DiscoveryRun).where(DiscoveryRun.id.in_(run_ids))):
            db.delete(run)
    for version in db.scalars(select(IntentVersion).where(IntentVersion.intent_id == intent_id)):
        db.delete(version)
    for route in db.scalars(select(IntentDestination).where(IntentDestination.intent_id == intent_id)):
        db.delete(route)
    db.delete(row)
    db.flush()


def list_intents(db: Session, *, account_id: int) -> list[IntentDTO]:
    rows = db.scalars(select(Intent).where(Intent.account_id == account_id).order_by(Intent.id))
    return [_intent_dto(row) for row in rows]


# ── 查询编译版本 ─────────────────────────────────────────────────────────


def create_intent_version(
    db: Session,
    *,
    intent_id: int,
    query_json: dict,
    source: str,
    model: str | None = None,
    status: str = "ready",
    error: str | None = None,
) -> IntentVersionDTO:
    if source not in ("ai", "override"):
        raise ValueError(f"未知的版本来源：{source!r}，必须是 'ai' 或 'override'")
    if status not in ("ready", "failed"):
        raise ValueError(f"未知的版本状态：{status!r}，必须是 'ready' 或 'failed'")

    row = IntentVersion(
        intent_id=intent_id,
        query_json=dict(query_json),
        source=source,
        model=model,
        status=status,
        error=error,
    )
    db.add(row)
    db.flush()
    return _version_dto(row)


def get_latest_ready_version(db: Session, intent_id: int) -> IntentVersionDTO | None:
    row = db.scalar(
        select(IntentVersion)
        .where(IntentVersion.intent_id == intent_id, IntentVersion.status == "ready")
        .order_by(IntentVersion.created_at.desc())
        .limit(1)
    )
    return _version_dto(row) if row is not None else None


def list_intent_versions(db: Session, intent_id: int) -> list[IntentVersionDTO]:
    rows = db.scalars(
        select(IntentVersion).where(IntentVersion.intent_id == intent_id).order_by(
            IntentVersion.created_at.desc()
        )
    )
    return [_version_dto(row) for row in rows]


# ── 发现运行记录 ─────────────────────────────────────────────────────────


def create_discovery_run(
    db: Session, *, intent_id: int, intent_version_id: int, job_id: int
) -> DiscoveryRunDTO:
    row = DiscoveryRun(
        intent_id=intent_id,
        intent_version_id=intent_version_id,
        job_id=job_id,
        status="running",
    )
    db.add(row)
    db.flush()
    return _run_dto(row)


def finish_discovery_run(
    db: Session,
    run_id: int,
    *,
    status: str,
    candidate_count: int,
    new_candidate_count: int,
    error: str | None = None,
) -> DiscoveryRunDTO:
    if status not in ("succeeded", "failed"):
        raise ValueError(f"未知的结束状态：{status!r}，必须是 'succeeded' 或 'failed'")
    row = _get_run_row(db, run_id)
    row.status = status
    row.candidate_count = candidate_count
    row.new_candidate_count = new_candidate_count
    row.error = error
    row.finished_at = _utcnow()
    db.flush()
    return _run_dto(row)


def get_discovery_run(db: Session, run_id: int) -> DiscoveryRunDTO:
    return _run_dto(_get_run_row(db, run_id))


def list_discovery_runs(db: Session, *, intent_id: int, limit: int = 20) -> list[DiscoveryRunDTO]:
    rows = db.scalars(
        select(DiscoveryRun)
        .where(DiscoveryRun.intent_id == intent_id)
        .order_by(DiscoveryRun.started_at.desc())
        .limit(limit)
    )
    return [_run_dto(row) for row in rows]


# ── 候选文献 + 跨轮去重 ────────────────────────────────────────────────────


def is_seen(db: Session, *, intent_id: int, source: str, source_id: str) -> bool:
    row = db.scalar(
        select(IntentSeen.id).where(
            IntentSeen.intent_id == intent_id,
            IntentSeen.source == source,
            IntentSeen.source_id == source_id,
        )
    )
    return row is not None


def mark_seen(db: Session, *, intent_id: int, source: str, source_id: str) -> None:
    """记"这个 intent 见过这条来源记录了"，用于下一轮发现跳过重复。重复
    标记是幂等的——已经标记过就什么都不做。`outcome` 这时还不知道（候选
    还没判），留 NULL，后续用 `set_seen_outcome` 补上。"""
    if is_seen(db, intent_id=intent_id, source=source, source_id=source_id):
        return
    row = IntentSeen(intent_id=intent_id, source=source, source_id=source_id)
    db.add(row)
    db.flush()


def forget_unimported_seen(db: Session, intent_id: int) -> int:
    """忘掉「见过但没入库」的记录（判过不相关的、还没判完的），让下一轮按**新的**问题重新判一遍。
    已入库的保留（不重复推送）。研究问题改了才需要——用户的原话是「一次可能说不准，边做边改」。返回忘了几条。"""
    rows = list(db.scalars(select(IntentSeen).where(
        IntentSeen.intent_id == intent_id,
        or_(IntentSeen.outcome.is_(None), IntentSeen.outcome != "imported"))))
    for row in rows:
        db.delete(row)
    db.flush()
    return len(rows)


def set_seen_outcome(
    db: Session, *, intent_id: int, source: str, source_id: str, outcome: str
) -> None:
    """候选被流水线判完之后补记它的去向。`outcome` 必须是 'imported' 或
    'dismissed'——两者都是"流水线真的判过"，不是 `_already_in_library`
    那种短路（那种情况下这一列永远留 NULL，见 `IntentSeen.outcome` 的
    docstring）。这一行必须已经存在（`mark_seen` 先于它调用），不存在是
    调用方的编排错误，直接让 `AttributeError` 爆出来，不吞。"""
    if outcome not in ("imported", "dismissed"):
        raise ValueError(f"未知的 outcome：{outcome!r}，必须是 'imported' 或 'dismissed'")
    row = db.scalar(
        select(IntentSeen).where(
            IntentSeen.intent_id == intent_id,
            IntentSeen.source == source,
            IntentSeen.source_id == source_id,
        )
    )
    if row is None:
        raise ValueError(
            f"候选 {source}:{source_id} 在 intent {intent_id} 下还没有 IntentSeen 记录，"
            "set_seen_outcome 必须在 mark_seen 之后调用"
        )
    row.outcome = outcome
    db.flush()


def create_candidate(
    db: Session,
    *,
    discovery_run_id: int,
    intent_id: int,
    source: str,
    source_id: str,
    title: str | None = None,
    url: str | None = None,
    payload: dict | None = None,
) -> CandidateDTO:
    """新建一条候选文献记录。同一个 intent 下 `(source, source_id)` 重复
    是幂等的，直接返回已有那条——理由同 `domain.tags.create_tag` 的同名
    说明：调用方（`features/discovery`）不需要先查一遍这个候选是不是已经
    存在。"""
    existing = db.scalar(
        select(Candidate).where(
            Candidate.intent_id == intent_id,
            Candidate.source == source,
            Candidate.source_id == source_id,
        )
    )
    if existing is not None:
        return _candidate_dto(existing)

    row = Candidate(
        discovery_run_id=discovery_run_id,
        intent_id=intent_id,
        source=source,
        source_id=source_id,
        title=title,
        url=url,
        payload_json=dict(payload) if payload else None,
    )
    db.add(row)
    db.flush()
    return _candidate_dto(row)


def delete_candidate(db: Session, candidate_id: int) -> None:
    """候选被流水线处理完（导入成 work，或判定不相关）之后删掉这一行。
    `Candidate` 是纯中间态，不是历史档案——处理结果要么已经搬进
    `domain.works`（导入了），要么已经不需要了（判掉了），长期去重靠
    `IntentSeen`（见它的 docstring），不靠这张表堆积。删一条不存在的
    candidate_id 是幂等的，不报错——调用方可能在重试路径上重复删同一条。"""
    row = db.get(Candidate, candidate_id)
    if row is None:
        return
    db.delete(row)
    db.flush()


def list_candidates(
    db: Session, *, intent_id: int, discovery_run_id: int | None = _UNSET, limit: int = 100
) -> list[CandidateDTO]:
    stmt = select(Candidate).where(Candidate.intent_id == intent_id)
    if discovery_run_id is not _UNSET:
        stmt = stmt.where(Candidate.discovery_run_id == discovery_run_id)
    stmt = stmt.order_by(Candidate.created_at.desc()).limit(limit)
    return [_candidate_dto(row) for row in db.scalars(stmt)]


# ── 推送路由：意图 → 目的地（+ 目的地里的话题） ────────────────────────────────


def list_intent_destination_ids(db: Session, intent_id: int) -> list[int]:
    """这个意图被选了哪些目的地；空 = 没选过，跟随默认。"""
    return list(db.scalars(
        select(IntentDestination.destination_id).where(IntentDestination.intent_id == intent_id)
        .order_by(IntentDestination.id)))


def set_intent_destinations(db: Session, intent_id: int, destination_ids: Sequence[int]) -> list[int]:
    """整组替换（传目标集合，不是增减）。传空 = 回到跟随默认。"""
    _get_intent_row(db, intent_id)
    wanted = list(dict.fromkeys(int(x) for x in destination_ids))
    for row in db.scalars(select(IntentDestination).where(IntentDestination.intent_id == intent_id)):
        if row.destination_id not in wanted:
            db.delete(row)
    have = set(list_intent_destination_ids(db, intent_id))
    for destination_id in wanted:
        if destination_id not in have:
            db.add(IntentDestination(intent_id=intent_id, destination_id=destination_id))
    db.flush()
    return wanted


def forget_destination(db: Session, destination_id: int) -> None:
    """某条目的地被删了：清掉所有指向它的路由（意图自动退回跟随默认）。话题记录在 `domain.rooms`。"""
    routes = select(IntentDestination).where(IntentDestination.destination_id == destination_id)
    for row in db.scalars(routes):
        db.delete(row)
    db.flush()
