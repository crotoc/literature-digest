"""domain/ai_reviews 包的再导出清单。

和 `contract.py` 是**两份独立维护的清单**（约定见其他 domain 模块）：加一个
导出符号要同时改 service.py / contract.py / 这里，漏了这一份起服务就
`ImportError`。
"""

from domain.ai_reviews.service import (
    MAX_TEMPLATES,
    ReviewSectionDTO,
    ReviewTemplateDTO,
    SectionNotFound,
    TemplateNotFound,
    TooManyTemplates,
    create_template,
    delete_section,
    delete_template,
    detach_template_sections,
    effective_instruction,
    get_section,
    get_template,
    instruction_is_ai_written,
    instruction_is_stale,
    list_sections,
    list_selected_templates,
    list_templates,
    move_template,
    save_section_body,
    sections_for_works,
    update_template,
    upsert_section,
)

__all__ = [
    "MAX_TEMPLATES",
    "ReviewSectionDTO",
    "ReviewTemplateDTO",
    "SectionNotFound",
    "TemplateNotFound",
    "TooManyTemplates",
    "create_template",
    "delete_section",
    "delete_template",
    "detach_template_sections",
    "effective_instruction",
    "instruction_is_ai_written",
    "instruction_is_stale",
    "get_section",
    "get_template",
    "list_sections",
    "list_selected_templates",
    "list_templates",
    "move_template",
    "save_section_body",
    "sections_for_works",
    "update_template",
    "upsert_section",
]
