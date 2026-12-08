# adapters/remote

`caps.remotestore.RemoteStore` 的实现。

| 后端 | 用途 |
|---|---|
| `LocalDirStore` | 本地/挂载目录（NAS、外接盘、rclone/clouddrive 挂载点） |
| `WebDavStore` | WebDAV：坚果云、Nextcloud、群晖、alist/openlist、clouddrive2。115/百度网盘经 openlist 或 clouddrive2 暴露成 WebDAV 接入，本项目不维护非官方网盘接口 |

计划中：OneDrive（Microsoft Graph，OAuth，大文件分段上传）。

测试：`tests/test_remote_adapters.py` 让内存/本地/WebDAV 三种实现过同一套契约；WebDAV 对着
`tests/fake_webdav.py`（内存里的最小服务器）。真实服务器：SFTPGo（适配器，2026-12-07）、`rclone serve webdav`（网盘备份全流程，2026-12-08）。

接到哪里：账号的「网盘备份」（`app/shell/storage_targets.py`，页面「备份与迁移」）。网页只开放 WebDAV，
`LocalDirStore` 能写服务器任意目录，不给账号配。
