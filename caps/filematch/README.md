# caps/filematch

把书目记录里写的附件路径，对到一批现有文件上（导入 Zotero 文献库用）。纯函数，只看路径。

| 结果 | 意思 | 调用方怎么办 |
|---|---|---|
| `exact` | 相对路径整条一致（导出时勾了 Export Files） | 自动挂 |
| `suffix` | 尾部至少两段一致且唯一（`…/storage/ABCD1234/x.pdf`） | 自动挂 |
| `name` | 只有文件名一致且唯一 | 列给用户确认 |
| `ambiguous` | 多个一样好 | 不挂，进报告 |
| `missing` | 没有 | 不挂，进报告 |

`zotero_key` 单独给出 8 位编号：Zotero 的 WebDAV 目录按编号存 zip，那条路不比较文件名。
