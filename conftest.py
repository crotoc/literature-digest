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
# `.env` 里可能已经切成分库、指着真实数据目录；测试一律从单库默认值和临时目录出发
os.environ.setdefault("TENANCY", "single")
os.environ.setdefault("DATA_ROOT", f"{_TMP}/data")
