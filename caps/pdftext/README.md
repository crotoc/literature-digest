# caps/pdftext

把 **PDF 字节**抽成**有序的文本块**，给下游做本地索引 / 关键词检索用。无表、无网络，单测不建库。

## 对外承诺

```python
from caps.pdftext import extract_chunks, Chunk, PdfText, DEFAULT_CHUNK_SIZE, DEFAULT_OVERLAP

result = extract_chunks(pdf_bytes)              # 也收文件路径 / 可 seek 的流
result.page_count                               # 页数；读不出结构时 None
result.has_text_layer                           # 有没有抽出任何正文（扫描件/空 = False）
result.chunks                                   # tuple[Chunk, ...]，已按 (页码, 页内偏移) 排序

chunk.text                                      # 块内文本，两端已 strip
chunk.page                                      # 1 起页码；块不跨页，所以页码精确
chunk.char_start, chunk.char_end                # 在**该页**抽出文本里的偏移
chunk.hash                                      # sha256(页|起|止|文本)，稳定且按位置唯一

extract_chunks(pdf, chunk_size=1000, overlap=200)   # 切块策略由调用方给
```

异常：`NotPdf`（基类 `PdfTextError`）。

### 三条硬保证

1. **内容坏了不崩，是答案不是异常**。扫描件（无文本层）、空口令加密、空 PDF、结构损坏——
   全部返回**空块列表 + `has_text_layer=False`**（结构读不出时 `page_count=None`），
   而不是抛异常。这正是 `caps/fileprobe` 的「是否有文本层」那个布尔信号，在这里落成块。
   **只有**把非 PDF 字节硬塞进来（调用方忘了先 `sniff` 的 bug）才抛 `NotPdf`。
2. **坐标永远自洽**。块落在单独一页内，`page_text[char_start:char_end] == chunk.text` 恒成立
   （`page_text` 指 pypdf 从该页抽出的文本）。所以页码诚实、片段可回溯定位。
   单测里也用 pypdf 抽一遍当真值盯着这条，不靠猜 pypdf 的输出。
3. **hash 可复现**。对 `页|起|止|文本` 做 sha256，不含时间戳 / 随机：同一 PDF 抽两次块完全一致，
   且正文里重复出现的同一段文字因位置不同而 hash 不撞（下游拿 hash 当键不会误合并）。

### 几个刻意的取舍

- **按页 + 字符窗口切**。每块不跨页；`overlap` 让相邻块重叠，避免正好切断短语两边都搜不到。
- 文本块两端 **strip**，但 `char_start/char_end` 已收到去空白后的实际位置，保证上面第 2 条不破。
- 切块策略（`chunk_size` / `overlap`）**当参数传**，带默认值，cap 里不内置业务规则——
  和 `check_upload(max_bytes=..., allowed=...)`、`jobs.transition(allowed=...)` 一个套路。
- 三种入口（bytes / 路径 / 可 seek 流）给出**完全相同**的块；不可 seek 的流直接报错，
  让调用方自己决定怎么缓冲，而不是在这里偷偷读进内存。传进来的流不会被本模块关闭。

## 依赖方向

标准库（`io` `os` `hashlib` `pathlib`）+ `pypdf`。**不依赖任何 infra / domain / adapters / features，也不 import 其它 cap**（和 `fileprobe` 各留一份 `_as_stream`，不互相咬）。

## 刻意裁剪的范围

| 不做 | 归谁 |
|---|---|
| 存块 / 建索引 / FTS5 检索 | `domain/pdf_chunks`（表和 SQL 的唯一住处在 domain） |
| 取某篇的主 PDF 字节、批量编排 | `features/pdf_index`（跨 cap/domain/attachments 的组合逻辑） |
| OCR / 扫描件文字识别 | 不做。无文本层的页返回空块 + 标记，不假装有内容 |
| section / 书签语义切分 | 不做。v1 按页 + 字符窗口切；真要语义切分时再议，不为它引新库 |
| embedding / 向量 | 不做。检索用 FTS5 关键词（见上一层决策） |
| 算 sha256 内容寻址 | `caps/blobstore`（寻址是它的本职）。这里的 hash 只标识「块」，不是文件寻址 |
| 识别这是不是 PDF | `caps/fileprobe.sniff`（先 sniff 再来抽）。本模块只做最轻的头部 `%PDF-` 兜底 |
