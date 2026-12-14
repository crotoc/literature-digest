"""`python -m app.worker` —— systemd 跑的就是这一条。

刻意不收任何命令行参数：要调的东西（轮询间隔、租约时长）都是
`app/worker/loop.py` 里的模块常量，改它们要改代码、过测试、留 diff。做成命令行
开关的话，"线上到底在用什么参数"的答案就跑到 systemd 的 unit 文件里去了——
那是第二个住处。
"""

from __future__ import annotations

import logging

from app.worker.loop import Stopping, run_forever
from infra import logging as app_logging
from infra.config import settings
from infra.worker_wake import remove_pidfile, write_pidfile


def main() -> None:
    config = settings()
    app_logging.configure(
        config.log_level, config.log_file, max_bytes=config.log_max_mb * 1024 * 1024,
        backups=config.log_backups, levels=config.log_levels)
    logging.getLogger(__name__).info("worker 进程启动")
    stopping = Stopping()
    # ★ **先装 SIGUSR1 处理器，再落 pidfile**——顺序反过来的话，pidfile 一落盘
    #   就已经"可以被戳"了，但这一刻还没有任何处理器接 SIGUSR1，Python 默认
    #   处置是直接终止进程。真撞上这个窗口（比如刚重启就有 job 入队）的后果是
    #   worker 在跑第一轮之前就被自己的唤醒信号杀死。
    stopping.install()
    write_pidfile()
    try:
        run_forever(stopping=stopping)
    finally:
        remove_pidfile()


if __name__ == "__main__":
    main()
