# 9. 网盘与备份

**网盘页**（`/drives`）连接外部存储，用于备份。

| 类型 | 连接方式 |
|---|---|
| OneDrive | 点一下跳转微软登录授权，或用设备码 |
| Google Drive | 点一下跳转 Google 登录授权，只访问本应用创建的文件 |
| WebDAV | 填地址、用户名、密码 |

> **跳转登录需要你先申请自己的应用凭据**：OneDrive 在 Microsoft Entra 注册应用，Google 在 Google Cloud 创建 OAuth 客户端，并把 client id（和 Google 的 client secret）写进部署的 `.env`（`ONEDRIVE_CLIENT_ID`、`GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`），`PUBLIC_BASE_URL` 要是 https 地址，回调地址是 `<站点>/drives/onedrive/callback`。WebDAV 不需要这些。

连接后在 **备份** 页勾选要备份到哪些网盘，设置备份内容、频率、保留份数，可加密，也能手动「立即备份」。
