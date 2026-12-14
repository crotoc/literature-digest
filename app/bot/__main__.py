"""`python -m app.bot` —— systemd 跑的就是这一条（见 `deploy/literature-digest-bot.service`）。

和 `app.worker` 一样刻意不收命令行参数。唯一的环境变量：`BOT_API_BASE`（默认
`http://127.0.0.1:18002`，bot 和服务同机，令牌不过公网）。开关/频道/超时在设置页，
不在这里。
"""

from __future__ import annotations

import logging
import os
import signal
import threading

from app.bot.runner import run_supervisor
from app.bot.web_runner import run_web_dispatcher
from infra import logging as app_logging
from infra.config import settings

DEFAULT_API_BASE = "http://127.0.0.1:18002"


def main() -> None:
    config = settings()
    app_logging.configure(
        config.log_level, config.log_file, max_bytes=config.log_max_mb * 1024 * 1024,
        backups=config.log_backups, levels=config.log_levels)
    log = logging.getLogger(__name__)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    api_base = os.environ.get("BOT_API_BASE", DEFAULT_API_BASE)
    log.info("命令机器人进程启动（API %s）", api_base)
    # 桌面「AI 控制」页的收发箱调度：和 Telegram 的监督线程并行，互不依赖
    threading.Thread(target=run_web_dispatcher, args=(stop,), kwargs={"api_base": api_base},
                     name="web-dispatcher", daemon=True).start()
    run_supervisor(stop, api_base=api_base)


if __name__ == "__main__":
    main()
