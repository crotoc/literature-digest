# features/ai_enrichment

LLM 对单篇/批量文献的打标签 + 点评，以及它自己的 `ai_profile` 连接管理。

## `ai_profile` 的 CRUD 为什么长在这里

`domain/connections` 四种 kind（`ai_profile` / `telegram_destination` /
`source_credential` / `download_proxy`）共用一张表，但`features/
connection_setup` 自己的 README 明确写了"怎么管理某一种 kind 是业务知
识"——v1 只实现了 `source_credential`，其余三种"留给 E2/E4/E5 阶段各自
的 feature 自己开一份同构但独立的管理模块"。本模块就是 `ai_profile` 那
份：`create_ai_profile`/`list_ai_profiles`/`update_ai_profile`/
`rotate_ai_profile_key`/`delete_ai_profile`/`set_default_ai_profile`/
`check_ai_profile`，和 `connection_setup` 管理 `source_credential` 的那
一组函数结构对称。`_secret_key()`/`derive_key(..., purpose="connections")`
这个常量/约定是刻意重复的一份（features 之间禁止互相 import）。

`config` 字段形状：`{"provider": "openai_compat"|"anthropic", "model": str, "base_url"?: str}`，
`api_key` 永远加密存（和 `source_credential` 的 crossref/pubmed 两条路径
不同，`ai_profile` 不存在"这种 provider 不需要凭据"的情况）。

## 对外暴露什么（见 `contract.py`）

- `review_work(db, *, account_id, library_id, work_id, connection_id, overwrite_edited=False, period=None, transport=None, resolve=None) -> ReviewResult`
  —— 单篇点评：按账号选中的那几个模板，**一次请求**写出全部小节 + 建议标签。
  一个模板写出一段（2026-10-21：模板从"点评里的一节"变成"一个模板"，见
  `domain/ai_reviews/README.md`）。
- `bulk_review_works(db, *, account_id, library_id, work_ids, connection_id, ...) -> BatchAssessResult`
  —— 批量点评，"长流程批量"粒度（见下）。
- `ReviewResult(work_id, sections, tags, skipped_headings, missing_headings, model, provenance_id)`。
  `skipped_headings`（用户手改过所以这次没覆盖）和 `missing_headings`
  （模型根本没给）**必须分开**：两种原因给用户的处置完全不同。
- `tag_language(db, account_id)` / `set_tag_language(db, *, account_id, language)`
  + `TAG_LANGUAGES` / `TAG_LANGUAGE_LABELS` / `DEFAULT_TAG_LANGUAGE`。
- `compile_review_template(db, *, connection_id, name, description, transport=None, resolve=None) -> CompiledTemplate`
  —— 把一段自然语言描述编译成"给模型的要求"（= `domain/intents` 那条
  `question_text` → `compile_intent_query`）。**一个字都不写库**：结果是一份
  提案，页面填进输入框，用户确认才走正常的保存路径。
  也**刻意不计 usage**——和两个 AI 标签提案按钮（`features/tag_grouping`）
  一致，它们同样是"调了 LLM 但结果不落库"、同样没记账。真要给这类调用记账，
  三处一起改，别在这里单独开先例。
- `MAX_SECTION_CHARS`（一段正文的上限，超了截断）/ `MAX_INSTRUCTION_CHARS`
  （编译出来的要求的上限）。
- `NO_TEMPLATE_ERROR`（一个模板都还没建）/ `NO_SELECTED_TEMPLATE_ERROR`
  （模板都在但一个都没勾中）。**两种"没有"分开报**，因为用户要做的事不一样：
  去建一个 vs 去勾一个。前者 2026-10-21 之前不报错——服务端会自己填一份"推荐
  模板"，那套跟着设置页那个按钮一起删了。
- `AiEnrichmentError`（`AppError` 子类，502）：LLM 调用失败。
- `JOB_KIND_BULK_ASSESS` / `JOB_KIND_ASSESS_ITEM`。
- `KIND = "ai_profile"`，`PROVIDERS = {"openai_compat", "anthropic"}`。

模板本身的 CRUD **不在这里**，在 `domain/ai_reviews`——那是"有哪些模板、
这篇有哪几节"这种存取问题，不需要经过这一层（设置页直接用 domain 的
contract，和它用 `domain/tags` 一样）。这一层只管"拿模板去调 LLM"：用它们
点评一篇文献，以及把描述编译成要求。

拼 prompt 时那一行的"要求"用的是 `domain/ai_reviews.effective_instruction(t)`，
**不是** `t.instruction`——模板可以只填了描述、还没编译，那时描述本身就是
要求。那个退路只在 domain 那一处定义（两处各写一个 `or` 必然漂）。

## AI 点评结果怎么落库（分两处，刻意的）

- **当前这一版**的小节在 `domain/ai_reviews` 的 `ai_review_sections`：它是
  **用户可以改的内容**（卡片上就是输入框，改完能存），而
  `record_provenance` 是"只追加不覆盖的历史"，语义正好相反——历史不该被
  编辑。
- **历史**仍然追加一条 `record_provenance(work_id, source="ai_review", ...)`，
  里面连这次被跳过（用户手改过）的那几节的新文本一起记——以后想看"模型
  当时怎么写的"只能从这儿找。

`domain/works` 没有、也不该新增 AI 专用字段，这一条没变。

2026-10-20 之前的那些历史记录 `source` 是 `"ai_enrichment"`（旧版固定
提示词的 summary/relevance/novelty），还在库里，但页面不再读它们。

AI 建议的标签是真标签，走 `domain/tags.create_tag`（同名幂等）+
`add_tag_to_work`——这样"AI 重新打标签"产生的标签和手动打的标签完全一
样，侧栏筛选、三态聚合都直接能用，不需要任何特殊通道。

**新造标签有硬上限，复用已有标签不限数量**（`_align_tags` 的
`MAX_NEW_TAGS_PER_CALL`，`tag_work`/`review_work` 共用同一道闸）。
提示词里会把库里最常用的前 `MAX_EXISTING_TAGS_IN_PROMPT` 个标签列出来
让模型优先复用，但那只是请求，不是强制——真实账号撞到过 74% 的标签只
挂过 1 篇文献，就是"只提示不强制"长期下来的真实后果，所以加了这道代码
层面的硬闸兜底。

## `caps/template` 和 `caps/redact` 用在哪

- `caps/template.render_jinja()` 渲染发给 LLM 的 prompt——和 `caps/
  template` 自己 README 里"Jinja（给 prompt 用）"直接对应，不是手工拼
  f-string。
- `caps/redact` 用两处：
  1. 发出去之前：`redact_text(prompt, policy=with_known_values([api_key]))`
     ——纯防御性的一步，正常情况下 `api_key` 不会出现在文献标题/摘要里，
     但万一真出现了（比如用户粘贴笔记时手滑），不该让它原样发给第三方
     LLM 服务。
  2. 存库之前：`redact_mapping()` 过一遍要写进 `payload_json` 的结构化
     结果——这条记录以后会在页面上展示，和日志是同一类"会被人看到的
     输出"。

## job 粒度：为什么批量点评和 `features/organizing` 不一样

单篇点评 `review_work()` 不建 job——一次同步调用，失败直接抛异常，没有
"部分成功"的概念。

批量点评 `bulk_review_works()` 走计划「两处已定」里**"长流程批量"**这
一类：**每项一个子 job**，不是像 `features/organizing` 的"瞬时批量"那样
只有失败才建子行。原因：AI 调用是真正的网络 I/O，慢且可能单项超时，调
用方需要能单独看每一项的状态——这和"打标签/去文件夹"这种纯本地数据库
操作不是同一类。

连接解析（provider/model/api_key）**和模板选择**在批量开始前只做一次，
不是每项重新解析一遍——一个连接配置错误、或者"模板一个都没勾中"，不应该
制造出一整批内容相同的失败子 job，
而是在建任何 job 之前就直接拒绝（和 `features/organizing.bulk_add_tag`
"标签不属于这个库时在建 job 前就拒绝"是同一个处理原则）。

## 依赖方向

`adapters/llm`（`openai_compat`/`anthropic`）+ `caps/{template,redact,secrets,httpfetch,probe}`
+ `domain/{works,tags,connections,jobs,usage,settings,ai_reviews}`。本模块不开表
（模板和小节那两张表是 `domain/ai_reviews` 的）。

provider 的分发（`openai_compat` ↔ `anthropic`）是本模块自己维护的一张
小表，和 `features/tag_grouping` 各自维护一份是同一个理由——`adapters/
llm` 的两个模块之间没有共享 `contract.py`。

## 刻意裁剪的范围

| 不做 | 为什么 |
|---|---|
| AI 结果的"当前状态"覆盖式存储 | `WorkProvenance` 只追加，和它自己的设计一致；要看最新一次就取第一条 |
| 用量超限自动拒绝 | `domain/usage` 本身"只记账，不判断配额"——配额上限比较是调用方（页面层）的职责 |
| 并发批量点评 | v1 顺序执行；旧代码报告分析那条路径用了 `ThreadPoolExecutor`，这里先不引入并发复杂度 |
| ~~自定义 prompt 模板~~ | **2026-10-20 做了、2026-10-21 改成"多个模板"**：模板由用户自己在设置页里建（`domain/ai_reviews`），还能用自然语言描述让 AI 编译成要求。仍然不可配置的是**系统提示词**和"不要编"那几条通用要求——那是这一层对输出格式的要求，不是口味 |
| 编译结果的版本历史 | 编译是一份提案，用户确认才落库；"上一版要求是什么"没人需要（intent 需要版本是因为要记"那次 discovery 用的哪一版查询"） |
| 每个模板各发一次请求 | 现在是一次请求写完全部选中的。真撞上输出截断（后面几段缺）就该改，那时 `_REVIEW_TEMPLATE` 和 `_review_with_profile` 的循环一起改，别在两处各留一条路 |
| 小节的版本历史 | 重新点评是覆盖；"上一次模型说了什么"在 provenance 里（那条本来就是只追加的） |
| 模板的库级覆盖 | 模板跨库共用一份——同一个人看文献的角度不会因为换了一个库就变 |
| LLM 调用重试/修正 | 和 `adapters/llm` 自己的裁剪一致——校验失败算一次失败 |

## 测试

`pytest features/ai_enrichment -q`，内存 SQLite + `httpx.MockTransport`，
不依赖真实网络或真实 API key。
