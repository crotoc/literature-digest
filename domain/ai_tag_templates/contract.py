"""domain/ai_tag_templates 的对外表面。外部只许 import 这里的东西，不碰 models.py。"""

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
