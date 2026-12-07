# caps/remotestore

按**路径**存取字节的协议（`RemoteStore`）：迁移包、定时备份、将来的文献文件都经它放到别处。
协议、异常、路径校验在 `contract.py`；实现在 `adapters/remote/`（本地目录、WebDAV）；
测试替身 `testing.MemoryRemoteStore`。和 `caps/blobstore`（内容寻址、只在本机落盘）不是一回事。

方法：`check / put / get / stat / list / delete`。约定见 `contract.py` 文件头。
新增后端（OneDrive、S3…）= 在 `adapters/remote/` 加一个实现协议的类，并让 `adapters/remote/tests`
的契约测试 fixture 多一个参数。
