# Paperpile 浏览器扩展功能图谱（逆向，build 1.5.1201）

2026-11-09，8 个并行 agent 对拆包后的 Paperpile 扩展（MV3，extension id
`bomfdkbfpdhijjbeoicnfhjbdhncfhig`，版本 `1.5.1201`）做的一轮系统性逆向。
目的：建一份能直接 grep 回源码的"功能目录"，以后我们做自己的扩展撞到不确定的地方，
先来这里查，而不是重新拆包一遍。

**这不是我们自己项目的架构文档**（那是 `docs/ARCHITECTURE.md` / Obsidian
`v2-module-architecture.md`）——这份是**对手/参考实现**的笔记，纯描述性，没有"我们该怎么做"
的结论,只在明显能直接复用/已经验证过的地方标出来。

## 0. 源码怎么来的、放在哪

拆包后的扩展目录来自一个跑着 Chrome 的容器 `paperpile-check`
(`selenium/standalone-chrome`)，之前的会话里手动登录过真实 Paperpile 账号触发过它安装/更新。

```bash
docker cp paperpile-check:/tmp/chrome-manual/Default/Extensions/bomfdkbfpdhijjbeoicnfhjbdhncfhig/1.5.1201_0 .
```

bundle 是 webpack 产物、变量名混淆，但**字符串字面量、chrome.\* API 名字不混淆**，这是整份笔记能成立的前提。用 `npx prettier@3 --parser babel` 把每个 `dist-new/*.js` 重新排版（只加换行/缩进，不改语义），这样才能 `grep -n` 定位再 `Read` 上下文,直接读原文件（单行几 MB）不可行。

本机留了一份不进 git 的缓存（`.gitignore` 已加 `.cache/`）：

```
.cache/paperpile-ext-1.5.1201/1.5.1201_0/           ← 原始拆包（manifest.json、_locales、images…）
.cache/paperpile-ext-1.5.1201/1.5.1201_0/dist-new/        ← 原始 webpack bundle（单行，几百KB~9MB）
.cache/paperpile-ext-1.5.1201/1.5.1201_0/dist-new/pretty/ ← prettier 排版后的同名文件，下面所有行号指这里
```

下文行号/模块号都是**当时**版本的坐标，Paperpile 升级后会漂移；真正稳定可靠的是**字符串字面量**本身，撞不上行号时优先 `grep` 字符串。

## 1. 整体架构

### 1.1 manifest.json 要点

- MV3，`background.service_worker: dist-new/bg-wrapper.js`——这个文件只有 326 字节，用
  `importScripts("bg.js")` 把一份体量巨大（9MB/44万行排版后）、写法仍是 MV2 常驻页面风格的
  `bg.js` 整个塞进 service worker 里跑，靠 `window=self`、`document.getElementsByTagName=()=&gt;{}`
  这类 shim 让旧代码不报错——**是代码搬运，不是"背景页本身没升级成 MV3"**。
- `content_scripts` 里**只声明了一个**：`cs-webapp.js`，`matches: *://app.paperpile.com/*`，
  `all_frames:true`，`run_at:document_start`。所有其它 `cs-*.js`/`pp-write.js` 都不在
  manifest 里——全部由 `bg.js` 在运行时用 `chrome.scripting.executeScript` 动态注入（见 1.3）。
- `permissions`: `storage, unlimitedStorage, contextMenus, tabs, scripting,
  declarativeNetRequestWithHostAccess, offscreen, cookies, alarms`；
  `host_permissions: http://*/, https://*/`（装时就要这么宽，不是逐步升级）；
  `optional_host_permissions: file://*/`（按需申请，见 2.3 的 page-permissions.js）。
- 没有 `default_popup`——点图标这件事完全是运行时决定的，见 1.3 / 第 4 节。

### 1.2 每个 context 共用同一套 RPC 总线（"Remote"/"Messenger"）

所有 context（service worker、offscreen document、每个独立页面、每个注入的内容脚本）都实例化
**同一个 bundled 类**（webpack module id `1562`，在 `offscreen.js`、`page-proxy.js`、
`cs-webapp.js` 里反复出现，说明没做 entry 间代码分割，每个 bundle 都重复打包了一份）：

```js
new Remote({ origin: "<name>", actions: {...}, logger, setupCompleted })
```

`origin` 取值见过的有 `"bg"`、`"cs"`、`"webapp"`、`"popup"`、`"sw"`、`"offscreen"`。
对外暴露 `.bg.execute(action, retries, args, opts)` / `.offscreen.execute(...)` /
`.webapp.execute(...)` 这类按目标分组的调用口，内部统一走
`chrome.runtime.sendMessage`/`onMessage`，带重试 + `backLog`（目标还没挂上监听器时先排队，
等 `resolveBacklog()` 再补发——专门应付 MV3 service worker 被唤醒的时序）。

消息封装（在 `cs-webapp.js` 里抓到的真实构造）：

```js
{
  type: "remote-message",
  origin: "bg", target: "cs",
  action: "webapp.terminateCS",
  tabId: null,
  data: { contentScriptId, timeStamp, extensionId },
  id: "<uuid>", idType: "request",
  transferables: {}
}
```

路由按 `(origin, target)` 配对过滤（例如 `origin==="webapp" && otherOrigin==="popup"` 直接丢弃；
`target===this.origin` 才接受）。页面内部走 `window.postMessage(..., "*")`，跨 context 走
`chrome.runtime.sendMessage`。**action 是分层命名字符串**（`"utils.debugInfo"`、
`"webapp.terminateCS"`、`"webimport.pubAdded"`、`"queue.cancelJob"`、`"remote.get-tabid"`…），
按 `addActions({name: handler})` 注册，不是一个大 switch——这是个 action-registry 模式，
和我们现在"一个 `Command.op` + `hint` 字段"的扁平协议是两种不同的设计，供参考，不是说我们要改。

### 1.3 动态注入表：一张表决定"这个 tab 该跑哪个脚本"

`bg.js` 里有一张核心映射（module 附近 `bg.js:149558`，函数
`decideWhatToInjectAndInitInjections`/`injectContentScripts`/`reinject`）：

| key | 文件 | 备注 |
|---|---|---|
| `popup` | `cs-popup.js` | 点图标时注入进页面的真正弹窗 UI（见第 4 节） |
| `clear` | `cs-clear.js` | 重新注入前的"清场"脚本（见 6.3） |
| `webimport` | `cs-webimport.js` | 第三方站点"加到 Paperpile"按钮（见第 6 节） |
| `cite` | **`pp-write.js`** | **生产版**"边写边引用"侧栏（Google Docs），见第 5 节 |
| `citeNew` | `cs-cite-new.js` | `cite` 的 **beta 替身**，`isCitationDialogBetaFlag()` 为真时顶替 `cite` |
| `citeNotification` | `cs-cite-notification.js` | 轻量通知气泡（见第 5 节） |
| `citeOptInDialog` | `cs-cite-optinmodal.js` | Docs V2 beta 的 opt-in/opt-out 弹窗 |
| `webapp` | `cs-webapp.js` | 与 manifest 里静态声明的那份是同一个文件 |

⚠️ **容易搞错的一点**：“引用采集”功能的生产代码是 `pp-write.js`，不是
`cs-cite.js`！`cs-cite.js`（4 个 cite 相关文件里最小的一个，25万字节）**完全不在这张表里**，
内容几乎全是 vendor 样板代码（React 内部实现、i18next、ResizeObserver polyfill），
零 Paperpile 自有字符串/逻辑——**是失效的构建产物，不是遗留兜底路径，可以不管它**。

注入机制：`chrome.scripting.executeScript` 先注入一个内联 `func` 把
`self.PP_CS_INITIAL_DATA`（这次注入的 "reason" + 用户/会话 payload）塞进页面，再注入真正的
bundle；`chrome.scripting` 不可用时（旧 Firefox？）回退到 MV2 的
`chrome.tabs.executeScript`。`pp-write.js` 额外会被 `chrome.scripting.insertCSS` 注入
`pp-write.css`——按文件名正则 `/pp-write/.test(path)` 触发，不是表里单独的一项。
注入失败会分类成 `CHROME_POLICY_ERROR`/`CHROME_DIFFERENT_EXTENSION`/`CHROME_NO_TAB_WITH_ID`/
`FIREFOX_*`/`SAFARI_*`——这份代码库是 Chrome/Firefox/Safari 共用一套的，到处能看到按浏览器分支
的错误码表。

`chrome.runtime.onInstalled`：全新安装打开登录页（Safari 走专门的 `/safari-setup/`）；
每次装/更新都会重扫所有未被丢弃的 tab，该拦的拦（`blocked URL → setPopup("no-access")`），
该插 `citeNotification` 的插。还有一个**原生** `self.addEventListener("install")`
（service worker 生命周期事件，不是 extension API 的那个）在 SW 更新后给已开着的 webapp tab
补注入。

## 2. bg.js 内部

### 2.1 PDF 取全文 / 代理登录 / 发布商规则表 / 验证码检测

#### 发布商规则表（`getByName`，module `83869`，约 bg.js:380068）

一张以出版商/期刊展示名为 key 的扁平对象（如 `"TheJEO"`、`"StarProtocol"`、
`"Columbia University Press"`），每条规则字段全是可选的正则字符串，经共享的 `getRegExp`
helper 匹配：

- `urls` — 匹配哪些 host/URL 这条规则生效
- `article_sigs` — "这是一篇文章/一本书的页面"的确认正则
- `pdf_body_sigs` — 正文里"这页含有/链接着 PDF"的信号（例如 `bepress_citation_pdf_url`）
- `pdf_restricted_sigs` / `pdf_url_restricted_sigs` — "付费墙"信号（如 Trans Tech 的
  `id="paper-price-info"`）
- `blocking_body_sigs` / `blocking_url_sigs` — 硬拦截信号，例如 `"Access denied"`、
  `<title>Client Challenge</title>`、`captcha-container`、`number_captcha_input`、
  `distil_r_captcha`
- `login_required_sigs` — "请登录"提示文本
- `proxify: false` — **把某个域名排除在机构代理改写之外**（例如 Medra、
  Fishpond.co.nz 这类 DOI 重定向器/书商，永远不该走代理）——**这是我们
  `extension/publisher_rules.js` 目前可能没有的字段，值得回头检查要不要补**
- `allowed_mime_types`
- `rules: [{ steps: [{ match: "<带捕获组的正则>" }] }]` 或
  `{ steps: [{ fn: "JqMeta" }] }` —— 给"太不规则，signature 那套搞不定"的站点用的另一套
  更命令式的逐步抓取器；命名的 step 函数（如 `"JqMeta"`）在别处查找解析，这次没查到定义。

字段结构和我们自己 `extension/publisher_rules.js`/`gen_publisher_rules.py` 几乎一一对应——
确认了之前那轮黑盒观察（CDP 里翻 Paperpile 真实行为）照抄的表结构是对的。**没确认到**
`citation_pdf_url` meta 标签是不是总是先试、规则表后备，这次 grep（8 处命中）附近看不出明确的
优先级顺序。

#### 取全文的爬取状态机（`fetchFull`/`fetchSimple`，约 bg.js:347900-348262）

某个爬虫类上的递归方法 `fetchFull(url, init, options, state)`：

1. `fetchSimple` 拿到原始响应；`readBodyStream` 解析正文同时顺手判断 `pdfFound`
   （PDF 签名嗅探是读正文这一步的副产品，不是单独一步——**和我们自己"一次请求两种读法"的设计
   完全一样**）。
2. 用 `isRateLimitedStatusCode` 检查限流；错误码集合里见到
   `RATE_LIMITED`/`NETWORK_ERROR`/`BLOCKED`/`PROXY_LOGGED_OUT`…
3. 找到 PDF → （若 `cacheResult`）缓存，返回 `ok`。
4. 没找到 → 验证码检测（见下）。检测到：
   - 原始请求是 `http://` 且没重试过 → 换成 `https://` 重试一次（`httpsRetriedUrls` 去重）
   - 否则，若传了 `solveChallengeInTab` 选项、这个 URL 没试过、模式不是已经判定失败的
     `"INTERACTIVE"`、且 `challengeAttempts < 5` → 开一个可见 tab 让用户解（见下方"通用验证码
     解谜 tab"），解完 (`"solved"`) 调 `copyPartitionedCookiesForUrl(url)` 再递归重试
     `fetchFull`（`challengeAttempts+1`）
   - 否则失败：`FETCH_FAILED: "Blocked by <type> (<mode>)"`
5. 没检测到验证码 → 从正文里再抽候选跳转地址
   （`getRedirectUrlsFromContent(url, body, mode, logger)`——不仅处理 HTTP 3xx，也处理
   meta-refresh/JS 跳转/表单式跳转），去重/排队候选地址，检测跳转环
   （`url === previousUrl` 且不是新的 POST → `"Detected redirection cycle"`），POST
   式跳转会重建 `URLSearchParams` 请求体再递归，否则 GET 递归。
6. 默认 `maxRedirects = 10`（报错文案 `"Exceeded maxRedirects. Probably stuck in a
   redirect loop"`）——**我们自己 `MAX_HOPS=5` 比这个紧，但没证据说 5 不够用**，这条之前就
   存档过，这次等于又确认了一遍更准的数字（10，不是之前猜测的"旧版见过 21"那个量级，21
   是另一个不相关的 HTTP 客户端依赖）。
7. `isLoggedOut(url)` + `isUnsupportedUrl(body, originalUrl, landedUrl)` 区分
   `"Site not supported by proxy"` 还是 `"Logged out from proxy"`。

整条链路的返回值是 `{ok, err}` 风格的结果对象（`s.ok`、`c.err("CAPTCHA_BLOCKED")`、
`p("FETCH_FAILED", msg)`），不是抛异常。

#### 验证码/人机验证检测器（纯函数，module 约 bg.js:240479-240621）

签名 `(status, bodyText, headers) → {type, mode} | null`。见到的 `type`：
`FriendlyCaptcha`（CSS 类 `frc-captcha` 或域名 `api.friendlycaptcha.com`）、
`MicrosoftCaptcha`、`RecaptchaInterstitial`（正文里有调用 Google reCAPTCHA Enterprise
loader 的 `grecaptcha.enterprise.execute()`，正则抽出回调函数名）、DataDome 风格（正文含
`captcha-delivery.com`）、Amazon WAF（HTTP 405 + header `x-amzn-waf-action: captcha`）。
`mode` 至少有 `UNKNOWN`/`NON_INTERACTIVE`/`INTERACTIVE`。

**另有一张更小的表**（约 bg.js:299300）只映射"哪种验证码、靠哪个 cookie 出现就算过关"——
只有 4 条：`Cloudflare → cookie "cf_clearance"`、`FriendlyCaptcha`、`MicrosoftCaptcha`、
`RecaptchaInterstitial`（正则 `^recaptcha-(ca|fastly|cf|akam)-e$`）。**DataDome / Amazon
WAF 不在这张"能自动过关"的表里**——印证了我们之前的判断：Elsevier 那类 CRA/Cloudflare
验证码，Paperpile 自己也没搞定自动化，这是真实的覆盖缺口，不是我们漏做了什么
（对应 `refs/extension-event-driven-watch.md` 里"其它确认不需要改动"一节的那条结论，
这次是从源码层面拿到了更精确的证据：确切的 cookie 名单）。

#### 通用验证码"解谜 tab"（module `f`，约 bg.js:348172，解析逻辑约 bg.js:289130-289137）

开一个可见 tab 让用户解，解析成 `"solved" | "timedOut" | "closedByUser"` 三种之一。
非 `"solved"` 会把这个 URL 记进 `triedUrls`，`fetchFull` 下次不会再从头试。这次没在这个模块里
直接看到 `chrome.tabs.onUpdated`/`onRemoved`——**但第 2.3 节找到了另一个专门的、基于
`chrome.cookies.onChanged` 的通用"等验证码解完"实现**，很可能就是这个 `f` 实际用的机制，只是
module 别名混淆没能在预算内把两处对上号。

#### 机构登录 tab-watch——`authorize()`（module `1064`，约 bg.js:4539-4620，`page-proxy.js` 里也有同一份）

**这正是 `refs/extension-event-driven-watch.md` 里引用的那段代码**，webpack 没做 entry
间去重，`page-proxy.js`（独立页面）和 `bg.js`（service worker）各自打包了一份：

```js
t.authorize = async (url, testPattern, msg) => {
  const tab = await chrome.tabs.create({ url, active: true });
  return new Promise((resolve) => {
    o[tab.id] = {
      originalUrl: url, testPattern, msg,
      login: async (tabId, changeInfo) => {
        /* deproxify(changeInfo.url) 后用 testPattern（正则）匹配；
           命中就摘监听器，resolve({success:true, msg:"Successfully logged in!"})，
           自己不关 tab */
      },
      close: async (tabId) => {
        /* resolve({success:false, msg:"Tab closed during authentication!"}) */
      },
    };
    chrome.tabs.onUpdated.addListener(o[tab.id].login);
    chrome.tabs.onRemoved.addListener(o[tab.id].close);
  });
};
```

**对之前文档的一处订正**：这两个监听器是在 `authorize()` **被调用时**（每次开一个新 tab 才
注册一次）加的，**不是模块顶层**无条件注册——不是"监听器一直在、Chrome 回收 SW 也不怕"的写法，
状态 `o[tabId]` 活在一次调用的内存闭包里。这反而**证明了我们自己"状态存
`chrome.storage.session`、监听器放模块顶层"的选择更站得住**：Paperpile 这条路如果 SW 在用户
正在登录的几十秒里被回收，这个闭包会丢，监听器也跟着没了——他们可能也没完全解决这个问题，
不是"已验证稳妥、可以放心照抄"的实现，只是刚好逻辑思路一致（原生事件而非轮询）。

`testPattern` 是**正则**，不是子串；`deproxify(url)`（约 bg.js:40750/41008）把代理包裹剥掉
拿到 `{cleanUrl, proxy}`，用剥完的 host 去匹配 `testPattern`。

`page-proxy.js` 单独那份还多查到：`loginProxy(e)`/`testProxy(e)`（module `25370`，约
page-proxy.js:31027）里，"代理载体" host 不是泛指——硬编码成两个出版商平台之一：
`https://onlinelibrary.wiley.com/`（默认）或 `https://www.sciencedirect.com/`，由
`getOpenAthensScope(url)`（OpenAthens 机构范围判断）决定选哪个；传给 `authorize()` 的
`testPattern` 就是对应的正则（`/^https?:\/\/onlinelibrary.wiley.com/` 或 ScienceDirect
版本）——不是我们 `PROXY_PROBE_HOST_PATTERN="onlinelibrary"` 这种裸子串，但思路一致。
`testProxy()`（"测一下"按钮，不开 tab）其实是一次**真实的后台爬取**，不是裸 `fetch`：
构造同样的登录地址后丢进共享的爬虫类（`crawlOptions:{mode:"META"}`，`AbortController`
**20 秒**超时），记录 `visitedUrls`，最后落地地址 = 落地 URL；如果要 `saveBody`，再单独
`fetch` 一次（**10 秒**超时）抓正文。返回码：`PROXY_IS_WORKING`、`PROXY_BY_PORT`
（同域名换端口=配置错了）、`PROXY_NOT_REACHABLE`、`PROXY_NOT_LOGGED_IN`
（从错误信息 `"Logged out from proxy"` 推出）、`PROXY_WORKING_ONCAMPUS`
（落地地址等于没代理的原地址）、`"No proxy configured"`。还会打一条服务端埋点
`logToPlack("Proxy test", {url, responseUrl, status})`。`mode:"META"` 暗示爬虫类
还有别的 mode（很可能是真正取 PDF 用的 mode），这次没确认。

#### `fetchPdf` — 已知 PDF 地址后的最后一步（module 约 bg.js:294772）

```js
t.fetchPdf = async ({ pdfUrl, errorCallback }) => {
  const resp = await fetch(pdfUrl);
  const blob = await resp.blob();
  if (!blob.type.match(/pdf/) || blob.size > ATTACHMENT_FILESIZE_LIMIT)
    return errorCallback?.({ reason: oversized ? "size" : "" }), null;
  return { blob, contentDisposition: resp.headers.get("content-disposition") };
};
```

和上面"跟着链路找 PDF 地址"的状态机是分开的——这一步只管"地址已经知道了，把字节拿下来"。

#### 没查到 / 这轮没覆盖

`unpaywall`（0 命中）；Crossref/DOI 具体怎么用（9/43 命中，没细追）；`oauth`（36 命中，
基本都是 `oxauth/authorize.htm` 和 Google Docs 插件的授权，是第 5 节的范围，不是机构 SSO）；
`JqMeta` 命名 step 函数的定义。

### 2.2 本地数据模型 & 同步引擎

#### 本地数据库：Dexie（IndexedDB 封装）+ schema 迁移

Dexie.js（vendor）管本地库缓存。schema diff/迁移代码在 bg.js:212960-213120
（混淆后的函数名 `Sr`/`Tr`/`Cr`/`xr`）：算存量 schema 和目标 schema 之间的
`{del, add, change}`，调 `db.createObjectStore`/`createIndex`——典型 Dexie 式带版本号的
迁移。`schemaVersion` 字段另外在 bg.js:146125-146137（看起来是"prompts"功能，不相关）和
bg.js:284986/285025（库本身的版本号，没细追）出现。

#### 文献/引用字段 schema（真正的数据模型）

一张很大的、自解释的字段定义表，bg.js:114554-115968，由
`generalFields()` → `identifierFields()`(114554/115168) → `dateFields()`(115294) →
`libraryFields()`(115352) → `authorFields()`(115633) → `temporaryFields()`(115695) →
`citationFields()`(115754) 串起来，最后 `getFields()`(115968) 合并。每个字段条目有
`name`、`label`/`shortLabel`、`note`/`help`、`dataType`，以及按导出格式分的 key：
`bibtex`/`biblatex`/`bibtex_name`/`bibtex_support`、`csl`、`ris`、`zotero`、`mendeley`、
`endnote`、`openxml`。`libraryFields()`（115352-~115460）里值得记的字段：`imported`、
`_id`（GUID）、`original_id`、`owner`、`id_list`、`_keywords`、
`collection_timestamps`（collection-id → timestamp 的哈希）、`sha1`、`dup_sha1`、
`duplicates`、`ignore_duplicates`、`created`、`updated`、`trashed`、`starred`。
**这张表是字段定义的权威来源**，以后要查某个具体字段直接 `grep bg.js:114554` 往后找。

#### 查重

靠每条文献上的两个哈希字段：`sha1`（"主要内容的哈希"）和 `dup_sha1`
（"更简单……用来查重的"），加上 `duplicates`（命中的 ID 数组）和
`ignore_duplicates`（用户手动忽略的误报）。还有一个内存里的实时队列
`general.duplicateUpdatePubs`（bg.js:41810, 42076）和一个
`duplicateSyncError` 标志（bg.js:56599）——暗示查重索引的重算是个能失败/重试的异步后台步骤。

#### `keepInSync` — 周期性库同步（bg.js:29550-29572）

签名 `async (reason, skipProbability) => ...`。库没初始化就跳过；webapp 自己的 tab
已经开着就跳过（`isWebAppOpen()`，避免跟用户自己开的 `app.paperpile.com` 打架）；还有概率性跳过
（`Math.random() < skipProbability`）。按库的本地设置做防抖：`last_server_sync` 或
`lastSyncAttempt` 在 **1800 秒（30 分钟）**内就不重新同步。遍历 `Library.libraries`
（不止一个库——大概是个人库 + 共享/团队库）逐个调 `forLibrary(e).sync()`，成功就盖章
`lastSyncAttempt`。**这是轮询，不是推送**——`bg.js` 里所有 `WebSocket` 命中都是通用 vendor
polyfill 代码，没找到 Paperpile 自己的实时 socket 客户端（但见 2.3 "keep-awake"，那边确实有一个
websocket，只是用途是别的）。

#### 本地附件（PDF）存储 + S3 同步

- `h.backend.LocalAttachments`，存储 key `"PP.backend.LocalAttachments." + user_id`
  （bg.js:101901-101904）。
- `h.files.Files` 封装实际 blob 存储；文件夹常量 `"pp_attachments"`（bg.js:101912）；
  `writeBlobToFile`/`getFile`/`getBlobMd5`。
- 本地没有就从后端拉：`h.cloud.S3.download(id, "latest", ...)`（bg.js:101941-101960）。
- 远端地址（配置块约 bg.js:39726 附近）：
  `BACKEND_URL=https://api.paperpile.com`、`CONTENT_URL=https://paperpile.com`、
  `CDN_URL=https://cdn.paperpile.com`、`LIBRARY_SEARCH_URL=https://library.paperpile.com`、
  `LIBRARY_SEARCH_SYNC_URL=https://virginia.library.paperpile.com`（搜索索引同步走另一个
  host）、`MIXPANEL_PROXY=https://e.paperpile.com`、
  `BUGSNAG_API_KEY=1d56ddd9b2081d1ae1acb38c28c2ec60`。
- 具体 REST 路径：`GET /api/attachments/{id}/file?type=latest[&redirect=false]`，
  `GET/PUT /api/s3{path}{query}`（通用 S3 代理），`/api/users/me`，
  `/api/billing/licenses/external`，`/api/report/crawler`，`/api/profiles?{...}`。
- 后台任务队列（`queue.addJob`/`queue.cancelJob(s)`/`queue.run`，bg.js:87441-87487）调度
  S3 附件上传：`type==="s3-sync"` 的任务用 `throttleStrategy:"periodic"`，
  `throttleValue:60000ms`，`timesMaxRun:3`；优先级里 `SINGLE_PDF_DOWNLOAD` 是"快车道"。
  另有 `ensureS3SyncJobForAllFiles`（bg.js:87459-87483）每 24 小时才重扫一次所有本地文件的
  待同步状态（`localStorageGetValue("s3-sync","lastSync")`，门槛 `864e5` ms），其余时间跳过。

#### BibTeX 导出的自定义调整

每个库的用户设置里有 `bibtex_config`（JSON 字符串，bg.js:46158-46163），至少含
`bibtex_doubleDash`（bg.js:46192）——比如页码范围用不用 `--`，这类导出细节是跟着库单独存的，
和上面字段 schema 表是两件事。

### 2.3 chrome 插件管线：图标/弹窗状态机、菜单、alarms、offscreen、DNR

#### 右键菜单（`chrome.contextMenus`）

顶层只有一项 `PP_MAIN`（"Paperpile"），**权限/选中状态一变就整体 `removeAll()` 重建**
（唯一例外是 `PP_ATTACH_FILE` 用 `update()` 原地改）。子项：
- `PP_OPEN_WEBAPP` — 打开/聚焦 webapp tab
- `PP_OPEN_DIAGNOSE` — 打开 `diagnose.html`（已开着就聚焦，靠
  `chrome.tabs.query({url: chrome.runtime.getURL("diagnose.html")})`）
- `PP_ATTACH_FILE` — 把右键的链接/图片附到 webapp 里当前选中的那条文献
  （`getSelectedPubFromLocalSettings`）；标题动态显示"Attach to &lt;Author Year&gt;"或禁用态；
  入队 `{type:"add-attachment", ...}`
- `PP_IMPORT_PERSONAL` / `PP_IMPORT_MULTIPLE` + 最多 10 个共享库/文件夹各一条
  `pp_import_<libraryId>` — 右键"把链接加到库 X"；入队 `{type:"autocomplete", ...}`，
  经 `detectDuplicates` 去重
- `initMinimalContextMenu()` — 权限/用户数据还没加载好之前的 2 项精简兜底（仅
  webapp + diagnose）

两套右键上下文：`PP_ADD=["link"]`，`PP_ATTACH=["link","image"]`，`PP_OPEN=["all"]`。

#### 图标 & 弹窗状态机（`chrome.action`，模块约 bg.js:248384）

把 `chrome.action`/`chrome.browserAction` 包了一层 `setIcon`/`setDefaultIcon`/
`setPopup`/`setPopupAllTabs`。
- **popup 从来不是静态的**：manifest 没有 `default_popup`，运行时按 tab（或全局）从一张
  3 项表里设：`"no-access" → dist-new/html/popup-noaccess.html`，
  `"old-extension" → html/popup.html`（这次构建里文件根本不存在的死路径），
  `"unset" → ""`（清空，点击退回走 `browserActionClicked`）。
- **图标** 5 种状态 × 明暗两套：`ready`、`autocompleted`、`imported`、`default`、
  `signedout`（`autocompleted` 和 `ready` 共用同一张 PNG）。明暗主题靠 offscreen document 的
  `matchMedia` 判断，结果缓存 10 秒（`b.timestamp`/`b.theme`）省得每次都跨 context 问一遍。
- 每次 `setIcon`/`setPopup` 都把 `chrome.runtime.lastError` 过一遍 `checkBrowserError`，
  按浏览器分 Chrome/Firefox/Edge/Safari 各自的错误字符串表——比如"tab 已经不存在"这种
  只记 `info` 级，不当 `error`。

#### 点图标时到底发生什么——`browserActionClicked`（bg.js:248593）

1. 查权限，缺了就转去 webapp 的权限申请流程（而不是直接报错）。
2. 用 `cs.execute("popup.utils.checkPopupConnection", tabId)` 探一下这个 tab 里
   `cs-popup.js` 是不是已经注入/活着。
3. 库还没初始化（`forLibrary().getIsInitialized()` 为假）且弹窗已存在 →
   显示"未初始化"态（`popup.nonInitializedMode`）；否则带 `{popup:true}` +
   `reason:"nonInitialized"` 注入。
4. 否则 `togglePopup(tabId)`——页面里已有一个弹窗实例就切换可见性，不重新注入。
5. 是新开的 webapp tab → 什么都不做（`cs-webapp.js` 自己管）。
6. `isBlockedUrl(url)`（`chrome://`、`about:`、扩展商店、
   moz/edge/vivaldi/brave 内部页、`view-source:`、`data:`）→
   `setPopup("no-access", tabId)`——**这正是会弹出 `cs-noaccess.js` 那个原生小弹窗的唯一时机**。
7. `isFileUrl`（`file://*.pdf`）→ 走专门的文件权限注入路径（`handleFileInjection`）。
8. 其余情况落到通用的 `decideWhatToInjectAndInitInjections`——**把 `cs-popup.js` 当内容脚本注入进当前页面本身**（`chrome.scripting.executeScript`，见 1.3 的表），由
   `isSupportedPage`/`isCiteSupported`/`isWebimportSupported`/`isAIintegrationSupported`
   这类检查把关。

所以：**`cs-popup.js` 才是真正"点 P 图标"看到的东西**，按需注入到当前页面 DOM 里，不是浏览器原生
popup；`cs-noaccess.js` 只是"结构上碰不到页面"（浏览器内部页）时的原生小弹窗兜底，见第 4 节细节。

#### offscreen document

懒加载单例，**只**为 `chrome.offscreen.Reason.MATCH_MEDIA`（"access matchMedia"）创建——
两个 fork 独立确认，纯粹是明暗主题检测，没有别的用途。创建前先检查
`chrome.runtime.getContexts({contextTypes:["OFFSCREEN_DOCUMENT"]})`（或退化到
`clients.matchAll()`）；撞上 `"Only a single offscreen document may be created"` 会强制
关掉再重试。

#### alarms（`chrome.alarms`）—— 三个独立用途，没有"轮询一切"的通用闹钟

1. **保活**（bg.js:37023）——维护一条到后端的 websocket；`ensureAlarm`/`clearAlarm`
   在 socket 被挂起时（`onConnectionRejected`）建/清一个周期性闹钟当重连兜底。
   **这是 Paperpile 的实时同步通道，不是 HTTP 轮询循环**。
2. **`tab-mode-pdf-expire-<tabId>`**（bg.js:225822）——每次
   `sessionStorageSetValue("tab-mode", tabId, {mode:"pdf", ...})` 写入时建一个
   5 分钟的一次性闹钟；到点清掉这个 session key，经 CS-RPC 桥对那个 tab 调
   `webimport.terminateNewExtension`/`popup.utils.terminateNewExtension`。tab 提前离开
   pdf 模式或关闭会提前清掉这个闹钟。
3. `chrome.runtime.onInstalled` 时把以上两个监听器各注册一次。

#### 基于 cookie 的"验证码解谜等待器"（通用版，bg.js:289090）

和 2.1 节 `authorize()` 是**不同**的函数——开/跳转一个 tab，然后三个原生事件 promise 赛跑：
`chrome.cookies.onChanged`（出现匹配 `{domain, name}` 的 cookie 就 resolve `"solved"`）、
`chrome.tabs.onRemoved`（`"closedByUser"`）、`setTimeout`（`"timedOut"`）——这里的
`chrome.tabs.onUpdated` **只用来打一条调试日志，不参与判定完成**。这是"去登录"tab-watch
之外**另一个**"原生事件而非轮询"的真实实现，用 cookie 出现代替 URL 匹配——
对我们以后接"去解决"（验证码）那条事件驱动路径是个很好的第二参考实现。

#### `declarativeNetRequest` —— 给 `fetch()` 加 `Referer`

`fetch()` API 本身不让设置 `Referer`，Paperpile 的做法（bg.js:347922）：发请求前临时加一条
**session 级、精确到这个 URL 的 `urlFilter`** 的 DNR 规则来改写 `referer`/`sec-ch-ua`，
`finally` 块里 `removeRuleIds` 删掉；还有个 `clearLeftoverHeaderRules` 兜底清理。
**这是个可以直接抄的技巧**，如果我们自己的取件器以后需要伪造 Referer。

## 3. 独立页面：proxy.html / permissions.html / diagnose.html / offscreen.html

（这几个都是扩展自己开的整页，不是内容脚本；`offscreen.js` 已经在 2.3 里讲完了。）

### page-permissions.js

单一用途："需要额外权限"页面（i18n key
`extension:popup.specialPage.heading_setPermissions`），在主机权限没被授予时出现（新装，或
Safari 上不会自动授予权限的情况）。按钮逻辑（约 page-permissions.js:27043）组装
`{origins: ["http://*/","https://*/", ...manifest.content_scripts[].matches]}`；Safari
还会额外要 `permissions:["tabs","storage","contextMenus"]` 和更宽的 origin；调
`chrome.permissions.request(n, cb)`，拿到授权后 `chrome.runtime.reload()`。**这里不申请
`file://`**——和"已经不走 downloads 落盘读 PDF 那条老路"的结论一致。

### page-diagnose.js —— "Troubleshoot" 故障排查页

- 整套 Bugsnag JS SDK 打包进来（`notify.bugsnag.com`、`sessions.bugsnag.com`），
  靠 `PP_APP_ENV === "chrome-mv3"` 门控；包了全局 `onerror`/`unhandledrejection`，
  喂给一个自定义 logger（级别 `debug/info/warn/errorNoNotify/error`）。
- 页面两个 tab："Fix problems" / "Send logs"（按钮：下载日志、重载扩展、重置数据库、
  发送日志、立即同步、测试代理连接）。
- **"重置数据库"**的文案直接证实了本地数据模型：关掉所有打开的 webapp tab，删掉扩展
  **本地那份库的副本**，重启，再从服务器重新下载——明确警告没同步的本地改动会丢。**证明有一个
  离线优先的本地复制（IndexedDB 为底，见 2.2），定期从服务器这个"真相源"重新对齐**。
- 诊断报告构建器（约 page-diagnose.js:45751 的 `DOMContentLoaded` handler）依次收集：
  扩展版本+id、`navigator.userAgent`、`navigator.platform`、
  `navigator.storage.estimate()` 配额、`indexedDB.databases()` 名字列表，然后经 RPC 总线
  依次问：`utils.debugInfo`（字段：`dataClientPromises`、`dataClientInitialized`、
  `queueCurrentlyRunning`、`queueCurrentlyRunningTimestamp`——证实 `bg.js` 会把队列 worker
  的实时状态暴露出来）、`utils.fetchUserFromApi`（服务器上的真实账号）、
  `utils.getUserFromDb`（本地复制）、`utils.getAllUserData`、
  `utils.getAllJobs`（按 `status` 分类计数：`"running"`/`"queued"`——
  **和我们自己的任务队列模型在精神上完全一致**）、
  `utils.getAllChanges`（每个 collection 待同步改动数——对应"重置数据库"警告里说的
  "unsynced changes"）、`utils.getBugsnagLogs`，最后列出所有打开的 tab。
- 隐私文案明确说日志**不包含**密码/Google 登录令牌、PDF/附件/库内容、浏览历史/其它 tab；
  **包含**账号详情、文件夹/标签/共享库设置、未同步改动 + 后台任务状态（含 PDF 下载和它们属于哪条
  文献）、以及最近活动（Paperpile 处于活动状态的那些 tab 的网址）。

**附带发现（对整份目录很关键）**：`page-diagnose.js` 约第 44457 行（几乎肯定在
`cs-popup.js` 等其它 bundle 里也原样重复了一份，因为是打包进去的 i18n JSON）藏着**整份英文
locale 字符串表**——这一个 blob 本身就把几乎每个功能点的名字都列出来了：AI 聊天集成
（`aiIntegration`——对 PDF 做总结/元分析/数据抽取/批判的提示词菜单）、验证码解谜 tab 的提示
（`challengeTab`）、右键菜单（`contextMenu`）、PDF 状态枚举（`pdfStatus`:
`ACCESS_RESTRICTED`、`BLOCKED`、`CRAWLER_FAILED`、`DOWNLOAD_SIZE_EXCEEDED`、
`LOGIN_REQUIRED`、`NO_URL`、`PDF_NOT_FOUND`、`PROXY_LOGGED_OUT`、`RATE_LIMITED`、
`SITE_NOT_SUPPORTED`——直接对应我们自己 `features/fulltext/service.py` 的 `REASON_*`）、
完整的弹窗状态机文案（`popup.*`，见第 4 节）、设置菜单（`settings`：快捷键、一键导入、
代理配置、自动存 PDF、按站点开关 webimport）、本节提到的 diagnose/proxy 页面文案、
文献网格 UI 文案（`grid`：笔记/摘要/PDF/批注摘录、附件面板、分享/归属、PubMed/arXiv/PMC/
INSPIRE/Evernote/Mendeley/CiteULike 外链）。**这个 blob 比逆向代码本身更适合用来回答"Paperpile
到底有哪些功能"——它说不清"怎么实现"，但枚举"有什么"比代码更权威**，建议以后真要做"功能全集"
核对时，直接去 `.cache/paperpile-ext-1.5.1201/1.5.1201_0/dist-new/pretty/page-diagnose.js`
附近 `grep -n '"heading_\|"button_\|"notification_'` 翻这张表。

### page-proxy.js

见 2.1 节"机构登录 tab-watch"——`authorize()`、`loginProxy()`/`testProxy()` 都在这份独立
页面里（`bg.js` 里也打包了一份同样的 `authorize()`，webpack 没做跨 entry 去重）。

## 4. 工具栏弹窗 UI：cs-noaccess.js / cs-popup.js

两个文件分别对应"点 P 图标"能看到的两类 UI（触发条件见 2.3 节 `browserActionClicked`）：

- **`cs-noaccess.js`** = 浏览器**原生** popup（`chrome.action.setPopup` 指向
  `popup-noaccess.html`，364×162px），**只在**当前 tab 是"结构上碰不到"的页面时出现
  （`chrome://`、`about:`、商店页、`view-source:`、`data:` 等）。
- **`cs-popup.js`** = 注入进当前页面 DOM 的**内容脚本覆盖层**，是真正日常点图标看到的东西；
  manifest 里没声明、也没有任何 html 引用它，纯靠 1.3 节的注入表动态塞进页面。

bg.js 和这个覆盖层之间经 `cs.execute("popup.popup-helpers.<fn>", tabId)` 这条 RPC 桥通信；
内容脚本侧暴露的方法（bg.js:91367-91390 附近）：`showPopup`、`mockShowPopup`、`hidePopup`、
`resizePopup`、`focusPopup`、`removePopup`、`updateHeight`、`setBoxActive`、
`isPopupVisible`、`setSelectionMode`、`isSelecting`、`setImportingMode`、`isImporting`、
`showNonInitializedPopup`、`checkPopupConnection`（→`"alive"`）、`terminateNewExtension`。

locale 表里 `popup.*` 这个 keyPrefix 下的子状态（即 `cs-popup.js` 能渲染出来的各种态）：

- **`popup.default`** — 日常"存这页"卡片：`Save to Paperpile`、`Open in Paperpile`按钮，
  垃圾桶/设置提示，加到文件夹/标签/笔记的通知，"Searching metadata…"，分享到共享库的警告，
  "更多位置"菜单（`{{x}} other places`），收藏/取消收藏 collection 的提示。
- **`popup.loggedOut`** — 未登录：`Sign in` / `Sign up`。
- **`popup.nonInitializedMode`** — "更新成功……打开一次 Paperpile 完成设置"，按钮
  `Open Paperpile`。
- **`popup.attachMode`** — PDF/文件浏览并附加流程："Browse for PDF"、"Saving PDF"、
  "PDF saved and attached to {{name}}"，提示在 Google 搜索结果里点 *Select PDF*，或者点
  一个 PDF 链接会自动附加，另有右键驱动的"Browse for files"/"Attach linked file"变体。
- **`popup.cite`** — Google Docs 引用提示文案（大概是 `cs-popup.js` 在 docs.google.com
  上被注入、而不是 `pp-write.js` 接管时的兜底），含一条 Firefox 专属的
  "integration not yet supported" 提示。
- **`popup.specialPage`** — 就是 `cs-noaccess.js` 的内容：
  `heading_noAccessPage: "Special pages like this cannot be saved."`，还有**同一个
  prefix 下另两个子态**：`heading_localFile`/`subheading_localFile`（"这个 PDF 存在本地……
  需要额外权限……启用*允许访问文件网址*"）和 `heading_setPermissions`（"需要额外权限"/
  "需要访问你访问的网站的数据的权限"），按钮 `Allow access`、`Allow file access`、
  `Extension settings`、`Go to Paperpile`——**同一个小弹窗文件，根据"为什么被拒绝访问"
  （blocked URL / file:// / 缺主机权限）渲染不同变体**，由 bg.js 侧决定注入哪种初始数据
  （`self.PP_CS_INITIAL_DATA`），不是三个独立文件。
- **`popup.webApp`** — 任意页面上，存之前的提示："Save to your Paperpile library with
  one click."
- **`popup.webimport`** — 批量导入 UI，活在同一个覆盖层里：全选/清空，
  "Saving references · {{x}} of {{y}}"，"{{count}} references saved"，
  "No references selected"。
- **`popup.attachToPdf`** — 把这份 PDF 附加到当前选中文献的流程（和 `attachMode` 分开）：
  "Currently selected reference"，"Attaching PDF to {{pub}}"，附件过大报错。
- **`popup.overlay`** — 通用的"笔记没保存，要丢弃吗"确认。

还看到（共享 chunk，不是这个文件自己的，顺手记一下）：`extension.aiIntegration.*`
（"问 AI"聊天集成菜单——把 PDF 发给 AI 聊天，摘要/元分析/批判提示词模板）、
`challengeTab.banner_text`（"Paperpile opened this tab to solve the publisher's CAPTCHA.
It closes by itself."——直接证实验证码 tab 会自己关掉，和我们自己 `watch_pattern` 这条思路
是同一件事）、`contextMenu.*`、`diagnosePage.*`/`proxyPage.*`（属于第 3 节那两个文件）。
locale 表里还有完整的 `grid`/`sharingStatus`/`profiles`/`dialogs` 字段，暗示这个注入覆盖层
能展开成一个远比"存一下"复杂的迷你库视图（完整文献网格、分享/归属控制）。

**没能验证的一点**：`decideWhatToInjectAndInitInjections` 的实际注入调用是不是真的就叫
`initInjections`，还是一个相关的包装函数——模块别名混淆到预算内没法靠 grep+抽样钉死，
存档为"未确认"，没有瞪眼猜。

## 5. "边写边引用" / 引用采集套件（Google Docs 插件）

这整簇文件（`pp-write.js`、`cs-cite-new.js`、`cs-cite-notification.js`、
`cs-cite-optinmodal.js`，以及已确认死掉的 `cs-cite.js`）**全部只服务同一个功能**：
Google Docs 里"插入引用/生成参考文献"的侧栏/工具栏插件，不是"浏览器里逛到一篇论文时的 Cite
按钮"（那是 `cs-popup.js`/`cs-webimport.js` 的范围，第 4/6 节）。

### 触发条件

`bg.js` 里一个判断函数（约 bg.js:294205）：

```js
t.isCiteSupported = (e) =>
  e && (
    /docs.google.com\/(a\/.*?\/)?document\/d\/.*\/edit/i.test(e) ||
    /docs.google.com\/document\/edit\?id=.*/i.test(e)
  ) ? "Google" : null;
```

`shouldInjectCite(url)` 还要求用户 profile 的 `writing_injectDocsScripts` 为真才会真的注入。

### 生产版 vs beta 版

1.3 节的注入表里，`"cite"` 默认指向 **`pp-write.js`**（生产版）；
`bg.js` 注入时若 `isCitationDialogBetaFlag()` 为真，会把 key 换成 `"citeNew"`，顶替成
**`cs-cite-new.js`**——**同一个功能的 V2/beta 替身，按用户维度的服务端 feature flag 切换**，
不是两个不同功能。文档内菜单里还有手动 opt-in 入口（"Try the new plugin"，
`OPT_IN_NEW_GOOGLE_DOCS_PLUGIN` → `PP.Msg.sendMessage({fn:"openDocsV2OptInDialog"})` →
`bg.js` 的 `injectDocsV2OptInDialog` → 注入 `cs-cite-optinmodal.js`）。

在某个 Google Docs tab 上的具体逻辑：`shouldInjectCite` 为真但
`checkCiteConnection`（经 `cs.execute("cite.checkCiteConnection", tabId)` ping）判定没连上
时——如果页面已经有 `#pp-injected` 标记且**不是** beta，只注入轻量的
`citeNotification`（不重复注入整个对话框）；否则注入完整对话框（`pp-write.js` 或
`cs-cite-new.js`，看 flag）。`citeOptInDialog` 是单独走
`injectDocsV2OptInDialog(tabId)` 注入的，强制立即执行，只在用户主动点的时候触发——是
**Docs"V2"/beta 对话框的 opt-in/opt-out 提示**（字符串里能看到
`"docsV2OptInDialog"`/`"docsV2OptOutDialog"` 和一个"Beta feedback"链接，
`cs-cite-notification.js`、`cs-cite-optinmodal.js` 都有）。

`cs-cite-new.js`、`cs-cite-notification.js`、`cs-cite-optinmodal.js` 三个共用**同一套
i18n 字符串表**（`button_ok_cite`、`heading_cite`、`inputLabel_citeAs`、
`notification_*`、`errorNotification_*`，以及按库归属分的
`inYourLibrary.*`/`inSomeonesLibrary.*`/`inSharedLibrary.*` 标题/副标题对）——说明它们是
同一套 Docs-V2 对话框代码库拆出来的不同入口 bundle，不是各自独立设计的。侧栏状态有：
你自己的库/共享库/别人的库/共享但无权限，各带"去库里看"的操作；按钮
`button_changeCitationStyle`、`button_library`、`button_addNew`（新建文献）、
`url_newSearch`（高级搜索）。

### `pp-write.js`（生产版）细节

- 不在 `manifest.json` 里，纯运行时注入；CSS（`pp-write.css`，jQuery-UI 主题 +
  自定义对话框/工具栏样式）靠 `chrome.scripting.insertCSS`/`insertCSS` 跟着一起插。
- UI：在 Google Docs 原生"插入链接"按钮边上塞一个自定义"P"工具栏按钮（原始 DOM 插入，
  `PP.write.DocsRemoteControl.addToToolbar`，class `pp-cite-toolbar-icon`），加一个下拉菜单
  （`PP.write.DocsMenu`）：插入引用（`ADD_CITATION`，带快捷键）、格式化引用列表
  （`REFRESH_CITATIONS`）、引用格式…（`SELECT_STYLE`——APA/MLA/Chicago/Harvard，即 CSL 驱动）、
  查看所有引用、导出 BibTeX/RIS、帮助、你的许可证。
- `addCitation()` 先 `PP.write.CitationStore.loadIf(...)` 加载/刷新本地引用数据，再开
  `new PP.write.AddCitationDialog()`（页面内浮动对话框）。
- `PP.write.DocsRemoteControl` 是靠**轮询**（最多 30×200ms）再切成
  mutation-watching 去钩 Google Docs **自己的原生** `.docs-bubble` DOM 元素——是对 Docs
  内部 UI 做 DOM 抓取式集成，不是官方 Docs/Apps Script API。
- 跨 context 数据通道：`getSidebarPanel().api.routedAjax`（`ajaxFn`）——一个经
  postMessage 中转的 AJAX 代理，用来让一个被 iframe 进来的选择器（URL 带
  `frame=sidebar`）借助父页面的会话发起带身份的调用——和扩展别处"直接 iframe 真实 webapp，
  不重新实现一遍"的模式一致。
- 死代码：`bg.js` 里有改写旧 `file://.../pp-write.js` 路径的逻辑——某个更早期部署形态
  （bookmarklet？）的残留，不是当前行为。

### `cs-cite.js`（最小的那个）—— 确认死代码

`bg.js` 的注入表里**完全没有这个文件名**（两个独立的 fork 分别核对过）。内容几乎全是
vendor 样板（React 内部实现、i18next、ResizeObserver polyfill），零 Paperpile 自有逻辑。
**结论：构建产物里的失效文件，不是遗留兜底路径，可以不管**。

## 6. Webapp 中转 & 第三方站点导入 & 清场

### 6.1 cs-webapp.js —— webapp ↔ 扩展的中转

manifest 唯一静态声明的内容脚本（`matches: *://app.paperpile.com/*`，`all_frames:true`，
`run_at:document_start`）。用的就是 1.2 节那套 `Remote`/action-dispatch 总线。

**重新注入时的自我终止机制**：启动时算一个 `contextId` + `Date.now()`，经
`window.postMessage` 向页面广播 `webapp.terminateCS`。处理器比较
`extensionId`（`chrome.runtime.id`）和时间戳：如果检测到更新一代的内容脚本已经加载
（刷新、开发时重载，或者**另一个不同的扩展 id**在同一个 channel 上应答），旧的那个实例会调
`removePopup()`、摘掉自己的监听器、清掉自己的 interval——**这是他们对"重载后旧内容脚本僵尸
实例"问题的答案**，和我们自己"SW 回收后监听器失效"的问题是同类性质（只是发生在内容脚本层，
不是 SW 层）。

**配置常量**（打包进来的，`cs-clear.js`、`pp-write.js` 里也有同一份共享模块）：按
`PP_ENV`（`development|test|staging|production`）分的端点表——
`PAPERPILE_API_URL=https://api.paperpile.com`、`NEW_WEBAPP_URL=https://app.paperpile.com`、
`SEARCH_URL=https://library.paperpile.com`、`GURU_API_URL=https://search.paperpile.com`、
`CDN_URL=https://cdn.paperpile.com`、`MIXPANEL_PROXY=https://e.paperpile.com`，加
`BUGSNAG_API_KEY`、`GIT_COMMIT`、`BUILD_NUMBER`（`1.5.1201`）这些诊断用的常量。

Bugsnag 错误上报直接接在内容脚本里（`renderNotification({bugsnag, logger, remote,
callback})`）——崩溃报告可以从 `app.paperpile.com` 页面 context 里直接发出，不一定要走
service worker。

### 6.2 cs-webimport.js —— 第三方站点的"加到 Paperpile"按钮

不在 manifest 里，靠 1.3 节的注入表动态注入。失败会按 `CHROME_POLICY_ERROR`/
`CHROME_DIFFERENT_EXTENSION`/`CHROME_NO_TAB_WITH_ID`/`FIREFOX_*`/`SAFARI_*` 分类，
权限/策略类失败会把弹窗切成 `setPopup("no-access", tabId)`。

**按站点的 feature flag**（bg.js:101444+）：`webimport_arxivButtons`、
`webimport_baseButtons`（BASE）、`webimport_ericSearchButtons`（ERIC）、
`webimport_dimensionsButtons`（Dimensions.ai）、`webimport_EBSCOButtons`、
`webimport_googlePatentsButtons`，另外还有 PsycNet、MathSciNet 专门处理的日志行
（`"[webimport] PsycNet: no element to append button to"`、
`"Error fetching MathSciNet JSON data"`）。用户可以按站点禁用
（`disabled_webimport` 设置数组，`_webimport_disable_match`）。

**站点/标识符识别**（文件内部）：PubMed/PMC 正则
（`pubmed.ncbi.nlm.nih.gov`、`ncbi.nlm.nih.gov/pubmed`、
`ncbi.nlm.nih.gov/pmc/articles`）、NCBI 新版 DOM 结构
（`aside.ncbi-ld-detail`、`table.ncbi-ld-articles__table`）、ISBN-10/13 抽取+校验
（`extractISBNs`、`isISBN10`、`isISBN13`、`isbn10To13`）、标识符前缀解析
（`/^(pmid|doi|pmc|arxivid|isbn):/i`）、Google Scholar 的 BibTeX 导出抓取
（`gs_bibtex`）。还打包了一个较大的"链接解析器"检测器（`m.crawling.Proxy.isLoginUrl`，
约 70 条硬编码正则），覆盖 OpenURL/重定向/短链服务（`doi.org`、`t.co`、`tinyurl.com`、
`hdl.handle.net`、SFX/ExLibris/Serials-Solutions 的 OpenURL resolver、
`on.worldcat.org`、`ebscohost.com/plink`、各出版商的 doifinder/linkinghub 端点）——
用来判断点击/落地的 URL 是"该继续解析的重定向器"还是"最终目的地"，`"PDF"`/`"META"` 两种
查找模式各自单独判断。

UI 是每条搜索结果行注入一个 `.add-reference-btn`，配一个 `.pp-webimport-checkbox`
做多选批量加（`react-webimport-wrapper` 标记注入的 React 容器；一个 `MutationObserver`
盯着 `menuitem-1021`/`menuitem-1022`——像是 Google Patents 专属的结果行菜单项）。
`bg.js` 和这个内容脚本之间经同一套 action-dispatch 总线来回：`webimport.pubAdded`、
`webimport.pdfProgress`、`webimport.pdfCrawlFinished`、`webimport.importsCancelled`、
`webimport.updateUserState`——**webimport 也能驱动和"去登录"共用的那条 PDF 爬取管线，
不只是抓元数据**。

### 6.3 cs-clear.js —— 重新注入前的 DOM 清场

主要是打包的 jQuery + 一个自定义 `LoggerConsole`（日志级别存
`localStorage` key `ppLoggerLogLevel`），没找到直接的 `chrome.*` 调用——纯粹操作页面 DOM。
它自己的逻辑（文件尾部，很小）按已知 ID/class 删掉其它内容脚本留下的元素：
`#<EXTENSION_ROOT_ID>`、`#<REACT_APP_ROOT_ID>`、`#<STYLE_CONTAINER_ID>`、
`#<PDF_BACKDROP_ID>`、`.pp-extension-collections`、`#pp-no-access-popup`（body id 检查）、
`.pp-webimport-checkbox`，以及扩展根节点下所有 `<iframe>`。是 1.3 节注入表
`g.clear` 这一项——每次 `reinject`/`decideWhatToInjectAndInitInjections` 往页面塞新 UI
之前先跑这个，避免 SPA 内导航或重复注入留下重叠的覆盖层。

## 7. 和我们自己项目直接相关的要点（速查）

- **`authorize()` 的监听器是调用时注册、不是模块顶层**（2.1 节订正）——反过来佐证了我们
  `extension/background.js` 选择"顶层注册 + `chrome.storage.session`"更扛 SW 回收，
  Paperpile 自己这条可能都没完全解决。
- **验证码"能自动过关"只覆盖 4 种**（Cloudflare/FriendlyCaptcha/MicrosoftCaptcha/
  RecaptchaInterstitial，靠 cookie 出现判定），DataDome、Amazon WAF、以及我们撞见的
  CRA/Cloudflare on Elsevier **不在**这张表里——这是真实的覆盖缺口，不是我们漏做什么。
- **第二个"原生事件而非轮询"的参考实现**：`chrome.cookies.onChanged` 竞速
  `chrome.tabs.onRemoved`/`setTimeout`（2.3 节）——以后接验证码"去解决"的事件驱动版，
  这个比 `authorize()` 更贴近需求（cookie 出现 vs. URL 匹配）。
- **发布商规则表字段**基本和我们 `extension/publisher_rules.js` 一一对应，但
  `proxify:false`（domain 级别禁止走代理）和 `rules:[{steps:[{match|fn}]}]`
  这套命令式转义口子，值得回头核对我们 `gen_publisher_rules.py` 有没有覆盖。
- **`maxRedirects=10`**（Paperpile 实际值）比我们 `MAX_HOPS=5` 宽，暂无证据说 5 不够，
  先不改，这次只是把具体数字坐实。
- **`declarativeNetRequest` 伪造 `Referer`/`sec-ch-ua`** 的具体写法（2.3 节）——如果以后
  需要伪造请求头，直接抄这个思路（临时加一条精确到 URL 的 session 级规则，用完即删）。
- **PDF 状态枚举**（`ACCESS_RESTRICTED`、`BLOCKED`、`CRAWLER_FAILED`、
  `DOWNLOAD_SIZE_EXCEEDED`、`LOGIN_REQUIRED`、`NO_URL`、`PDF_NOT_FOUND`、
  `PROXY_LOGGED_OUT`、`RATE_LIMITED`、`SITE_NOT_SUPPORTED`）和我们
  `features/fulltext/service.py` 的 `REASON_*` 覆盖面高度重合，命名思路可以互相对照。
- `cs-cite.js` 是死代码；"引用采集"生产路径是 `pp-write.js`，不是名字看起来更贴切的
  `cs-cite.js` / `cs-cite-new.js`（后者是 beta 替身）——纯 Paperpile 内部的事，和我们无关，
  只是免得以后翻文件名猜错。

## 8. 存档的开放问题（有证据但没查透，列出来省得以后重查一遍）

- `JqMeta` 命名 step 函数（发布商规则表 `rules/steps/fn` 逃生口）的具体实现没找到定义。
- `testProxy()`/`fetchFull` 共享的爬虫类里 `mode:"META"` 之外还有什么 mode（大概率有一个
  专门取 PDF 的 mode），没确认。
- `bg.js` 里那个 `fn`/`callbackId`/`isCallbackResponse`/`targetId`/`fromOutsideExtension`/
  `requestReceipt` 字段的消息分发器（约 bg.js:92970-93060）到底是不是真的接在
  `chrome.runtime.onMessage` 上，还是纯 `window.postMessage` 用的另一套——没能从 `bg.js`
  单独确认，`cs-webapp.js` 那边看到的是 1.2 节的 `Remote` 封装，两者是否是同一套还是刻意分层
  没搞清楚。
- `isAIintegrationSupported` + 对 `chatgpt.com` 的硬编码立即注入——"AI 集成"功能存在但没有
  任何 fork 展开调查，纯粹是顺手看到记一笔。
- `decideWhatToInjectAndInitInjections` 的实际注入调用是否真的叫 `initInjections`——模块
  别名混淆没能在预算内钉死。
