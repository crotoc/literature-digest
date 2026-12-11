"""仓库根的 pytest 配置：**任何**子集测试（哪怕只跑 `app/bot`）都不许碰开发库、开发的附件目录和日志。

以前这几行只在 `tests/conftest.py` 里，单独跑别的目录时就会读 `.env` 里的开发库——
在这里设默认值（环境变量优先于 `.env`），必须早于任何一次 `settings()` 调用。
"""

import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="ld-test-")
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-at-least-32-chars-long")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("APP_SECRET_SALT", "test-salt-123456")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP}/test.sqlite3")
os.environ.setdefault("BLOB_ROOT", f"{_TMP}/blobs")
os.environ.setdefault("LOG_FILE", f"{_TMP}/app.log")
# `.env` 里的 DATA_ROOT 指着真实数据目录；测试一律用临时目录
os.environ.setdefault("DATA_ROOT", f"{_TMP}/data")


# ── 让测试别做「真的等」和「真的慢」的事 ─────────────────────────────────────────
# 全量测试曾经要 9 分半，其中约三分之一是：重试退避真的睡了几秒、每次注册/登录真的算一遍 64 MiB 的 argon2。
# 这些不是被测的东西（被测的在各自的专用测试里：caps/httpfetch 测退避数值，caps/authn 和 domain/accounts 测哈希参数），
# 所以其余所有测试里换成零等待、最小代价的版本。
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_waiting_or_slow_hashing(request, monkeypatch):
    path = str(request.fspath).replace(os.sep, "/")
    if "/caps/authn/" not in path and "/domain/accounts/" not in path:
        from argon2 import PasswordHasher

        import caps.authn.service as authn_service
        monkeypatch.setattr(authn_service, "_hasher",
                            lambda params: PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
    if "/caps/httpfetch/" not in path:
        import caps.httpfetch.service as httpfetch_service
        monkeypatch.setattr(httpfetch_service, "_backoff_delay", lambda *args, **kwargs: 0.0)
