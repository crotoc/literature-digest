"""`python -m app.migrate export|inspect|import` —— 整个实例的完整迁移。

    python -m app.migrate export 备份.smb [--no-blobs]     # 可以在服务运行时导出（SQLite 在线备份）
    python -m app.migrate inspect 备份.smb                  # 看包里有什么（要口令）
    python -m app.migrate import 备份.smb --dry-run         # 预览：会新增什么、目标里有没有数据
    python -m app.migrate import 备份.smb [--force]         # 导入。**必须先停掉 web / worker / bot**
    python -m app.migrate split 新目录                       # 单库拆成 控制库+账号库+文库库（只读源库）
    python -m app.migrate upgrade                            # 升级数据库结构（单库、分库都用这条）

口令：环境变量 `SCHOLARMIND_BUNDLE_PASSPHRASE`，没有就交互输入（导出要输两遍）。至少 12 个字符，
**丢了没有任何办法找回**。Docker 里：
`docker compose -f docker-compose.prod.yml run --rm scholarmind-web python -m app.migrate …`
（文件放在挂载的 ./prod-data 下）。
"""

from __future__ import annotations

import argparse
import getpass
import importlib
import os
import pkgutil
import sys
import tomllib
from importlib import metadata
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

import domain
from app.shell.migration import MigrationError, export_bundle, import_bundle, read_manifest
from app.shell.migration.split import SplitError, split_database
from app.shell.migration.split_bundle import export_split_bundle, import_split_bundle
from app.shell.migration.upgrade import UpgradeError, upgrade_tenants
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


def _load_all_models() -> None:
    """拆分要按全部表建库：把每个 domain 包 import 一遍，模型就都登记上了。"""
    for module in pkgutil.iter_modules(domain.__path__):
        importlib.import_module(f"domain.{module.name}")


def _split(args) -> int:
    _load_all_models()
    try:
        report = split_database(args.source or _database_path(), args.out)
    except (SplitError, MigrationError, OSError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    print(f"拆好了：{len(report.accounts)} 个账号库，{len(report.libraries)} 个文库库 → {args.out}")
    print(f"  共 {sum(total for total, _c in report.tables.values())} 行，"
          f"分出去 {sum(copied for _t, copied in report.tables.values())} 行")
    for table, count in sorted(report.orphans.items()):
        print(f"  ⚠ {table}: {count} 行找不到归属（父记录已删），没有搬过去")
    if report.ignored:
        print(f"  跳过临时表：{', '.join(report.ignored)}")
    print("源库没有改动。确认无误后设置 TENANCY=split、DATA_ROOT=<新目录> 再启动。")
    return 0


def _upgrade_schema() -> int:
    """启动服务前跑这个：单库就是 alembic upgrade head，分库则逐个库升级。"""
    config = settings()
    if config.tenancy != "split":
        command.upgrade(_alembic_config(), "head")
        print("数据库结构已是最新")
        return 0
    try:
        report = upgrade_tenants(config.data_root)
    except UpgradeError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    print(f"{report.total} 个库，本次升级 {len(report.upgraded)} 个，结构版本 {report.revision}")
    if report.backup:
        print(f"升级前的快照在 {report.backup}")
    return 0


def _print_import(report) -> None:
    _print_manifest(report.manifest)
    if report.dry_run:
        print("预览：" + ("目标库里已有账号数据，导入需要 --force（旧数据会先备份）" if report.target_has_data
                        else "目标是空的，可以直接导入"))
        return
    print(f"导入完成：文献文件新增 {report.blobs_added} 个，已存在 {report.blobs_already_present} 个")
    if report.backup_path:
        print(f"旧数据已备份到 {report.backup_path}")
    print("现在可以启动 web / worker / bot；机器人的 API 令牌和 Telegram 状态不在包里，启动后会重新生成。")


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
    spl = sub.add_parser("split", help="把单个数据库拆成每账号、每文库一个文件（先停服务）")
    spl.add_argument("out", type=Path, help="输出目录（必须不存在或为空）")
    spl.add_argument("--source", type=Path, help="源数据库文件，默认用当前配置的那个")
    sub.add_parser("upgrade", help="升级数据库结构（先停服务）")
    args = parser.parse_args(argv)
    config = settings()
    if args.action == "upgrade":
        return _upgrade_schema()
    if args.action == "split":
        return _split(args)
    try:
        if args.action == "export":
            if args.file.exists():
                raise MigrationError(f"{args.file} 已存在，不覆盖；换个文件名")
            passphrase = _passphrase(confirm=True)
            fd = os.open(args.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as out:
                    common = {"blob_root": config.blob_root, "secret_key": _secret_key(), "out": out,
                              "passphrase": passphrase, "include_blobs": not args.no_blobs,
                              "app_version": _app_version()}
                    if config.tenancy == "split":
                        manifest = export_split_bundle(data_root=config.data_root, **common)
                    else:
                        manifest = export_bundle(database=_database_path(), **common)
            except BaseException:
                args.file.unlink(missing_ok=True)
                raise
            print(f"已导出 {args.file}（{args.file.stat().st_size / 1e6:.1f} MB）")
            _print_manifest(manifest)
        elif args.action == "inspect":
            with args.file.open("rb") as src:
                _print_manifest(read_manifest(src, _passphrase(confirm=False)))
        elif config.tenancy == "split":
            with args.file.open("rb") as src:
                report = import_split_bundle(
                    src=src, passphrase=_passphrase(confirm=False), data_root=config.data_root,
                    blob_root=config.blob_root, secret_key=_secret_key(), force=args.force, dry_run=args.dry_run)
            _print_import(report)
        else:
            script = ScriptDirectory.from_config(_alembic_config())
            known = {rev.revision for rev in script.walk_revisions()}
            with args.file.open("rb") as src:
                report = import_bundle(
                    src=src, passphrase=_passphrase(confirm=False), database=_database_path(),
                    blob_root=config.blob_root, secret_key=_secret_key(), known_revisions=known,
                    force=args.force, dry_run=args.dry_run, upgrade=_upgrade)
            _print_import(report)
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
