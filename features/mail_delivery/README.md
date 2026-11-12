# features/mail_delivery

发信配置（SMTP）的管理 + 发信。

`domain/connections` 上 `kind="smtp"` 的那些行就是这个模块的全部数据，
**本模块不开表**。"怎么管理某一种 kind"是业务知识，不是 `domain/connections`
该知道的——所以它和 `features/connection_setup`（`source_credential`）、
`features/ai_enrichment`（`ai_profile`）、`features/fulltext`（`download_proxy`）
是四份同构但独立的管理模块。

## ★ 2026-10-23：从「一个账号恰好一条」放宽成「多条、一条生效」

原来 `service.py` 里写着一条明确反对多条的理由：

> 一个账号只留一条——「同时配两个发信服务器」不是这个产品要解决的问题，
> 多一条只会让「用哪个发」变成又一个要问的问题。

用户要的是四张单值卡片**统一成一个形制**（「邮件发送也是一样，都按照一个
逻辑」），而那条顾虑**有答案，而且答案是现成的**：

```
active_mail_profile() = 启用着的里面挑 is_default，没设过默认就用第一条启用的
```

和 `features/fulltext.active_proxy`、`features/{metadata_lookup,discovery}`
挑数据源凭据的规则**一字不差**。所以「用哪个发」不是又一个要问的问题，
它有一个定好的答案，而卡片上那个 ★ 就是这个答案的显示。

那条理由被推翻了，但它当时是认真写下来的，所以 `service.py` 的 docstring 里
留着它和推翻它的依据——悄悄删掉会让下一个人以为从来没人想过这件事。

**这一张零数据迁移**：老代码建行时就是 `enabled=True`（`create_connection`
的默认）+ `is_default=True`，所以库里已有的每一条**本来就满足"生效的那条"
的条件**。四张卡片里只有这一张不用迁移（机构代理那条要从 `domain/settings`
搬家，见迁移 `8a3d61c0f2b7`）。

## 对外表面

- `MAIL_CONNECTION_KIND = "smtp"`、`SECURITY_MODES`（从 adapter 透出来）
- `MailNotConfigured`、`SmtpError`（从 adapter 透出来）
- `NO_MAIL_PROFILE_ERROR` / `NO_ACTIVE_MAIL_PROFILE_ERROR`
- `list_mail_profiles(db, account_id)` —— **含停用的**
- `active_mail_profile(db, account_id)`、`is_configured(db, account_id)`
- `mail_host_of(profile)`、`mail_config_of(profile)`
- `add_mail_profile(db, *, account_id, name="", host, port=None, username="",
  from_addr="", security="starttls", password=None)`
- `update_mail_profile(db, *, account_id, profile_id, ...)`
- `set_mail_profile_enabled(db, *, account_id, profile_id, enabled)`
- `set_active_mail_profile(db, *, account_id, profile_id)`
- `delete_mail_profile(db, *, account_id, profile_id) -> str`
- `check_mail_profile(db, *, account_id, profile_id, transport=None) -> ProbeResult`
- `parse_recipients(raw) -> list[str]`
- `send_mail(db, *, account_id, to_addrs, subject, body, transport=None)`

**`send_mail` 和 `is_configured` 的签名一个字都没变**（含义从「那一条」变成
「生效的那条」），所以两个调用方——`app/pages/library/routes_share.py` 和
`app/pages/library/context.py`——这一轮一行都不用改。

## 依赖方向

`domain/connections` + `caps/secrets`（派生解密密钥）+ `caps/probe`
（强制 adapter 的 `check()` 结果形状）+ `adapters/delivery/smtp`。

`_secret_key()` / `derive_key(..., purpose="connections")` 这个约定和
`features/{ai_enrichment,connection_setup}` 里的**完全一样**。features 之间
禁止互相 import（lint 规则 4），而这份知识没有第三个地方可放（`domain/
connections` 故意不认识 `purpose` 是哪个业务层商定的用途标签）。所以三处
各自维护一份，**改动时必须同步改三处**——这是运维提醒，不是设计缺陷。

## 密码：存得进去、取得出来、永远拿不回页面上

- 加密后落在 `connections.secret_ciphertext`，**永不回填到 HTML**。
- 所以设置页那个框永远是空的，于是 `update_mail_profile` 的 `password`
  有三种含义：`None` = **别动**、`""` = **明确清掉**（有些内网中继不要认证）、
  非空 = 换成这个。
  把空串当"清掉"会让用户每改一次端口就把密码弄丢，而且一点提示都没有
  （和 AI 连接那张卡片的 `api_key` 同一条规矩）。
- 「清掉密码」走的是 `domain/connections.clear_secret` 而不是
  `rotate_secret(secret_plain=None)`——后者的 `secret_plain` 不收 `None`
  （它一定要加密点什么），"换一个凭据"和"没有凭据"在那一层是两个函数。

## 「测一下」按行给，而机构代理那张不行

这是两张卡片**唯一**的结构性差别，值得记一下：

| | 凭据在哪 | 探针怎么发 | 能不能按行 |
|---|---|---|---|
| SMTP | 服务端（加密存库） | 服务端直接连 | **能** |
| 机构代理 | 用户自己浏览器的 cookie jar | 走扩展那条**账号级**的命令循环 | 不能——trace 的 `source_url` 是脱敏存的，没有载体能表达"刚才测的是哪一行" |

`check_mail_profile` 因此收一个 `profile_id`，结果落在那一行上
（`last_checked_at` / `last_check_ok` / `last_check_message`）。

**不发信是刻意的**：一次「测一下」往别人收件箱扔一封信是副作用。代价是它
测不出"信能不能到达对方收件箱"——那件事只有真发一次才知道。

## 刻意裁剪的范围

- **信的文案不在这儿。** features 之间禁止互相 import，所以本模块不认识
  "分享"这件事，只提供"把这段文字发给这些人"。主题和正文由
  `app/pages/library/routes_share.py` 决定——那本来就是用户可见的文案。
- **只发纯文本**，没有 HTML 版。够用（链接自己会被客户端识别）；真要做就是
  `adapters/delivery/smtp.build_message` 加一个 `add_alternative`。
- **没有「发一封测试信」**。见上面「测一下」那一节。
- **不校验地址长什么样**（`parse_recipients` 只负责拆）。那是 adapter 的事：
  它拒绝换行是为了挡邮件头注入，这种判定**一处就够**。
- **没有发信记录/配额**。发了几封、失败了几封都没落库；分享那条路把结果
  当场显示给用户，没有事后回查的入口。
- **不限条数**。一个账号攒几个发信邮箱是他自己的事，没有技术代价。
