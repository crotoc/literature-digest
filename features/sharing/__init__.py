"""features/sharing。详见 contract.py。"""

from features.sharing.contract import (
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
