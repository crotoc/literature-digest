"""features/extension_dist：动态打包扩展源码。详见 contract.py。"""

from features.extension_dist.contract import (
    ExtensionPackageDTO,
    ExtensionPackageError,
    package_extension,
)

__all__ = ["ExtensionPackageDTO", "ExtensionPackageError", "package_extension"]
