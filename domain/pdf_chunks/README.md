# domain/pdf_chunks

一篇文献 PDF 正文切出来的块：存表 + SQLite FTS5 关键词检索。单表 `pdf_chunks`
+ FTS5 虚表 `pdf_chunks_fts`。「AI 聊文献」链条（E6）的第二节——第一节
`caps/pdftext` 把 PDF 字节抽成有序文本块，这一层把块存下来、能搜。

## 对外承诺

```python
from domain.pdf_chunks import ChunkInput, index_work, clear_index, search, list_chunks_for_work

index_work(db, work_id, [
    ChunkInput(page=1, char_start=0, char_end=120, hash=chunk.hash, text=chunk.text, section=chunk.section),
    ...
])  # 重索引幂等：内部先清空这篇旧的块，再插入这次传入的；section 不传就是 None（旧调用点不炸）

hits = search(db, "gene expression", limit=10)              # 全库搜
hits = search(db, '"machine learning"', work_id=work_id)     # 短语 + 限定在一篇里
hits = search(db, "apoptosis", work_id=work_id, section="methods")  # 再加只看这一个章节
# hits: list[RetrievalHit{work_id, page, section, snippet, score}]，score 越大越相关

clear_index(db, work_id)       # 这篇不再索引（比如 PDF 被删了）；返回删了几条
list_chunks_for_work(db, work_id)  # 调试/测试用，不是检索路径
```

异常：无（`work_id` 查不到块、`search` 查不到命中都返回空列表，不是错误）。

## 设计要点

### 为什么用触发器同步 FTS5 虚表，不用应用层双写

`domain.attachments` 不认识 `caps.blobstore`（字节删除权交给调用方）同一个
分工原则不适用这里——FTS5 索引必须和主表**随时**一致，任何一次写入漏了同步
都会让"搜不到"和"确实没有"变得分不清。触发器（`AFTER INSERT/UPDATE/DELETE`）
挂在数据库层，对任何写路径都生效，包括以后可能出现的绕过 `service.py` 的
批量 SQL；应用层双写只能保证"经过这几个函数的写入"同步，少一个前提就会
和检索结果脱节。

### 为什么虚表是 external content（不是普通 content 表）

`CREATE VIRTUAL TABLE pdf_chunks_fts USING fts5(text, content='pdf_chunks',
content_rowid='id')`——虚表只存 `text` 列的分词索引，不重复存一份正文字节，
`content_rowid` 指回主表的 `id`。代价是查询要 `JOIN pdf_chunks` 才能拿到
`work_id`/`page`，换来的是一份长文本不用存两遍。

### 为什么 `create_all()` 和 `alembic upgrade head` 建出同一个 schema

FTS5 虚表/触发器不是 SQLAlchemy 的 `Table`/`Column` 能描述的东西，默认只有
迁移知道怎么建。本模块把这几条 SQL 文本定义在 `models.py`
（`FTS5_CREATE_STATEMENTS`/`FTS5_DROP_STATEMENTS`），挂在 `PdfChunk.__table__`
的 `after_create`/`before_drop` DDL 事件上，让 `Base.metadata.create_all()`
（测试、`app_env=dev` 新库）也会建/删这些对象；迁移原样 `import` 这两个常量
去 `op.execute`，不抄第二份。两边不一致的话 `scripts/check_schema_matches_
migrations.py` 会报——这是这个仓库自己的规矩，不是本模块发明的。

### 为什么 `index_work` 内部自己先 clear 再插入，不要求调用方记得顺序

重新索引（比如用户换了一个新版本的 PDF）必须是幂等的：调用一次就只留这一次
传入的块，不会和上一版的块混在一起。把"先清后建"做进 `index_work` 本身，
调用方（`features/pdf_index`）不用记得按正确顺序调两个函数——少一个能被
用错的台阶。

### 为什么 `search` 的 `score` 是 `-bm25()` 而不是原始值

SQLite 的 `bm25()` 越小越相关（可能是负数）。返回时取负号，让"分数越高越
相关"符合调用方的直觉；排序仍然在 SQL 里用原始 `bm25()` 升序做，不是先排
再在 Python 里翻转。

### 为什么 `section` 过滤是精确相等，不把 `NULL` 也算命中

`caps/pdftext` 的标题识别是启发式的，`section=None` 的真实含义是"没把握
属于哪个章节"，不是"确实不属于任何章节"（见 `caps/pdftext` README 的「章节
标签」一节）。调用方传 `section="methods"` 时明确表达了"我只要方法部分"，
把一堆"不知道属于哪"的内容也塞进来会让这个过滤变得不可靠——过滤的意义就是
排除掉不确定的东西。真要「不管识别出章节没有都搜」，不传这个参数就是原来
的全量行为，不需要用 `NULL` 兼容两种语义。

### 为什么 `search` 接受可选的 `work_id` 过滤，而不是另开一个函数

唯一已知的消费者场景是"只聊这一篇"（`features/pdf_index.search_work`）：
每次聊天都在一篇文献的范围内检索，不是搜整个库。给 `search` 加一个可选
关键字参数、在 SQL 里按需拼一段 `AND work_id = :work_id`，比维护两份几乎
一样的检索函数更省。全库检索（不传 `work_id`）目前没有消费者，但 SQL 层面
免费带了，没有为它多写代码。

## 依赖方向

`infra/db`（`Base`、`new_memory_session`）。**不依赖任何 domain/caps/features**——
不 import `caps.pdftext`（块的形状由调用方转成 `ChunkInput`，见 `service.py`
顶部说明），也不 import `domain.works`（不校验 `work_id` 对应的文献是否存在，
那是调用方职责）。

## 刻意裁剪的范围

| 不做 | 归谁 |
|---|---|
| 从 PDF 字节抽块（页码/坐标/hash） | `caps/pdftext` |
| 取某篇的主 PDF 字节、编排"抽块→存索引" | `features/pdf_index`（③，待建） |
| 批量索引 job、worker 注册 | `features/pdf_index`（③.2，待建） |
| `ai_chat` 两阶段问答协议、带引用回答、聊天 UI | 下一期 ⑥，不在本模块 |
| embedding / 向量检索 | 不做——FTS5 关键词检索够用（PLAN「明确不做」） |
| OCR / 扫描件文字 | 不做——`caps/pdftext` 判定没有文本层时传空块，`index_work([])` 等价于清空 |
| 校验 `work_id` 对应的文献确实存在 | 调用方职责（本模块不 import `domain.works`） |
