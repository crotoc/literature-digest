"""domain/ai_tag_templates 包的再导出清单。

和 `contract.py` 是**两份独立维护的清单**（约定同 `domain/ai_reviews`）：加一个
导出符号要同时改 service.py / contract.py / 这里，漏了这一份起服务就
`ImportError`。
"""

from domain.ai_tag_templates.service import (
    MAX_TEMPLATES,
    TagTemplateDTO,
    TemplateNotFound,
    TooManyTemplates,
    create_template,
    delete_template,
    effective_instruction,
    get_template,
    instruction_is_ai_written,
    instruction_is_stale,
    list_selected_templates,
    list_templates,
    move_template,
    update_template,
)

__all__ = [
    "MAX_TEMPLATES",
    "TagTemplateDTO",
    "TemplateNotFound",
    "TooManyTemplates",
    "create_template",
    "delete_template",
    "effective_instruction",
    "get_template",
    "instruction_is_ai_written",
    "instruction_is_stale",
    "list_selected_templates",
    "list_templates",
    "move_template",
    "update_template",
]
