"""命令机器人的对话记忆：最近若干轮（原文备忘）+ 一份早期对话的压缩摘要。

两种实现，同一个形状：
  - `ListMemory`：进程内，测试和没有数据库的场景用；
  - `DbMemory`：记在命令栏这一栏的消息表里（`kind=note/summary`），**重启、闲置回收都不丢**，
    桌面和 Telegram 共用同一个 Agent，所以共用同一份记忆。压缩摘要在界面上可见。

Agent 只通过 `summary` / `turns` / `append()` / `fold()` 用它，不关心存在哪。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from domain.ai_control import load_memory, post_memory_summary, post_memory_turn
from infra.db import SessionFactory, bind_account


@dataclass
class Turn:
    user: str
    note: str
    id: int | None = None       # DbMemory 里是记忆条目的 id；摘要靠它标「覆盖到哪条」


@dataclass
class ListMemory:
    summary: str = ""
    turns: list[Turn] = field(default_factory=list)

    def append(self, user: str, note: str) -> Turn:
        turn = Turn(user, note)
        self.turns.append(turn)
        return turn

    def fold(self, summary: str, count: int) -> None:
        """把最早的 `count` 轮并进摘要：摘要换成 `summary`，这几轮不再单独保留。"""
        self.summary = summary
        del self.turns[:count]


class DbMemory:
    def __init__(self, account_id: int) -> None:
        self.account_id = account_id
        with SessionFactory() as db:
            bind_account(db, account_id)
            self.summary, rows = load_memory(db, account_id=account_id)
        self.turns = [Turn(user, note, turn_id) for turn_id, user, note in rows]

    def append(self, user: str, note: str) -> Turn:
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            turn_id = post_memory_turn(db, account_id=self.account_id, user_text=user, note=note)
            db.commit()
        turn = Turn(user, note, turn_id)
        self.turns.append(turn)
        return turn

    def fold(self, summary: str, count: int) -> None:
        covered = self.turns[count - 1].id
        with SessionFactory() as db:
            bind_account(db, self.account_id)
            post_memory_summary(db, account_id=self.account_id, summary=summary, covers_through=covered or 0)
            db.commit()
        self.summary = summary
        del self.turns[:count]
