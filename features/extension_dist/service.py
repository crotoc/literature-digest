"""features/extension_dist 服务层：动态打包扩展源码。"""

import json
import os
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from caps.archive import entry, write_zip_to


# DTO 和异常定义在 service、由 contract 再导出——和其余模块同一个形状。
# 以前反着来（contract 定义、service import 它），于是 contract 没法再导出
# `package_extension`，`app/api/extension/dist.py` 只好去 import
# `features.extension_dist.service`，绕过了"只许碰 contract"。
@dataclass
class ExtensionPackageDTO:
    filename: str  # e.g. "literature-digest-ext-0.1.27.zip"
    content: bytes
    content_type: str = "application/zip"
    version: str = ""  # manifest.json 里的 version；读不到就是空串


class ExtensionPackageError(Exception):
    pass


def package_extension(project_root: str = None) -> ExtensionPackageDTO:
    """
    动态打包 extension/ 源码成 ZIP。
    
    扫描 extension/ 目录，打包所有文件（除了 node_modules、.git 等）。
    
    Args:
        project_root: 项目根目录（默认为环境变量或当前目录）
    
    Returns:
        ExtensionPackageDTO(filename, content)
    """
    if project_root is None:
        project_root = os.getenv("PROJECT_ROOT", ".")

    extension_path = Path(project_root) / "extension"
    version = _manifest_version(extension_path)
    if not extension_path.exists():
        raise ExtensionPackageError(f"extension directory not found at {extension_path}")

    # 收集要打包的文件条目
    entries_list = []
    for root, dirs, filenames in os.walk(extension_path):
        # 跳过某些目录
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", ".dist")]

        for filename in filenames:
            # 跳过某些文件
            if filename.startswith("."):
                continue
            # 开发期的东西不发给用户：单元测试（`test_*.mjs`，跑法
            # `node --test extension/`）和部署脚本（`deploy*`，只对我们这台
            # 自查容器有意义）。装进 ZIP 不会出错，但用户解压之后会看到几个
            # 不该管的文件，而 `deploy.sh` 里还写着服务器地址。另外 `gen_*.py` 是
            # 生成 publisher_rules.js 的脚本（要读 VPS 上那份 pp-rules.json），
            # 用户手里跑不了也没必要有。
            if (
                filename.startswith("test_")
                or filename.startswith("deploy")
                or filename.startswith("gen_")
            ):
                continue
            filepath = Path(root) / filename
            arcname = filepath.relative_to(extension_path)
            
            # 读文件内容
            with open(filepath, "rb") as f:
                data = f.read()
            
            # 创建 ZIP 条目
            entries_list.append(entry(str(arcname), data))

    if not entries_list:
        raise ExtensionPackageError("No files found to package")

    # 用 caps/archive 打包
    output = BytesIO()
    write_zip_to(output, entries_list)
    zip_bytes = output.getvalue()

    # ★ 文件名带版本号：用户下载的目的通常就是"我要装新版"，而装之前要能核对
    # 装的是哪一版（§18.6 那条规矩：解释任何"改了没变化"之前先确认跑的是哪一版）。
    stem = f"literature-digest-ext-{version}" if version else "literature-digest-ext"
    return ExtensionPackageDTO(
        filename=f"{stem}.zip",
        version=version,
        content=zip_bytes,
        content_type="application/zip",
    )


def _manifest_version(extension_path: Path) -> str:
    """从 manifest.json 里读 version。读不到就返回空串——**不抛异常**：
    打包本身不依赖它，为了一个文件名把下载整条路弄挂不值得。
    """
    try:
        with open(extension_path / "manifest.json", encoding="utf-8") as handle:
            value = json.load(handle).get("version")
    except (OSError, ValueError):
        return ""
    return str(value) if value else ""
