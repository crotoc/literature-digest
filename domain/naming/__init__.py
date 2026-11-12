"""domain/naming 包的再导出清单。内容和 contract.py 一致——这一份是给
`from domain.naming import X` 用的（漏掉它会在服务启动时 ImportError）。"""

from domain.naming.service import (
    NamingTemplateDTO,
    NamingTemplateNotFound,
    active_naming_template,
    clear_active_naming_template,
    create_naming_template,
    delete_naming_template,
    get_naming_template,
    list_naming_templates,
    set_active_naming_template,
    update_naming_template,
)

__all__ = [
    "NamingTemplateDTO",
    "NamingTemplateNotFound",
    "active_naming_template",
    "clear_active_naming_template",
    "create_naming_template",
    "delete_naming_template",
    "get_naming_template",
    "list_naming_templates",
    "set_active_naming_template",
    "update_naming_template",
]
