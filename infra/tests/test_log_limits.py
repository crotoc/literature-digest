"""日志的体积和级别：不能无限涨，吵的库要压住，旧文件要能按天清。"""

import logging
import os
import time

from infra import logging as app_logging


def _reset():
    root = logging.getLogger()
    root.handlers[:] = []
    root.setLevel(logging.WARNING)


def test_the_log_file_rolls_over_and_total_size_is_bounded(tmp_path):
    path = tmp_path / "app.log"
    app_logging.configure("INFO", path, max_bytes=2000, backups=2)
    try:
        log = logging.getLogger("t")
        for i in range(400):
            log.info("一行日志 %d %s", i, "x" * 40)
    finally:
        for handler in logging.getLogger().handlers:
            handler.close()
        _reset()
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["app.log", "app.log.1", "app.log.2"]                # 只留 2 个旧的，没有 .3
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) <= 3 * 2000 + 400   # 总量有上限（每个文件最多多出一行）


def test_noisy_libraries_are_quiet_by_default_and_can_be_raised(tmp_path):
    app_logging.configure("INFO", None)
    try:
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("pypdf").level == logging.ERROR
        assert logging.getLogger("app.bot").getEffectiveLevel() == logging.INFO      # 我们自己的不受影响
        app_logging.configure("INFO", None, levels="httpx=INFO,垃圾,x=NOPE")
        assert logging.getLogger("httpx").level == logging.INFO                      # 想看可以调回来
    finally:
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        logging.getLogger("pypdf").setLevel(logging.NOTSET)
        _reset()


def test_prune_removes_only_old_rolled_files_and_never_the_live_log(tmp_path):
    live = tmp_path / "app.log"
    live.write_text("now")
    old, fresh, other = tmp_path / "app.log.2", tmp_path / "app.log.1", tmp_path / "app.log.bak"
    for f in (old, fresh, other):
        f.write_text("x")
    long_ago = time.time() - 30 * 86400
    for f in (old, live, other):
        os.utime(f, (long_ago, long_ago))
    assert app_logging.prune_logs(live, keep_days=14) == 1
    assert live.exists() and fresh.exists() and other.exists() and not old.exists()
