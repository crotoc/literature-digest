"""`python -m app.migrate export|inspect|import` —— 整个实例的完整迁移。

    python -m app.migrate export 备份.smb [--no-blobs]     # 可以在服务运行时导出（SQLite 在线备份）
    python -m app.migrate inspect 备份.smb                  # 看包里有什么（要口令）
    python -m app.migrate import 备份.smb --dry-run         # 预览：会新增什么、目标里有没有数据
    python -m app.migrate import 备份.smb [--force]         # 导入。**必须先停掉 web / worker / bot**

口令：环境变量 `SCHOLARMIND_BUNDLE_PASSPHRASE`，没有就交互输入（导出要输两遍）。至少 12 个字符，
**丢了没有任何办法找回**。Docker 里：
`docker compose -f docker-compose.prod.yml run --rm scholarmind-web python -m app.migrate …`
（文件放在挂载的 ./prod-data 下）。
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import tomllib
from importlib import metadata
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

from app.shell.migration import MigrationError, export_bundle, import_bundle, read_manifest
from caps.sealedstream import SealedStreamError
from caps.secrets import derive_key
from infra.config import REPO_ROOT, settings

_PASS_ENV = "SCHOLARMIND_BUNDLE_PASSPHRASE"


def _alembic_config() -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    return cfg


def _database_path() -> Path:
    url = make_url(settings().database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        raise MigrationError("目前只支持 SQLite 数据库的迁移")
    path = Path(url.database)
    return path if path.is_absolute() else Path.cwd() / path


def _secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose="connections")


def _passphrase(*, confirm: bool) -> str:
    value = os.environ.get(_PASS_ENV)
    if value:
        return value
    value = getpass.getpass("迁移包口令（至少 12 个字符，丢了无法找回）：")
    if confirm and getpass.getpass("再输一遍：") != value:
        raise MigrationError("两次口令不一致")
    return value


def _upgrade() -> None:
    from infra.db import ENGINE
    ENGINE.dispose()                         # 库文件刚被换过，别沿用旧连接
    command.upgrade(_alembic_config(), "head")


def _print_manifest(manifest) -> None:
    info = manifest.public()
    print(f"  程序版本   {info['app_version']}    数据库版本 {info['alembic_revision']}    "
          f"导出时间 {info['created_at']}")
    print(f"  数据库     {info['db_bytes'] / 1e6:.1f} MB，{len(info['tables'])} 张表，"
          f"{info['tables'].get('accounts', 0)} 个账号，{info['secrets_count']} 条连接凭据")
    if info["includes_blobs"]:
        files = f"{info['blob_count']} 个，{info['blob_bytes'] / 1e6:.1f} MB"
    else:
        files = "不含"
    print(f"  文献文件   {files}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.migrate", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    exp = sub.add_parser("export", help="导出完整迁移包")
    exp.add_argument("file", type=Path)
    exp.add_argument("--no-blobs", action="store_true", help="不含文献文件（轻量，只搬数据库和设置）")
    insp = sub.add_parser("inspect", help="查看迁移包概要")
    insp.add_argument("file", type=Path)
    imp = sub.add_parser("import", help="导入迁移包（先停服务）")
    imp.add_argument("file", type=Path)
    imp.add_argument("--dry-run", action="store_true", help="只预览，不写任何东西")
    imp.add_argument("--force", action="store_true", help="目标里已有数据时覆盖（旧库先改名备份）")
    args = parser.parse_args(argv)
    config = settings()
    try:
        if args.action == "export":
            if args.file.exists():
                raise MigrationError(f"{args.file} 已存在，不覆盖；换个文件名")
            passphrase = _passphrase(confirm=True)
            fd = os.open(args.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    manifest = export_bundle(
                        database=_database_path(), blob_root=config.blob_root, secret_key=_secret_key(),
                        passphrase=passphrase, out=out, include_blobs=not args.no_blobs,
                        app_version=_app_version())
            except BaseException:
                args.file.unlink(missing_ok=True)
                raise
            print(f"已导出 {args.file}（{args.file.stat().st_size / 1e6:.1f} MB）")
            _print_manifest(manifest)
        elif args.action == "inspect":
            with args.file.open("rb") as src:
                _print_manifest(read_manifest(src, _passphrase(confirm=False)))
        else:
            script = ScriptDirectory.from_config(_alembic_config())
            known = {rev.revision for rev in script.walk_revisions()}
            with args.file.open("rb") as src:
                report = import_bundle(
                    src=src, passphrase=_passphrase(confirm=False), database=_database_path(),
                    blob_root=config.blob_root, secret_key=_secret_key(), known_revisions=known,
                    force=args.force, dry_run=args.dry_run, upgrade=_upgrade)
            _print_manifest(report.manifest)
            if report.dry_run:
                print("预览：" + ("目标库里已有账号数据，导入需要 --force（旧库会先改名备份）" if report.target_has_data
                                else "目标库是空的，可以直接导入"))
            else:
                print(f"导入完成：文献文件新增 {report.blobs_added} 个，已存在 {report.blobs_already_present} 个")
                if report.backup_path:
                    print(f"旧数据库已备份为 {report.backup_path}")
                print("数据库已升级到最新版。现在可以启动 web / worker / bot；"
                      "机器人的 API 令牌和 Telegram 状态不在包里，启动后会重新生成。")
    except (MigrationError, SealedStreamError, OSError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    return 0


def _app_version() -> str:
    """优先读仓库里的 pyproject（已安装的包元数据可能是旧的）。"""
    try:
        return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except (OSError, KeyError, ValueError):
        try:
            return metadata.version("literature-digest-v2")
        except metadata.PackageNotFoundError:
            return "unknown"


if __name__ == "__main__":
    sys.exit(main())
