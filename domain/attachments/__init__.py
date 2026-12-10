"""domain/attachments。详见 contract.py。"""

from domain.attachments.contract import (
    DEFAULT_ROLE,
    ROLES,
    AttachmentDTO,
    AttachmentNotFound,
    count_references,
    create_attachment,
    delete_attachment,
    get_attachment,
    list_attachments_by_digests,
    list_attachments_for_library,
    list_attachments_for_work,
    list_work_ids_with_pdf,
    rename_attachment,
    set_main_attachment,
    set_content,
    set_remote_location,
)

__all__ = [
    "DEFAULT_ROLE",
    "ROLES",
    "AttachmentDTO",
    "AttachmentNotFound",
    "count_references",
    "create_attachment",
    "delete_attachment",
    "get_attachment",
    "list_attachments_by_digests",
    "list_attachments_for_library",
    "list_attachments_for_work",
    "list_work_ids_with_pdf",
    "rename_attachment",
    "set_main_attachment",
    "set_content",
    "set_remote_location",
]
