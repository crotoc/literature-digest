# features/discovery

拿 `features/query_planner` 编译好的检索式，去这个 intent 挂的每种
"搜索类型"（`domain.intents.SEARCH_KINDS`：`literature` → Crossref+
PubMed，`grant` → NIH RePORTER）各跑一轮搜索，把"没见过的"结果落成
`domain.intents.Candidate`。

对应 `refs/v2-module-architecture.md` 的 E3 阶段：设置页"立即运行"按钮 +
`intents` 分区的调度触发，最终都落到本模块的 `run_discovery`；真正
"定时触发"的调用方是 `app/worker/intent_pipeline.enqueue_due_intents`
（本模块自己**不**认识 `domain.schedules`，见下面"依赖方向"一节）。

## 对外表面

- `run_discovery(db, *, account_id, intent_id, today=None, transport=None, resolve=default_resolve) -> DiscoveryRunDTO`
- `IntentDisabled` / `NoReadyQuery`（都是 `ValueError` 子类，前置校验失败时抛）
- `SOURCES`（`("crossref", "pubmed", "nih_reporter")`——具体一个 intent
  跑哪几个，看它的 `search_kinds` 展开出来的那几个，不是这三个全跑）
- `JOB_KIND`（`"discovery_run"`）

## 两层去重，缺一不可

1. **`domain.intents.is_seen()`**——"这个 intent 这一轮之前见过这条
   `(source, source_id)` 吗"，跨轮增量的核心机制：没有它，同一个检索式
   每次重新跑都会把上一轮已经播报过的旧文献再播报一遍。
2. **"已经在库里了吗"**（本模块自己加的一层）——用 `domain.works.
   find_by_identifier` 按 DOI/PMID 查这个账号能看到的**所有**库
   （`domain.libraries.list_libraries_for_account`），命中就直接
   `mark_seen` 跳过、不建候选。`domain/intents` 自己不会做这一层检查
   （它刻意不认识 `domain.works`），但研究雷达不该把用户已经手动收进库
   里的文献当"新发现"再播报一遍，所以放在这里。两层共用同一张
   `intent_seen` 标记表，命中任一层都会写标记，下一轮两层都不用再查。

## 失败是否抛异常，分两种情况

- **前置校验失败**（`intent.enabled == False`，或者还没有一条
  `status == "ready"` 的检索式版本）：直接抛 `IntentDisabled`/
  `NoReadyQuery`，不建 `domain.jobs.Job`、不建 `DiscoveryRun`——这时候
  还没发生任何检索动作，不是"这次运行失败了"，是"根本没法开始这次运行"，
  不值得留一条历史记录。
- **检索请求本身失败**（`CrossrefError`/`PubMedError`/`NihReporterError`）：
  这时候 job 和 `DiscoveryRun` 都已经建好了，不会再抛异常——落一条
  `DiscoveryRun`（`error` 字段记原因）直接返回。这是一次可能被 cron
  触发的后台动作，没有人在同步等着异常被 catch，失败本身需要留痕让用户
  在设置页能看到"上次跑失败了，原因是…"。

**按搜索类型独立成败**（2026-11-29 起，取代了"任一来源报错就整次运行
失败"那条旧纪律）：`literature`/`grant` 各自的检索请求分开
try/except——一种类型报错不拖累另一种类型已经查到的结果，两者是概念上
不同的事（发现新论文 / 发现新资助项目）。只有这个 intent 挂的**全部**
类型都报错才判整次运行 `status="failed"`；有任意一种成功就是
`"succeeded"`，失败的那种留一条 `error` 备注（哪怕整体是 succeeded）。
`DiscoveryRun` 本来就只有粗粒度的 `running`/`succeeded`/`failed`，没有
新增"部分成功"这个状态值——"是不是全部类型都成功"体现在 `error` 字段
有没有内容，不是靠多一个状态值表达。

## `intent.search_kinds` → 具体跑哪几个数据源

`domain.intents.SEARCH_KINDS`（`literature`/`grant`）只是一组校验用的
合法字符串，`domain/intents` 自己不知道每个值具体对应哪几个 adapter
（刻意无知）——这张展开表只住在本模块（`_SEARCH_KIND_SOURCES`）：

| 搜索类型 | 展开成哪些 adapter | 产出的 `item_type` |
|---|---|---|
| `literature` | crossref + pubmed | `journal_article` |
| `grant` | nih_reporter | `grant` |

以后要加新类型（比如"预印本"展开成 bioRxiv/medRxiv），只改这张表，
不改 `run_discovery` 的主干逻辑。

## 跨全账号定时触发在 `app/worker/intent_pipeline`，不在这里

`domain.schedules.list_due_schedules()` 是跨全部账号、不筛 `target_kind`
的通用查询（它自己的 README 写明"谁来认领哪个 target_kind 是调用方的
事"）。`app/worker/intent_pipeline.enqueue_due_intents` 是"认领
`target_kind == 'intent'`"的那个调用方——它排队（`enqueue_run_intent`）
而不是直接调 `run_discovery`，因为判相关性/入库/推送这些后续步骤也要
跟着跑，而那些步骤要调 `app/` 层的东西，本模块不能 import `app/`
（依赖方向反了，lint 规则 4）。本模块只管"跑一次发现"这一件事，"谁来
定期调它"不是这一层的知识。

## `candidate_limit` 怎么生效

`intent.candidate_limit` 是这一轮**最多新建多少条候选**——按"搜索类型
→ 来源"展开后的顺序遍历结果，新候选数够了就不再看剩下的结果（"看了但
因为去重跳过"的不会让这一轮停不下来，它们不计入新候选数，但也不会被
无限遍历，因为每个 `search()` 调用本身已经按 `candidate_limit` 限了量，
不会请求远超需要的数量）。

## 依赖方向

`adapters/sources/{crossref,pubmed,nih_reporter}` + `domain/{intents,
works,libraries,connections,jobs}`。不依赖 `features/query_planner`——
本模块只读 `IntentVersion.query_json["query"]` 这一个字符串字段，不关心
它是 AI 编译出来的还是用户手动指定的（`source == "ai"` 还是
`"override"`），两个 feature 之间不需要互相认识（lint 规则 4）。不依赖
`domain/schedules`——定时触发的职责在 `app/worker/intent_pipeline`
（见上一节）。

## 刻意裁剪的范围

- **不做"按搜索类型各自不同检索式"**：`literature`/`grant` 共用
  `query_planner` 编译出的同一条 `query`（RePORTER 的
  `advanced_text_search` 认的写法和 crossref 的 `query.bibliographic`
  够接近），理由见 `features/query_planner/README.md` 和
  `adapters/sources/README.md` 的"NIH RePORTER 是另一种东西"一节。
- **不做实时进度上报**：`run_discovery` 是一次同步调用，没有子 job——
  一轮发现最多几次 HTTP 请求（每个来源一次），不是"长流程批量"，不需要
  `domain/jobs` 的子 job 粒度。
- **不管 Candidate 之后怎么被人审阅/投递**：那是
  `app/worker/intent_pipeline` 的职责，本模块只负责"发现并记录"。
