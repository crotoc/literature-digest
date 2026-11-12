"""features/extension_dist 的公开接口。"""

from features.extension_dist.service import (
    ExtensionPackageDTO,
    ExtensionPackageError,
    package_extension,
)

__all__ = ["ExtensionPackageDTO", "ExtensionPackageError", "package_extension"]
