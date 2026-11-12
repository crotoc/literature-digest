"""features/sharing 的对外表面。外部只许 import 这里的东西。"""

from features.sharing.service import (
    MAX_ZIP_BYTES,
    SharedViewDTO,
    SharedWorkDTO,
    attachment_in_share,
    open_share,
    zip_total_bytes,
)

__all__ = [
    "MAX_ZIP_BYTES",
    "SharedViewDTO",
    "SharedWorkDTO",
    "attachment_in_share",
    "open_share",
    "zip_total_bytes",
]
