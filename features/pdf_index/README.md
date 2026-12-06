# features/pdf_index

把一篇已下载 PDF 的正文变成可检索的本地索引——「AI 聊文献」链条（E6 第一期）
的编排层。**不含聊天 UI / 两阶段问答协议**（下一期 ⑥）。

## 对外表面

- `INDEXABLE_CONTENT_TYPES`：当前只有 `application/pdf`
- `IndexResult{work_id, indexed, chunk_count}`
- `find_main_pdf_for_index(db, work_id) -> AttachmentDTO | None`
- `index_attachment(db, work_id, *, blob_store) -> IndexResult`
- `search_work(db, work_id, query, *, limit=20) -> list[RetrievalHit]`

## 依赖方向

`caps/pdftext`（抽块）+ `domain/attachments`（找主 PDF）+ `domain/pdf_chunks`
（存+搜）。**不 import `caps/blobstore`**——`blob_store` 鸭子类型由调用方
注入，和 `features/pdf_reading` 同一个约定。**不 import 任何其它 feature**
（lint 规则 4 没有例外），包括 `features/pdf_reading`——两边都有一份"找主
附件"的逻辑，是刻意的重复，理由见下一节。

## 为什么不复用 `pdf_reading.get_main_attachment_for_view`

两个函数几乎一样（都是"挑 `role == 'main'` 的附件"），但回答的问题不同：
`pdf_reading` 回答"内嵌阅读器该打开哪个"（任何 `content_type` 都行，连非
PDF 的 main 附件也会被挑中，由 `open_for_view` 另外拒绝）；本模块的
`find_main_pdf_for_index` 回答"这篇有没有能抽正文的 PDF"，`content_type`
过滤是函数本身的一部分，不是另一层校验。features 之间禁止互相 import
（lint 规则 4 没有例外——`scripts/lint.sh` 规则 4 注释里记着 2026-10-27
开过一次例外、当天就撤了），所以各自维护这几行，不共享。

## 为什么"索引哪份 PDF"要锚定 `role == "main"`，不是"随便一个 PDF 附件"

一篇文献可能挂着好几个 PDF（正式版 + 预印本 + 补充材料），「聊文献」聊的
应该是用户在内嵌阅读器里默认看到的那一份，不能在索引阶段自己另挑一个——
否则搜索命中的页码/片段和用户实际在看的文件对不上。`role="main"` 已经是
这篇文献"默认该打开哪个"的唯一住处（`domain/attachments`），这里原样借用，
不新发明一套"该索引哪个"的规则。

## `index_attachment`：没有主 PDF 不是异常，但要连带清掉旧索引

一篇文献完全可以还没有上传 PDF，或者主附件被换成了别的类型——这些都是
正常状态，`index_attachment` 返回 `IndexResult(indexed=False, chunk_count=0)`，
不抛异常。但它**不是什么都不做**：会先调 `domain.pdf_chunks.clear_index`
清空这篇旧的索引。理由：`domain.pdf_chunks.index_work` 的幂等保证只覆盖
"重复调用不留旧块"，没覆盖"主 PDF 本身消失了"这个场景——如果不清，用户
删掉旧版 PDF 换了新文件类型之后，搜索还会命中早就不存在的旧内容，这比
"暂时搜不到"更糟（后者诚实，前者是在骗用户）。

`caps.pdftext.extract_chunks` 可能抛的 `NotPdf`（`content_type` 元数据
记错、字节其实不是 PDF）**本函数不捕获**，会直接往外抛。批量场景下
"一篇炸不连累后面"的隔离是调用方（③.2 批量 job，待建）的职责，`index_attachment`
只处理单篇，捕获了反而会在单篇调用场景里把真实故障悄悄吞掉。

## `search_work`：按 work 限定范围，不是全库搜

「聊文献」的语境天然是"聊这一篇"，`search_work` 直接把 `work_id` 传给
`domain.pdf_chunks.search` 的过滤参数，不在 Python 层面再过滤一遍结果——
过滤下推到 SQL 既更快，也不用在这一层维护第二份"这条结果是不是这篇的"
判断逻辑。全库检索（不按 work 限定）目前没有消费者，`domain.pdf_chunks.search`
本身支持（`work_id` 是可选参数），但本模块没有为它单开一个函数。

## 刻意裁剪的范围

| 不做 | 归谁 |
|---|---|
| 从 PDF 字节抽块 | `caps/pdftext` |
| 存块、FTS5 检索 | `domain/pdf_chunks` |
| 批量索引 job、worker 注册、失败隔离 | 本模块的下一步（③.2，待建） |
| 索引触发入口（API/批量按钮） | ④.1，待建，复用 `POST /api/v1/exe` 或 worker 批量入口 |
| `ai_chat` 两阶段问答协议 + 聊天 UI | 下一期 ⑥ |
| 权限校验（`work_id` 是否属于当前用户可见的库） | `app/pages` 路由层职责 |
