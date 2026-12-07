"""命令对话的分段与目录：切段、列目录、读某一段、写卡片。原文不改不删，只记范围。

切段规则（机械、确定，不让 AI 判断）：和上一条停顿超过 `GAP`、本段正文超过 `MAX_CHARS`、
或者用户说了「换个话题」（一条 `kind="break"` 标记）。**最后一段还在进行中时不落库**
（停顿超过 GAP 才算收口），所以最近的对话在记忆里，更早的在目录里。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from domain.ai_control.models import AiControlMessage, AiControlSegment
from domain.ai_control.service import MessageDTO, _message_dto

GAP = timedelta(minutes=30)
MAX_CHARS = 6000
MAX_DESCRIBE_ATTEMPTS = 3
_WORK_ID = re.compile(r"\bid\s*=\s*(\d+)")


class SegmentNotFound(Exception):
    """这一段不存在，或不属于这个账号。"""


@dataclass(frozen=True)
class SegmentDTO:
    id: int
    first_message_id: int
    last_message_id: int
    started_at: datetime
    ended_at: datetime
    title: str
    summary: str
    tags: list[str]
    work_ids: list[int]
    described: bool


def _dto(row: AiControlSegment) -> SegmentDTO:
    return SegmentDTO(row.id, row.first_message_id, row.last_message_id, row.started_at, row.ended_at,
                      row.title, row.summary, row.tags.split(), [int(x) for x in row.work_ids.split()],
                      row.described)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _command_messages(account_id: int):
    return select(AiControlMessage).where(
        AiControlMessage.account_id == account_id, AiControlMessage.room_id.is_(None),
        AiControlMessage.kind.in_(("text", "break")))


def sync_segments(db: Session, *, account_id: int, now: datetime | None = None) -> int:
    """把还没分段的命令对话切成段落库（惰性：读目录前、机器人处理完消息后调）。返回新增几段。"""
    now = now or _now()
    covered = db.scalar(select(func.max(AiControlSegment.last_message_id))
                        .where(AiControlSegment.account_id == account_id)) or 0
    rows = db.scalars(_command_messages(account_id).where(AiControlMessage.id > covered)
                      .order_by(AiControlMessage.id)).all()
    groups: list[tuple[list[AiControlMessage], bool]] = []      # (消息, 是否已收口)
    current: list[AiControlMessage] = []
    size = 0
    for row in rows:
        if row.kind == "break":
            if current:
                groups.append((current, True))
            current, size = [], 0
            continue
        if current and (row.created_at - current[-1].created_at > GAP or size >= MAX_CHARS):
            groups.append((current, True))
            current, size = [], 0
        current.append(row)
        size += len(row.body)
    if current and now - current[-1].created_at > GAP:
        groups.append((current, True))
    added = 0
    for messages, _closed in groups:
        first_user = next((m.body.strip() for m in messages if m.direction == "in"), messages[0].body.strip())
        ids = sorted({int(x) for m in messages for x in _WORK_ID.findall(m.body)})
        row = AiControlSegment(
            account_id=account_id, first_message_id=messages[0].id, last_message_id=messages[-1].id,
            started_at=messages[0].created_at, ended_at=messages[-1].created_at,
            title=(first_user.splitlines()[0] if first_user else "对话")[:80],
            work_ids=" ".join(map(str, ids)))
        try:
            with db.begin_nested():               # 另一个进程刚好切了同一段：跳过这条，不影响外层事务
                db.add(row)
                db.flush()
        except IntegrityError:
            continue
        added += 1
    return added


def post_topic_break(db: Session, *, account_id: int) -> None:
    """用户说「换个话题」：在这里切一刀（隐藏标记，不显示、不镜像）。"""
    db.add(AiControlMessage(account_id=account_id, room_id=None, direction="out", kind="break", body="",
                            handled=True, origin="agent", tg_sent=True, tg_buttons_cleared=True))
    db.flush()


def list_segments(
    db: Session, *, account_id: int, query: str | None = None, since: datetime | None = None,
    limit: int = 30, offset: int = 0,
) -> tuple[list[SegmentDTO], int]:
    """目录：最新的在前。`query` 在标题/摘要/标签**和段内原文**里找。返回 (本页, 总数)。"""
    stmt = select(AiControlSegment).where(AiControlSegment.account_id == account_id)
    if since is not None:
        stmt = stmt.where(AiControlSegment.ended_at >= since)
    if query:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        in_text = select(AiControlMessage.id).where(
            AiControlMessage.account_id == account_id, AiControlMessage.room_id.is_(None),
            AiControlMessage.kind == "text", AiControlMessage.body.ilike(pattern, escape="\\"),
            AiControlMessage.id.between(AiControlSegment.first_message_id, AiControlSegment.last_message_id))
        stmt = stmt.where(or_(
            AiControlSegment.title.ilike(pattern, escape="\\"),
            AiControlSegment.summary.ilike(pattern, escape="\\"),
            AiControlSegment.tags.ilike(pattern, escape="\\"),
            in_text.exists()))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(AiControlSegment.last_message_id.desc()).limit(limit).offset(offset))
    return [_dto(r) for r in rows], total


def _own(db: Session, account_id: int, segment_id: int) -> AiControlSegment:
    row = db.get(AiControlSegment, segment_id)
    if row is None or row.account_id != account_id:
        raise SegmentNotFound(f"没有这一段：{segment_id}")
    return row


def get_segment(db: Session, *, account_id: int, segment_id: int) -> SegmentDTO:
    return _dto(_own(db, account_id, segment_id))


def segment_messages(db: Session, *, account_id: int, segment_id: int) -> list[MessageDTO]:
    row = _own(db, account_id, segment_id)
    messages = db.scalars(_command_messages(account_id).where(
        AiControlMessage.kind == "text",
        AiControlMessage.id.between(row.first_message_id, row.last_message_id)).order_by(AiControlMessage.id))
    return [_message_dto(m) for m in messages]


def segments_to_describe(db: Session, *, account_id: int, limit: int = 1) -> list[SegmentDTO]:
    """还没有 AI 卡片的段（试过太多次的放弃，保留首句标题）。"""
    rows = db.scalars(select(AiControlSegment).where(
        AiControlSegment.account_id == account_id, AiControlSegment.described.is_(False),
        AiControlSegment.describe_attempts < MAX_DESCRIBE_ATTEMPTS)
        .order_by(AiControlSegment.id.desc()).limit(limit))
    return [_dto(r) for r in rows]


def set_segment_card(db: Session, *, account_id: int, segment_id: int, title: str, summary: str,
                     tags: list[str]) -> None:
    row = _own(db, account_id, segment_id)
    row.title = (title.strip() or row.title)[:200]
    row.summary = summary.strip()
    row.tags = " ".join(t.strip().replace(" ", "-") for t in tags if t.strip())
    row.described = True
    db.flush()


def note_describe_failure(db: Session, *, account_id: int, segment_id: int) -> None:
    _own(db, account_id, segment_id).describe_attempts += 1
    db.flush()
