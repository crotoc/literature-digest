# features/uploading

接收上传的字节：校验（`caps/fileprobe`）+ 内容寻址存储（`caps/blobstore`）+
挂到一篇文献名下（`domain/attachments`），外加重名策略（ask/overwrite/rename）
的编排和"整目录批量上传"的瞬时批量 job 追踪（`domain/jobs`）。本模块不开表。

## 对外承诺

```python
from features.uploading import (
    ON_CONFLICT_POLICIES, DEFAULT_ON_CONFLICT, DEFAULT_MAX_BYTES,
    UploadInput, UploadOutcome, BatchUploadResult,
    UploadRejected, FilenameConflict,
    upload_file, upload_batch, download_attachment, remove_attachment,
    resolve_naming_template, add_naming_template, edit_naming_template,
    preview_naming, validate_naming_pattern,
)

attachment = upload_file(
    db, library_id=lib.id, work_id=work.id, filename="paper.pdf",
    content=file_bytes_or_stream, blob_store=blob_store, on_conflict="rename",
)

result = upload_batch(
    db, account_id=account.id, library_id=lib.id, work_id=work.id,
    files=[UploadInput(filename="a.pdf", content=..., rel_path="subdir/a.pdf")],
    blob_store=blob_store,
)
```

异常：`UploadRejected`（422，统一包装 `fileprobe` 的三种拒绝原因）、
`FilenameConflict`（409，仅 `on_conflict="ask"` 时抛）。跨库误用
（`work.library_id != library_id`）抛裸 `ValueError`，和
`domain.tags`/`domain.folders`/`library_browse`/`metadata_lookup` 同一个
约定。

## 为什么依赖 `domain/works`，尽管计划表里只写了 `domain/{attachments,jobs}`

`domain/attachments/README.md` 的刻意裁剪范围里写着"验证 `work_id` 对应的
文献确实存在——调用方职责（本模块不 import `domain.works`）"，本模块就是
那个调用方，所以补上这一步校验。这是防御性的边界校验，不是访问控制——
访问控制仍然是调用方 `app/pages` 在路由层做的事，和 `features/exporting`/
`features/metadata_lookup` 同一个套路。重命名模板还需要用到文献的
标题/年份/第一作者，这进一步要求本模块认识 `WorkDTO`。

## ~~`_naming_values` 和 `features/exporting` 里同名函数重复~~（2026-10-23 解决了）

原来这里写的是"两个 feature 禁止互相 import（规则 4），所以这段逻辑各留一份、
不值得为它单独开一个 caps/domain 模块"。**那个判断在扩词表的时候不成立了**：
两份拷贝是**逐字相同**的，而词表从 3 个占位扩到 12 个之后，漂移的代价
（上传能用的占位和导出能用的不一样，而且没有任何报错）明显大于一个 cap 函数。

现在词表在 **`caps/bibformats.naming_values` / `NAMING_KEY_HINTS`**——那里本来
就住着 `Record`、`first_author_sort_key`、`authors_search_text`，"一条书目记录
能拿出哪些字段"正是它的职责。折叠缺值留下的分隔符在
**`caps/template.tidy_separators`**（渲染器自己产出的形状，由它自己收）。
两个 feature 各自只剩"把 `WorkDTO` 摊成 `Record`"这一步。

## 两个真实想清楚才落地的编排细节

### 1. `on_conflict="overwrite"` 时必须先建新行再删旧行

内容寻址下有一个容易踩的顺序坑：如果新旧文件内容恰好完全相同（同一个
digest），先删旧附件行再建新附件行的话，`count_references` 在两行之间的
瞬间会看到这个 digest 的引用数为零（旧行已删、新行还没建），被误判为孤儿
而删掉共享的 blob——但新行马上就要引用它。所以 `upload_file` 的顺序固定是
`blob_store.put()` → `create_attachment()`（新行落地）→ 只有这之后才
`delete_attachment()`（旧行）→ 只有返回值显示"确实变孤儿了"才
`blob_store.delete()`。`test_upload_file_on_conflict_overwrite_keeps_blob_if_identical_content`
专门测的就是这条顺序。

### 2. `caps/fileprobe` 和 `caps/blobstore` 对同一个 stream 的要求不一样，衔接处要手动桥

`check_upload` 要求可寻址（seekable）的流，且用后不保证把位置重置回 0；
`blob_store.put` 不要求可寻址，但要从真正的开头完整读一遍内容。两个 cap
各自的文档都如实写了这条差异，但谁都没有替对方兜底——因为兜底需要同时
知道"用的是同一个 stream 对象"这个事实，这是只有组合它们的 feature 层才
知道的信息。所以 `upload_file` 在 `check_upload` 和 `blob_store.put` 之间
插了一次 `_reset(content)`（仅当 `content` 有 `.seek` 时才重置，纯 `bytes`
不需要）。

## "整目录批量上传"是瞬时批量，不是长流程批量

按计划里"两处已定"的子 job 粒度规则：

- **长流程批量**（全文下载/AI 评估/导入）每项都有自己的多步状态机、
  自己的失败原因、可能停下来等人——每项值得单独留一行。
- **瞬时批量**（打标签/去标签/加移文件夹/删除/导出）父 job 一行 +
  `counts_json`，只有失败项才建子行，成功不留痕。

批量上传离哪一类更近？`upload_batch` 对每个文件只做"校验 → 存 → 建附件
行"三步，没有多阶段状态机，也不会停下来等人介入。和"导入"不一样——导入
对每一项有 created/merged/flagged_duplicate/failed 四种业务含义不同的
结果，值得分别留痕；批量上传的成功结果只有一种："这个文件成了一条附件"，
没有值得单独记录的业务分支，只有失败原因（哪个文件为什么被拒）值得单独
看。所以归为**瞬时批量**：`upload_batch` 建一个父 job（`counts_json`
记 total/created/failed），只有失败的文件才建子 job 记原因。

## 命名模板：多条、一条生效（2026-10-23 从单值设置搬过来的）

原来这是 `domain/settings` 里的**一个值**（`(module="uploading",
key="attachment_filename_template")`）。用户 2026-10-22 要求四张单值卡片都改成
"添加多条，然后启用一条"，所以搬到了 `domain/naming` 的一张小表上
（迁移 `6a1f0b7c4e52`，**必须回填**——不搬的话用户配好的模板静悄悄不生效了）。

本模块在那张表外面只加两件事，都是**业务知识**（所以不在 domain 里）：

1. **校验 pattern**（`validate_naming_pattern`）：合法占位有哪些取决于上传时
   能填出什么——`caps.template.validate_bracket_template(allowed_keys=NAMING_KEYS)`，
   词表来自 `caps/bibformats`。和 `domain/connections` 存 `config_json` 自由
   dict、而 `features/fulltext` 去查"有没有 `$@`"是同一个分工。
   **在保存那一刻就拒**，不是等几天后上传时才发现名字写错了。
2. **"加第一条就直接生效"**（`add_naming_template`）：产品决定，镜像
   `features/fulltext.add_proxy`。`domain/naming.create_naming_template` 的
   `is_active` 要调用方显式传。

`resolve_naming_template(db, *, account_id)` 的**签名一个字都没变**（`None` =
保留原始文件名），所以 `app/pages/library/routes_attachments.py` 那两个调用点
没动过——"命名模板存在哪"换了，"上传时按哪条 pattern 改名"这个问题没换。

`preview_naming` 拿一条**固定的假记录**渲染一遍给设置页看：用户填模板时手上
没有文献，而一条固定示例让几条模板的效果可以横着比。

## 依赖方向

依赖 `caps/{fileprobe,template}` + `domain/{attachments,jobs,settings,works}`
+ `infra/errors`。不依赖任何其它 `features/*`（符合规则 4）。不依赖
`caps/blobstore` 本身——`BlobStore` 实例由调用方（装配层）持有并注入，本
模块只调用它的方法，不构造它、不认识它的 `Backend` 实现。

## 刻意裁剪的范围

| 没做的事 | 原因 |
|---|---|
| `rel_path` 路径穿越防护 | `caps/fileprobe/README.md` 明确把这条归给本模块（"目录上传时才有 `rel_path` 这个概念"），但 v1 只是把 `rel_path` 原样存进 `domain.attachments`，不做展示层以外的文件系统操作，暂无实际穿越风险面；真要把 `rel_path` 落到物理目录结构时需要补这一步 |
| 断点续传/分片上传 | v1 没有这个真实需求，附件以完整字节一次性 `put` |
| 病毒扫描 | `caps/fileprobe/README.md` 同样明确裁掉，不在范围内 |
| 上传配额/限流 | 归 `domain/usage`（E5 及之后），本模块不感知账号配额 |
| `on_conflict="ask"` 的"等用户选"交互本身 | 本模块只负责在冲突时抛 `FilenameConflict`，由调用方（页面层）捕获后向用户提供选择，再带着用户的决定重新调用 |
