"""结构化日志 + request_id。

request_id 用 contextvar 传递，这样 service 层不需要把它当参数一路传下去。
"""

import json
import logging
import logging.handlers
import re
import sys
import time
from contextvars import ContextVar
from pathlib import Path

_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def set_request_id(value: str | None) -> None:
    _request_id.set(value)


def current_request_id() -> str | None:
    return _request_id.get()


#: Telegram 把机器人令牌放在网址路径里（`/bot<id>:<令牌>/方法`），`httpx` 的请求日志和异常
#: 堆栈都会原样打出来——令牌进了日志文件/journal 就等于泄露。统一在出口打码，不指望每个
#: 调用方记得别打网址。
_BOT_TOKEN_IN_URL = re.compile(r"/bot\d+:[A-Za-z0-9_-]+")


#: NCBI 等把 API key 放在查询串里，httpx 的请求日志会原样记下整个网址
_KEY_IN_QUERY = re.compile(r"([?&](?:api_key|apikey|access_token|key|token)=)[^&\s\"'\\]+", re.IGNORECASE)


def redact(text: str) -> str:
    return _KEY_IN_QUERY.sub(r"\1<已隐藏>", _BOT_TOKEN_IN_URL.sub("/bot<已隐藏>", text))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        if rid := current_request_id():
            payload["request_id"] = rid
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        for key, value in getattr(record, "extra_fields", {}).items():
            payload[key] = value
        return json.dumps(payload, ensure_ascii=False)


#: 这些库每做一件事都打一行 INFO（httpx 每个出站请求一行——机器人每 25 秒轮询 Telegram 就是一行），
#: 价值很低、量很大：实测 7 周的日志文件里 77% 是 httpx 的请求行。统一压到只记警告以上。
#: 要临时看它们，设环境变量 `LOG_LEVELS=httpx=INFO`。
QUIET_LOGGERS = {
    "httpx": "WARNING",
    "httpcore": "WARNING",
    "urllib3": "WARNING",
    "alembic": "WARNING",
    "pypdf": "ERROR",        # PDF 解析器对畸形文件每页都吐警告，我们自己的索引代码会记失败
    "watchfiles": "WARNING",
}

#: 日志文件的体积上限：单个 `max_bytes`，加 `backups` 个旧的，一共不超过 (backups+1) × max_bytes。
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_BACKUPS = 4
#: 旧日志最多留几天（`prune_logs` 按这个删）。
DEFAULT_KEEP_DAYS = 14


def _parse_levels(raw: str | None) -> dict[str, str]:
    """`"httpx=INFO,pypdf=ERROR"` → `{"httpx": "INFO", "pypdf": "ERROR"}`。写坏的项直接忽略。"""
    out: dict[str, str] = {}
    for part in (raw or "").split(","):
        name, _, level = part.partition("=")
        if name.strip() and level.strip().upper() in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            out[name.strip()] = level.strip().upper()
    return out


def configure(
    level: str = "INFO",
    log_file: str | Path | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backups: int = DEFAULT_BACKUPS,
    levels: str | None = None,
) -> None:
    """stdout handler 总是有（本地跑/容器日志采集都认它）；log_file
    给了就额外加一个文件 handler——这是 features/logs_viewer 读/清/导的
    唯一数据源，所以两个 handler 用同一个 JsonFormatter，保证落盘格式和
    屏幕上看到的一致。父目录不存在就先建好，避免 FileHandler 直接报错。

    文件按**大小滚动**（`max_bytes` 一个、留 `backups` 个旧的），所以体积有上限，不会无限涨；
    滚动用追加模式，`logs_viewer.clear_log` 从外面截断文件仍然安全。
    `levels`（或环境变量 `LOG_LEVELS`）可以按 logger 单独调级别，盖过 `QUIET_LOGGERS`。
    """
    import os

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8"))

    formatter = JsonFormatter()
    for handler in handlers:
        handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers[:] = handlers
    root.setLevel(level.upper())
    for name, quiet in {**QUIET_LOGGERS, **_parse_levels(levels or os.environ.get("LOG_LEVELS"))}.items():
        logging.getLogger(name).setLevel(quiet)


def prune_logs(log_file: str | Path, *, keep_days: int = DEFAULT_KEEP_DAYS, now: float | None = None) -> int:
    """删掉滚动出来的旧日志（`app.log.1`、`.2`…）里超过 `keep_days` 天没改过的，返回删了几个。
    **不碰当前正在写的 `app.log`**（它的体积由滚动上限管）。"""
    path = Path(log_file)
    cutoff = (now if now is not None else time.time()) - keep_days * 86400
    removed = 0
    for old in path.parent.glob(path.name + ".*"):
        if old.suffix[1:].isdigit() and old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
            removed += 1
    return removed
