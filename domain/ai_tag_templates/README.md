# domain/ai_tag_templates

AI 打标签的**模板**。一张表：

| 表 | 一行是什么 |
|---|---|
| `ai_tag_templates` | 账号级的一个**模板**（名字 + 自然语言描述 + 给模型的要求 + 选中没 + 顺序） |

形状和 `domain/ai_reviews` 的 `AiReviewTemplate` 完全同构，`description`/
`instruction`/`instruction_from_description`/`effective_instruction` 的语义、
`MAX_TEMPLATES` 的"选多了就拒"、`move_template` 的"整列重新编号"都是照抄过来的
——同一套"模板=账号可配置的一行"的设计,`domain/intents` 也是这个形状。

## 为什么没有"小节"这一层

`domain/ai_reviews` 多一张 `ai_review_sections`：点评写出来的是一段要展示、能
被用户手改的正文，必须单独存一行才能编辑/删除/保留用户改过的内容。

打标签的产出不是正文，是**标签关联**——`domain.tags` 的 `Tag`/`WorkTag` 已经
完整表达"这篇文献有这个标签"，`WorkTag.origin == "ai"` 已经能回答"这是不是 AI
打的"。再建一张表去记"这个标签是哪个模板提的"是在给一个还没出现的需求
（"按模板撤回标签"）买单——2026-11-10 定：模板数量少、语义可读，不加；真需要
那天再加，到时候要同时想清楚"一个标签被两个模板都建议过"怎么记。

所以本模块**没有 `models.py` 之外的第二张表**，也没有 `upsert_section`/
`sections_for_works` 之类的对应物。

## 依赖方向

和 `domain/ai_reviews` 一样，本模块不认识 LLM——不知道 provider、不知道怎么把
多个启用模板的 `instruction` 拼进一次"给我这篇文献的标签候选"请求。那是
`features/ai_enrichment`(`tag_work`/`bulk_tag_works`)的编排工作。这里只回答
"有哪些模板、启用了哪几个、这段要求是什么"。

## 没有"推荐模板"

和 `domain/ai_reviews` 同一个理由：新建模板走"自然语言描述 + AI 编译成要求"，
不需要出厂预置几条。一个模板都没有时打标签照实报错，由 `features/ai_enrichment`
决定错误文案和"去设置页建一个"的指路。
