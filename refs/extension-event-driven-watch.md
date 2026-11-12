# 扩展：从"轮询复查"改成"标签页事件驱动"

**状态：2026-11-09 收尾，已完成并实测验证通过。** 三处改动全部落地：①标签页
`onUpdated`/`onRemoved` 事件驱动判断"登完了没"（本文档主体）；②判据订正成
hostname 而不是整条 URL 子串（「第二次订正」）；③网页点击直接推消息叫醒扩展，
消除轮询发现任务的延迟（「第三件事」）。真实走过一遍完整 SSO（用户名→Okta push
MFA→密码→落地）实测：点击到标签页弹出 <0.3 秒，落地到标签页关闭 ~1 秒，和
Paperpile 实测的"几乎瞬间开、登完瞬间关"对齐。过程中顺带修了一个独立的根因 bug
（`watch_pattern` 从没真正传到扩展手上，见下方「第三件事」里的记录）。手工测试
流程另见 `refs/sso-login-manual-test-playbook.md`。

2026-11-09 定，同天订正过一次关键前提（见下）。动机：用户实测"去登录"从点击到
标签页真正弹出来、到判定成功关掉，全程约 40 秒，而真实 Paperpile 点一下几乎瞬间
开、登完瞬间关。直接去读了 Paperpile 真实扩展的源码（容器 `paperpile-check` 里
`/tmp/chrome-manual/Default/Extensions/bomfdkbfpdhijjbeoicnfhjbdhncfhig/1.5.1201_0/`，
解包后的 webpack bundle，变量名混淆了但 `chrome.*` API 名字和字符串字面量没有），
找到了真正的原因和做法。

## 现状（改之前）：我们怎么判断"人弄完了没"

`REASON_PROXY_LOGIN`（去登录）、`REASON_AWAITING_RESUME`（验证码"去解决"）这两条路，
判断"人是不是弄完了"用的都是同一招：**扩展按固定周期（`chrome.alarms`，约
15~30 秒一轮）悄悄在后台重新 fetch 一次目标地址，报给服务端，服务端看落地的地址
像不像"过关了"**。这条路本身是对的（`REASON_PROXY_LOGIN_AWAITING` 那个两步状态机
已经测过，"反复抢标签页焦点"的 bug 已经修掉了），但慢。

## Paperpile 真实怎么做的

`page-proxy.js` 里 `authorize()`（去登录）：开标签页的同时，直接订阅这个标签页的
原生事件，完全不轮询、不重新 fetch：

```js
const c = await new Promise(t => { chrome.tabs.create({url: e, active: true}, t); });
chrome.tabs.onUpdated.addListener(d.login);   // 标签页一导航，浏览器直接通知
chrome.tabs.onRemoved.addListener(d.close);   // 用户自己关了标签页，也直接通知
```

`d.login(tabId, changeInfo)` 每次标签页导航都会被调用一次，直接检查
`changeInfo.url` 是不是命中"过关了"的样子（`testPattern`，一个 regexp/子串），
命中就 `chrome.tabs.remove()` 立刻关、立刻 resolve 成功——**不发任何网络请求去
确认，标签页自己的 URL 就是唯一证据**。验证码处理那段用的是另一个原生事件
`chrome.cookies.onChanged`，同样不轮询。

`testProxy()`（测一下）是另一回事：就是一次 background `fetch()`，20 秒超时，
和我们现在的 `open_hidden`/`crawlForPdf` 做法结构一致。它感觉"瞬间"不是技术不同，
是因为**它的"设置页"是扩展自己的页面**（`chrome-extension://...`），点按钮就是
直接调扩展内部函数，没有跨 context 的一轮消息/轮询等待——这件事我们这次先不碰，
见文末「后续」。

## 关键订正：Paperpile 不是 MV2，之前判断错了

第一版这份文档写"Paperpile 是 MV2 常驻页面，所以能把状态放内存闭包，我们是 MV3
不能照抄"——**这个前提是错的，已经用真代码查证并纠正**。证据：

- `manifest.json` 写明 `"manifest_version": 3`，`"background": {"service_worker":
  "dist-new/bg-wrapper.js"}`。
- `bg-wrapper.js`（326 字节）注释是 *"we need to wrap background page script in
  mv3 in order to catch possible errors"*，用 `importScripts('bg.js')` 把一份老的
  MV2 风格背景页代码整体塞进 MV3 service worker 里跑，靠 `window=self`、
  `document.getElementsByTagName=()=>{}` 这类 shim 让旧代码不报错——是**代码搬运**，
  不是"它真的是 MV2"。
- 之前在 CDP target 列表里看到的 `background_page` 类型，其实是**offscreen
  document**（`dist-new/html/offscreen.html`，唯一用途是
  `chrome.offscreen.createDocument({reasons:["MATCH_MEDIA"]})`，就为了拿
  `matchMedia`）——offscreen document 在 CDP 里本来就显示成 `background_page`
  类型，这是误读，不是常驻页面的证据。

所以：**Paperpile 和我们一样是 MV3 service worker，`authorize()` 里那个内存闭包表
`o[tabId]` 理论上一样会被 Chrome 闲置 ~30 秒之后回收**。没找到它有专门的 keepalive
机制防住这件事——它可能也没完全解决这个问题，不是我们能安心照抄的"已验证稳妥
方案"。**这恰好是坚持"watch 状态存 `chrome.storage.session`、不存内存变量"这个
决定更站得住脚的理由，不是更弱**：我们选的那条路可能比 Paperpile 自己的实现更
扛得住 SW 回收。

## 已经做的（这次会话内，代码层面）

1. ✅ `adapters/fetchers/extension.py`：`Command` 加字段
   `watch_pattern: str = ""`——`open_visible` 命令带上它，告诉扩展"标签页的 host
   一旦含有这段子串，就认为人弄完了"。
2. ✅ `features/fulltext/service.py`：`REASON_PROXY_LOGIN` 分支的 `open_visible`
   带上 `watch_pattern=PROXY_PROBE_HOST_PATTERN`（和 `_finish_proxy_test` 判断
   "通没通"用的是同一个常量，两处判据不能不一致）。
3. ✅ `extension/background.js`：
   - 新增 `TAB_WATCHES`（`tabId -> {jobId, pattern}`，存
     `chrome.storage.session`，写法照抄已有的 `OPEN_TABS`）。
   - `openTab` 之后、`command.watch_pattern` 非空时写一条 watch。
   - `closeTab` 里顺手删掉对应的 watch（避免 Chrome 回收 tabId 之后被另一条 job
     错误复用）。
   - **顶层**（不是条件性临时加）注册了 `chrome.tabs.onUpdated` /
     `chrome.tabs.onRemoved` 两个监听器——顶层注册是关键：MV3 的 service worker
     被回收之后，Chrome 在事件真的发生时会把这个脚本从头跑一遍，顶层的
     `addListener` 调用自然又执行了一次，监听器就位之后才派发事件，不需要"记得
     被杀之前要重新挂監听器"。
   - ⚠️ **当前这两个监听器里，`onUpdated` 命中之后调用的是通用的 `poll()`**
     （见下一节「还没做完、要删的部分」，这一步**要改掉**，不是最终形态）。
4. ✅ 已经用 CDP 实测过一轮：拷贝新 `background.js` 进容器（`/tmp/ld-extension/`，
   **不是**仓库里的 `extension/` 目录，容器里跑的是一份独立拷贝，改完代码要
   `docker cp` 再 `chrome.runtime.reload()` 才会生效）、`chrome.runtime.reload()`
   强制扩展重启、重新触发一次"去登录"——标签页正常打开、`TAB_WATCHES` 机制本身
   跑通了，但因为第 3 步那个"⚠️"还没改完，**没测出"事件触发后瞬间关闭"这个最终
   效果**，当时测到的还是旧的轮询节奏。

## 还没做完、要删的部分：去掉"轮询当兜底"

用户 2026-11-09 当场纠正：**不需要轮询兜底**——Paperpile 的 `authorize()` 本身
就没有轮询兜底，只靠 `tabs.onUpdated`/`onRemoved` 这一条路；如果它都不需要，我们
也不需要。"轮询不删，继续留着当兜底"这条（上一版文档里写的）**作废**。

真正该做的改法：

1. **`REASON_PROXY_LOGIN_AWAITING` 的命令不再触发后台重新 fetch**。目前它返回
   `Command(op="wait", hint="awaiting_resume", url=...)`——`hint="awaiting_resume"`
   这个字符串是背景 JS 认得的"去后台重爬一次"的信号（和验证码「去解决」共用）。
   改成一个背景 JS **不认得**的 hint（比如空字符串，和 `resolving` 这种"球不在
   扩展手上"的 reason 用同一个空 hint 惯例），背景 JS 的默认分支
   (`if (command.hint !== "awaiting_resume") return true;`) 自然会把它当"没事干，
   什么都不做"——这样常规闹钟轮询到这条 job 时**不会再发出一次背景 fetch**。
2. **`chrome.tabs.onUpdated` 的监听器不再调用通用 `poll()`**，改成直接拼一条
   `{url: changeInfo.url}` 的观察对象，直接 `POST /observe?job_id=<jobId>`
   （用已有的 `api()` 辅助函数），上报完了**再**调一次 `poll()`——这次 `poll()`
   问到的会是 `done`/`fail` 命令（因为上一步已经让 `_finish_proxy_test` 判完了），
   用来把标签页关掉。这样"判断通没通"完全不发一次多余的网络请求去重爬，直接用
   标签页自己给的 URL 当证据，和 Paperpile 的 `d.login` 做的事一模一样。
3. **唯一的安全网改成纯粹的耐心钟**：如果 `onUpdated` 因为某些边缘情况没触发
   （目前没有具体反例，只是没法证明一定不会发生），这条 job 就会一直停在
   `running/proxy_login_awaiting`，直到 `PATIENCE_FOR_HUMAN_SECONDS`（5 分钟）
   到点，`expire_overdue_jobs` 把它判成 `failed/waited_too_long`，用户看到"重试"
   按钮——这是**已经存在、不用新写**的兜底，不是本次改动要新增的东西，只是现在
   变成了唯一的安全网，而不是"轮询 + 耐心钟"两层。
4. 对应要改的测试（`features/fulltext/tests/test_fulltext.py::
   test_proxy_login_opens_a_real_tab_that_the_job_lifecycle_owns`）：第二轮
   `next_command_for_job` 的断言目前是
   `assert second.op == "wait"; assert second.hint == "awaiting_resume"`——
   改成断言新的空/不触发 hint（具体断言值要跟着第 1 条的实际改法写，别漏改）。
5. 重新走一遍第 4 步的 CDP 实测：拷贝新代码进容器、reload 扩展、触发"去登录"、
   这次要看到**标签页落地的那一刻（几百毫秒到一两秒内）就被关掉**，不再是
   十几秒的轮询节奏。

## 范围：先做"去登录"，"去解决"（验证码）先不动

`REASON_PROXY_LOGIN`/`REASON_PROXY_LOGIN_AWAITING` 这条路机制最清楚，先接这个
事件驱动的快路径。验证码「去解决」/`REASON_AWAITING_RESUME` 概念上类似
（`_latest_observed_url` 算出来的"卡住的那一页"可以是 `watch_pattern` 的候选），
但 CRA 这类验证码导航模式更复杂（中间会经过几跳挑战页，最终落地页的判定规则还没
摸清楚到可以写成一个简单子串），这一轮先不碰，等后续单独验证清楚落地规则再接。

## 第三件事：网页 → 扩展的"立刻检查一次"消息（2026-11-09，同天做完）

精确量过"点击「去登录」到标签页真正弹出来"这一步单独的延迟（和"判断登完了没"
是两件不同的事，上面两次订正都是后者）：4 次独立测量散在 0.35~24.90 秒之间，
均值接近 15 秒——跟"30 秒周期闹钟，点击时机随机落在周期里哪个位置"的数学期望
（均匀分布，期望值 15 秒）完全对得上。根子是**轮询本身**：网页建完 job，扩展要等
自己下一次闹钟醒来才会发现——跟上面两次"事件驱动 vs 轮询"是同一类问题，只是发生
在"开头怎么发现"而不是"结果怎么判"。

做法照抄 Paperpile 的 `cs-webapp.js`：它的网页（`app.paperpile.com`）和扩展通信走
**content script 中转**——`manifest.json` 里 `content_scripts` 声明
`matches: ["*://app.paperpile.com/*"]`，脚本用 `window.postMessage`/
`addEventListener("message")` 收网页发来的消息，再用 `chrome.runtime.sendMessage`
（同扩展上下文，不用知道扩展 ID）转给 background。**不是** `externally_connectable`。

和 Paperpile 的差别只有一处：他们能在 manifest 里写死 `app.paperpile.com`，我们的
服务器地址是用户自己填的，没法写死，所以改成运行时用
`chrome.scripting.registerContentScripts` 按 `chrome.storage.local.serverUrl`
动态注册（`syncWakeupContentScript`，`extension/background.js`），地址一变
（`chrome.storage.onChanged`）就重新注册一遍。新增文件 `extension/cs-wakeup.js`
（十几行，只认一句固定口令），manifest 加了 `scripting` 权限（`extension/README.md`
的权限边界那一节已经更新，记录了这个例外）。网页侧：`app/pages/settings/
templates/settings/index.html` 的「测一下」「去登录」两个表单提交后，`fetch(...)`
的 `.then()` 里调 `wakeExtension()`（故意放在 `.then` 不是提交那一刻——job 得先
在服务端真的建出来，提前喊的话扩展问到的是"还没有这条"，白白唤醒一次还是要等
下一轮闹钟）。

实测效果：同一条 CDP 精确量延迟脚本，4 次独立测量 0.34~0.36 秒（之前 0.35~24.90
秒）——**消除的是"轮询发现任务"这一步，不是把轮询调快**。配合前两次订正（标签页
事件驱动判断"登完了没"），"去登录"这条路径现在首尾两段都不再依赖任何定时器：
点击几乎瞬间开标签页，落地几乎瞬间关标签页，和 Paperpile 实测的"几乎瞬间开、
登完瞬间关"对齐。

## 后续（这次没做，下次可以继续的方向）

- **验证码「去解决」接上同一套事件驱动**：等摸清楚 CRA/Cloudflare 这类验证码
  "过关之后落地页长什么样"的判定规则之后，照抄这次「去登录」的改法接上去——
  包括"立刻检查一次"这条消息通道（文献库卡片上的"去解决"按钮同理可以接）。
- **`app/api/extension/fulltext.py` 的 `CommandResponse`/`ObservationPayload`
  是白名单模型**：这次 `watch_pattern` 漏了字段、形同虚设了一整轮的教训，提醒
  以后 `Command`/观察对象加新字段时，服务端算的那处和 API 响应模型那处要一起改，
  别只改一边。

## 第二次订正：判据必须是 hostname，不能是整条 URL 子串（2026-11-09，实现这份计划时发现）

把「还没做完」第 1/2 条真正接上之后才暴露：`chrome.tabs.onUpdated` 命中 `watch_pattern`
那一步，原计划写的是直接 `changeInfo.url.includes(watch.pattern)`，而服务端
`_finish_proxy_test` 判的是 `urlsplit(url).hostname` 里有没有这段子串——**两边判据的
匹配范围不一样**，而且不是"不一样但都对"那种无害分叉。

代理模板是 `.../login?url=$@`（`proxy_url()`），`$@` 换成目标地址时只做百分号编码，
字母数字原样保留。于是 `open_visible` **刚打开**标签页那一下，地址栏整条 URL
（代理自己的登录页 + 查询串里原样带着的目标地址）字面上就已经含有
`"onlinelibrary"`——这时用户什么都还没做，登录表单可能都没渲染出来。按整条 URL 做子串
匹配，`onUpdated` 会在**这一瞬间**就判定"命中"，立刻 `POST /observe` 把这条 URL（hostname
是代理自己的登录域，不是 Wiley）报上去，服务端老老实实按 hostname 判成没通
→ 立刻 `failed`/`PROXY_NOT_SIGNED_IN` → 标签页被当场关掉——用户看到的是"标签页一闪就
关了，根本没来得及登录"，而不是"登完立刻关"。

修法：`background.js` 的 `onUpdated` 监听器改成先 `new URL(changeInfo.url).hostname`
再匹配 `watch.pattern`，和 `_finish_proxy_test` 的判据对齐。两边只要**都按 hostname
判**，结论就不可能分叉——这是比"两边用同一个常量"更强的一条约束（常量一样但比较范围
不一样，照样能对不上）。

## 其它从 Paperpile 源码里确认、不需要改动的地方（放这里存档，省得以后重新查一遍）

- **PDF 候选规则表结构**：Paperpile 按出版商建规则表，字段名
  `urls`/`article_sigs`/`pdf_body_sigs`/`blocking_body_sigs`，和我们
  `extension/publisher_rules.js` 的字段几乎一一对应——说明这套表结构本来就抄对了，
  不用改。没能确认它"先试通用 `citation_pdf_url` meta 标签还是先试专属规则"的
  优先级顺序，这点不确定，留着不动。
- **验证码检测器的结构**一致（按状态码/响应头/正文模式判断，返回
  `{type, mode}`）。它的清关 cookie 名单里**没有 `cra-ch-clearance`**——侧面
  印证 Elsevier 的 CRA 验证码它大概率也没做成自动化，和我们之前实测"`crasolve`
  不能靠复用 URL 绕过"的结论互相佐证，不是我们漏做了什么。
- **offscreen document** 只用来拿 `matchMedia`，和"要不要开标签页/怎么解析 HTML"
  完全无关，不是什么值得借鉴的东西。
- **重定向跳数**：旧版 HTTP 库里见过 `maxRedirects` 到 10~21 这个量级，比我们
  `MAX_HOPS=5` 宽松不少。目前没有证据说明 5 不够用，先不改，哪天真撞见长重定向链
  被提前切断再参考这个数量级往上调。
- **日志/诊断隐私边界**：`page-diagnose.js` 里的 redact 逻辑是第三方崩溃上报 SDK
  Bugsnag 的通用配置，不是 Paperpile 自己写的隐私声明，没法跟我们"不传 cookie/
  不传页面正文"这条直接对比，这条不确定，没有足够证据支持或反驳。
