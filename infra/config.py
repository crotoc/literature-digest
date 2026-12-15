"""进程级配置：只读 .env / 环境变量。

设置分三处，不要混：
  - 这里（.env）：部署参数与密钥
  - 各模块 config.yaml：静态参考数据（CSL 样式表、出版商规则等）
  - DB settings_site / settings_account：用户可改的设置，三级回退
"""

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    app_secret_key: str
    # `caps.secrets.derive_key` 的 salt 参数——和 app_secret_key 一起派生出
    # 具体用途（如 domain/connections 的凭据加密）的 Fernet 密钥。单独一个
    # 字段而不是复用 app_secret_key 本身，因为 app_secret_key 只是人能管理
    # 的口令，不保证是合法的 44 字符 base64 Fernet 密钥。
    app_secret_salt: str
    database_url: str = "sqlite:///./data/dev.sqlite3"
    #: 存储布局固定为分库：控制库 + 每账号一个账号库 + 每文库一个文库库（都在 `data_root` 下，
    #: 见 `infra/tenancy.py`）。这个字段只为拦住旧配置：写着 `single` 的实例要先拆分。
    #: `database_url` 现在只是 `python -m app.migrate split` 默认读的旧单库。
    tenancy: str = "split"
    data_root: Path = REPO_ROOT / "data" / "tenants"
    blob_root: Path = REPO_ROOT / "data" / "blobs"
    log_level: str = "INFO"
    # JSON Lines，和 blob_root 一样常驻磁盘而非可选——features/logs_viewer
    # 的读/清/导三个操作都要有一个具体文件可以指向，不做『不落盘就什么都
    # 读不到』这种默认行为。
    log_file: Path = REPO_ROOT / "data" / "app.log"
    #: 日志文件的体积上限（MB）、留几个旧的、旧的最多留几天。总占用不超过 (留几个+1) × MB。
    log_max_mb: int = 10
    log_backups: int = 4
    log_keep_days: int = 14
    #: 按 logger 单独调级别，如 `httpx=INFO,app.bot=DEBUG`；默认见 `infra/logging.QUIET_LOGGERS`
    log_levels: str = ""
    timezone: str = "UTC"
    allow_self_signup: bool = True
    # 后台 job（worker 进程，没有 HTTP request 可以借 `request.base_url`）要
    # 拼"点回文献库"这种绝对链接时用——`app/pages/library/routes_share.py`
    # 的分享链接拿得到 request，故意不读这个配置，用的是 `request.base_url`
    # 本身（更准，不怕这里配错/配漏）；只有真的没有 request 的场景才落到
    # 这个配置，所以留空是合法状态（调用方自己决定没配的时候要不要省略
    # 那条链接，不在这里报错）。
    public_base_url: str | None = None
    #: 网盘备份是否允许内网地址（自己部署的 openlist/clouddrive2 常在内网）。默认不允许：
    #: 有多个账号时，别人能借这个地址去访问服务器内部的服务。
    storage_allow_private_hosts: bool = False
    #: OneDrive 用的微软应用（客户端）ID：管理员在 Microsoft Entra 登记一次，所有用户共用，
    #: 用户添加 OneDrive 时就不用自己填。它不是密码。留空 = 每个网盘自己填。
    onedrive_client_id: str = ""
    #: Google Drive 用的 OAuth 客户端（类型「Web 应用」）。ID 不是密码，**密钥是**，只放服务器配置。
    #: Google 没有设备码方式，所以要用 Google Drive 就要配这两个，并且实例有 https 的对外网址。
    google_client_id: str = ""
    google_client_secret: str = ""
    #: 这个实例叫什么（开发、生产…），显示在设置页上，提醒「同一个机器人别在两个实例同时收命令」。可空。
    instance_name: str = ""

    @field_validator("tenancy")
    def _only_split(cls, value: str) -> str:
        if value != "split":
            raise ValueError(
                "单库布局已经移除。旧实例先停服务，alembic upgrade head，再运行 "
                "python -m app.migrate split <新目录>，设置 DATA_ROOT=<新目录> 启动")
        return value

    @field_validator("app_secret_key")
    @classmethod
    def _long_enough(cls, value: str) -> str:
        if len(value) < 32:
            raise ValueError("APP_SECRET_KEY 至少 32 字符")
        return value

    @field_validator("app_secret_salt")
    @classmethod
    def _salt_long_enough(cls, value: str) -> str:
        if len(value) < 8:
            raise ValueError("APP_SECRET_SALT 至少 8 字符")
        return value


@lru_cache(maxsize=1)
def settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
