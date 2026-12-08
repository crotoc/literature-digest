"""features/ai_enrichment：AI 对单篇/批量文献的打标签 + 点评，以及它自己的
`ai_profile` 连接管理。

**`ai_profile` 的 CRUD 为什么长在这里、不长在 `features/connection_setup`**：
`domain/connections` 四种 kind 共用一张表，但`features/connection_setup`
自己的 README 明确写了"怎么管理某一种 kind 是业务知识"——v1 只实现了
`source_credential`，`ai_profile`/`telegram_destination`/`download_proxy`
"留给 E2/E4/E5 阶段各自的 feature 自己开一份同构但独立的管理模块"。本模块
就是那个"自己的 feature"：`create_ai_profile`/`list_ai_profiles`/
`update_ai_profile`/`rotate_ai_profile_key`/`delete_ai_profile`/
`set_default_ai_profile`/`check_ai_profile` 这一组函数，和
`connection_setup` 管理 `source_credential` 的那一组函数结构上完全对称，
`_secret_key()`/`derive_key(..., purpose="connections")` 这个常量/约定也是
刻意重复的一份（features 之间禁止互相 import，见
`features/connection_setup/README.md` 同一条说明）。

**点评是"按模板生成多个小节"**（2026-10-20 换掉了原来那条写死的提示词）：
账号在设置页里建若干模板，一条模板 = 点评里的一节（标题 + 给模型的要求），
勾中的那几节在**一次 LLM 请求**里一起写出来。用户原话："搞成可以填多个、
选多个的列表模式，到时候一次请求生成多个符合模板的总结之后按 section 放到
文献卡片的 ai 位置，这些总结可以手动修改保存。"

旧版那条固定提示词产出 `summary + relevance + novelty + tags`，其中两个
0-1 的小数是模型凭空给的（看不出依据、也没法核对）——正是用户说"现在的
不好"的那部分。**整条换掉而不是并存**：留着就是两条点评路径、两套卡片
渲染、两份提示词，以后必然漂。

**落库分两处，刻意的**：
- **当前这一版**的小节在 `domain/ai_reviews`——因为它是**用户可以改的
  内容**（改完要能存），而 `record_provenance` 是"只追加不覆盖的历史"，
  语义正好相反（历史不该被编辑）。
- **历史**仍然追加一条 `record_provenance(work_id, source="ai_review", ...)`，
  里面包括这次被跳过（用户手改过）的那几节的新文本——以后想看"模型当时
  怎么写的"只能从这儿找。

`domain/works` 没有、也不该新增 AI 专用字段，这一条没变。

AI 建议的标签是真标签，走 `domain/tags.create_tag`（同名幂等）+
`add_tag_to_work`，这样"AI 重新打标签"产生的标签和手动打的标签完全一样，
侧栏筛选、三态聚合都直接能用，不需要任何特殊通道。标签的**语言**由账号
设置决定（`tag_language`，默认英文）——原来那条提示词写着"中文或英文"，
于是同一个概念变成两个标签，见 `_align_tags` 的两条护栏。

**`caps/template` 用在哪**：发给 LLM 的 prompt 不是手工拼 f-string，是
`render_jinja()` 渲一个固定模板——和 `caps/template` 自己 README 里写的
"Jinja（给 prompt 用）"直接对应。

**`caps/redact` 用在哪**：
1. 发出去之前：用 `with_known_values([api_key])` 对渲染好的 prompt 文本过
   一遍 `redact_text`——这是纯防御性的一步，正常情况下 `api_key` 根本不会
   出现在文献的标题/摘要里，但万一真出现了（比如用户粘贴笔记时手滑），
   不应该让它原样发给第三方 LLM 服务。
2. 存库之前：用 `redact_mapping` 对要写进 `payload_json` 的结构化结果过
   一遍——这条记录以后会在页面上展示，和日志是同一类"会被人看到的输出"。

**job 粒度**：单篇点评 `review_work()` 不建 job——它是一次同步调用，失败
就直接抛异常，没有"部分成功"的概念。批量点评 `bulk_review_works()` 走
计划「两处已定」里"长流程批量"这一类（每项一个子 job，不是像
`features/organizing` 那样只有失败才建子行）——AI 调用是真正的网络 I/O，
慢且可能单项超时，调用方需要能单独看每一项的状态，这和"打标签/去文件夹"
这种纯本地数据库操作的"瞬时批量"不是同一类。连接解析（哪个 provider/
model/api_key）**和模板选择**都在批量开始前只做一次，不是每项重新解析
——一个连接配置错误、或者"模板一个都没勾中"，不应该制造出一整批内容相同
的失败子 job，而是在建任何 job 之前就直接拒绝。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial

from pydantic import BaseModel
from sqlalchemy.orm import Session

from adapters.llm import anthropic, openai_compat
from adapters.llm.anthropic import AnthropicError
from adapters.llm.openai_compat import OpenAiCompatError
from caps.httpfetch import default_resolve
from caps.probe import run_check
from caps.redact import redact_mapping, redact_text, with_known_values
from caps.secrets import derive_key
from caps.template import render_jinja
from domain.ai_reviews import (
    ReviewSectionDTO,
    effective_instruction,
    list_sections,
    list_selected_templates,
    list_templates,
    upsert_section,
)
from domain.ai_tag_templates import (
    effective_instruction as tag_effective_instruction,
)
from domain.ai_tag_templates import (
    list_selected_templates as list_selected_tag_templates,
)
from domain.ai_tag_templates import (
    list_templates as list_tag_templates,
)
from domain.connections import (
    ConnectionDTO,
    create_connection,
    delete_connection,
    get_connection,
    get_decrypted_secret,
    list_connections,
    rotate_secret,
    set_default_connection,
    update_connection,
)
from domain.connections import record_check_result as _record_check_result
from domain.jobs import JobDTO, create_job, transition, update_counts
from domain.settings import resolve_setting, set_account_setting
from domain.tags import (
    add_tag_to_work,
    canonical_tag_key,
    canonical_tag_key_aliases,
    count_works_by_tag,
    create_tag,
    list_tags,
)
from domain.usage import increment_usage
from domain.works import WorkDTO, get_work, record_provenance
from infra.config import settings
from infra.errors import AppError
from infra.worker_wake import wake_worker

KIND = "ai_profile"
PROVIDERS = frozenset({"openai_compat", "anthropic"})
JOB_KIND_BULK_ASSESS = "ai_enrichment_bulk_assess"
JOB_KIND_ASSESS_ITEM = "ai_enrichment_assess_item"
JOB_KIND_BULK_TAG = "ai_enrichment_bulk_tag"
JOB_KIND_TAG_ITEM = "ai_enrichment_tag_item"
_CONNECTIONS_SECRET_PURPOSE = "connections"
#: 批量点评那个**父** job 的转移表。公开，因为 `app/worker/registry.py` 要用它
#: ——worker 在 handler 跑完而 job 还停在 running 时拿它收尾。
#: ★ 它必须含 `queued → running`：worker 的 `claim_next_job` 走的就是这条边。
BULK_ASSESS_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
#: 批量打标签的父 job 转移表——和 `BULK_ASSESS_TRANSITIONS` 形状一样，分开
#: 声明是因为两个 kind 各自是各自 job 的转移表，不是同一张表的两个别名
#: （哪天两者需要不一样的转移边时不用先拆）。
BULK_TAG_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
_CHILD_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}

_PROVIDER_FNS = {
    "openai_compat": openai_compat.complete_structured,
    "anthropic": anthropic.complete_structured,
}
_PROVIDER_CHECKS = {
    "openai_compat": openai_compat.check,
    "anthropic": anthropic.check,
}
_PROVIDER_ERRORS = (OpenAiCompatError, AnthropicError)

_REVIEW_SYSTEM_PROMPT = (
    "你是一个文献点评助手。用户给你一篇文献的元数据和几个点评模板，"
    "每个模板说明要从什么角度写，你按每个模板各写一段。"
)

#: 一次请求写完全部选中的模板。**为什么是一次而不是每个模板一次**：用户明确要
#: "一次请求生成多个符合模板的总结"；而且每个各发一次的话，同一篇文献的元数据
#: 要重复发 N 遍（贵），各段之间也会互相重复（模型看不到别段写了什么）。
#:
#: 代价是输出长度：N 个模板 × 一整段要一次写完，所以有 `MAX_TEMPLATES` 这个上限
#: （现在 12，那个常量上面记了它来回改过几次以及为什么）。
#: 真撞上截断（后面几段缺）就该改成每个模板一次请求——那时这里和
#: `_review_with_profile` 的循环一起改，别在两处各留一条路。
#:
#: `existing_tags`/`max_new_tags` 这两个变量和 `_TAG_WORK_TEMPLATE` 共用同一套
#: 道理（见那边的说明）——`review_work` 顺带产出的标签走的也是 `_align_tags`
#: 这同一道闸，提示词不给同样的"优先复用"信息的话，这条路等于绕过了闸的软
#: 提示那一半（硬上限 `MAX_NEW_TAGS_PER_CALL` 两条路都管得到，但没有
#: `existing_tags` 的话模型连去哪儿找可复用的标签都不知道）。
_REVIEW_TEMPLATE = (
    "下面这篇文献，请按后面列出的每一个模板各写一段。\n\n"
    "通用要求：\n"
    "- 每个模板都要有一段，`key` 原样抄那个模板给的，一个字都不要改。\n"
    "- **只根据下面给的元数据写**。摘要里没有的事实不要编——没有就直接说"
    "“摘要里没给”。\n"
    "- 正文里不要重复模板的标题，也不要写 Markdown 标题或者列表符号。\n"
    "- 各段之间不要互相重复：一个角度已经说过的，别的段不用再说一遍。\n"
    "{% if existing_tags %}"
    "- 下面给的标签**优先从「库里已有的标签」列表里选**，写法要跟列表里完全"
    "一样；只有列表里确实没有能表达这个意思的标签时，才新造一个。\n"
    "{% endif %}"
    "- **新造的标签最多 {{ max_new_tags }} 个**（复用上面已有的不算在这个数"
    "里面，不限数量）。\n"
    "{{ tag_instruction }}\n\n"
    "{{ existing_tags }}"
    "文献：\n"
    "标题：{{ title }}\n"
    "作者：{{ authors }}\n"
    "年份：{{ year }}\n"
    "期刊/来源：{{ container_title }}\n"
    "摘要：{{ abstract }}\n\n"
    "要写的几段：\n{{ sections }}\n"
)

#: 一段正文的字数上限。超了就截断——不是省钱，是一段几千字塞在卡片里没法读，
#: 而模型偶尔会把"写一段"理解成"写一篇"。截断比丢掉好：前面那部分通常是有用的。
MAX_SECTION_CHARS = 2000

_TAG_WORK_SYSTEM_PROMPT = (
    "你是一个文献打标签助手。用户给你一篇文献的元数据和几个打标签模板，"
    "每个模板说明要从什么角度挑标签，你综合这几个角度给出最终的标签列表。"
)

#: `tag_work` 的提示词——和 `_REVIEW_TEMPLATE` 同一个"一次请求"的理由（同一篇
#: 文献的元数据不重复发、各模板互相看得见对方的角度），区别是**不产出按模板
#: 分的小节**，只有一份合并后的标签列表（2026-11-10 定：不建"溯源子表"，所以
#: 这里也不需要让模型按模板分别回答）。
#:
#: `existing_tags` 这一段是 2026-11-11 加的：之前只在模型回答**之后**靠
#: `_align_tags` 按拼写对齐已有标签，模型压根不知道库里已经有哪些——同一个
#: 意思换个新说法（"single cell transcriptomics" vs 库里已有的
#: "single-cell"）对齐救不了，会变成两个标签。现在把标签池**发在生成之前**，
#: 和 `features/tag_grouping._existing_groups_block` 同一个道理（"已经建好的
#: 组连成员一起发过去，不然模型永远另起一批近义新名字"）。`_align_tags` 仍然
#: 保留，当兜底——模型没完全照抄大小写/连字符时还能对齐回去。
_TAG_WORK_TEMPLATE = (
    "下面这篇文献，请综合后面列出的每一个角度，给出最终要打的标签。\n\n"
    "通用要求：\n"
    "- 每个角度都要考虑到，但**最终只给一份合并后的标签列表**，不要按角度分组。\n"
    "- **只根据下面给的元数据判断**。摘要里没有的事实不要编。\n"
    "{% if existing_tags %}"
    "- **优先从下面「库里已有的标签」列表里选**，写法要跟列表里完全一样；"
    "只有列表里确实没有能表达这个意思的标签时，才新造一个。\n"
    "{% endif %}"
    "- **新造的标签最多 {{ max_new_tags }} 个**（复用上面已有的不算在这个数里面，不限数量）。\n"
    "{{ tag_instruction }}\n\n"
    "{{ existing_tags }}"
    "文献：\n"
    "标题：{{ title }}\n"
    "作者：{{ authors }}\n"
    "年份：{{ year }}\n"
    "期刊/来源：{{ container_title }}\n"
    "摘要：{{ abstract }}\n\n"
    "打标签的角度：\n{{ angles }}\n"
)

NO_TEMPLATE_ERROR = (
    "还没有点评模板——去设置页的「AI 点评模板」里建一个："
    "用自己的话写一句想要什么样的点评，再点「用 AI 写要求」"
)
"""一个模板都还没建时给用户看的那句话。

**2026-10-21 之前这里不报错**：服务端会自己把一份"推荐模板"填上。那套跟着
「用推荐模板填一份」按钮一起删了——改成"自然语言描述 + AI 编译"之后它多余了，
而且留着等于"界面上看不见、却会在背后往库里写三行"。所以照实报错，并且**把
下一步说出来**（去哪儿、填什么），不只是说"没有模板"。
"""

NO_SELECTED_TEMPLATE_ERROR = (
    "点评模板一个都没选中——去设置页的「AI 点评模板」里至少勾一个"
)

NO_TAG_TEMPLATE_ERROR = (
    "还没有标签模板——去设置页的「AI 标签模板」里建一个："
    "用自己的话写一句想按什么角度打标签，再点「用 AI 写要求」"
)
"""`tag_work` 版的 `NO_TEMPLATE_ERROR`：一个标签模板都还没建时给用户看的那句话，
理由同上——照实报错，把下一步说出来。"""

NO_SELECTED_TAG_TEMPLATE_ERROR = (
    "标签模板一个都没选中——去设置页的「AI 标签模板」里至少勾一个"
)
COMPILE_SYSTEM_PROMPT = (
    "你在帮用户写一个“文献点评模板”。用户用自己的话说了想要什么样的点评，"
    "你把它改写成一段直接给另一个模型看的要求。"
)
#: 把自然语言描述编译成"给模型的要求"。照 `domain/intents` 那条
#: `question_text` → `compile_intent_query` 的路子：人话进，结构化的东西出。
#:
#: 为什么要编译这一步、而不是每次点评直接把那段人话丢给模型：编译出来的要求是
#: **定下来的**，于是每篇文献按同一个模板写出来的东西形状一样、能横着比；直接
#: 丢描述的话模型每篇各自即兴。而且编译完用户能先看一眼再存——提案不落库，
#: 确认才写（和标签那两个 AI 按钮同一个交互）。
_COMPILE_TEMPLATE = (
    "用户想要的点评模板叫「{{ name }}」，他自己的话是：\n\n"
    "{{ description }}\n\n"
    "请把它改写成一段“要求”，这段话会被原样放进另一个模型的提示词里，"
    "让它对着一篇文献的元数据写出这一段点评。要求：\n"
    "- 写成**对那个模型说话**的祈使句，不要写成对用户的说明，也不要分点编号。\n"
    "- 说清三件事：写几句、写哪几个方面、看不出来的时候怎么办。\n"
    "- 必须带一句“只根据给的元数据写，摘要里没有的不要编”这个意思的话"
    "——这是点评里最容易出错的地方。\n"
    "- 2-5 句，不超过 300 字。只输出这段要求本身，不要前言后记。\n"
    "- 用户用什么语言描述的，就用那个语言写。\n"
)
MAX_INSTRUCTION_CHARS = 600
"""编译出来的要求的长度上限。超了截断——一段比正文还长的要求会把文献元数据
挤出模型的注意力，而前半截通常已经把话说完了。"""

#: 和 `compile_review_template` 同一个工作，换一套提示词：产出的是"按什么角度
#: 给这篇文献打标签"的要求，不是"写一段点评"。两段提示词刻意分开写，不是共用
#: 一份模板再插变量——点评和打标签对"要求"这个词的期望不一样（一段是写正文的
#: 指示，一段是挑词的指示），混在一份模板里早晚会出现"这句话是哪边的"的歧义。
TAG_COMPILE_SYSTEM_PROMPT = (
    "你在帮用户写一个“AI 打标签模板”。用户用自己的话说了想按什么角度给文献贴"
    "标签，你把它改写成一段直接给另一个模型看的要求。"
)
_TAG_COMPILE_TEMPLATE = (
    "用户想要的打标签模板叫「{{ name }}」，他自己的话是：\n\n"
    "{{ description }}\n\n"
    "请把它改写成一段“要求”，这段话会被原样放进另一个模型的提示词里，"
    "让它对着一篇文献的元数据挑出几个标签。要求：\n"
    "- 写成**对那个模型说话**的祈使句，不要写成对用户的说明，也不要分点编号。\n"
    "- 说清这个角度要抓什么：是主题、研究方法、研究对象，还是别的什么线索。\n"
    "- 必须带一句“只根据给的元数据判断，摘要里没有的不要编”这个意思的话。\n"
    "- 2-5 句，不超过 300 字。只输出这段要求本身，不要前言后记。\n"
    "- 用户用什么语言描述的，就用那个语言写。\n"
)
"""模板都在、但一个都没勾中时给用户看的那句话。

和 `NO_AI_PROFILE_ERROR` 放在一起同一个理由："去哪儿找"和"找不到时怎么说"是
同一件事的两半。注意这**不包括**"一个模板都还没建"——那种情况
`review_work` 自己会把推荐模板填上，不打扰用户。
"""
_PLACEHOLDER = "（无）"

# ── AI 标签用什么语言 ───────────────────────────────────────────────────
#
# 用户 2026-10-20 反馈："ai 点评产生的关键词居然有时候中文有时候英文，算做
# 了不同的两个。" 根因是原来的提示词自己写着"中文或英文短词"——两种都允许，
# 于是同一个概念在不同文献上一次 `单细胞`、一次 `single-cell`，而
# `domain/tags` 的标签名是**大小写敏感的精确匹配**（`create_tag` 的幂等靠
# `Tag.name == name`），两种写法就是两个标签，侧栏里并列、筛选时互相漏掉。
#
# 所以语言成为一个账号级设置，默认英文（用户："最好采用英文"）。存在
# `domain/settings` 里，形状照 `features/fulltext.proxy_template`（account
# 优先、site 兜底）。
TAG_LANGUAGE_SETTING_MODULE = "ai_enrichment"
TAG_LANGUAGE_SETTING_KEY = "tag_language"
DEFAULT_TAG_LANGUAGE = "en"
TAG_LANGUAGE_LABELS = {"en": "英文（推荐）", "zh": "中文"}
TAG_LANGUAGES = tuple(TAG_LANGUAGE_LABELS)

#: 每种语言对应的那一行提示词。英文那条顺带把写法也定死（全小写 + 连字符），
#: 因为"大小写/空格不同"是和中英混用完全一样的病：`Single Cell` 和
#: `single-cell` 在 `domain/tags` 里也是两个标签。
_TAG_INSTRUCTIONS = {
    "en": (
        "- tags：3-6 个英文短标签。**一律用英文，不要中文**；全小写；多个词之间"
        "用连字符连接（single-cell、rna-seq、gene-regulation）；缩写也小写（gwas）"
    ),
    "zh": (
        "- tags：3-6 个中文短标签。**一律用中文**；只有确实没有通行中文译名的"
        "专有名词和缩写（CRISPR、GWAS 这类）才保留原文"
    ),
}

#: 中日韩字符（含日文假名——模型偶尔会吐片假名音译）。
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def tag_language(db: Session, account_id: int) -> str:
    """这个账号的 AI 标签语言（account 优先、site 兜底），没配就是
    `DEFAULT_TAG_LANGUAGE`。认不出来的值也退回默认——这一列是展示/提示词用的
    枚举，库里存着一个旧值时应该退回默认而不是把点评整个搞挂。"""
    value = resolve_setting(
        db, account_id=account_id, module=TAG_LANGUAGE_SETTING_MODULE, key=TAG_LANGUAGE_SETTING_KEY
    )
    raw = getattr(value, "value", value)
    if isinstance(raw, str) and raw.strip() in TAG_LANGUAGE_LABELS:
        return raw.strip()
    return DEFAULT_TAG_LANGUAGE


def set_tag_language(db: Session, *, account_id: int, language: str) -> str:
    """保存 AI 标签语言。不认识的值直接拒绝，不要静默存一个以后只会退回默认
    的字符串（那样用户会以为自己设好了）。"""
    value = (language or "").strip()
    if value not in TAG_LANGUAGE_LABELS:
        raise ValueError(f"不认识的标签语言：{language!r}（支持：{', '.join(TAG_LANGUAGES)}）")
    set_account_setting(
        db,
        account_id=account_id,
        module=TAG_LANGUAGE_SETTING_MODULE,
        key=TAG_LANGUAGE_SETTING_KEY,
        value=value,
    )
    return value


MAX_NEW_TAGS_PER_CALL = 3
"""一次打标签最多新造这么多个标签——复用库里已有的不限数量。

没有这道闸之前实测撞到的真实情况：539 个标签里 397 个（74%）只挂过 1 篇
文献，中位数是 1——AI 每篇都会按好几个角度各自新造一个专用词，库里已有
标签的提示词虽然鼓励复用，但不是强制，长期下来标签池随文献数量线性膨胀
成一堆一次性标签，设置页/文献库页侧栏渲染也跟着变慢（见
`domain.tags.count_works_by_tag` 的 docstring）。复用已有标签不占这个
配额——这道闸管的是"造多少新词"，不是"打多少标签"。
"""


def _align_tags(
    db: Session, *, library_id: int, names: Sequence[str], language: str
) -> tuple[str, ...]:
    """把 LLM 吐回来的标签名对齐到"库里已经在用的那个写法"，并按语言过一遍。

    **提示词只是请求，所以这里还有几条执行**（和 `features/tag_grouping` 的
    `MAX_CLUSTER_SIZE` 同一个道理）：

    1. 语言：选英文时，含 CJK 的标签直接丢掉——这正是用户反馈的那个病，而本地
       翻译不了，所以是丢不是改。选中文时**不**丢纯英文的：CRISPR/GWAS 这类
       没有通行中文译名，丢掉等于把有用的标签删了。两边刻意不对称。
    2. 写法：库里已经有一个只差大小写/空格/连字符/单复数（结尾 s/es）的标签时，
       用**已有那个**（`CRISPR` 已经在用，模型吐 `crispr` 就还打 `CRISPR`；
       `biomarker` 已经在用，模型吐 `biomarkers` 也对齐回去，不新建一个）。
       这一条不分语言——它治的是同一个病的另一半。
    3. 停用：对齐到一个**已停用**的标签时，这个名字整个丢掉。停用就是用户说过
       "别用它"，所以 AI 既不该打上它、也不该换个写法把它新建回来。
    4. 新词数量：对不上任何已有标签的，最多留 `MAX_NEW_TAGS_PER_CALL` 个，
       超额的按模型给的顺序丢弃——复用已有标签的那些不受这条限制。
    """
    # `include_disabled=True` 是**故意**的，配合下面那条"停用的丢掉"：
    # 用户说过"别用 CRISPR"，那 AI 就不该换个写法（`crispr`）把它新建回来——
    # 不看停用的那些，对齐这一步就看不见 `CRISPR`，于是正好新建一个重复写法。
    #
    # 每个已有标签按它的**全部** alias（`canonical_tag_key_aliases`，含单复数
    # 变体）存进索引，而不是只存它自己的那一个键——这样候选名字不管是单数
    # 还是复数，只要库里已经有另一种写法，查它自己的 `canonical_tag_key` 都能
    # 命中。两个标签的 alias 真的撞上时（比如库里 `gas`/`gases` 都是正式标签）
    # 谁先处理谁占那个 alias，双方各自的精确键不受影响。
    existing = {}
    for tag in list_tags(db, library_id=library_id, include_disabled=True):
        for alias in canonical_tag_key_aliases(tag.name):
            existing.setdefault(alias, tag)
    aligned: list[str] = []
    new_count = 0
    for raw in names:
        name = raw.strip()
        if not name:
            continue
        if language == "en" and _CJK_RE.search(name):
            continue
        match = existing.get(canonical_tag_key(name))
        if match is not None:
            # 3. 停用：**跳过**（不是报错）。停用就是用户说过"别用它"，而 AI
            #    产出的是建议——它命中一个被停用的标签时正确的动作是不提。
            #    人手动打同一个标签会被 `add_tag_to_work` 拒掉并给一句话，
            #    两边刻意不一样：那是一次明确的点击，这是一次自动建议。
            if not match.enabled:
                continue
            name = match.name
            if name not in aligned:
                aligned.append(name)
            continue
        # 4. 没对上任何已有标签——真正的新词，收着这道闸。
        if name in aligned:
            continue
        if new_count >= MAX_NEW_TAGS_PER_CALL:
            continue
        new_count += 1
        aligned.append(name)
    return tuple(aligned)


_UNSET = object()


class WrongKind(ValueError):
    """这个 `connection_id` 不是 `ai_profile` 类型。"""

    def __init__(self, connection_id: int, actual_kind: str) -> None:
        super().__init__(f"连接 #{connection_id} 是 {actual_kind!r} 类型，不是 {KIND!r}")
        self.connection_id = connection_id
        self.actual_kind = actual_kind


class UnknownProvider(ValueError):
    """`provider` 不在 `PROVIDERS` 里。"""


class AiEnrichmentError(AppError):
    """调用 LLM 失败，或者 LLM 的输出没有可用的结果。"""

    status_code = 502
    code = "ai_enrichment_llm_error"


@dataclass(frozen=True)
class ReviewResult:
    """一篇文献点评完的结果。

    `skipped_headings` / `missing_headings` 必须跟着回来，否则页面只能说"点评
    完了"而用户发现有一节没变——两种原因（手改过所以跳过 / 模型没给）给的
    处置完全不同。
    """

    work_id: int
    sections: tuple[ReviewSectionDTO, ...]
    tags: tuple[str, ...]
    skipped_headings: tuple[str, ...]
    missing_headings: tuple[str, ...]
    model: str
    provenance_id: int


@dataclass(frozen=True)
class TagResult:
    """一篇文献打完标签的结果。

    没有 `skipped_headings`/`missing_headings` 那一对——打标签不产出"小节"，
    没有"用户改过所以跳过"这件事（2026-11-10 定：不建溯源子表，标签本身也没有
    "手改"这个状态，`domain.tags` 的标签要么存在要么不存在）。
    """

    work_id: int
    tags: tuple[str, ...]
    model: str
    provenance_id: int


@dataclass(frozen=True)
class BatchAssessOutcome:
    work_id: int
    status: str  # "done" | "failed"
    reason: str | None = None


@dataclass(frozen=True)
class BatchAssessResult:
    job: JobDTO
    outcomes: tuple[BatchAssessOutcome, ...]


class _ReviewSectionOut(BaseModel):
    key: str
    body: str


class _ReviewModel(BaseModel):
    """一次请求同时要回全部小节和标签。

    `sections` 是**列表而不是按小节名的字典**：模型要填的 key 是运行时才知道
    的（用户自己建的模板），而 pydantic 的字段得在类上写死。列表 + 一个 `key`
    字段就不需要在运行时拼 schema。
    """

    sections: list[_ReviewSectionOut]
    tags: list[str]


class _TagOnlyModel(BaseModel):
    """`tag_work` 的响应——只有标签，没有小节。"""

    tags: list[str]


class _CompiledTemplateModel(BaseModel):
    instruction: str


@dataclass(frozen=True)
class CompiledTemplate:
    """编译出来的一份要求。**不落库**——调用方拿它去填那个输入框，用户确认之后
    才走正常的保存路径写进 `domain/ai_reviews`。

    带上 `model` 是为了页面上能说"这是哪个模型写的"：同一段描述换个模型编译出
    来的要求可能差很多，而用户下一步就要判断"这段要求行不行"。
    """

    name: str
    instruction: str
    model: str


# ── ai_profile 连接管理 ──────────────────────────────────────────────────


def _secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose=_CONNECTIONS_SECRET_PURPOSE)


def _validate_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        raise UnknownProvider(f"不认识的 provider：{provider!r}（支持：{sorted(PROVIDERS)}）")


def _require_ai_profile(connection: ConnectionDTO) -> None:
    if connection.kind != KIND:
        raise WrongKind(connection.id, connection.kind)


def create_ai_profile(
    db: Session,
    *,
    account_id: int,
    provider: str,
    name: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    enabled: bool = True,
    is_default: bool = False,
) -> ConnectionDTO:
    _validate_provider(provider)
    if not api_key.strip():
        raise ValueError("api_key 不能为空")

    config: dict[str, object] = {"provider": provider, "model": model}
    if base_url:
        config["base_url"] = base_url

    return create_connection(
        db,
        account_id=account_id,
        kind=KIND,
        name=name,
        config=config,
        secret_plain=api_key,
        secret_key=_secret_key(),
        enabled=enabled,
        is_default=is_default,
    )


def list_ai_profiles(db: Session, *, account_id: int) -> list[ConnectionDTO]:
    return list_connections(db, account_id=account_id, kind=KIND)


NO_AI_PROFILE_ERROR = "还没有配置可用的 AI 模型连接，请先在设置页新建一个"
"""没有可用连接时给用户看的那句话。

和 `default_ai_profile_id` 放在一起：**"去哪儿找一个连接"和"找不到时怎么说"是
同一件事的两半**，分开放必然有一天只改了一半。页面层直接用这个字符串，不要各自
再写一句（文献库页和设置页都要用它——以前各写了一份）。
"""


def default_ai_profile_id(db: Session, *, account_id: int) -> int | None:
    """这个账号该用哪个 AI 连接：优先"设为默认且启用"的，否则第一个启用的，
    一个启用的都没有就 `None`（调用方据此提示去设置页配置，文案用
    `NO_AI_PROFILE_ERROR`）。

    本来在 `app/pages/library` 里。AI 点评、AI 标签提案都要做这个选择，而标签
    治理搬到设置页之后**两个 page 模块都需要它**——禁止跨 page import（架构硬
    约束），所以不是复制第二份，而是降到这一层：选哪个连接本来就是 ai_profile
    池自己的知识，不是某个页面的知识。
    """
    profiles = [profile for profile in list_ai_profiles(db, account_id=account_id) if profile.enabled]
    if not profiles:
        return None
    for profile in profiles:
        if profile.is_default:
            return profile.id
    return profiles[0].id


def update_ai_profile(
    db: Session,
    connection_id: int,
    *,
    name=_UNSET,
    model=_UNSET,
    base_url=_UNSET,
    enabled=_UNSET,
) -> ConnectionDTO:
    connection = get_connection(db, connection_id)
    _require_ai_profile(connection)

    kwargs: dict[str, object] = {}
    if name is not _UNSET:
        kwargs["name"] = name
    if enabled is not _UNSET:
        kwargs["enabled"] = enabled
    if model is not _UNSET or base_url is not _UNSET:
        config = dict(connection.config)
        if model is not _UNSET:
            config["model"] = model
        if base_url is not _UNSET:
            if base_url:
                config["base_url"] = base_url
            else:
                config.pop("base_url", None)
        kwargs["config"] = config

    if not kwargs:
        return connection
    return update_connection(db, connection_id, **kwargs)


def rotate_ai_profile_key(db: Session, connection_id: int, *, api_key: str) -> ConnectionDTO:
    connection = get_connection(db, connection_id)
    _require_ai_profile(connection)
    if not api_key.strip():
        raise ValueError("api_key 不能为空")
    return rotate_secret(db, connection_id, secret_plain=api_key, secret_key=_secret_key())


def delete_ai_profile(db: Session, connection_id: int) -> None:
    connection = get_connection(db, connection_id)
    _require_ai_profile(connection)
    delete_connection(db, connection_id)


def set_default_ai_profile(db: Session, connection_id: int) -> ConnectionDTO:
    connection = get_connection(db, connection_id)
    _require_ai_profile(connection)
    return set_default_connection(db, connection_id)


def check_ai_profile(db: Session, connection_id: int, *, transport=None, resolve=None) -> ConnectionDTO:
    connection = get_connection(db, connection_id)
    _require_ai_profile(connection)
    provider = connection.config.get("provider")
    _validate_provider(provider)

    api_key = None
    if connection.has_secret:
        api_key = get_decrypted_secret(db, connection_id, secret_key=_secret_key())
    probe_config = {
        "api_key": api_key,
        "model": connection.config.get("model"),
        "base_url": connection.config.get("base_url"),
    }

    check_fn = partial(
        _PROVIDER_CHECKS[provider], transport=transport, resolve=resolve or default_resolve
    )
    result = run_check(check_fn, probe_config)
    return _record_check_result(db, connection_id, ok=result.ok, message=result.message)


# ── 点评 ─────────────────────────────────────────────────────────────────


def _describe_work(work: WorkDTO) -> dict[str, str]:
    authors = ", ".join(
        person.literal or " ".join(filter(None, [person.given, person.family])) for person in work.authors
    )
    return {
        "title": work.title or _PLACEHOLDER,
        "authors": authors or _PLACEHOLDER,
        "year": str(work.year) if work.year is not None else _PLACEHOLDER,
        "container_title": work.container_title or _PLACEHOLDER,
        "abstract": work.abstract or _PLACEHOLDER,
    }


def resolve_ai_profile(db: Session, connection_id: int) -> tuple[str, str, str | None, str]:
    """返回 `(provider, model, base_url, api_key)`。批量点评只调一次，不是
    每项重新解析——见模块 docstring 的「job 粒度」一节。

    公开导出（不加下划线）：`features/tag_grouping` 的 AI 分组/重复提案
    不依赖 `domain/connections`（按设计故意不知道"连接"这个概念，只认
    裸的 provider/model/api_key/base_url），所以 app/pages/library 需要
    一个地方把"这个账号选的 ai_profile 连接"解析成这四个值，再转手喂给
    `tag_grouping`——这个解析逻辑已经在这里写好了，没必要在页面层或
    `tag_grouping` 里再写一遍（那会是第三处 `_secret_key()` 派生逻辑）。"""
    connection = get_connection(db, connection_id)
    _require_ai_profile(connection)
    provider = connection.config.get("provider")
    _validate_provider(provider)
    model = connection.config.get("model")
    if not model:
        raise ValueError(f"ai_profile 连接 #{connection_id} 没有配置 model")
    base_url = connection.config.get("base_url")
    api_key = None
    if connection.has_secret:
        api_key = get_decrypted_secret(db, connection_id, secret_key=_secret_key())
    if not api_key:
        raise ValueError(f"ai_profile 连接 #{connection_id} 没有配置 api_key")
    return provider, model, base_url, api_key


def _current_period() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


def _templates_for_review(db: Session, account_id: int):
    """这次要生成哪几段。

    两种"没有"分开报，因为用户要做的事不一样：**一个都还没建**（去建一个）和
    **建了但一个都没勾中**（去勾一个）。

    这里**不再自动填推荐模板**（2026-10-21 跟着「用推荐模板填一份」按钮一起
    删的）：改成"用自然语言描述 + AI 编译成要求"之后那套就多余了，而且留着
    等于界面上看不见、却会在背后往库里写三行。
    """
    if not list_templates(db, account_id=account_id):
        raise AiEnrichmentError(NO_TEMPLATE_ERROR)
    selected = list_selected_templates(db, account_id=account_id)
    if not selected:
        raise AiEnrichmentError(NO_SELECTED_TEMPLATE_ERROR)
    return selected


def _templates_for_tagging(db: Session, account_id: int):
    """`_templates_for_review` 的打标签版——同一个"两种没有分开报"的理由，
    错误文案指向「AI 标签模板」而不是「AI 点评模板」。"""
    if not list_tag_templates(db, account_id=account_id):
        raise AiEnrichmentError(NO_TAG_TEMPLATE_ERROR)
    selected = list_selected_tag_templates(db, account_id=account_id)
    if not selected:
        raise AiEnrichmentError(NO_SELECTED_TAG_TEMPLATE_ERROR)
    return selected


def _template_key(template) -> str:
    """给模型用的那个 key。用 id 而不是模板名：名字里可能有空格、引号、换行，
    模型抄回来时很容易抄歪，而 id 抄歪了就是对不上、直接被丢掉（看得见）。"""
    return f"t{template.id}"


MAX_EXISTING_TAGS_IN_PROMPT = 30
"""「库里已有的标签」提示词那一段最多列这么多个，按挂文献数从高到低——不是
全列。标签池会随账号使用时间线性变大（本模块自己就是那个增长的来源），全列
的话这段提示词跟着库一起无限变长（成本、延迟都涨），而且让模型从几百个平铺
的名字里自己挑"真正该复用的那个"，效果反而不如先只给一份压缩过的高频表：
这些是库里**已经验证过值得复用**的标签，新词如果和它们里的某一个同义，模型
更容易注意到；用得少的尾部标签给不给看，对"要不要复用"这个判断贡献很小。
"""


def _existing_tags_block(db: Session, *, library_id: int) -> str:
    """「库里已有的标签」那一段，拼给 `tag_work`/`review_work` 的提示词用——和
    `features/tag_grouping._existing_groups_block` 同一个道理："已经建好的
    东西连名字一起发过去，不然模型永远另起一批近义新名字"。

    只列启用的标签（`list_tags` 默认就不含停用的）：停用就是用户说过"别用它"，
    不该被打标签这条路又建议回来——`_align_tags` 对齐那一步也是同一条规则。

    只列最常用的前 `MAX_EXISTING_TAGS_IN_PROMPT` 个（按挂文献数降序，同数再按
    名字排序保证确定性），不是全列——见 `MAX_EXISTING_TAGS_IN_PROMPT` 的说明。
    这意味着一个只被用过一次的冷门标签不会被当成"可复用对象"推给模型，但那
    正是目的：被用过一次的标签本来就不是"大家在复用的那个"。

    一个标签都没有时返回空串，而不是"（库里还没有标签）"：那只是多一句模型要
    读的话，而它本来就在做从零打标签。
    """
    tags = list_tags(db, library_id=library_id)
    if not tags:
        return ""
    counts = count_works_by_tag(db, library_id=library_id)
    ranked = sorted(tags, key=lambda tag: (-counts.get(tag.id, 0), tag.name))
    names = "、".join(tag.name for tag in ranked[:MAX_EXISTING_TAGS_IN_PROMPT])
    return f"库里已经在用的标签（按常用程度列前 {MAX_EXISTING_TAGS_IN_PROMPT} 个）：\n{names}\n\n"


def compile_review_template(
    db: Session,
    *,
    connection_id: int,
    name: str,
    description: str,
    transport=None,
    resolve=None,
) -> CompiledTemplate:
    """把一段自然语言描述编译成"给模型的要求"。**一个字都不写库。**

    对应 `domain/intents` 那条 `question_text` → `compile_intent_query`，但
    **刻意不记版本**：intent 需要版本是因为每次 discovery 要记"当时用的哪一版
    查询"；点评这边没有这个需求，白多一张表和一个"哪一版生效"的概念。所以
    结果是一份**提案**——页面把它填进输入框，用户看一眼、可以改、点保存才落库。

    **也刻意不计 usage**：和标签那两个 AI 提案按钮（`features/tag_grouping`）
    一致——它们同样是"调了 LLM 但结果不落库"，同样没记账。真要给这类调用记账，
    得把三处一起改，别在这里单独开一个先例。
    """
    name = (name or "").strip()
    description = (description or "").strip()
    if not description:
        raise AiEnrichmentError("先用自己的话写一句想要什么样的点评，再让 AI 来编译")

    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    prompt = render_jinja(_COMPILE_TEMPLATE, {"name": name or "（还没起名字）", "description": description})
    prompt = redact_text(prompt, policy=with_known_values([api_key]))

    kwargs: dict[str, object] = {
        "response_model": _CompiledTemplateModel,
        "messages": [{"role": "user", "content": prompt}],
        "model": model,
        "api_key": api_key,
        "system": COMPILE_SYSTEM_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    try:
        result = _PROVIDER_FNS[provider](**kwargs)
    except _PROVIDER_ERRORS as exc:
        raise AiEnrichmentError(f"调用 LLM 失败：{exc}") from exc

    instruction = (result.instruction or "").strip()[:MAX_INSTRUCTION_CHARS]
    if not instruction:
        raise AiEnrichmentError("AI 没写出要求来，再点一次，或者自己手写")
    return CompiledTemplate(name=name, instruction=instruction, model=model)


def compile_tag_template(
    db: Session,
    *,
    connection_id: int,
    name: str,
    description: str,
    transport=None,
    resolve=None,
) -> CompiledTemplate:
    """把一段自然语言描述编译成"给模型的要求"——`compile_review_template` 的
    打标签版，同一个产品选择：**一个字都不写库**，结果是一份提案，页面填进
    输入框，用户确认才存进 `domain/ai_tag_templates`。
    """
    name = (name or "").strip()
    description = (description or "").strip()
    if not description:
        raise AiEnrichmentError("先用自己的话写一句想按什么角度打标签，再让 AI 来编译")

    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    prompt = render_jinja(
        _TAG_COMPILE_TEMPLATE, {"name": name or "（还没起名字）", "description": description}
    )
    prompt = redact_text(prompt, policy=with_known_values([api_key]))

    kwargs: dict[str, object] = {
        "response_model": _CompiledTemplateModel,
        "messages": [{"role": "user", "content": prompt}],
        "model": model,
        "api_key": api_key,
        "system": TAG_COMPILE_SYSTEM_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    try:
        result = _PROVIDER_FNS[provider](**kwargs)
    except _PROVIDER_ERRORS as exc:
        raise AiEnrichmentError(f"调用 LLM 失败：{exc}") from exc

    instruction = (result.instruction or "").strip()[:MAX_INSTRUCTION_CHARS]
    if not instruction:
        raise AiEnrichmentError("AI 没写出要求来，再点一次，或者自己手写")
    return CompiledTemplate(name=name, instruction=instruction, model=model)


def review_work(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    connection_id: int,
    overwrite_edited: bool = False,
    period: str | None = None,
    transport=None,
    resolve=None,
) -> ReviewResult:
    """按账号选中的那几个模板点评一篇文献：**一次 LLM 请求**写出全部小节 +
    建议标签，小节存进 `domain/ai_reviews`（可以被用户改），标签照常打进
    `domain/tags`，整份结果再追加一条 provenance 当历史。

    `overwrite_edited=False`（默认）会**跳过用户手改过的小节**。不这么做的话，
    用户改了半天的字会被下一次点评悄悄盖掉——而"重新点评"这个动作本身看不出
    会有这个后果。
    """
    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    return _review_with_profile(
        db,
        account_id=account_id,
        library_id=library_id,
        work_id=work_id,
        language=tag_language(db, account_id),
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        overwrite_edited=overwrite_edited,
        period=period,
        transport=transport,
        resolve=resolve,
    )


def _review_with_profile(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    language: str,
    provider: str,
    model: str,
    base_url: str | None,
    api_key: str,
    overwrite_edited: bool,
    period: str | None,
    transport,
    resolve,
) -> ReviewResult:
    work = get_work(db, work_id)
    if work.library_id != library_id:
        raise ValueError(f"work_id 不属于这个库：{work_id}")

    templates = _templates_for_review(db, account_id)
    # `effective_instruction` 而不是 `t.instruction`：模板可以只填了描述、还没
    # 编译，那时描述本身就是要求。这个退路只在 domain 那一处定义。
    listing = "\n".join(
        f"- key={_template_key(t)}｜标题：{t.name}｜要求：{effective_instruction(t)}"
        for t in templates
    )
    instruction = _TAG_INSTRUCTIONS.get(language, _TAG_INSTRUCTIONS[DEFAULT_TAG_LANGUAGE])
    prompt = render_jinja(
        _REVIEW_TEMPLATE,
        {
            **_describe_work(work),
            "tag_instruction": instruction,
            "sections": listing,
            "existing_tags": _existing_tags_block(db, library_id=library_id),
            "max_new_tags": MAX_NEW_TAGS_PER_CALL,
        },
    )
    prompt = redact_text(prompt, policy=with_known_values([api_key]))

    kwargs: dict[str, object] = {
        "response_model": _ReviewModel,
        "messages": [{"role": "user", "content": prompt}],
        "model": model,
        "api_key": api_key,
        "system": _REVIEW_SYSTEM_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    db.commit()  # §12.2：等模型期间不持有事务
    try:
        result = _PROVIDER_FNS[provider](**kwargs)
    except _PROVIDER_ERRORS as exc:
        raise AiEnrichmentError(f"调用 LLM 失败：{exc}") from exc
    get_work(db, work_id)  # 等模型时没锁库，文献可能已经被彻底删掉——别给它写孤儿行

    # 模型的输出一律当"建议"过一遍筛（和 features/tag_grouping 那边同一个
    # 道理）：认不出的 key 丢掉、空的丢掉、太长的截断。
    by_key = {}
    for item in result.sections:
        body = (item.body or "").strip()
        if body:
            by_key.setdefault((item.key or "").strip(), body[:MAX_SECTION_CHARS])

    already_edited = {
        section.template_id for section in list_sections(db, work_id=work_id) if section.edited
    }

    written: list[ReviewSectionDTO] = []
    skipped: list[str] = []
    missing: list[str] = []
    for template in templates:
        body = by_key.get(_template_key(template))
        if body is None:
            missing.append(template.name)
            continue
        if template.id in already_edited and not overwrite_edited:
            skipped.append(template.name)
            continue
        written.append(
            upsert_section(
                db,
                library_id=library_id,
                work_id=work_id,
                template_id=template.id,
                heading=template.name,
                body=body,
                model=model,
                sort_order=template.sort_order,
            )
        )

    tags = _align_tags(db, library_id=library_id, names=result.tags, language=language)
    for name in tags:
        tag = create_tag(db, library_id=library_id, name=name)
        # origin="ai"：和 `tag_work` 那一处是全仓仅有的**两处**这么传（之前
        # 只有这一处，2026-11-10 `tag_work` 加了第二处）。标签行本身和手动建
        # 的完全一样（见本模块开头那段说明），区别只在这条关联上记着是谁贴的
        # ——于是卡片能标出来、"撤掉 AI 加的"能找到它们。重复打是只升不降的
        # （用户自己也贴过的话仍然算 manual），规则在 add_tag_to_work 的
        # docstring。
        add_tag_to_work(db, library_id=library_id, work_id=work_id, tag_id=tag.id, origin="ai")

    # 历史仍然进 provenance（只追加、不覆盖），**包括这次被跳过的那几节的新
    # 文本**——用户以后想看"模型当时怎么写的"只能从这里找。
    raw_payload = {
        "sections": [
            {"heading": t.name, "body": by_key.get(_template_key(t), "")} for t in templates
        ],
        "tags": list(tags),
        "skipped": skipped,
        "missing": missing,
    }
    provenance = record_provenance(
        db, work_id=work_id, source="ai_review", source_id=model, payload=redact_mapping(raw_payload)
    )

    increment_usage(db, account_id=account_id, period=period or _current_period(), kind="ai_enrichment")

    return ReviewResult(
        work_id=work_id,
        sections=tuple(written),
        tags=tags,
        skipped_headings=tuple(skipped),
        missing_headings=tuple(missing),
        model=model,
        provenance_id=provenance.id,
    )


def tag_work(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    connection_id: int,
    period: str | None = None,
    transport=None,
    resolve=None,
) -> TagResult:
    """按账号选中的那几个标签模板给一篇文献打标签：**一次 LLM 请求**综合全部
    角度，产出一份合并后的标签列表，写进 `domain/tags`（`origin="ai"`），整份
    结果再追加一条 provenance 当历史。

    和 `review_work` 是**两条独立但可能有重叠效果的路径**（2026-11-10 用户
    确认保持现状）：`review_work` 仍然会顺带产出标签，这个函数是单独跑一遍
    "只打标签、不写点评"的入口。两边都写 `origin="ai"`，`add_tag_to_work`
    本身对重复打标签是幂等的，不会因为两条路都跑过而出错或重复记录。
    """
    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    return _tag_with_profile(
        db,
        account_id=account_id,
        library_id=library_id,
        work_id=work_id,
        language=tag_language(db, account_id),
        provider=provider,
        model=model,
        base_url=base_url,
        api_key=api_key,
        period=period,
        transport=transport,
        resolve=resolve,
    )


def _tag_with_profile(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    language: str,
    provider: str,
    model: str,
    base_url: str | None,
    api_key: str,
    period: str | None,
    transport,
    resolve,
) -> TagResult:
    work = get_work(db, work_id)
    if work.library_id != library_id:
        raise ValueError(f"work_id 不属于这个库：{work_id}")

    templates = _templates_for_tagging(db, account_id)
    # `tag_effective_instruction` 而不是 `t.instruction`：模板可以只填了描述、
    # 还没编译，那时描述本身就是要求——退路只在 domain 那一处定义，理由同
    # `_review_with_profile` 里同款的 `effective_instruction`。
    angles = "\n".join(
        f"- {t.name}：{tag_effective_instruction(t)}" for t in templates
    )
    instruction = _TAG_INSTRUCTIONS.get(language, _TAG_INSTRUCTIONS[DEFAULT_TAG_LANGUAGE])
    prompt = render_jinja(
        _TAG_WORK_TEMPLATE,
        {
            **_describe_work(work), "tag_instruction": instruction, "angles": angles,
            "existing_tags": _existing_tags_block(db, library_id=library_id),
            "max_new_tags": MAX_NEW_TAGS_PER_CALL,
        },
    )
    prompt = redact_text(prompt, policy=with_known_values([api_key]))

    kwargs: dict[str, object] = {
        "response_model": _TagOnlyModel,
        "messages": [{"role": "user", "content": prompt}],
        "model": model,
        "api_key": api_key,
        "system": _TAG_WORK_SYSTEM_PROMPT,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    db.commit()  # §12.2：等模型期间不持有事务
    try:
        result = _PROVIDER_FNS[provider](**kwargs)
    except _PROVIDER_ERRORS as exc:
        raise AiEnrichmentError(f"调用 LLM 失败：{exc}") from exc
    get_work(db, work_id)  # 同 `_review_with_profile`：文献可能在等模型时被删了

    tags = _align_tags(db, library_id=library_id, names=result.tags, language=language)
    for name in tags:
        tag = create_tag(db, library_id=library_id, name=name)
        # origin="ai"：和 `_review_with_profile` 那一处是全仓仅有的**两处**
        # 这么传（之前只有那一处，2026-11-10 这里加了第二处）。标签行本身和
        # 手动建的完全一样，区别只在这条关联上记着是谁贴的。
        add_tag_to_work(db, library_id=library_id, work_id=work_id, tag_id=tag.id, origin="ai")

    provenance = record_provenance(
        db, work_id=work_id, source="ai_tag", source_id=model,
        payload=redact_mapping({"tags": list(tags)}),
    )

    increment_usage(db, account_id=account_id, period=period or _current_period(), kind="ai_enrichment")

    return TagResult(work_id=work_id, tags=tags, model=model, provenance_id=provenance.id)


def enqueue_bulk_review(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_ids: Sequence[int],
    connection_id: int,
    overwrite_edited: bool = False,
    period: str | None = None,
) -> JobDTO:
    """把一次批量点评**排进队列**，立刻返回那条父 job（状态还是 `queued`）。

    ★ 2026-10-24 起批量点评由 worker 跑，不在请求里同步跑完。原因是实测代价：
    一篇要几秒到几十秒的 LLM 调用，选 20 篇就是几分钟，而 §10.2 那条老约定
    （"一切同步"）同时写着它自己的出路——「真要异步，前提是先有 worker」。
    现在有了（`app/worker/`）。

    ★ **配置校验仍然同步做**，刻意的：连接解析不出来、或者一个点评模板都没勾
    中，用户必须**当场**知道。排进队列再在十分钟后失败的话，他看到的是一个
    莫名其妙失败的任务，而原因是他自己点之前就能改掉的那种。
    （这也是"一个配置错误不该制造出一整批内容相同的失败子 job"那条的延续。）

    `payload` 装的是 worker 重建这次调用要的全部东西。**不装 api_key**——
    密钥存在 `domain/connections` 里加密，worker 自己去解；把它抄进 payload
    等于让它以明文躺在 jobs 表里。
    """
    if not work_ids:
        raise ValueError("没有选中任何文献")

    resolve_ai_profile(db, connection_id)   # 配置错了立刻报，不建 job
    _templates_for_review(db, account_id)   # 没模板/没勾中，整批直接拒，不建 job

    job = create_job(
        db, account_id=account_id, kind=JOB_KIND_BULK_ASSESS, library_id=library_id,
        counts={"total": len(work_ids), "done": 0, "failed": 0},
        payload={
            "work_ids": [int(work_id) for work_id in work_ids],
            "connection_id": int(connection_id),
            "overwrite_edited": bool(overwrite_edited),
            "period": period,
        },
    )
    # 提前 commit 再叫醒 worker：worker 认领 job 靠查 `status='queued'`，
    # 查到之前这一行必须已经落盘，不然 `wake_worker()` 把它吵醒也白搭，照样
    # 落回 `IDLE_SLEEP_SECONDS` 那一轮（见 `infra.worker_wake`）。
    db.commit()
    wake_worker()
    return job


# ★ `pending_bulk_reviews` 在这里活到 2026-10-30，然后被删掉了：它只认
# `ai_enrichment_bulk_assess` 这**一种** kind，而页面要问的是「还有什么后台任务
# 没跑完」——于是每迁一条同步 I/O 进 worker 就欠一个新的轮询接口（补元数据那条
# 排队化之后干脆没有）。那个问题现在的住处是 `domain.jobs.list_active_jobs`，
# 它不认 kind。这里不留一个按 kind 查的版本，否则就是同一个问题两个住处。


def run_bulk_review_job(db: Session, job: JobDTO, *, transport=None, resolve=None) -> BatchAssessResult:
    """worker 的 handler：把排队好的那条批量点评跑完。

    进来的时候 `job` 已经是 `running` 了（`claim_next_job` 抢的时候就改了），
    参数在 `job.payload` 里（`enqueue_bulk_review` 放进去的）。

    "长流程批量"：每项一个子 job（不止失败项），和 `features/organizing` 的
    "瞬时批量"（只有失败才建子行）不是同一个粒度规则，理由见模块 docstring。

    ★ **它自己把父 job 收到终态**（有失败就是 `failed`），不交给 worker 兜底——
    worker 只知道"handler 没抛异常"，而"5 篇里 3 篇失败"这个结论只有这里算得
    出来。worker 看到 job 已经是终态就不会去盖它（见 `app/worker/loop.py` 的
    `_finish`）。

    ★ **每项都 commit 一次**（§12.2）。一次 LLM 调用要几秒到几十秒，攥着写事务
    进去的话 web 进程那边用户点任何要写库的东西都卡住；顺带还让 `counts` 的进度
    对页面**边跑边可见**，而不是跑完才一次性出现。
    """
    payload = job.payload or {}
    work_ids = [int(work_id) for work_id in payload.get("work_ids", [])]
    connection_id = int(payload["connection_id"])
    overwrite_edited = bool(payload.get("overwrite_edited", False))
    period = payload.get("period")
    account_id = job.account_id
    library_id = job.library_id
    assert library_id is not None, "批量点评的 job 一定带 library_id"

    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    language = tag_language(db, account_id)
    _templates_for_review(db, account_id)

    total = len(work_ids)
    outcomes: list[BatchAssessOutcome] = []
    done = 0
    failed = 0
    for work_id in work_ids:
        try:
            _review_with_profile(
                db, account_id=account_id, library_id=library_id, work_id=work_id,
                language=language, provider=provider, model=model, base_url=base_url,
                api_key=api_key, overwrite_edited=overwrite_edited, period=period,
                transport=transport, resolve=resolve,
            )
        except (AppError, ValueError) as exc:
            failed += 1
            outcome = BatchAssessOutcome(work_id=work_id, status="failed", reason=str(exc))
        else:
            done += 1
            outcome = BatchAssessOutcome(work_id=work_id, status="done")
        outcomes.append(outcome)
        # ★ 子 job 在 LLM 调用**之后**才建：那一步中途会 commit，先建的话它会以
        #   `running` 落盘，worker 一死/超时就成了没人收的孤儿。
        child = create_job(
            db, account_id=account_id, kind=JOB_KIND_ASSESS_ITEM, library_id=library_id, parent_job_id=job.id
        )
        child = transition(db, child.id, "running", allowed=_CHILD_TRANSITIONS)
        transition(
            db, child.id, "succeeded" if outcome.status == "done" else "failed",
            reason=outcome.reason, allowed=_CHILD_TRANSITIONS,
        )
        update_counts(db, job.id, {"total": total, "done": done, "failed": failed})
        # ★ 每项一 commit：放锁（§12.2）+ 让进度边跑边可见
        db.commit()

    final_status = "failed" if failed else "succeeded"
    job = transition(db, job.id, final_status, allowed=BULK_ASSESS_TRANSITIONS)
    return BatchAssessResult(job=job, outcomes=tuple(outcomes))


def enqueue_bulk_tag(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_ids: Sequence[int],
    connection_id: int,
    period: str | None = None,
) -> JobDTO:
    """把一次批量打标签**排进队列**——`enqueue_bulk_review` 的标签版，同一个
    理由（一篇要几秒到几十秒的 LLM 调用，选几十篇就是几分钟，必须走 worker）。

    配置校验仍然同步做：连接解析不出来、或者一个标签模板都没勾中，当场报错，
    不建一整批内容相同的失败子 job。
    """
    if not work_ids:
        raise ValueError("没有选中任何文献")

    resolve_ai_profile(db, connection_id)   # 配置错了立刻报，不建 job
    _templates_for_tagging(db, account_id)  # 没模板/没勾中，整批直接拒，不建 job

    job = create_job(
        db, account_id=account_id, kind=JOB_KIND_BULK_TAG, library_id=library_id,
        counts={"total": len(work_ids), "done": 0, "failed": 0},
        payload={
            "work_ids": [int(work_id) for work_id in work_ids],
            "connection_id": int(connection_id),
            "period": period,
        },
    )
    db.commit()
    wake_worker()
    return job


def run_bulk_tag_job(db: Session, job: JobDTO, *, transport=None, resolve=None) -> BatchAssessResult:
    """worker 的 handler：把排队好的那条批量打标签跑完——`run_bulk_review_job`
    的标签版，同一套"长流程批量·每项一个子 job·每项一 commit"规则，理由见那
    边的 docstring，这里不重复。
    """
    payload = job.payload or {}
    work_ids = [int(work_id) for work_id in payload.get("work_ids", [])]
    connection_id = int(payload["connection_id"])
    period = payload.get("period")
    account_id = job.account_id
    library_id = job.library_id
    assert library_id is not None, "批量打标签的 job 一定带 library_id"

    provider, model, base_url, api_key = resolve_ai_profile(db, connection_id)
    language = tag_language(db, account_id)
    _templates_for_tagging(db, account_id)

    total = len(work_ids)
    outcomes: list[BatchAssessOutcome] = []
    done = 0
    failed = 0
    for work_id in work_ids:
        try:
            _tag_with_profile(
                db, account_id=account_id, library_id=library_id, work_id=work_id,
                language=language, provider=provider, model=model, base_url=base_url,
                api_key=api_key, period=period, transport=transport, resolve=resolve,
            )
        except (AppError, ValueError) as exc:
            failed += 1
            outcome = BatchAssessOutcome(work_id=work_id, status="failed", reason=str(exc))
        else:
            done += 1
            outcome = BatchAssessOutcome(work_id=work_id, status="done")
        outcomes.append(outcome)
        # ★ 子 job 在 LLM 调用**之后**才建：那一步中途会 commit，先建的话它会以
        #   `running` 落盘，worker 一死/超时就成了没人收的孤儿。
        child = create_job(
            db, account_id=account_id, kind=JOB_KIND_TAG_ITEM, library_id=library_id, parent_job_id=job.id
        )
        child = transition(db, child.id, "running", allowed=_CHILD_TRANSITIONS)
        transition(
            db, child.id, "succeeded" if outcome.status == "done" else "failed",
            reason=outcome.reason, allowed=_CHILD_TRANSITIONS,
        )
        update_counts(db, job.id, {"total": total, "done": done, "failed": failed})
        # ★ 每项一 commit：放锁（§12.2）+ 让进度边跑边可见
        db.commit()

    final_status = "failed" if failed else "succeeded"
    job = transition(db, job.id, final_status, allowed=BULK_TAG_TRANSITIONS)
    return BatchAssessResult(job=job, outcomes=tuple(outcomes))
