"""叫醒 `app/worker` 常驻进程的轻量信号：有新 `queued` job 落盘之后别等它自己
`IDLE_SLEEP_SECONDS`（2 秒）一轮的闲时检查，直接戳一下。

走 `SIGUSR1` + 一个 pidfile，不是 Redis/消息队列——这是单机单 worker 部署，
systemd 管生命周期，为这点延迟上一整套 pub/sub 基建不值当。

纯锦上添花：pidfile 不存在、进程已经不在了、权限不够，都直接忽略——worker
自己那 2 秒一轮的闲时检查本来就是正确性的来源，这条只是把平均延迟往下压，
推不到不影响最终会不会跑。和 `extension/background.js` 的 `notifyOpenTabs()`
同一个设计：推送负责快，轮询负责对。
"""

from __future__ import annotations

import os
import signal

from infra.config import REPO_ROOT

_PIDFILE = REPO_ROOT / "data" / "worker.pid"


def write_pidfile() -> None:
    """worker 进程自己启动时调一次，把当前 pid 落盘。"""
    try:
        _PIDFILE.write_text(str(os.getpid()))
    except OSError:
        pass


def remove_pidfile() -> None:
    """worker 进程正常收到停止信号、准备退出时调一次。

    不删的话，这个 pid 迟早会被操作系统回收给另一个毫不相关的进程；那个进程
    大概率没注册 `SIGUSR1` 处理器，而 `SIGUSR1` 的默认处置是**终止进程**——
    `wake_worker()` 送出的本来是一句"有新活儿"的提醒，却可能杀掉一个完全无关
    的进程。退出时清掉 pidfile，把这个窗口缩小到"进程异常崩溃、没走到这一行"
    那种情况（更少见，而且下次 `write_pidfile()` 会覆盖掉旧内容）。
    """
    try:
        _PIDFILE.unlink()
    except OSError:
        pass


def wake_worker() -> None:
    """有新 `queued` job 提交完之后调一次。送不到就算了，不抛也不重试。"""
    try:
        pid = int(_PIDFILE.read_text().strip())
        os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        pass
