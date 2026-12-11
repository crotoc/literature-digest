"""纯内存通道：测试和本地演练用。证明 Agent/runner 不依赖任何真平台。"""

from __future__ import annotations

from app.bot.channels.base import Buttons, Event


class MemoryChannel:
    name = "memory"
    max_text = 3800

    def __init__(self, *, command_room=None, rooms: bool = False, max_text: int = 3800) -> None:
        self.command_room = command_room
        self._rooms = rooms
        self.max_text = max_text
        self.cursor = None
        self.inbox: list[Event] = []
        self.sent: list[tuple[str, Buttons | None, object]] = []
        self.opened: list[str] = []
        self.closed: list[object] = []
        self.acked: list[tuple[Event, str]] = []

    @property
    def supports_rooms(self) -> bool:
        return self._rooms

    def poll(self, *, busy: bool) -> list[Event]:
        events, self.inbox = self.inbox, []
        return events

    def send(self, text: str, buttons: Buttons | None = None, room=None) -> None:
        self.sent.append((text, buttons, room))

    def open_room(self, title: str):
        self.opened.append(title)
        return 100 + len(self.opened)

    def close_room(self, room) -> None:
        self.closed.append(room)

    def ack_button(self, event: Event, hint: str) -> None:
        self.acked.append((event, hint))

    def texts(self) -> list[str]:
        return [t for t, _b, _r in self.sent]
