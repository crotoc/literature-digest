"""设置页的「载入示例」：每类「模板/意图/规则」给几个能直接改着用的例子。

放在页面层而不是某个 feature 里：它要同时调命名模板（features/uploading）、
点评模板、标签模板、研究意图（domain）四处的创建函数，feature 之间不能互相
import，页面层是唯一合适的接线处。

规则：
- 只**补**不**覆盖**：同名（忽略大小写和首尾空格）的跳过，用户自己写的永远不动。
- AI 点评 / AI 标签模板载入后是**未勾选**状态：载入示例不该悄悄改变现在每篇
  文献点评/打标签实际用哪几个模板，要不要用由用户自己勾。
- 命名模板不自动设为生效（`add_naming_template` 在账号还没有任何模板时会让第
  一条生效，这是它自己的规则，这里不干预）。
"""

from __future__ import annotations

from dataclasses import dataclass

from domain.ai_reviews import create_template as create_review_template
from domain.ai_reviews import list_templates as list_review_templates
from domain.ai_tag_templates import create_template as create_tag_template
from domain.ai_tag_templates import list_templates as list_tag_templates
from domain.intents import create_intent, list_intents
from domain.naming import list_naming_templates
from features.uploading import add_naming_template

NAMING = (
    ("作者_年份_标题", "[firstauthor]_[year]_[title:30]", "[firstauthor]_[year]_[filename]"),
    (
        "按第一作者首字母分文件夹",
        "[FIRSTAUTHOR:1]/[Authors:1] [year] - [Title]",
        "[FIRSTAUTHOR:1]/[Authors:1] [year] - [Filename]",
    ),
    ("年份-期刊-作者", "[YEAR]-[journal]-[firstauthor]", ""),
    ("引用格式（含卷期页）", "[firstauthor]_[year]_[journal]_[volume]([issue])_[pages]", ""),
)

REVIEW = (
    ("速读", "我想要一段能替代读摘要的速读，一段话读完就知道要不要打开原文"),
    ("方法可靠性", "我想知道它的做法站不站得住：样本量、有没有对照、统计怎么做的，看不出来的别替它圆"),
    ("和我方向的关系", "我想知道这篇对我这个方向有什么具体用处，关系不大就直说"),
    ("局限与未解决的问题", "我想知道作者自己承认的局限，以及读完之后还悬着的问题；文中没提的不要替作者编"),
)

TAG = (
    ("研究方法", "按研究方法打标签：实验设计、样本量、统计方法这类线索"),
    ("研究对象", "按研究对象打标签：物种、细胞类型、疾病或组织这类线索"),
    ("对我的用处", "按这篇文献对我的研究方向有什么具体用处打标签"),
)

#: (名称, 问题, 检索类型)。问题用人话写，AI 再编译成检索式；这几个是领域
#: 无关的写法示范，用户要把里面的主题换成自己的。
INTENT = (
    ("某疾病的新进展", "最近一周关于【某疾病】的发病机制、生物标志物或治疗靶点的新研究", ("literature",)),
    ("某方法的新用法", "【某方法/技术】在【某领域】里的新应用或方法学改进，要有实际数据支持", ("literature",)),
    ("可以申请的基金", "和【我的研究方向】相关、近期开放申请的资助项目", ("grant",)),
)


@dataclass(frozen=True)
class LoadResult:
    added: int
    skipped: int
    stopped_at_limit: bool = False

    def message(self) -> str:
        parts = [f"载入了 {self.added} 个示例"]
        if self.skipped:
            parts.append(f"{self.skipped} 个同名的已有，没动")
        if self.stopped_at_limit:
            parts.append("已到模板数量上限，后面的没载入")
        return "，".join(parts)


def _norm(name: str) -> str:
    return name.strip().casefold()


def load_naming(db, *, account_id: int) -> LoadResult:
    have = {_norm(t.name) for t in list_naming_templates(db, account_id=account_id)}
    added = skipped = 0
    for name, pattern, other in NAMING:
        if _norm(name) in have:
            skipped += 1
            continue
        add_naming_template(db, account_id=account_id, name=name, pattern=pattern, other_pattern=other)
        added += 1
    return LoadResult(added, skipped)


def _load_templates(db, *, account_id: int, rows, lister, creator, too_many) -> LoadResult:
    have = {_norm(t.name) for t in lister(db, account_id=account_id)}
    added = skipped = 0
    for name, description in rows:
        if _norm(name) in have:
            skipped += 1
            continue
        try:
            creator(db, account_id=account_id, name=name, description=description, enabled=False)
        except too_many:
            return LoadResult(added, skipped, stopped_at_limit=True)
        added += 1
    return LoadResult(added, skipped)


def load_review(db, *, account_id: int, too_many) -> LoadResult:
    return _load_templates(
        db,
        account_id=account_id,
        rows=REVIEW,
        lister=list_review_templates,
        creator=create_review_template,
        too_many=too_many,
    )


def load_tag(db, *, account_id: int, too_many) -> LoadResult:
    return _load_templates(
        db,
        account_id=account_id,
        rows=TAG,
        lister=list_tag_templates,
        creator=create_tag_template,
        too_many=too_many,
    )


def load_intent(db, *, account_id: int) -> LoadResult:
    have = {_norm(i.name) for i in list_intents(db, account_id=account_id)}
    added = skipped = 0
    for name, question, kinds in INTENT:
        if _norm(name) in have:
            skipped += 1
            continue
        create_intent(db, account_id=account_id, name=name, question_text=question, search_kinds=kinds)
        added += 1
    return LoadResult(added, skipped)
