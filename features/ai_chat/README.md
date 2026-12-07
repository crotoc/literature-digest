# features/ai_chat

对一篇已索引 PDF 的正文多轮问答——「AI 聊文献」链条（E6 第二期）的编排层。
单篇范围，不做多篇对比；会话按账号私有（存储在 `domain/chat_threads`）。

## 对外表面

- `DEFAULT_HISTORY_TURNS`
- `NO_HITS_MESSAGE`：AI 判断"全文/章节/关键词都帮不上忙"时存的那条诚实
  消息的原文，调用方可以用它判断"这轮是不是没找到材料"
- `AiChatError(AppError, status_code=502)`：调 LLM 失败或模型没输出可解析的回答
- `ask(db, thread, question, *, provider, model, api_key, base_url=None, history_turns=3, has_full_text=True, work_context=None, transport=None, resolve=None, asked=None) -> ChatMessageDTO`
  ——**会自己 commit**：调 LLM 之前不持有 SQLite 写事务；用户消息先落库，回答事后写
  （由调用方 commit）。`asked` 是调用方已经存好的用户消息（后台生成用）

## 依赖方向

`domain/chat_threads`（存会话+消息）+ `domain/pdf_chunks`（检索，**直接调
`search(work_id=...)`**）+ `adapters/llm`（结构化输出补全）+ `caps/redact`。
**不 import 任何其它 feature**（lint 规则 4 没有例外）：

- 检索本该走 `features/pdf_index.search_work`，但那是跨 feature，所以直接
  调它底下真正做事的 `domain.pdf_chunks.search`（本来就支持 `work_id` 过滤，
  `search_work` 只是一层薄封装，没有额外逻辑，跳过它不丢任何东西）。
- "这篇有没有索引、没有就先建索引"需要 `features.pdf_index.index_attachment`，
  同样跨 feature——这段编排挪到了 app 层（`routes_chat.py`），和
  `app/worker/registry._run_bulk_fulltext` 同一个"app 层组合两个 feature"
  的理由。本模块完全不关心索引是怎么来的，没索引就是没有章节、没有可检索
  的内容，AI 判断也找不到材料，走诚实兜底分支。
- `provider`/`model`/`base_url`/`api_key` 是裸凭证，不是 `connection_id`——
  本模块不认识"连接"这个概念，和 `features/tag_grouping` 同一个套路。解析
  哪个连接是 app 层的职责（调 `features.ai_enrichment.default_ai_profile_id`/
  `resolve_ai_profile`，这两个函数本来就公开给这种用法）。

## 设计要点

### 为什么判断"该怎么找材料"这一步交给 AI，不交给关键词检索的命中数

早期设计是"先跑关键词检索，命中就直接用、零命中才问 AI"——这个设计有个
真正的缺陷：关键词检索自己当裁判，**命中非 0 就直接采用，不管命中的是不是
真的相关/充分**，AI 完全被排除在判断之外。比如问"你知道全文包括哪些块吗"
这类结构性问题时，关键词检索当然零命中，但即使命中，命中的内容也未必是
回答这个问题该用的材料。

现在反过来：**裁判权固定交给 AI，关键词检索降级成 AI 可以调用的一个
工具**。每次提问都先跑 `_route_via_outline`——把这篇识别出来的章节名字
列表（可能是空的）、文献元信息（如果有，见下一节）连同问题交给模型，
让它自己判断（`_OutlineReaction`，几条出路可以同时选，不是互斥的三选一）：

1. `answer` 非空——光看目录结构和/或元信息就能答，直接拿这个当最终回答，
   不再发第二次请求去抓正文；
2. `need_full_text` 为真——要纵览全篇才能答（总结全文、列出全文所有图/
   所有小标题），给这篇索引到的全部正文；
3. `need_sections` 非空——只需要看某几节的正文，可以是一个也可以是好几
   个；
4. `search_keywords` 非空——找个具体提法/数字/术语，模型自己给出它判断
   原文可能实际使用的说法去检索，**不依赖章节结构**，没识别出任何章节
   的论文也能靠这条路找到材料；
5. 2/3/4 选中哪个，取到的就是**全部**，没有数量上限（`list_chunks_for_
   section`/`search` 都不传 `limit`）——"要这节"或"关键词命中的"就该是
   全部，不是抽样：早期版本在这里设过一个固定上限（`limit=8`），长章节
   （比如某篇 Results 有 77 个块）只发出去前 8 个，后面的小标题、图全部
   漏发给模型却没有任何提示，这是真实出过的 bug，别再加回来。三项（2/3/4）
   都空，或这次请求本身失败，统一退回 `NO_HITS_MESSAGE`，不往上抛异常——
   判断这一步本身已经调了一次 LLM（便宜的结构化小请求，不带正文），不是
   "跳过调用"，只是没找到材料，不该让整轮问答报错。

### 为什么文献元信息不管有没有全文索引都会发给 AI

标题/作者/期刊/年份/摘要是 `domain.works` 里已经确认过的结构化数据
（通常来自 Zotero/CrossRef），不是从 PDF 正文里猜的。想靠识别 PDF 正文
里的作者/单位/邮箱块来补这类信息不现实——那块排版千奇百怪，没有一行
干净的标题可以像 methods/results 那样用正则匹配，层层换行、上标编号、
邮箱和姓名粘在一起都是常态。

所以 `work_context`（调用方传入，内容由 `routes_chat.py._work_context`
拼出来）**不随 `has_full_text` 变化**：`has_full_text=True` 时它和章节
列表一起交给 `_route_via_outline` 判断，也会原样拼进最终回答那次调用的
材料里；`has_full_text=False` 时它是唯一的材料来源。`has_full_text` 只
决定"要不要额外走检索/章节材料"，不决定"元信息给不给"——作者是谁、哪年
发表这类问题，不该因为这篇恰好有索引过的全文就答不出来（例如作者单位、
邮箱这类确实只存在于 PDF 正文里、没有结构化来源的信息，仍然要靠
`search_keywords` 这条路去检索，不是本节解决的范围）。

### 全文状态必须明说

`_route_via_outline` 看不到正文，不告诉它"全文已索引"，被问到有没有全文时
它会答没有，而且这些回答留在历史里继续带偏后面几轮。所以：有全文时两次
调用的 system 提示都带状态（块数/页数/章节）；历史里有"没有全文"的说法时
本轮消息前注明已过时（不改存储的历史）；纯粹问"有没有全文"的短句按索引
状态直接回答，不调 LLM。

### `search_keywords` 为什么必须讲究覆盖面，而且短语内部不能拆散

AI 给的关键词不是用户原话，是另一步判断挑出来的——原文的实际用词很可能
和用户的问法不一样（同义词、缩写、不同说法），`_OUTLINE_PROMPT` 明确要求
"不要只给一个词"，列够几个候选说法，否则容易一个都搜不到。

`_keyword_fts_query` 负责把这组短语变成安全的 FTS5 MATCH 表达式，和已删除
的 `_safe_fts_query`（原来处理用户整句自然语言问题，按单个 token 全部
`OR` 起来）不同：这里每个 phrase 是 AI 特意挑出来的一个术语，**短语内部
词序本身有意义**——"t-test" 不该被拆成独立的 "t"/"test" 分别去匹配（那样
任何同时含有这两个毫不相关的词的文本都会命中）。做法是每个 phrase 单独
分词后用空格拼起来、当一个双引号包住的 FTS5 短语（要求词序相邻），多个
phrase 之间才用 `OR`——覆盖面靠"多给几个 phrase"解决，不是靠放弱单个
phrase 内部的精确度。

### 为什么 citations 来自检索结果，不是解析模型输出

`ChatMessage.citations` 存的是这一轮**检索命中**的页码/片段
（`[{"page": h.page, "snippet": h.snippet}, ...]`），不是让模型自己吐一段
JSON 说"我引用了第几页"。模型只管在 `response_model`（一个 `answer: str`
字段）里写自然语言回答，引用来源的真实性由我们自己的检索结果担保——少一层
"模型生成的引用格式不稳定/编造"的风险，也少一次 JSON 解析。

### 为什么用 `complete_structured` 而不是纯文本补全

`adapters/llm` 这一层只暴露结构化输出（JSON mode），没有纯文本补全函数——
和 `features/ai_enrichment.review_work` 同一个限制。`_ChatAnswer` 就一个
`answer: str` 字段，相当于"借用"结构化接口发一句纯文本，不是真的需要结构化
产出。

### 为什么多轮历史要截断、且过滤 `role="system"` 的消息

`_history_for_llm` 只取最近 `history_turns` 轮（一轮=一条 user+一条
assistant），避免 context 随对话轮数无限变长；`role="system"` 的诚实兜底
消息（"没有检索到相关段落"）是说给用户看的，不是对话的一部分，喂回模型
会让它误以为自己说过这句话。

## 刻意裁剪的范围

| 不做 | 归谁 |
|---|---|
| 存会话/消息 | `domain/chat_threads` |
| 检索、PDF 抽块、建索引 | `domain/pdf_chunks` + `caps/pdftext`（通过 app 层调 `features/pdf_index`） |
| 解析用哪个 AI 连接 | app 层（`routes_chat.py`），调 `features/ai_enrichment` 的公开函数 |
| 多篇文献对比问答 | 不在本期范围（旧档案的"多篇模式"，用户这次要的是单篇卡片入口） |
| 不管问题是什么，默认都把全文发给模型 | 试过又撤掉了——每轮都发全文会让"元信息+全文"这块本该可复用的大段内容每次都出现在对话历史里变化的位置（跟着新问题一起在最后一条消息里），拿不到 provider 的上下文缓存折扣，比按需（`need_full_text`）取贵得多；现在全文只在 AI 判断"确实要纵览全篇"时才整段发出去 |
| 流式回答 | 不做——全站没有 SSE/WebSocket 基础设施 |
| 聊天系统提示模板化 | 不做——固定行为，写死在 `_SYSTEM_PROMPT` 常量 |
