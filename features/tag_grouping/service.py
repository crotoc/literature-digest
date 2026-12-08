"""features/tag_grouping 的业务逻辑：手动建组 / AI 分组提案 / AI 重复标签
合并，三个看起来不同的产品功能，落到实现上是**同一个编排动作**——把一组
已确定的 tag_id 合并成一个目标标签，三者只是"这组 tag_id 怎么来的"不同
（用户手选 / LLM 按语义聚类提案 / LLM 按近似重复检测提案）。

`domain/tags/README.md` 明确要求本模块**不得改动它的表结构**——合并操作
全部通过它已有的 contract 函数完成：`create_tag`（同名幂等复用，天然适合
把目标标签名解析成一个具体 tag）+ `list_work_ids_for_tag` + `add_tag_to_work`
+ `remove_tag_from_work` + `delete_tag`。本模块自己不开表，也没有 models.py。

组合 `domain/{tags,jobs}` + `adapters/llm`。AI 相关的两个函数都是"只提案、
不自动应用"——提案结果交回调用方（页面层），用户确认要合并哪些簇之后再
显式调 `merge_tags()`，这是刻意的产品选择：合并会删标签、不可撤销（和
`domain/tags.delete_tag()` 本身一样没有撤销机制），不能让 LLM 的输出直接
落地。

job 粒度：合并走计划「两处已定」里"瞬时批量"这一类（父 job 一行 +
`counts_json`，不需要像 `features/organizing` 那样按 work 建子 job）——
区别在于 organizing 的批量是"对用户传入的、规模可能很大的 work_id 列表
逐项执行、逐项可能失败"，这里的失败点只有结构性校验（tag_id 不存在/不属
于这个库/传入少于两个 tag），全部在建 job **之前**就能查清楚、一次性拒绝，
不存在"合并到一半某一项失败"的情况，所以不需要为失败隔离建子 job。

LLM provider 的分发（`openai_compat` / `anthropic`）是本模块自己维护的一张
小表，不是从 `adapters/llm` 借来的共享机制——`adapters/llm` 的 README 明确
写了两个适配器之间没有共享 contract.py，每个 feature 要自己决定怎么在它们
之间切换；`features/ai_enrichment` 以后会需要同样的分发逻辑，但两处各自维
护一份，不提炼成 features 之间共享的东西（features 互不 import）。

刻意裁剪的范围：
- 不做"AI 建议自动应用"——人工确认是必经步骤。
- 不做合并历史/撤销——`delete_tag()` 本身就不可撤销，合并作为它的组合操作
  继承同样的限制；真要恢复，只能手动重新打标签。
- 不做"跨库合并"——`tag_ids` 必须全部属于同一个 `library_id`（标签池本身
  就是库内范围，见 `domain/tags/models.py`）。
- AI 提案的 system 提示词只区分"语义聚类"和"近似重复"两种意图，不支持
  自定义提示词模板（那是 `caps/template` 的知识，`ai_enrichment` 如果需要
  会自己接）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass

from pydantic import BaseModel
from sqlalchemy.orm import Session

from adapters.llm import anthropic, openai_compat
from adapters.llm.anthropic import AnthropicError
from adapters.llm.openai_compat import OpenAiCompatError
from domain.jobs import JobDTO, create_job, transition, update_counts
from domain.tags import (
    TagDTO,
    TagGroupDTO,
    TagNotFound,
    add_tag_to_group,
    add_tag_to_work,
    create_tag,
    create_tag_group,
    get_tag,
    list_group_member_ids,
    list_tag_groups,
    list_tags,
    list_work_ids_for_tag,
    list_work_tags,
)
from domain.tags import delete_tag as _delete_tag
from domain.tags import remove_tag_from_work as _remove_tag_from_work
from infra.errors import AppError
from infra.worker_wake import wake_worker

JOB_KIND_MERGE = "tag_grouping_merge"
# 瞬时批量：父 job 一行 + counts_json，不建子 job（原因见模块 docstring）。
_PARENT_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded"}}

#: 三种 AI 提案（建议分组/找重复/精简建议）共用这一个 kind——它们的区别只是
#: `payload["proposal_kind"]` 不同，不是三种不同的后台活。排队而不是跟请求
#: 同步跑，是因为一次提案要把整个标签池发给 LLM，标签池越大越慢（实测几十秒
#: 到接近两分钟），同步的话这几个按钮点一下页面就卡住等那么久。
JOB_KIND_PROPOSE = "tag_grouping_propose"
PROPOSE_TRANSITIONS = {"queued": {"running"}, "running": {"succeeded", "failed"}}
_PROPOSE_KINDS = ("groups", "duplicates", "simplify")

_PROVIDERS = {
    "openai_compat": openai_compat.complete_structured,
    "anthropic": anthropic.complete_structured,
}

#: 两条提示词共用的开头。**关键是第二段**：必须先说清提案被采纳之后会发生
#: 什么，否则模型会去建一棵分类树。
#:
#: 原来那版写的是"按语义主题把可以归为同一类的标签分组"，产出的就是分类树
#: （`cancer` + `diabetes` → `疾病`）——而页面上那个按钮叫「确认合并」，合并
#: 掉之后两个标签变成一个、文献上再也分不出哪篇是哪个。用户 2026-10-20 反馈
#: "ai 分组提案现在产生的结果很不好"，根因就是这个：**要的是"哪些标签是重复
#: 的"，问的却是"哪些标签是一类的"。**
_MERGE_CONSEQUENCE = (
    "你是一个文献标签整理助手。下面是一个标签池，每行是 `id: 名称（用在 N 篇文献上）`。\n\n"
    "重要：你提出的每一组标签，用户点一下就会被**合并成一个标签**——这一组里"
    "原来的名字全部消失，所有相关文献上只剩合并后那一个。这是不可逆的，原来"
    "能分开筛选的两个标签从此分不开了。所以只有当用户**永远不会想把它们区分"
    "开**时，两个标签才该放进同一组。\n\n"
)

#: 两条提示词共用的结尾：怎么输出、以及"宁少勿多"。
_MERGE_RULES = (
    "规则：\n"
    "- 一个标签最多只能出现在一组里，不要让两组共用同一个标签。\n"
    "- 每组 2 到 {max_size} 个标签。要是某一组超过 {max_size} 个，那几乎一定是你在"
    "建分类，不是在找重复。\n"
    "- 组名**必须原样抄这一组里已有的某一个标签名**（挑最规范、用得最多的那个），"
    "不要另造一个更上层的新名字。\n"
    "{prefer_rule}"
    "- 宁少勿多。拿不准的就别放进来；整个标签池里没有该合并的，就返回空列表。"
    "返回空列表是完全可以接受的答案，比凑几组出来好。"
)

#: 一组里同时有中文和英文写法时，合并后那个名字该用哪种语言。用户
#: 2026-10-20："中英文也要对齐，最好采用英文。" 这里和 AI 点评产标签的那个
#: 设置（`features/ai_enrichment.tag_language`）说的是同一件事的两头：那边
#: 管"以后别再产出混着的"，这边管"已经混在库里的怎么并到一起"。
#: features 之间禁止互相 import，所以语言值由页面层从那个设置读出来、同时
#: 喂给两边（同一个账号设置，两处读法一致）。
_PREFER_RULES = {
    "en": (
        "- 一组里同时有英文和中文（或其他语言）的写法时，组名**选英文那一个**。\n"
    ),
    "zh": (
        "- 一组里同时有中文和英文的写法时，组名**选中文那一个**；"
        "但没有通行中文译名的缩写/专有名词（CRISPR、GWAS 这类）保留原文。\n"
    ),
}
DEFAULT_PREFER_LANGUAGE = "en"


#: 分组那条路的语言偏好。和 `_PREFER_RULES` 分开写，因为那几句是按"合并后留
#: 哪个名字"措辞的，而分组的组名本来就不必是组内任何一个标签名。
_GROUP_PREFER_RULES = {
    "en": "- 组名用**英文**。\n",
    "zh": "- 组名用**中文**（没有通行中文译名的缩写保留原文）。\n",
}


def _system_prompt(
    template: str,
    prefer_language: str,
    rules: Mapping[str, str] = None,
    max_size: int = None,
) -> str:
    """把提示词模板里那两个占位符填上。

    `max_size` 走模板而不是写死在句子里，是因为**提示词里那个数和代码里那道
    护栏必须是同一个数**：原来句子里写"每组 2 到 5 个"而 `MAX_CLUSTER_SIZE`
    是 6，两边已经不一致了（模型照 5 来，代码在 7 上才丢）。一个数两个住处，
    改一处就漂。
    """
    rules = _PREFER_RULES if rules is None else rules
    rule = rules.get(prefer_language, rules[DEFAULT_PREFER_LANGUAGE])
    return template.format(
        prefer_rule=rule,
        max_size=MAX_CLUSTER_SIZE if max_size is None else max_size,
    )


#: ★ 2026-10-21：「建议分组」从"提议合并"改回"提议分组"——`tags.group_id`
#: 落地之后 v2 终于有了分桶这个概念，所以这条路**不再接到合并那条路由上**。
#:
#: 这一改把 §34.1 那笔债还清了：v1 的分组提示词问的是"按主题归类"，它在 v1
#: 里是对的（v1 的 group-ai 只写标签↔组的成员关系，一个标签都不删）；当时危险
#: 的是我把它接到了**合并**上——一条建分类树的提示词驱动了一次不可逆删除。
#: 现在动作和问题终于是同一件事了，所以可以放心问归类。
_GROUP_CONSEQUENCE = (
    "你是一个文献标签整理助手。下面是一个标签池，每行是 `id: 名称（用在 N 篇文献上）`。\n\n"
    "重要：你提出的每一组，用户点一下就会**把这几个标签放进那个分组**"
    "（组名和已有的某个分组一样就加进那个，否则新建一个）。"
    "标签本身不改名、不合并、不会丢，文献上的标签也一点不变——分组只影响侧栏里"
    "这些标签怎么摆，而且随时能改、能删（删分组不删标签）。所以这一次可以放心"
    "按主题归类。\n\n"
)

#: 分组这条路的规则。和 `_MERGE_RULES` **有一条正好相反**：组名可以是一个组内
#: 没出现过的上层名字（那正是"桶"的意思）。
_GROUP_RULES = (
    "规则：\n"
    "- **一个标签可以同时属于多个分组**，所以同一个 id 可以出现在几组里。"
    "但只在它**真的**属于那几个主题时才这么写——为了凑数把它塞进勉强相关的组"
    "比不分组更坏。\n"
    "- 上面如果给了「已有的分组」，想把标签加进其中一个就**原样照抄那个组名**"
    "（一个字都别改）。同名会落到同一个分组上；起一个近义的新名字只会得到两个"
    "意思一样的分组。\n"
    "- 已有分组里已经在的标签**不用再写一遍**；只写你想**新加进去**的。\n"
    "- 每组 2 到 {max_size} 个标签。\n"
    "- 组名要概括这一组共同的主题，**可以是一个组里没出现过的上层名字**"
    "（这一点和「找重复」正好相反）。简短，12 个字以内。\n"
    "{prefer_rule}"
    "- 不是每个标签都得分进组里。归不进去的就别硬塞，留着它不分组。\n"
    "- 分组是为了让侧栏上百个标签能扫得过来，所以**组要少而大**，不要一组两个"
    "标签地切成几十组。\n"
    "- **如果这个标签池压根不需要分组，就返回空列表。** 比如标签很少、或者它们"
    "全都是同一篇文献的几个侧面——那种情况下任何划分都是硬凑的，凑出来的组名"
    "只会误导用户。宁可什么都不提。"
)

_GROUP_SYSTEM_PROMPT = (
    _GROUP_CONSEQUENCE
    + "请按研究主题/方法/物种/数据类型这类维度，把下面的标签归进几个分组。\n\n"
    + _GROUP_RULES
)

_DUPLICATE_SYSTEM_PROMPT = (
    _MERGE_CONSEQUENCE
    + "请只找出**写法不同、概念完全相同**的标签：大小写、全半角、单复数、"
    "多余的空格或连字符、同一个缩写的不同写法、明显的拼写错别字。\n\n"
    "这一次比「建议分组」更严格：**不要**凭语义相近就合并，哪怕两个词是同义词"
    "——如果它们是两个不同的词而不是同一个词的两种写法，就放过它。\n\n"
    + _MERGE_RULES
)

#: 「精简」一次问两件不同的事，后果也不一样（合并不可逆、停用可逆），所以
#: 不走 `_MERGE_CONSEQUENCE`/`_GROUP_CONSEQUENCE` 那两段，自己单独写清楚两种
#: 后果各自是什么。
_SIMPLIFY_SYSTEM_PROMPT = (
    "你是一个文献标签整理助手。下面是一个标签池，每行是 `id: 名称（用在 N 篇"
    "文献上）`。这个标签池粒度不齐，有的标签太具体、几乎只服务于一两篇文献；"
    "有的标签太笼统、几乎什么文献都能贴、分不出区别。你要分别找出这两类，"
    "给出两种不同的建议：\n\n"
    "①「合并」——建议把几个标签合成一个。用户点一下，这组标签的名字全部消失，"
    "相关文献上只剩合并后那一个，**不可逆**。用来处理太具体的标签：把它们"
    "并进一个更概括的标签。\n\n"
    "②「停用」——建议把一个标签停掉。用户点一下，这个标签在打标签/筛选里都"
    "看不到了，但已经打上的关联还留着，**随时能再启用回来，可逆**。用来处理"
    "太笼统、没有区分度的标签。\n\n"
    "合并的规则：\n"
    "- 挑太具体、归纳价值很低的标签（通常用的文献数很少，但**判断标准是"
    "够不够概括，不是单看数字**）。\n"
    "- 合并目标名**优先原样抄标签池里已经有的某个更概括的标签名**（这样才会"
    "真的并到那个已有标签上，不会凭空多出一个新标签）；只有池子里确实没有"
    "合适的已有标签时，才自己起一个新的概括性名字。\n"
    "- 每组 2 到 {max_merge_size} 个标签。\n"
    "- 一个标签只能出现在一组「合并」里，不要让两组共用同一个标签。\n\n"
    "停用的规则：\n"
    "- 挑太笼统、不能帮用户区分文献的标签（比如方法论里的大路话，不是具体"
    "的技术/物种/数据类型/疾病），**不管它用了多少次**——用得多也可能是因为"
    "大家都随手贴了这个没信息量的词。\n"
    "- 给一句简短理由（不超过 20 个字）。\n\n"
    "两类通用的规则：\n"
    "- 一个标签不能同时出现在「合并」和「停用」里，各自挑各自的。\n"
    "- 宁少勿多：拿不准的两类都别提，`merges`/`disables` 都允许是空列表；"
    "整个标签池如果本来就粒度均匀，两个都返回空列表是完全可以接受的答案。\n"
    "- 不要动用得很多、覆盖面本来就该广的正常标签（比如某个常见物种、常见"
    "研究方法）——只处理明显太细或明显太空的那一部分，大多数标签应该保持"
    "不动。"
)


#: 一组最多几个标签。超了就整组丢掉——提示词里也写了同一条，但**不能只靠
#: 提示词**：模型照旧会偶尔吐一个"把半个标签池装进一组"的分类，而那一组一旦
#: 被点下去就是一次不可逆的合并。6 是"同一个概念的 6 种写法还算可信、7 种
#: 就肯定是在建分类"这条线。
MAX_CLUSTER_SIZE = 6

#: 标签池少于这个数就**不提分组方案**，直接告诉用户"还用不上"。
#:
#: 这是实跑逼出来的（2026-10-22，用户："现在的 ai 建议分组非常扯"）：他真实那个
#: 库只有 8 个标签，其中 6 个是**同一篇文献**的关键词。模型被"组要少而大"逼着
#: 把它们劈成「Infection & tolerance」和「Lung tissue immunity」两个凭空起名的桶
#: ——怎么劈都是扯的，因为没有第二篇文献要跟它分开。
#:
#: **提示词里也加了同一条退路**（"压根不需要分组就返回空列表"），但不能只靠
#: 提示词：模型拿到一个"请分组"的指令时，倾向永远是产出点什么。这和
#: `MAX_CLUSTER_SIZE` 是同一条规矩（§34.1：提示词只是请求，代码里还有执行）。
#:
#: 12 这个数的来历：分组要有意义，至少得分出 2 个组、每组 3 个以上标签、而且还
#: 有剩下的不分组——再少的话侧栏本来就一眼能扫完，分了反而多两行小标题。
#: **它不是上限而是"有没有用"的门槛**，所以宁可定高一点：少报不如错报。
MIN_POOL_FOR_GROUPING = 12

#: 一个**分组**最多几个标签。比 `MAX_CLUSTER_SIZE` 宽得多，因为这两个数守的
#: 是完全不同的东西：那个守的是"一次不可逆合并最多吃掉几个标签"，这个只是
#: "一个桶大到什么程度就不像一个桶了"。分组可逆，所以可以放宽。
MAX_GROUP_SIZE = 20

#: 「精简」里「合并」那一半最多几个标签。也是不可逆合并，但比 `MAX_CLUSTER_SIZE`
#: 宽——那个数守的是"同一个词的几种写法"，天然就没几种；这里守的是"几个太
#: 具体的标签并进一个概括名"，具体的那一侧可能本来就有不少个。
MAX_SIMPLIFY_MERGE_SIZE = 10


class TagGroupingError(AppError):
    """调用 LLM 失败，或者 LLM 的输出没有一个能用的簇。"""

    status_code = 502
    code = "tag_grouping_llm_error"


@dataclass(frozen=True)
class TagClusterProposal:
    """一组建议合并到一起的标签——`name` 是建议的合并后标签名。"""

    name: str
    tag_ids: tuple[int, ...]


@dataclass(frozen=True)
class TagDisableProposal:
    """AI「精简」建议停用的一个标签。`reason` 只是展示文案，不参与任何校验。"""

    tag_id: int
    reason: str


@dataclass(frozen=True)
class TagSimplifyProposal:
    """AI「精简」一次提案：一批建议合并的簇 + 一批建议停用的标签。

    「合并」落地走 `merge_tags`，和「找重复」共用同一条路——提案的形状
    （`TagClusterProposal`）完全一样，只是挑选标准不同。「停用」落地走
    设置页已有的停用路由，这里只给 `tag_id`，不新开一条 domain 函数。
    """

    merges: tuple[TagClusterProposal, ...]
    disables: tuple[TagDisableProposal, ...]


@dataclass(frozen=True)
class MergeResult:
    job: JobDTO
    target_tag: TagDTO
    merged_tag_ids: tuple[int, ...]
    works_retagged: int


class _TagClusterItem(BaseModel):
    name: str
    tag_ids: list[int]


class _TagSimplifyMergeItem(BaseModel):
    name: str
    tag_ids: list[int]


class _TagSimplifyDisableItem(BaseModel):
    tag_id: int
    reason: str


class _TagSimplifyResult(BaseModel):
    merges: list[_TagSimplifyMergeItem]
    disables: list[_TagSimplifyDisableItem]


class _TagClusteringResult(BaseModel):
    clusters: list[_TagClusterItem]


def merge_tags(
    db: Session, *, account_id: int, library_id: int, tag_ids: Sequence[int], target_name: str
) -> MergeResult:
    """把 `tag_ids` 这些标签合并成名为 `target_name` 的一个标签。

    `target_name` 走 `create_tag()` 的同名幂等逻辑：如果库里已经有同名标签
    （包括恰好就是 `tag_ids` 里的某一个），直接复用它当目标，不会被当成
    "待合并的源标签"重复处理。
    """
    unique_ids = list(dict.fromkeys(tag_ids))
    if len(unique_ids) < 2:
        raise ValueError("合并至少需要 2 个不同的标签")

    tags = [get_tag(db, tag_id) for tag_id in unique_ids]
    for tag in tags:
        if tag.library_id != library_id:
            raise ValueError(f"tag_id 不属于这个库：{tag.id}")

    # ★★ **要么整个合并成，要么什么都没发生。** 调用方（设置页那两条路由）接住
    #   `TagNotFound`/`ValueError` 之后是**正常返回**响应的，请求收尾那次 commit 会
    #   把做到一半的东西原样落盘：标签搬了一半、job 永远停在 `running`（2026-12-01
    #   实测攒了 10 条）。所以中途任何异常都在这里先回滚。
    try:
        target = create_tag(db, library_id=library_id, name=target_name)
        source_tag_ids = [tag.id for tag in tags if tag.id != target.id]

        job = create_job(
            db, account_id=account_id, kind=JOB_KIND_MERGE, library_id=library_id,
            counts={"tags_merged": 0, "works_retagged": 0},
        )
        job = transition(db, job.id, "running", allowed=_PARENT_TRANSITIONS)

        works_retagged = 0
        for source_tag_id in source_tag_ids:
            for work_id in list_work_ids_for_tag(db, source_tag_id):
                # 继承原来那条关联的 origin。★ 这一处最要紧：AI「找重复」产出的
                # 提案点下去走的就是这里，不继承的话"用 AI 清理 AI 贴的标签"每跑
                # 一次就把一批 AI 标签洗成人工的，而那正是"撤掉 AI 加的"要找的。
                # 多一次查询（这个循环本来每条关联就有两次写），量级没变。
                origin = next(
                    (link.origin for link in list_work_tags(db, work_id) if link.tag_id == source_tag_id),
                    "manual",
                )
                add_tag_to_work(
                    db,
                    library_id=library_id,
                    work_id=work_id,
                    tag_id=target.id,
                    origin=origin,
                    # 这是在**搬关联**（把源标签那几篇挪到目标标签上）。目标标签自己
                    # 可能是停用的——设置页的合并下拉现在列着停用的那几个（它是唯一
                    # 还列着它们的地方）。中途拒掉只会留下一半搬完的状态。
                    allow_disabled=True,
                )
                _remove_tag_from_work(db, work_id=work_id, tag_id=source_tag_id)
                works_retagged += 1
            # ★ `_remove_tag_from_work` 自己会在"摘掉的是 AI 贴的最后一条关联"时
            # 顺手删掉那个标签（domain/tags 的规则：AI 标签没人用了就不留着）。
            # 对 `source_tag_id` 来说，"这是它最后一条关联"和"这是上面循环的最后
            # 一个 work_id"是同一件事，所以这里的删除经常已经被做过了——按"目标
            # 本来就该不存在"处理，不是异常。
            try:
                _delete_tag(db, source_tag_id)
            except TagNotFound:
                pass

        update_counts(db, job.id, {"tags_merged": len(source_tag_ids), "works_retagged": works_retagged})
        job = transition(db, job.id, "succeeded", allowed=_PARENT_TRANSITIONS)

        return MergeResult(
            job=job,
            target_tag=target,
            merged_tag_ids=tuple(source_tag_ids),
            works_retagged=works_retagged,
        )
    except Exception:
        db.rollback()
        raise


def apply_tag_groups(
    db: Session, *, library_id: int, name: str, tag_ids: Sequence[int]
) -> TagGroupDTO:
    """把 `tag_ids` 这些标签放进一个叫 `name` 的分组（没有同名的就建一个）。

    AI 分组提案点「确认分组」走这条。设置页里手动建组 + 逐个指派走的是
    `domain/tags` 的那两个函数——同一件事两个入口，而这一份编排
    （建组→逐个指派）只有这里一处。

    **刻意不建 job**（`merge_tags` 建了一条）：分组是可逆的、瞬时的、没有逐项
    失败模式，为它落一条 job 行只是噪音。合并不一样——那是不可逆的，用户以后
    要能回查"我那两个标签什么时候被并掉的"。
    """
    unique_ids = list(dict.fromkeys(tag_ids))
    if not unique_ids:
        raise ValueError("至少要选一个标签")
    if not name.strip():
        raise ValueError("分组名不能为空")

    tags = [get_tag(db, tag_id) for tag_id in unique_ids]
    for tag in tags:
        if tag.library_id != library_id:
            raise ValueError(f"tag_id 不属于这个库：{tag.id}")

    group = create_tag_group(db, library_id=library_id, name=name)
    for tag in tags:
        add_tag_to_group(db, tag.id, group_id=group.id)
    return group


def propose_ai_groups(
    db: Session,
    *,
    library_id: int,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    prefer_language: str = DEFAULT_PREFER_LANGUAGE,
    transport=None,
    resolve=None,
) -> list[TagClusterProposal]:
    """让 LLM 按主题给标签池提一份**分组**方案——只提案，确认才落库。

    和 `propose_ai_duplicates` 的区别不是程度，是**两种不同的后果**：这一条
    确认之后走 `apply_tag_groups`（建分组、把标签放进去，可逆）；那一条走
    `merge_tags`（标签合成一个，不可逆）。所以提示词、每组上限、组名规则三样
    都不一样，见 `_GROUP_SYSTEM_PROMPT` 上面那段。

    ★ **标签池少于 `MIN_POOL_FOR_GROUPING` 个时直接返回空列表，连 LLM 都不问。**
    见那个常量上面那段：标签太少时任何划分都是硬凑的。

    ★ **已有的分组连成员一起发过去**（用户 2026-10-22："propose_ai_groups 显然
    要把已有的组发过去啊，这样才能准确的做分类"）。不发的话模型只能凭标签池
    从零划分，于是每次都另起一批近义的新组名，而用户已经建好的那几个组永远
    长不大。落地是按**名字**走 `create_tag_group`（同名幂等），所以"照抄原名"
    就等于"加进那个组"，不需要在协议里传 group_id。
    """
    return _propose(
        db, library_id=library_id, provider=provider, model=model, api_key=api_key,
        base_url=base_url,
        system=_system_prompt(
            _GROUP_SYSTEM_PROMPT,
            prefer_language,
            _GROUP_PREFER_RULES,
            MAX_GROUP_SIZE,
        ),
        prefer_language=prefer_language, max_size=MAX_GROUP_SIZE, keep_model_name=True,
        allow_shared_tags=True,
        context_block=_existing_groups_block(db, library_id=library_id),
        min_pool=MIN_POOL_FOR_GROUPING,
        transport=transport, resolve=resolve,
    )


def propose_ai_duplicates(
    db: Session,
    *,
    library_id: int,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    prefer_language: str = DEFAULT_PREFER_LANGUAGE,
    transport=None,
    resolve=None,
) -> list[TagClusterProposal]:
    """让 LLM 找出写法不同但语义相同的重复标签——只提案，不自动合并。

    `prefer_language`：同上，一组里中英两种写法都有时组名优先用哪种。
    """
    return _propose(
        db, library_id=library_id, provider=provider, model=model, api_key=api_key,
        base_url=base_url, system=_system_prompt(_DUPLICATE_SYSTEM_PROMPT, prefer_language),
        prefer_language=prefer_language, max_size=MAX_CLUSTER_SIZE,
        transport=transport, resolve=resolve,
    )


def propose_ai_simplify(
    db: Session,
    *,
    library_id: int,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    transport=None,
    resolve=None,
) -> TagSimplifyProposal:
    """一次请求里同时找「该合并」（太具体）和「该停用」（太笼统）的标签。

    不走 `_propose()`：那个函数假设输出只有一种形状（一份 `clusters`
    列表），而这里要的是两份不同形状、后果也不同的列表（合并不可逆，
    停用可逆），所以单独一份结构化输出 schema（`_TagSimplifyResult`）和
    一份校验逻辑，和 `_propose()` 有重复但刻意不提炼——两边的校验规则
    已经在往不同方向分叉（这里多了"合并和停用不能共用同一个 tag_id"
    这条，`_propose()` 没有）。

    `prefer_language` 不传：精简的合并目标名优先抄标签池里已有的名字，
    没有合适的已有名字才自己起——语言由那个已有名字自己决定，不需要像
    「找重复」/「建议分组」那样单独偏好一种语言。
    """
    tags = list_tags(db, library_id=library_id)
    if len(tags) < MIN_POOL_FOR_GROUPING:
        return TagSimplifyProposal(merges=(), disables=())

    tag_listing = "\n".join(
        f"{tag.id}: {tag.name}（用在 {len(list_work_ids_for_tag(db, tag.id))} 篇文献上）"
        for tag in tags
    )
    kwargs: dict[str, object] = {
        "response_model": _TagSimplifyResult,
        "messages": [{"role": "user", "content": f"标签池：\n{tag_listing}"}],
        "model": model,
        "api_key": api_key,
        "system": _SIMPLIFY_SYSTEM_PROMPT.format(max_merge_size=MAX_SIMPLIFY_MERGE_SIZE),
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    db.commit()  # §12.2：等模型期间不持有事务
    result = _complete_structured(provider, kwargs)

    valid_tag_ids = {tag.id for tag in tags}
    claimed: set[int] = set()
    seen_names: set[str] = set()
    merges: list[TagClusterProposal] = []
    for item in result.merges:
        name = item.name.strip()
        ids = tuple(
            dict.fromkeys(tid for tid in item.tag_ids if tid in valid_tag_ids and tid not in claimed)
        )
        if not name or len(ids) < 2 or len(ids) > MAX_SIMPLIFY_MERGE_SIZE or name in seen_names:
            continue
        seen_names.add(name)
        merges.append(TagClusterProposal(name=name, tag_ids=ids))
        claimed.update(ids)

    disables: list[TagDisableProposal] = []
    seen_disable_ids: set[int] = set()
    for item in result.disables:
        if (
            item.tag_id not in valid_tag_ids
            or item.tag_id in claimed
            or item.tag_id in seen_disable_ids
        ):
            continue
        seen_disable_ids.add(item.tag_id)
        disables.append(TagDisableProposal(tag_id=item.tag_id, reason=item.reason.strip()))

    return TagSimplifyProposal(merges=tuple(merges), disables=tuple(disables))


def enqueue_propose(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    proposal_kind: str,
    connection_id: int,
    prefer_language: str = DEFAULT_PREFER_LANGUAGE,
) -> JobDTO:
    """把一次 AI 提案（建议分组/找重复/精简建议）**排进队列**。

    只传 `connection_id`，不在这里解析成 provider/model/api_key——
    `resolve_ai_profile` 是 `features.ai_enrichment` 的函数，这里不能 import
    （lint 规则 4：features 之间零互依赖）。调用方（`app/pages/settings`）在
    排队**之前**先解析一次：连接不存在/没配好当场报错、不排一条注定失败的
    job；worker 那边的胶水（`app/worker/registry.py`）再解析一次给真正跑的
    那一下用——两次解析不是多余，是"因为跨 feature 禁止互相 import，credential
    不能提前塞进 payload 里存着"的必然结果（同一条路 `enqueue_bulk_tag` 也是
    这么做的，只是那边两次解析都在 `features/ai_enrichment` 内部，看不出来
    这条边界）。
    """
    if proposal_kind not in _PROPOSE_KINDS:
        raise ValueError(f"不认识的提案类型：{proposal_kind!r}")

    job = create_job(
        db, account_id=account_id, kind=JOB_KIND_PROPOSE, library_id=library_id,
        counts={"total": 1, "done": 0},
        payload={
            "proposal_kind": proposal_kind,
            "connection_id": int(connection_id),
            "prefer_language": prefer_language,
        },
    )
    db.commit()
    wake_worker()
    return job


def run_propose_job(
    db: Session,
    job: JobDTO,
    *,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None = None,
    transport=None,
    resolve=None,
) -> JobDTO:
    """worker 的 handler：把排队好的那次 AI 提案跑完。

    结果**存进 `counts_json`**（`{"total": 1, "done": 1, "result": "<json>"}`），
    不是新建一张表——提案本来就不落库（只提案，确认才真改），这条规则到了
    异步也一样，`counts_json` 现成是个 JSON 列，够用。`result` 是
    `json.dumps` 过的字符串，不是嵌套 dict/list：`app/pages/activity` 的
    `_done_of` 按"除了 total，剩下每个值都是数字"的假设把 counts 里的值当
    计数加总，直接塞一个 list 进去会在那条通用轮询接口上炸——存成字符串绕开
    这条假设，读的时候（`parse_propose_result`）自己 `json.loads` 回来。

    LLM 失败时**不** re-raise：worker 的通用 catch-all 会把它标成
    `reason="worker_error"`，前端拿不到具体原因。这里改成自己判定失败、把
    具体消息存进 `counts_json["error"]`，`reason` 留一个简短的分类码
    （`reason` 这一列是 `String(64)`，装不下一整句 LLM 错误消息）。
    """
    payload = job.payload or {}
    proposal_kind = payload.get("proposal_kind")
    prefer_language = payload.get("prefer_language") or DEFAULT_PREFER_LANGUAGE
    library_id = job.library_id
    assert library_id is not None, "AI 提案的 job 一定带 library_id"

    try:
        if proposal_kind == "groups":
            proposals = propose_ai_groups(
                db, library_id=library_id, provider=provider, model=model, api_key=api_key,
                base_url=base_url, prefer_language=prefer_language, transport=transport, resolve=resolve,
            )
            result = {"kind": "groups", "proposals": [asdict(p) for p in proposals]}
        elif proposal_kind == "duplicates":
            proposals = propose_ai_duplicates(
                db, library_id=library_id, provider=provider, model=model, api_key=api_key,
                base_url=base_url, prefer_language=prefer_language, transport=transport, resolve=resolve,
            )
            result = {"kind": "duplicates", "proposals": [asdict(p) for p in proposals]}
        elif proposal_kind == "simplify":
            simplify = propose_ai_simplify(
                db, library_id=library_id, provider=provider, model=model, api_key=api_key,
                base_url=base_url, transport=transport, resolve=resolve,
            )
            result = {
                "kind": "simplify",
                "merges": [asdict(m) for m in simplify.merges],
                "disables": [asdict(d) for d in simplify.disables],
            }
        else:
            raise TagGroupingError(f"不认识的提案类型：{proposal_kind!r}")
    except TagGroupingError as exc:
        update_counts(db, job.id, {"total": 1, "done": 1, "error": str(exc)})
        return transition(db, job.id, "failed", reason="llm_error", allowed=PROPOSE_TRANSITIONS)

    update_counts(db, job.id, {"total": 1, "done": 1, "result": json.dumps(result)})
    return transition(db, job.id, "succeeded", allowed=PROPOSE_TRANSITIONS)


def parse_propose_result(job: JobDTO) -> dict | None:
    """把 `run_propose_job` 存进 `counts_json["result"]` 的字符串解回 dict。

    job 还没跑完、或者失败了（这时候是 `counts_json["error"]`，不是
    `"result"`）都返回 `None`——调用方（设置页的结果路由）据此判断该显示
    "还在跑"还是"提案出来了"。
    """
    raw = (job.counts or {}).get("result")
    if not raw:
        return None
    return json.loads(raw)


def _existing_groups_block(db: Session, *, library_id: int) -> str:
    """「已有的分组」那一段，拼给 `propose_ai_groups` 的用户消息用。

    连**成员标签名**一起给：只给组名的话，模型看不出「方法」这个组里装的是
    测序方法还是统计方法，照样会另起一个新组。空组也列出来——那是用户刚建、
    正等着填的那几个，它们最该被用上。

    一个组都没有时返回空串（而不是"（还没有分组）"）：那只是多一句模型要读的
    话，而它本来就在做从零划分。
    """
    groups = list_tag_groups(db, library_id=library_id)
    if not groups:
        return ""
    names = {tag.id: tag.name for tag in list_tags(db, library_id=library_id)}
    members = list_group_member_ids(db, library_id=library_id)
    lines = []
    for group in groups:
        inside = [names[tag_id] for tag_id in members.get(group.id, ()) if tag_id in names]
        lines.append(f"- {group.name}：" + ("、".join(inside) if inside else "（还是空的）"))
    return (
        "已有的分组（想把标签加进其中一个，就**原样照抄这个名字**）：\n"
        + "\n".join(lines)
        + "\n\n"
    )


def _propose(
    db: Session,
    *,
    library_id: int,
    provider: str,
    model: str,
    api_key: str,
    base_url: str | None,
    system: str,
    prefer_language: str,
    max_size: int,
    keep_model_name: bool = False,
    allow_shared_tags: bool = False,
    context_block: str = "",
    min_pool: int = 2,
    transport,
    resolve,
) -> list[TagClusterProposal]:
    tags = list_tags(db, library_id=library_id)
    # **在调 LLM 之前就退出**：标签池不够大的时候，正确答案是"这个功能帮不上忙"，
    # 为此烧一次调用（还要等几秒）只会换回两个硬凑出来的组。
    if len(tags) < min_pool:
        return []

    # 篇数是有用的信号：一个只用在 1 篇上、名字又和某个用在 40 篇上的标签
    # 几乎一样的，基本就是手滑打错的那次。代价是每个标签一次查询，而标签池
    # 本来就小（这一页的侧栏每次渲染也是这么逐个数的）。
    tag_listing = "\n".join(
        f"{tag.id}: {tag.name}（用在 {len(list_work_ids_for_tag(db, tag.id))} 篇文献上）"
        for tag in tags
    )
    kwargs: dict[str, object] = {
        "response_model": _TagClusteringResult,
        "messages": [
            {"role": "user", "content": f"{context_block}标签池：\n{tag_listing}"}
        ],
        "model": model,
        "api_key": api_key,
        "system": system,
    }
    if base_url:
        kwargs["base_url"] = base_url
    if transport is not None:
        kwargs["transport"] = transport
    if resolve is not None:
        kwargs["resolve"] = resolve

    db.commit()  # §12.2：等模型期间不持有事务
    result = _complete_structured(provider, kwargs)

    # 模型的输出一律当"建议"过一遍筛，不直接相信——每一组都是一次不可逆合并
    # 的按钮，宁可少给几组。提示词里写了同样的规则，这里是执行。
    valid_tag_ids = {tag.id for tag in tags}
    proposals = []
    claimed: set[int] = set()
    seen_names: set[str] = set()
    for cluster in result.clusters:
        name = cluster.name.strip()
        # 去掉不存在的 id 和组内重复的 id。
        #
        # ★ `claimed`（"已经被前面某一组用掉的 id"）**只对合并那条路生效**：
        # 两组共用一个标签时，合并完第一组那个标签就不在了，第二组点下去只会
        # 报错或者合出一个用户没预期的结果。
        #
        # 分组那条路相反——多对多之后（2026-10-22）一个标签本来就可以属于几个
        # 组，拦掉它等于把用户刚要回来的那个能力又关掉。所以
        # `allow_shared_tags=True` 时不查 claimed。
        ids = tuple(
            dict.fromkeys(
                tid
                for tid in cluster.tag_ids
                if tid in valid_tag_ids and (allow_shared_tags or tid not in claimed)
            )
        )
        if not name or len(ids) < 2 or len(ids) > max_size:
            continue
        # ★ 同名的两组要并掉。分组那条路放开了 claimed，于是模型可能吐两组
        # 同名的；而「确认分组」是按**名字**落地的（`create_tag_group` 同名
        # 幂等），页面上摆两张写着同一个组名的卡片只会让人以为点错了。
        if name in seen_names:
            continue
        seen_names.add(name)
        if not keep_model_name:
            # 合并那条路要把组名拽回"组内已有的某个标签名"。**分组那条路不能
            # 这么干**：桶的名字本来就该是一个上层新名字，拽回去会把「单细胞
            # 方法」改名成它里面某一个标签。语言偏好那边只能靠提示词。
            name = _prefer_name(name, [tag.name for tag in tags if tag.id in ids], prefer_language)
        proposals.append(TagClusterProposal(name=name, tag_ids=ids))
        claimed.update(ids)
    return proposals


#: 中日韩字符。和 `features/ai_enrichment._CJK_RE` 是刻意重复的一份
#: （features 之间禁止互相 import），两处都只用来回答"这个名字是中文的吗"。
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def _prefer_name(name: str, candidates: Sequence[str], prefer_language: str) -> str:
    """组名按语言偏好再挑一遍——**提示词里写了同一条，这里是执行**（和
    `MAX_CLUSTER_SIZE` 同一个道理：每一组都是一次不可逆的合并）。

    只在"模型挑的那个不符合偏好、而这一组里恰好有一个符合的"时才换，换成**这
    一组里已有的**某个标签名（绝不另造名字）。一组里没有符合偏好的写法就留着
    模型挑的那个——合并仍然是对的，只是名字是中文的而已。
    """
    wants_cjk = prefer_language == "zh"
    if bool(_CJK_RE.search(name)) == wants_cjk:
        return name
    for candidate in candidates:
        if bool(_CJK_RE.search(candidate)) == wants_cjk:
            return candidate
    return name


def _complete_structured(
    provider: str, kwargs: Mapping[str, object]
) -> _TagClusteringResult | _TagSimplifyResult:
    """按 `kwargs["response_model"]` 返回对应的结构化结果——调用方自己知道
    传的是哪个 schema，这里不关心，只管 provider 分发和错误包装。"""
    try:
        fn = _PROVIDERS[provider]
    except KeyError:
        raise TagGroupingError(f"不支持的 LLM provider：{provider!r}") from None

    try:
        return fn(**kwargs)
    except (OpenAiCompatError, AnthropicError) as exc:
        raise TagGroupingError(f"调用 LLM 失败：{exc}") from exc
