"""domain/shares 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

from domain.shares.service import (
    MAX_SHARE_WORKS,
    TOKEN_PREFIX,
    EmptyShare,
    NewShare,
    ShareDTO,
    ShareNotFound,
    ShareTooLarge,
    create_share,
    find_share_by_token,
    list_share_work_ids,
    list_shares,
    revoke_share,
)

__all__ = [
    "EmptyShare",
    "MAX_SHARE_WORKS",
    "NewShare",
    "ShareDTO",
    "ShareNotFound",
    "ShareTooLarge",
    "TOKEN_PREFIX",
    "create_share",
    "find_share_by_token",
    "list_share_work_ids",
    "list_shares",
    "revoke_share",
]
