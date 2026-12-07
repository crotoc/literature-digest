"""命令机器人的「脑子」：一条聊天消息进来 → 该做什么 → 往频道回什么。

**纯逻辑，不碰网络、不碰数据库**：命令表和执行走 `exe`（`ExeClient`），规划走
`planner`（调 `features.command_planner`），说话走 `send`——三样都是构造时注入的，
所以整条流程能在测试里用假的跑通。真正的平台收发在 `channels/`（一个平台一个适配器），
账号配置、令牌在 `runner.py`。

**room（房间）** 是平台无关的「一场对话」：Telegram 是论坛话题，Discord 是 thread，
不分房间的平台恒为 `None`（单频道模式）。

三种模式：
- **普通命令**：规划器每次规划一步 → 执行 → 把结果喂回去 → 直到它 reply（最多 `MAX_STEPS` 步）。
  `read`/`write` 直接执行；`irreversible` 先发确认按钮，点了才带 `confirm=true`。
- **聊天通道**：`chat_start` 之后每句话直接是 `chat` 的一轮，不再过规划器；发「聊完了」/`/end`
  或空闲超时就 `chatend`（摘要写进文献备注、给建议标签）。
- **排队任务**：命令回了 `job_id` 就登记观察；`tick()` 轮询，终态时主动推送；
  `blocked`（等人，典型是 SSO/人机验证）**只通知并停止**，不替用户往下做。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from app.bot.exe_client import ExeError
from app.bot.memory import ListMemory
from features.command_planner import Plan, PlannerError

log = logging.getLogger(__name__)

MAX_STEPS = 6
DEFAULT_MAX_TEXT = 3800   # 单条消息字数上限；各通道用自己的（Discord 是 2000 等）
RESULT_CHARS = 3500          # 备忘/摘要类短文本的截断长度（不是命令结果）
RESULT_BUDGET = 12000        # 一条命令结果喂给 AI 的 JSON 字符预算；超了按**条数**截并告诉 AI 还有多少
#: 对话记忆的预算（字符数，约等于 token 的 1.5–2 倍）。**上限的一半**就自动 compact：把早期对话
#: 压成一份摘要，只留最近几轮原文。以前是固定只记最近 3 轮，所以上面问的下面就忘。
CONTEXT_LIMIT_CHARS = 60000
KEEP_RECENT_TURNS = 6
MECHANICAL_SUMMARY_CHARS = 3000       # 没有可用的 AI 压缩时，机械摘要的长度上限
PENDING_TTL_SECONDS = 600
WATCH_INTERVAL_SECONDS = 8
WATCH_MAX_AGE_SECONDS = 6 * 3600

#: 说这些就在对话目录里另起一段（手动换话题；不说也会按停顿/长度自动切）
NEW_TOPIC_WORDS = frozenset({"换个话题", "换话题", "新话题", "/new"})

END_WORDS = frozenset({"/end", "聊完了", "聊完", "结束", "结束聊天", "退出聊天", "end"})
HELP_TEXT = (
    "直接用口语告诉我要做什么：\n"
    "• 发一个文献标题 → 加进文献库\n"
    "• 「给这几篇取全文」「给 xxx 打标签」「总结一下 xxx」\n"
    "• 「聊聊 xxx 这篇」→ 进入聊天；发「聊完了」结束（摘要会写进这篇的备注）\n"
    "撞到 SSO/人机验证我会通知你并停下，不会替你处理。"
)

#: 聊天由 bot 自己管（模式/超时/收尾），规划器不该直接调这几条。
HIDDEN_FROM_PLANNER = frozenset({"chat", "chatend", "chattag"})

CHAT_START = {
    "name": "chat_start",
    "level": "write",
    "help": "进入「聊文献」模式：之后用户的每句话都直接问这一篇，直到用户说聊完了。"
            "term 是 PMID 或标题（必须在库里恰好指到一篇）；question 可选，是第一个问题",
    "params": {
        "term": {"required": True, "help": "PMID 或标题"},
        "question": {"required": False, "help": "第一个问题；不给就问「这篇主要讲了什么」"},
    },
}
DEFAULT_FIRST_QUESTION = "这篇文献主要讲了什么？请简要概括。"

#: send(text, buttons=None, room=None)：room 是房间标识（Telegram 话题 id 等），不分房间的通道恒为 None。
Send = Callable[..., None]
_CURRENT = object()  # say() 的 room 缺省 = 当前正在处理的那个话题


@dataclass
class _Pending:
    cmd: str
    params: dict
    messages: list
    steps: int
    expires: float
    tags: list = field(default_factory=list)  # 仅标签按钮用
    thread_id: int | None = None


@dataclass
class _Watch:
    job_id: int
    label: str
    started: float
    last_poll: float = 0.0


@dataclass
class ChatMode:
    thread_id: int
    title: str
    last_activity: float


def _compact_authors(authors: list) -> str:
    names = []
    for person in authors[:3]:
        if isinstance(person, dict):
            initial = (person.get("given") or "")[:1]
            name = person.get("literal") or " ".join(x for x in (person.get("family"), initial) if x)
        else:
            name = str(person)
        if name:
            names.append(name)
    return ", ".join(names) + (f" 等{len(authors)}人" if len(authors) > 3 else "")


def _compact(value):
    """给 AI 看的精简视图：作者结构压成「Zhao Q, Li W 等5人」，去掉空值。REST 本身不受影响（完整）。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if item in (None, "", [], {}):
                continue
            if key == "authors" and isinstance(item, list):
                out[key] = _compact_authors(item)
            else:
                out[key] = _compact(item)
        return out
    if isinstance(value, list):
        return [_compact(item) for item in value]
    return value


def shape_result(cmd: str, result, budget: int = RESULT_BUDGET) -> str:
    """命令结果 → 喂给 AI 的 JSON 文本。

    **不按字符硬砍**（那会让 AI 看不到后面的条目、还不知道有没有看全）：
    列表（`[...]` 或带 `items` 的结果）按条数截，截的时候明说「共 N 条，已给前 M 条」和怎么取剩下的；
    其他超长内容才截字符，同样带说明。
    """
    compact = _compact(result)
    text = json.dumps(compact, ensure_ascii=False, default=str)
    if len(text) <= budget:
        return text
    if isinstance(compact, list):
        container, items, key = None, compact, None
    elif isinstance(compact, dict) and isinstance(compact.get("items"), list):
        container, items, key = compact, compact["items"], "items"
    else:
        return text[:budget] + f"…（结果太长，只给了前 {budget} 个字符；需要具体内容请换更精确的命令或条件重新查）"
    total = (compact.get("total") if isinstance(compact, dict) else None) or len(items)
    kept: list = []
    for item in items:
        trial = {**{k: v for k, v in (container or {}).items() if k != key}, "items": kept + [item]} \
            if container is not None else kept + [item]
        if len(json.dumps(trial, ensure_ascii=False, default=str)) > budget - 300 and kept:
            break
        kept.append(item)
    paged = isinstance(compact, dict) and "page" in compact and "limit" in compact
    note = f"共 {total} 条，这里只给了前 {len(kept)} 条（结果太长）。"
    if paged:
        note += f"其余用同一条命令加 page={compact['page'] + 1} 继续取，直到取全或够用；不要把没看到的当成不存在。"
    else:
        note += "没给的那部分不是不存在；需要的话用更具体的条件缩小范围再查。"
    shown = ({**{k: v for k, v in container.items() if k != key}, "items": kept}
             if container is not None else {"items": kept})
    return json.dumps({**shown, "_shown": len(kept), "_total": total, "_note": note}, ensure_ascii=False, default=str)


def _clip(text: str, limit: int = RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "…（已截断）"


def split_message(text: str, limit: int = DEFAULT_MAX_TEXT) -> list[str]:
    text = text.strip() or "（空）"
    out = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = cut if cut > limit // 2 else limit
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    out.append(text)
    return out


class Agent:
    def __init__(
        self, *, exe, planner, send: Send, idle_minutes: int = 30,
        max_text: int = DEFAULT_MAX_TEXT, now: Callable[[], float] = time.time,
        chat: ChatMode | None = None, command_room: int | None = None,
        chats: dict[int | None, ChatMode] | None = None,
        open_room: Callable[[str], int] | None = None, close_room: Callable[[int], None] | None = None,
        room_link: Callable[[int], str | None] | None = None,
        room_destination: int | None = None,
        room_bound: Callable[[int, int], None] | None = None,
        memory=None, summarizer: Callable[[str, str], str] | None = None,
        context_limit: int = CONTEXT_LIMIT_CHARS, new_topic: Callable[[], None] | None = None,
    ) -> None:
        """`command_room`：命令话题 id（开了话题的群）；None = 普通频道/不分话题。
        `open_room`/`close_room`：给了就是「每场聊文献自动开一个话题、聊完关掉」模式；
        不给就是单通道模式（同一时刻只有一场聊天，聊天状态记在 `chats[None]`）。
        """
        self.exe = exe
        self.planner = planner
        self._send = send
        self.idle_seconds = idle_minutes * 60
        self.max_text = max_text
        self.now = now
        self.command_room = command_room
        self.open_room = open_room
        self.close_room = close_room
        self.room_link = room_link
        self.room_destination = room_destination   # 话题开在哪个目的地（记下来才删得掉）
        self.room_bound = room_bound               # (房间, 聊文献会话 id)：房间和聊天会话绑上时通知通道
        self.chats: dict[int | None, ChatMode] = dict(chats or {})
        if chat is not None:
            self.chats[None] = chat
        # 不同会话可能同时在不同线程里处理（见 web_runner.Lanes）：「此刻在处理哪个话题」按线程记
        self._local = threading.local()
        self._memory_lock = threading.RLock()
        self._watch_lock = threading.Lock()
        self.active_rooms: Callable[[], set] = set       # 正在被处理的会话（别在它忙着时按闲置收口）
        self.pending: dict[str, _Pending] = {}
        self.watches: list[_Watch] = []
        self.memory = memory if memory is not None else ListMemory()
        self.summarizer = summarizer              # (已有摘要, 要并入的新对话) → 新摘要；没有就用机械摘要
        self.context_limit = context_limit
        self.new_topic = new_topic                # 在对话目录里切一刀（有持久记录的通道才给）
        self._commands: list[dict] | None = None

    @property
    def room(self):
        """当前线程正在处理哪个话题；没设过就是命令话题。"""
        return getattr(self._local, "room", self.command_room)

    @room.setter
    def room(self, value) -> None:
        self._local.room = value

    @property
    def chat(self) -> ChatMode | None:
        """单通道模式下的那场聊天（兼容旧用法）。"""
        return self.chats.get(None)

    # ── 对外 ────────────────────────────────────────────────────────────

    def busy(self) -> bool:
        """有观察中的任务/聊天在跑——runner 据此缩短轮询间隔，让 tick 更勤。"""
        return bool(self.watches) or bool(self.chats)

    def accepts(self, room: int | None) -> bool:
        """这个话题里的消息归不归 bot 管：命令话题，或者一场进行中的聊天话题。"""
        return room == self.command_room or room in self.chats

    def say(self, text: str, buttons: list[list[tuple[str, str]]] | None = None, *, room=_CURRENT) -> None:
        target = self.room if room is _CURRENT else room
        parts = split_message(text, self.max_text)
        for index, part in enumerate(parts):
            self._send(part, buttons if index == len(parts) - 1 else None, target)

    def on_text(self, text: str, room: int | None = None) -> None:
        text = (text or "").strip()
        if not text or not self.accepts(room):
            return
        self.room = room
        if text in ("/start", "/help"):
            self.say(HELP_TEXT)
            return
        self._expire_idle()
        try:
            if room in self.chats:
                if text.lower() in END_WORDS or text in END_WORDS:
                    self.end_chat(room)
                else:
                    self._chat_turn(room, text)
                return
            if room != self.command_room:
                return          # 刚被空闲超时收掉的聊天话题
            if text.lower() in NEW_TOPIC_WORDS:
                if self.new_topic is not None:
                    self.new_topic()
                self.say("好的，换个话题。刚才那段已经记进对话目录。")
                return
            self._run_planner(text)
        except ExeError as exc:
            self.say(f"⚠️ 命令没跑成：{exc.detail}")
        except PlannerError as exc:
            self.say(f"⚠️ 没能理解/规划这条指令：{exc}")

    def on_callback(self, data: str, room: int | None = None) -> str:
        """内联按钮回调。返回一句给平台弹窗/回执的短提示。"""
        self.room = room    # 按钮的 key 是不可猜的随机串，谁点的由 runner 的频道白名单把关
        action, _, key = data.partition(":")
        entry = self.pending.pop(key, None)
        if entry is None or entry.expires < self.now():
            return "这个按钮已过期"
        try:
            if action == "no":
                self.say("已取消。")
                return "已取消"
            if action == "ok":
                self._run_confirmed(entry)
                return "执行中"
            if action == "tags":
                self._apply_tags(entry)
                return "已打标签"
        except ExeError as exc:
            self.say(f"⚠️ 命令没跑成：{exc.detail}")
            return "失败"
        except PlannerError as exc:
            self.say(f"⚠️ 没能继续规划：{exc}")
            return "失败"
        return "未知操作"

    def tick(self) -> None:
        """runner 每轮调一次：聊天空闲超时、观察排队任务（通知发到命令话题）。"""
        self.room = self.command_room
        self._expire_idle()
        self._poll_watches()

    # ── 规划循环 ─────────────────────────────────────────────────────────

    def _planner_commands(self) -> list[dict]:
        if self._commands is None:
            table = [c for c in self.exe.commands() if c["name"] not in HIDDEN_FROM_PLANNER]
            self._commands = [*table, CHAT_START]
        return self._commands

    def _levels(self) -> dict[str, str]:
        return {c["name"]: c.get("level", "write") for c in self._planner_commands()}

    def _history_messages(self) -> list[dict]:
        with self._memory_lock:
            return self._history_messages_locked()

    def _history_messages_locked(self) -> list[dict]:
        """压缩摘要（如果有）+ 摘要没覆盖到的各轮原文，总量不超过上限（超了丢最早的）。"""
        budget = self.context_limit - len(self.memory.summary)
        kept = []
        for turn in reversed(self.memory.turns):
            budget -= len(turn.user) + len(turn.note)
            if budget < 0 and kept:
                break
            kept.append(turn)
        out: list[dict] = []
        if self.memory.summary:
            out.append({"role": "user", "content": "[对话摘要] 更早的对话已压缩，要点如下：\n" + self.memory.summary})
            out.append({"role": "assistant", "content": "（已读取早期对话摘要）"})
        for turn in reversed(kept):
            out.append({"role": "user", "content": turn.user})
            out.append({"role": "assistant", "content": turn.note})
        return out

    def _run_planner(self, text: str) -> None:
        messages = [*self._history_messages(), {"role": "user", "content": text}]
        self._loop(text, messages, steps=0, log=[])

    def _loop(self, user_text: str, messages: list[dict], *, steps: int, log: list[str]) -> None:
        while steps < MAX_STEPS:
            steps += 1
            plan = self.planner(messages, self._planner_commands())
            messages.append({"role": "assistant", "content": plan.model_dump_json(exclude_none=True)})
            if plan.action == "reply":
                self.say(plan.say or "（没有内容）")
                self._remember(user_text, plan.say or "", log)
                return
            try:
                outcome = self._execute_step(plan, messages, steps, log, user_text)
            except _EndLoop:
                return
            if outcome == "wait":  # 等用户点确认按钮
                return
        self.say("这件事步骤太多了，我先停在这里。已完成的部分结果见上面，需要的话请再说一句继续。")
        self._remember(user_text, "（步骤过多，中途停下）", log)

    def _execute_step(self, plan: Plan, messages: list, steps: int, log: list, user_text: str) -> str:
        cmd, params = plan.cmd or "", dict(plan.params)
        # `confirm` 只能由用户点按钮产生，规划器给的一律丢掉——否则它能绕过确认
        params.pop("confirm", None)
        if plan.say:
            self.say(f"▶ {plan.say}")
        levels = self._levels()
        if cmd == "chat_start":
            self._start_chat(params, messages, log)
            return "continue"
        if cmd not in levels:
            self._feed(messages, log, cmd, params, error=f"没有叫 {cmd!r} 的命令，可用命令见命令表")
            return "continue"
        if levels[cmd] == "irreversible":
            key = uuid.uuid4().hex[:10]
            self.pending[key] = _Pending(cmd, params, messages, steps, self.now() + PENDING_TTL_SECONDS)
            shown = json.dumps(params, ensure_ascii=False)
            self.say(f"⚠️ 这是不可撤销的操作：{cmd} {shown}\n确认执行吗？",
                     [[("✅ 确认执行", f"ok:{key}"), ("❌ 取消", f"no:{key}")]])
            self._remember(user_text, f"（等待用户确认 {cmd}）", log)
            return "wait"
        self._run_one(cmd, params, messages, log)
        return "continue"

    def _run_one(self, cmd: str, params: dict, messages: list, log: list, *, confirm: bool = False) -> None:
        call_params = {**params, "confirm": True} if confirm else params
        try:
            body = self.exe.call(cmd, call_params)
        except ExeError as exc:
            self._feed(messages, log, cmd, params, error=exc.detail)
            return
        self._register_jobs(cmd, body)
        self._feed(messages, log, cmd, params, result=body.get("result"), job_id=body.get("job_id"))

    def _run_confirmed(self, entry: _Pending) -> None:
        log: list[str] = []
        self._run_one(entry.cmd, entry.params, entry.messages, log, confirm=True)
        self._loop("（确认后继续）", entry.messages, steps=entry.steps, log=log)

    @staticmethod
    def _feed(messages, log, cmd, params, *, result=None, job_id=None, error=None) -> None:
        if error is not None:
            line = f"[命令结果] {cmd} 失败：{error}"
        else:
            shown = shape_result(cmd, result)
            extra = f"（排队任务 job_id={job_id}，完成后会自动通知用户）" if job_id else ""
            line = f"[命令结果] {cmd} 成功{extra}：{shown}"
        log.append(_clip(f"{cmd} {json.dumps(params, ensure_ascii=False)} → {line[:300]}", 400))
        messages.append({"role": "user", "content": line})

    def _remember(self, user_text: str, say: str, log: list[str]) -> None:
        note = say + (("\n（本轮执行：" + "；".join(log[-4:]) + "）") if log else "")
        with self._memory_lock:
            self.memory.append(user_text, _clip(note, 1200))
            self._maybe_compact()

    def _memory_chars(self) -> int:
        return len(self.memory.summary) + sum(len(t.user) + len(t.note) for t in self.memory.turns)

    def _maybe_compact(self) -> None:
        """记忆用量到上限的一半就压缩：早期各轮并成一份摘要，只留最近 `KEEP_RECENT_TURNS` 轮原文。
        AI 压缩失败/没有 AI 时退化成机械摘要——绝不因为压缩失败卡住用户的下一句话。"""
        turns = self.memory.turns
        if self._memory_chars() <= self.context_limit // 2 or len(turns) <= KEEP_RECENT_TURNS:
            return
        old = turns[:-KEEP_RECENT_TURNS]
        dialogue = "\n".join(f"用户：{t.user}\n机器人：{t.note}" for t in old)
        summary = None
        if self.summarizer is not None:
            try:
                summary = (self.summarizer(self.memory.summary, dialogue) or "").strip() or None
            except Exception:  # noqa: BLE001 — 压缩失败不影响对话
                log.warning("对话压缩失败，改用机械摘要", exc_info=True)
        if summary is None:
            lines = [f"- 用户：{_clip(t.user, 80)} → {_clip((t.note.splitlines() or [''])[0], 120)}" for t in old]
            summary = (self.memory.summary + "\n" if self.memory.summary else "") + "\n".join(lines)
            summary = summary[-MECHANICAL_SUMMARY_CHARS:]
        self.memory.fold(summary, len(old))

    # ── 排队任务观察 ─────────────────────────────────────────────────────

    def _register_jobs(self, cmd: str, body: dict) -> None:
        ids: list[int] = []
        result = body.get("result")
        if isinstance(result, dict) and isinstance(result.get("job_ids"), list):
            ids = [i for i in result["job_ids"] if isinstance(i, int)]
        if body.get("job_id") and not ids:
            ids = [body["job_id"]]
        status = result.get("status") if isinstance(result, dict) else None
        # 同步命令也会留一条已结束的 job（历史记录）——只观察真排队的
        if status not in (None, "queued", "running", "blocked") and not ids:
            return
        if isinstance(result, dict) and status in ("succeeded", "failed", "cancelled"):
            return
        with self._watch_lock:
            for job_id in ids:
                self.watches.append(_Watch(job_id, cmd, self.now()))

    def _poll_watches(self) -> None:
        now = self.now()
        remaining = []
        with self._watch_lock:
            snapshot = list(self.watches)
        for watch in snapshot:
            if now - watch.started > WATCH_MAX_AGE_SECONDS:
                self.say(f"⌛ 任务 #{watch.job_id}（{watch.label}）等太久了，我不再盯了；去网页看。")
                continue
            if now - watch.last_poll < WATCH_INTERVAL_SECONDS:
                remaining.append(watch)
                continue
            watch.last_poll = now
            try:
                job = self.exe.call("job", {"id": watch.job_id})["result"]
            except ExeError as exc:
                self.say(f"⚠️ 查不到任务 #{watch.job_id}：{exc.detail}")
                continue
            status = job.get("status")
            counts = "，".join(f"{k}={v}" for k, v in (job.get("counts") or {}).items() if v) or "无计数"
            if status == "succeeded":
                waiting = (job.get("counts") or {}).get("awaiting") or 0
                tail = (
                    f"\n⛔ 其中 {waiting} 篇在等浏览器扩展/人工（多半是 SSO 登录或人机验证），"
                    "我不往下做了，你到网页处理。"
                ) if waiting else ""
                self.say(f"✅ 任务 #{watch.job_id}（{watch.label}）完成：{counts}{tail}")
            elif status == "failed":
                tally = job.get("counts") or {}
                if tally.get("done") and tally.get("failed"):       # 批量任务有一条失败整条就记 failed
                    self.say(f"⚠️ 任务 #{watch.job_id}（{watch.label}）部分完成：成功 {tally['done']} 条，"
                             f"失败 {tally['failed']} 条（原因多为缺少对应的标识符，如没有 PMID/DOI）")
                else:
                    reason = job.get("reason") or "未知原因"
                    self.say(f"❌ 任务 #{watch.job_id}（{watch.label}）失败：{reason}（{counts}）")
            elif status == "cancelled":
                self.say(f"🚫 任务 #{watch.job_id}（{watch.label}）已取消")
            elif status == "blocked":
                self.say(
                    f"⛔ 任务 #{watch.job_id}（{watch.label}）卡住了，需要人工处理"
                    f"（多半是 SSO 登录或人机验证）：{job.get('reason') or ''}\n"
                    "我就停在这里，不会替你处理。你处理完在网页上点继续，或者再告诉我。"
                )
            else:
                remaining.append(watch)
        with self._watch_lock:     # 盯任务期间别的线程可能又排了新任务，别把它们覆盖掉
            seen = {id(w) for w in snapshot}
            self.watches = remaining + [w for w in self.watches if id(w) not in seen]

    # ── 聊天通道 ─────────────────────────────────────────────────────────

    def _start_chat(self, params: dict, messages: list, log: list) -> None:
        term = str(params.get("term") or "").strip()
        question = str(params.get("question") or "").strip() or DEFAULT_FIRST_QUESTION
        if not term:
            self._feed(messages, log, "chat_start", params, error="需要 term（PMID 或标题）")
            return
        try:
            body = self.exe.call("chat", {"term": term, "text": question})
        except ExeError as exc:
            self._feed(messages, log, "chat_start", params, error=exc.detail)
            return
        result = body["result"]
        title = result.get("title") or term
        key: int | None = None
        if self.open_room is not None:
            # 每场聊天一个话题：命令话题里只留一句话，聊天全在新话题里
            try:
                key = self.open_room(f"💬 {title}"[:100])
            except Exception as exc:  # noqa: BLE001 — 平台失败不该让整条规划崩掉
                self._feed(messages, log, "chat_start", params, error=f"建话题失败：{exc}")
                return
        self.chats[key] = ChatMode(result["thread_id"], title, self.now())
        if key is not None and self.room_bound is not None:
            self.room_bound(key, result["thread_id"])
        if key is not None and self.room_destination is not None:
            try:   # 记不下来只是之后没法一键删，不该挡住聊天
                self.exe.call("chatroom", {"thread_id": result["thread_id"], "room": key,
                                           "destination": self.room_destination})
            except ExeError:
                pass
        if key is not None:
            link = self.room_link(key) if self.room_link else None
            tail = f"\n👉 点这里进入：{link}" if link else "\n👉 到话题列表里找「💬」开头的那个话题。"
            self.say(f"💬 已在新话题里开聊：《{title}》{tail}", room=self.command_room)
        welcome = f"💬 已进入聊天：《{title}》\n直接发问；发「聊完了」结束并把摘要写进这篇的备注。"
        self.say(welcome, room=key)
        self._show_answer(result, key)
        messages.append({"role": "user", "content": "[命令结果] chat_start 成功：已进入聊天模式，"
                                                    "用户的下一句话会直接问这篇文献，不需要你再规划。"})
        self._remember(f"（聊文献：{term}）", "已进入聊天模式", log)
        # 进入聊天后规划循环到此为止
        raise _EndLoop

    def _chat_turn(self, room: int | None, text: str) -> None:
        chat = self.chats[room]
        body = self.exe.call("chat", {"thread_id": chat.thread_id, "text": text})
        chat.last_activity = self.now()
        self._show_answer(body["result"], room)

    def _show_answer(self, result: dict, room: int | None) -> None:
        answer = result.get("answer") or "（没有回答）"
        if result.get("role") == "system":
            self.say(f"⚠️ {answer}", room=room)
            return
        pages = sorted({c.get("page") for c in result.get("citations") or [] if c.get("page")})
        tail = f"\n\n📄 引用页码：{', '.join(map(str, pages))}" if pages else ""
        self.say(answer + tail, room=room)

    def _expire_idle(self) -> None:
        busy = self.active_rooms() - {self.room}
        for room in [t for t, c in list(self.chats.items())
                     if t not in busy and self.now() - c.last_activity > self.idle_seconds]:
            self.end_chat(room, auto=True)

    def end_chat(self, room: int | None = None, *, auto: bool = False) -> None:
        chat = self.chats.pop(room, None)
        if chat is None:
            return
        prefix = f"⏲ 聊天空闲超过 {self.idle_seconds // 60} 分钟，已自动结束。\n" if auto else ""
        try:
            body = self.exe.call("chatend", {"thread_id": chat.thread_id})
        except ExeError as exc:
            self.say(f"{prefix}聊天已结束，但整理摘要失败：{exc.detail}", room=room)
            self._close(room)
            return
        result = body["result"]
        lines = [f"{prefix}聊天结束：《{chat.title}》", f"摘要：{result['summary']}"]
        lines.append("已写入这篇文献的备注。" if result.get("note_written") else "（没有实质内容，没写备注）")
        tags = result.get("suggested_tags") or []
        if tags:
            key = uuid.uuid4().hex[:10]
            self.pending[key] = _Pending("chattag", {}, [], 0, self.now() + 24 * 3600,
                                         tags=tags, thread_id=chat.thread_id)
            lines.append("建议标签：" + "、".join(tags))
            buttons = [[("🏷 全部打上", f"tags:{key}"), ("不用了", f"no:{key}")]]
            self.say("\n".join(lines), buttons, room=room)
        else:
            self.say("\n".join(lines), room=room)
        if room is not None and room != self.command_room:
            self.say(f"✅ 聊天《{chat.title}》已结束，摘要已写入备注。", room=self.command_room)
        self._close(room)
        done = f"聊天已结束并写入备注。摘要：{result['summary']}"
        with self._memory_lock:
            self.memory.append(f"（聊完了《{chat.title}》）", _clip(done, 600))
            self._maybe_compact()

    def _close(self, room: int | None) -> None:
        """话题模式下聊完关掉那个话题（保留历史，不能再发消息）。关不掉不影响收尾。"""
        if room is not None and self.close_room is not None:
            try:
                self.close_room(room)
            except Exception:  # noqa: BLE001
                pass

    def _apply_tags(self, entry: _Pending) -> None:
        body = self.exe.call("chattag", {"thread_id": entry.thread_id, "name": entry.tags})
        self.say(f"🏷 已给《{body['result']['title']}》打上：{'、'.join(body['result']['tags'])}")


class _EndLoop(Exception):
    """`chat_start` 成功后结束规划循环（之后的话不再过规划器）。"""
