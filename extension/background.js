// literature-digest 取件助手。
//
// 服务端直取不到的 PDF（付费墙、机构订阅、Cloudflare），用用户自己浏览器里的
// 登录态取回来。形状照 Paperpile 的爬取引擎（它的扩展源码读过，见计划 §18.1）：
//
//   **整条链在 service worker 里一次跑完，一个标签页都不开。**
//
//     doi.org/10.1002/…  ──fetch(带 cookie)──→  文本 + 字节
//       ↳ 正文有 %PDF 签名 → 结束，字节已在手
//       ↳ 没有 → 正则抽 citation_pdf_url / 像 PDF 的链接 → 下一跳
//       ↳ 撞上人机验证/要登录 → 回报原因，由服务端决定下一步
//
// 关键一点（这是整个设计的支点）：**一次请求同时给出"这是不是 PDF 的字节"和
// "如果是 HTML，正文说了什么"。** 这两件事本来就是同一次请求的两种读法。
// 上一版把它拆成 `observe`（看页面）和 `fetch`（取字节）两条命令、两次请求、中间
// 还穿一次服务端编排，一篇文章要走七次往返——那是之前大半 bug 的来源（计划 §18.0）。
//
// **标签页只给人用。** 只有 `open_visible`（解人机验证）/ `prompt_sso`（登录）会创建
// 标签页，而且只在**用户在卡片上点过按钮之后**才下发。"看一眼页面"永远不开标签页：
// 为了放隐形标签页还得建个窗口，于是用户眼前不停弹窗（他的原话："为啥就只是一个
// 扩展打开文章页的问题，每次都弹出新窗口啊？"）。
//
// **不往出版商/验证码那些页面注入脚本。** "用户解完验证码了吗"不靠读他那个标签页的
// DOM，而是在后台重新爬一遍——过关记的是**整个 profile 的 cookie**（`cf_clearance`
// 之类），不是记在那个标签页上。好处是判定只剩一份实现（正则），而且完全不碰他正在
// 操作的那一页。Paperpile 也是这么做的。
//
// ★ 唯一的例外（2026-11-09 加）：往**我们自己服务器的那个域**注入一个只有十几行的
//   中转脚本（`cs-wakeup.js`，见 `syncWakeupContentScript`），只做一件事——网页点
//   「去登录」/「测一下」之后立刻喊一声，让扩展马上去问 `/pending`，不必等自己的
//   30 秒闹钟。没有这个的话，光是"扩展什么时候发现这条新任务"这一步就要等
//   0~30 秒（实测均值 15 秒）——这不是轮询快慢的问题，是"靠轮询发现任务"这件事
//   本身的代价，Paperpile 没有这段等待是因为它的触发按钮**就长在扩展自己的页面
//   里**，点击直接调内部函数，没有网页→扩展这一跳。我们的触发按钮长在网页上，
//   跳不开这一跳，但可以把它从"定时轮询"换成"事件推送"，跳本身的延迟压到毫秒级。
//   这个注入**只读网页发出的一句口令**（`postMessage` 里一个固定的
//   `{source,type}` 组合），不读页面任何其它内容，不是"往任意网页插代码"那种
//   口子的开始。
//
// 编排仍然在服务端（`features/fulltext` 的状态机）：它管"下一个该试哪个地址"
// （换机构代理）和"跟用户怎么说"；扩展管"从这个地址把 PDF 弄回来，弄不到就说清
// 是什么挡住了"。扩展除此之外无状态——被 Chrome 杀掉无所谓，醒来问一句 `/pending`。
//
// 唯一的本地状态是 jobId → tabId 的对应（见 OPEN_TABS），只记**开给人的那个**
// 标签页。它存在 `chrome.storage.session` 里：只在内存、随浏览器关闭消失、
// **永远不落盘也不发给服务端**（tab id 属于用户的浏览器），但能熬过 service worker
// 被回收——MV3 的 SW 闲置 30 秒就被杀，而"等人解验证码"这一段本来就要等好几分钟。
//
// **隐私边界（协议的一部分，不是实现细节）**：上报给服务端的只有
// url / title / is_pdf / has_captcha / has_password_field / has_auth_prompt /
// found_pdf_links。**不上报 cookie，不上报页面正文。** 落盘的诊断日志（dlog）守
// 同一条线，只记"走到哪一步/状态码/落地主机"。

import {
  CHALLENGE_COOKIES,
  CHALLENGE_MODES,
  CHALLENGE_PATTERNS,
  extractFromHtml,
  hostOf,
  hostnameOf,
  applyMatch,
  applyRewrite,
  reproxifiedUrl,
  runPublisherFn,
  metaPdfUrl,
  publisherRulesFor,
  matchesChallengeCookie,
  canSolveChallenge,
  shouldSolveInBackground,
  looksLikeTransientInterstitial,
  isPastProxyLogin,
  matchesChallengeDomain,
  urlFilterFor,
} from "./extract.js";

// ── 诊断日志 ────────────────────────────────────────────────────────────────
//
// **service worker 的 `console.*` 在这个环境里是看不到的。** 实测：容器里的
// Chrome 用 `--enable-logging=stderr --v=1` 起着，content script 的 console 会
// 落成 `CONSOLE` 行，但 service worker 的一条都不落。于是扩展断在哪一步只能从
// 服务端日志反推（"拿了命令却从不回报"），这是之前调不动的真正原因——不是哪
// 行代码难，是瞎的。
//
// 所以日志写进 `chrome.storage.local`：它**会落盘**到 profile 的 LevelDB
// （`<profile>/Default/Local Extension Settings/<ext-id>/*.log`，写前日志，明文），
// 容器外一条 `strings … | grep '\[ld\]'` 就能读。不开窗口、不改服务端、不用 CDP。
//
// 注意这是**调试设施，不是产品功能**：
//   · 只记"走到哪一步/状态码/落地主机"，**不记页面正文、不记 cookie**——
//     和 `/observe` 的隐私边界同一条线，日志落盘比上报更该守。
//   · 环形缓冲封顶 DLOG_MAX 条，不让它无限涨。
// ── 版本印 ──────────────────────────────────────────────────────────────────
//
// ~~每次改扩展就 +1~~ → **直接取 manifest 的 version**（改版本号本来就要改
// manifest，于是不存在"忘了同步"这件事），附在它本来就要发的 `/pending` 请求上
// （`?build=<n>`，服务端忽略未知查询参数）。于是**服务端的访问日志一眼就能看出
// 现在跑的是哪一版扩展**。
//
// 为什么非要这个：unpacked 扩展"改完文件 + 重启 Chrome"看着就该生效，实际有一堆
// 能让它静默不生效的东西——`docker cp` 写出 root:root 640 让 Chrome 读不到
// （§18.4，踩过）、pkill 没真杀掉于是老 service worker 还活着、Chrome 的 SW 脚本
// 缓存。这些的共同症状都是"行为没变"，于是人会去怀疑代码逻辑，而真相是**新代码
// 根本没上去**。我为此连判了三轮"这个修法没用"，全是假前提。
//
// 规则：解释任何一次"行为没变"之前，先看日志里的 build 号是不是你刚部署那个。
// （`?build=0.1.28` 这种形状；看到纯数字说明跑的是 2026-11-03 之前那一版。）
// ★ 从 manifest 读，**不手抄第二份**。2026-11-03 踩过：①.d 把 manifest 从
//   0.1.27 升到 0.1.28，这个常量没动，于是心跳一直自报 `?build=27`——
//   这把尺子量到的是「我有没有记得改这一行」，不是「跑的是哪一版」。
//   一个永远给同一个读数的检查，比没有检查更坏（判据要跟着它量的那一层走）。
const EXT_BUILD = chrome.runtime.getManifest().version;

const DLOG_KEY = "ld_log";
const DLOG_MAX = 300;

// **写日志本身要排队，不能并发读改写。** `dlog` 被好几条独立的异步链调用——轮询
// 循环里的每个 job、`chrome.tabs.onUpdated`/`chrome.cookies.onChanged` 这两个顶层
// 监听器——谁先谁后不由这个文件决定。`get → push → set` 中间隔着一次 `await`，
// 两条链同时写的话后写的那次会拿着"没见过对方那一行"的旧数组整个覆盖过去，刚好
// 把这条唯一的调试通道（见文件头）变成最不可靠的那一刻。排成一条链，用谁都不用
// 等锁、也不用显式解锁。
let dlogChain = Promise.resolve();

function dlog(...parts) {
  const stamp = new Date().toISOString().slice(11, 23); // HH:MM:SS.mmm，UTC
  const line = "[ld] " + stamp + " " + parts.map((p) => String(p)).join(" ");
  dlogChain = dlogChain.then(async () => {
    try {
      const stored = await chrome.storage.local.get(DLOG_KEY);
      const lines = Array.isArray(stored[DLOG_KEY]) ? stored[DLOG_KEY] : [];
      lines.push(line);
      // 从头截，留最近的——出问题要看的是最后几步。
      await chrome.storage.local.set({
        [DLOG_KEY]: lines.slice(Math.max(0, lines.length - DLOG_MAX)),
      });
    } catch (error) {
      // 日志本身不许影响正事。
    }
  });
  return dlogChain;
}

const POLL_ALARM = "ld-poll";
// 有活儿的时候用的"马上再来一次"闹钟，见 poll() 末尾那段说明。
const POLL_SOON_ALARM = "ld-poll-soon";
const POLL_PERIOD_MINUTES = 0.5;
const MAX_PDF_BYTES = 50000000; // 和服务端 features/fulltext.MAX_PDF_BYTES 一致

/** jobId -> tabId，见文件头说明。 */
const OPEN_TABS = {
  key: (jobId) => "tab:" + jobId,
  async get(jobId) {
    const stored = await chrome.storage.session.get(this.key(jobId));
    return stored[this.key(jobId)];
  },
  async set(jobId, tabId) {
    await chrome.storage.session.set({ [this.key(jobId)]: tabId });
  },
  async delete(jobId) {
    await chrome.storage.session.remove(this.key(jobId));
  },
};

/**
 * tabId -> {jobId, pattern}：**事件驱动**地盯着「去登录」开出去的那个标签页，
 * 一旦它的 URL 命中 `pattern`（host 含有这段子串）就立刻复查+收尾，不必等下一轮
 * 轮询闹钟（见 refs/extension-event-driven-watch.md，读的是 Paperpile 真实
 * `page-proxy.js` 的 `authorize()`：它用 `chrome.tabs.onUpdated` 而不是轮询）。
 *
 * ★ 存 `chrome.storage.session`，**不是** JS 变量：Paperpile 那个扩展是 MV2
 *   常驻页面，状态能放内存闭包；我们是 MV3 service worker，闲置 ~30 秒就被杀，
 *   真人走 SSO+MFA 很容易超过这个时间——状态放内存，SW 一被回收这段等待就断了，
 *   没人知道该怎么办。放 `chrome.storage.session`：SW 被杀之后，事件真的发生时
 *   Chrome 会先把这个脚本从头跑一遍（下面那两个顶层 `addListener` 自然又注册了
 *   一次），监听器就位之后才把事件派给它——不需要"记得重新挂监听器"，脚本重跑
 *   本身就会把顶层代码再跑一次；而这张表是监听器拿来"查刚才在等什么"的，必须
 *   是脚本重跑也留得住的东西。
 *
 * 没有 watch 的标签页（`pattern` 没给，走的还是老的轮询路径）查不到记录，两个
 * 监听器直接跳过——不影响没接这条快路径的其它流程（验证码「去解决」暂时还是
 * 纯轮询，见 refs 文档「范围」那一节）。
 */
const TAB_WATCHES = {
  key: (tabId) => "watch:" + tabId,
  async get(tabId) {
    const stored = await chrome.storage.session.get(this.key(tabId));
    return stored[this.key(tabId)];
  },
  async set(tabId, watch) {
    await chrome.storage.session.set({ [this.key(tabId)]: watch });
  },
  async delete(tabId) {
    await chrome.storage.session.remove(this.key(tabId));
  },
  /** 所有还在盯着的 watch，连 tabId 一起给——cookie 事件不带 tabId，要反查。 */
  async list() {
    const all = await chrome.storage.session.get(null);
    return Object.keys(all)
      .filter((k) => k.startsWith("watch:"))
      .map((k) => ({ tabId: Number(k.slice("watch:".length)), watch: all[k] }));
  },
};

/** 防同一个 service worker 里两次 `poll()` 重叠（闹钟和 poll_now 消息前后脚到）
 * 去抓同一份 `/pending` 重复处理；不同 job 之间的并发由 `pollOnce` 内部控制。 */
let busy = false;

async function settings() {
  const stored = await chrome.storage.local.get(["serverUrl", "apiToken"]);
  const serverUrl = (stored.serverUrl || "").replace(/\/+$/, "");
  return { serverUrl, apiToken: stored.apiToken || "" };
}

async function api(path, options = {}) {
  const { serverUrl, apiToken } = await settings();
  if (!serverUrl || !apiToken) {
    throw new Error("还没填服务器地址和访问令牌（点扩展图标去设置）");
  }
  const response = await fetch(serverUrl + "/api/extension/fulltext" + path, {
    ...options,
    headers: {
      Authorization: "Bearer " + apiToken,
      ...(options.headers || {}),
    },
  });
  if (!response.ok) {
    throw new Error("服务端返回 " + response.status + "：" + (await response.text()).slice(0, 200));
  }
  return response.status === 204 ? null : response.json();
}

/**
 * 推一条"有进展"消息给所有打开着我们自己网站的标签页，让它们立刻重新拉一次
 * `/fulltext/states`，不用等轮询调度器自己的下一轮（最多 15 秒退避）。
 *
 * 走 `chrome.tabs.sendMessage` + 页面上常驻的 `cs-wakeup.js`（和它本来就有的
 * 反向通道——网页点按钮喊扩展"马上查一次"——对称）。消息本身不带任何状态，
 * 只是"去问一次"的信号：真正该显示什么仍然只有 `/fulltext/states` 一个住处，
 * 这里要是把状态内容也塞进消息，等于多开一个会和它对不齐的第二住处。
 *
 * 纯锦上添花：这个标签页可能还没找到（`cs-wakeup.js` 没来得及注入/没监听），
 * `sendMessage` 失败就算了——网页自己的轮询本来就是正确的兜底，推送只是把
 * 平均延迟从几秒压到近乎即时，推不到不影响最终会不会更新。
 */
async function notifyOpenTabs() {
  const { serverUrl } = await settings();
  if (!serverUrl) {
    return;
  }
  let origin;
  try {
    origin = new URL(serverUrl).origin;
  } catch (error) {
    return;
  }
  let tabs;
  try {
    tabs = await chrome.tabs.query({ url: origin + "/*" });
  } catch (error) {
    return;
  }
  for (const tab of tabs) {
    chrome.tabs.sendMessage(tab.id, { source: "literature-digest", type: "job_progress" }).catch(() => {
      // 那个标签页上没有活着的监听器（页面还没加载完/不是文献库页），不用管。
    });
  }
}

// ── 四条原语 ──────────────────────────────────────────────────────────────

/**
 * **把一个页面开到用户眼前。这是整个扩展里唯一会创建标签页的地方。**
 *
 * 只有两种命令会走到这里：`open_visible`（去解人机验证）和 `prompt_sso`（去登录）。
 * 两者都是**用户在卡片上点了按钮之后**才下发的，所以"抢窗口"这件事是他自己要的。
 *
 * "看一眼页面"**不走这里**——那是后台 `crawlForPdf` 的事，一个标签页都不开。
 * 之前为了放隐形标签页搞了一套工作窗口机器（建窗口 / minimize / 挪到 left:4000），
 * 在 Xvfb 无窗口管理器下 minimize 本来就是 no-op，结果就是用户眼前不停弹窗。
 * 隐形标签页没了，那套机器也就整段删掉了（见计划 §18.2）。
 *
 * 开在**当前窗口**里，像用户自己按 Ctrl+T 一样——不另建窗口，这才是最不打扰的做法。
 */
async function openTab(jobId, url) {
  const existing = await OPEN_TABS.get(jobId);
  if (existing !== undefined) {
    try {
      const tab = await chrome.tabs.get(existing);
      // 已经开过了：聚焦过去就行，别再开一个。
      await chrome.windows.update(tab.windowId, { focused: true });
      await chrome.tabs.update(tab.id, { active: true });
      return tab.id;
    } catch (e) {
      await OPEN_TABS.delete(jobId); // 用户自己关掉了
    }
  }
  const tab = await chrome.tabs.create({ url, active: true });
  await OPEN_TABS.set(jobId, tab.id);
  return tab.id;
}

async function closeTab(jobId) {
  const tabId = await OPEN_TABS.get(jobId);
  await OPEN_TABS.delete(jobId);
  if (tabId !== undefined) {
    // 这条 job 不管是成功收尾还是被别处关掉，都别留着一条没人要的 watch——
    // 留着的话标签页如果被别的 job 复用了同一个 tabId（Chrome 会回收 id），
    // `onUpdated` 会把它错当成这条早就结束的 job 去触发复查。
    await TAB_WATCHES.delete(tabId);
    try {
      await chrome.tabs.remove(tabId);
    } catch (e) {
      /* 已经没了 */
    }
  }
}

const MAX_HTML_BYTES = 4 * 1024 * 1024;
const HOP_TIMEOUT_MS = 20000;
// 一条链最多几跳。实测够用：文章页 → citation_pdf_url →（Wiley 还要一次 pdfdirect
// 改写）→ 字节，三跳到头。给到 5 是留余量，同时防住规则写错导致的无限跳。
const MAX_HOPS = 5;
// 这些状态码的正文仍然有意义（"你没订阅"/"请登录"都靠它），要继续读，不算坏。
// 照 Paperpile 的 `isRestrictedStatusCode`。
const RESTRICTED_STATUS = new Set([401, 402, 403]);

// **每次调用发一条独立的 DNR 规则，用完各自删各自的**（Paperpile 固定用 id 600，
// 因为它的爬取链是严格串行的，同一时刻只有一条 fetch 在飞；我们这边 poll 循环
// 的并发 job 和顶层的 `tabs.onUpdated`/`cookies.onChanged` 监听器随时可能同时各发
// 一次 `fetchHop`，共享同一个 id 会让后下的规则在前一个请求还没落地时就被覆盖——
// 实测场景：job A 在等 host X 的响应，这时 job B 的 fetchHop 把规则改成了 host Y
// 的 Referer，A 的请求就带着错的 Referer 落地，撞上校验来源页的出版商会非确定性
// 403）。用 **session** 规则而不是 dynamic：session 规则只活在内存里，浏览器
// 一关就没；dynamic 规则会落盘，万一 service worker 在 `finally` 之前被杀，那条
// 带着旧 Referer 的规则会一直留在磁盘上影响后面所有请求。
let refererRuleSeq = 0;

/**
 * **把 Referer 真的发出去。**
 *
 * `fetch(url, {referrer})` 在这里是个空操作：按 Fetch 规范，`init.referrer` 的源和
 * 发起方的源不同就被降级成 `client`，而我们是从 `chrome-extension://…` 的 service
 * worker 发跨源请求，于是 Referer 一个字节都不发（2026-10-13 用回显服务器实测确认：
 * 第二跳的请求头里只有 Host/Connection/User-Agent/Accept/Accept-Encoding/
 * Accept-Language/Cookie）。`Referer` 又是 forbidden header，`headers` 里也设不了。
 *
 * 唯一的办法是 declarativeNetRequest 的 `modifyHeaders`——这正是 Paperpile 的做法
 * （它的 `fetchSimple` 里同样是先 `headers.set("referer", …)`（会被丢），**再**下一条
 * DNR 规则补上真正生效的那一刀）。
 *
 * 返回下成的规则 id（调用方在 `finally` 里删这一个 id），没下成就返回 `null`。
 */
async function setReferrerRule(url, referrer) {
  if (!referrer) {
    return null; // 第一跳没有来源页，正常
  }
  if (!chrome.declarativeNetRequest) {
    // **这不是"浏览器不支持"，多半是权限没真授予。** 注入式安装的扩展用的是注入
    // 那一刻的权限快照，manifest 里新加的权限不会自动生效（见 deploy_permissions.py）。
    await dlog("DNR 不可用：chrome.declarativeNetRequest 是", typeof chrome.declarativeNetRequest);
    return null;
  }
  refererRuleSeq += 1;
  const ruleId = refererRuleSeq;
  try {
    await chrome.declarativeNetRequest.updateSessionRules({
      addRules: [
        {
          id: ruleId,
          action: {
            type: "modifyHeaders",
            requestHeaders: [{ header: "referer", value: referrer, operation: "set" }],
          },
          // service worker 发出去的 fetch 在 DNR 眼里是 xmlhttprequest。
          condition: { urlFilter: urlFilterFor(url), resourceTypes: ["xmlhttprequest"] },
        },
      ],
    });
    return ruleId;
  } catch (error) {
    await dlog("下发 Referer 规则失败", (error && error.message) || String(error));
    return null;
  }
}

async function clearReferrerRule(ruleId) {
  if (ruleId === null || ruleId === undefined) {
    return;
  }
  try {
    await chrome.declarativeNetRequest.updateSessionRules({
      removeRuleIds: [ruleId],
    });
  } catch {
    // 删不掉也不要紧：浏览器关掉 session 规则就没了，不会像 dynamic 规则那样落盘。
  }
}

/**
 * 一跳：把一个地址取回来，**同时**拿到"这是不是 PDF 的字节"和"如果是 HTML，正文
 * 说了什么"。
 *
 * 这是整个设计的支点，照 Paperpile 的 `fetchClient.fetch` 抄的——它一次请求就给出
 * `{response, bodyBlob, bodyText}`。这两件事本来就是同一次请求的两种读法；上一版
 * 把它拆成 `observe` 和 `fetch` 两条命令、两次请求、中间还穿一次服务端编排。
 *
 * `credentials: "include"` + `host_permissions` 让这次请求带上 profile 里的 cookie
 * （机构代理会话、出版商登录态都在里面），所以拿到的和在浏览器里打开是同一份。
 *
 * 省一点：PDF 可能有几十 MB，没必要整份解码成文本。先取头 1 KB 看签名，是 PDF 就
 * 不解码正文了。
 *
 * **不抛异常**：失败回 `{ok:false, error}`，由 `crawlForPdf` 累积进 errors 集合。
 */
async function fetchHop(url, referrer) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), HOP_TIMEOUT_MS);
  // referrer 全链路透传。**不是可选项**：很多出版商的 PDF 链接会校验来源页，
  // 少这一项就被当成盗链挡掉。但**不能靠 `init.referrer`**，见 `setReferrerRule`。
  const refererRuleId = await setReferrerRule(url, referrer);
  try {
    const init = {
      credentials: "include", // 带 profile 里的 cookie：代理会话、出版商登录态
      redirect: "follow",
      signal: abort.signal,
    };
    const response = await fetch(url, init);
    const contentType = response.headers.get("content-type") || "";
    const blob = await response.blob();

    const head = await blob.slice(0, 1024).text();
    const isPdf = head.startsWith("%PDF-") || contentType.includes("application/pdf");
    if (isPdf) {
      return { ok: true, response, isPdf: true, blob, bodyText: "" };
    }
    return {
      ok: true,
      response,
      isPdf: false,
      blob,
      bodyText: (await blob.text()).slice(0, MAX_HTML_BYTES),
    };
  } catch (error) {
    // 超时走的也是这里（AbortError）。**超时不是优化，是硬性要求**：MV3 的 service
    // worker 挂在 in-flight fetch 上最多活 5 分钟，之后连 fetch 一起被杀——既不
    // 上报也不排下一次闹钟，整个扩展假死且一点动静都没有（实测踩过）。
    return { ok: false, error: (error && error.message) || "fetch failed" };
  } finally {
    clearTimeout(timer);
    await clearReferrerRule(refererRuleId);
  }
}

// 一条链里最多替人解几次挑战。Paperpile 用的是 5。封顶是必须的：解不掉的话每次都
// 开一个标签页、等一个超时，没有上限就会一直耗下去。
const MAX_CHALLENGE_SOLVES = 5;
const CHALLENGE_SOLVE_TIMEOUT_MS = 25000;

// ── 「这家解不开」的记忆 ──────────────────────────────────────────────────────
//
// 上面那个封顶只管**一条链之内**。跨任务的浪费它拦不住：science.org 直取永远是
// 403 + 非交互式 Cloudflare，而那道关在这个 profile 上**根本解不开**（代理那条路
// 才通）。于是每一篇 Science 都要先白等 25 秒超时，然后才换代理——实测 job 193
// 的 31 秒里 25 秒花在这上面。
//
// 所以记一笔：某个主机上自动解挑战失败过，这个浏览器会话里就不再为它等那 25 秒，
// 直接回报 BLOCKED 让服务端换代理。
//
// 这张表存在**模块级 JS 变量**里，不是 `chrome.storage.session`：它只是一个性能
// 优化（省掉白等的 25 秒），不是正确性所需的状态——service worker 被回收重启的话
// 顶多是"下一个撞上这家的 job 重新白等一次 25 秒再记住"，退化到没有这张表时的
// 行为，不是 bug。换成模块变量换来的是**读写不用跨 await、天然不会有并发更新
// 互相覆盖**：这张表原来存在 `chrome.storage.session` 时是 `get → 改 Set →
// set` 三步中间夹着 `await`，poll 循环的并发 job 和 `cookies.onChanged` 监听器
// 真的会同时摸这张表，后写的那次会拿着"没见过对方刚加的那个 host"的旧 Set 整个
// 覆盖过去——相当于白白把前一个 job 刚记住的"这家没救"又忘掉了。
//
// 随浏览器关闭消失——这件事本来就不该长期记住：清关 cookie 过期了、用户换了
// 网络、Cloudflare 改了策略，都可能让原来解不开的变成解得开，记一辈子就等于
// 永久放弃自动解挑战，那是比白等 25 秒更坏的结果（模块变量天然满足这一条，
// SW 进程本身就不会比浏览器活得更久）。
//
// Paperpile 有同一枚硬币的另一面（`challengeSolvedUrls`，**成功**去重），
// 没有失败记忆——它没有我们这条"换机构代理"的退路，失败了也只能下次再试。
const challengeHopelessHosts = new Set();

function rememberChallengeHopeless(host, hopeless) {
  if (!host) {
    return;
  }
  if (hopeless) {
    challengeHopelessHosts.add(host);
  } else {
    challengeHopelessHosts.delete(host);
  }
}

/**
 * **替用户把一次非交互式挑战解掉：开一个后台标签页，等清关 cookie 落地。**
 *
 * 为什么必须用标签页：挑战是一段要**真渲染器**跑的 JS，service worker 里的 fetch
 * 只会拿回那张挑战页本身。跑完浏览器会在那个域上写下一条 cookie（Cloudflare 是
 * `cf_clearance`），之后同一个 profile 的后台 fetch 就通了——这正是 §18.8 里
 * `open_visible` "挑战自己过了"的真正原因，当时没认出来是这个机制。
 *
 * 和 `openTab` 的区别（两者都建标签页，但语义完全相反，不要合并）：
 *   · `openTab`  —— 开给**人**看的，`active: true`，用户点过按钮才开，留在那儿等他操作；
 *   · 这里       —— 开给**浏览器**跑 JS 的，`active: false`（后台、不抢焦点），
 *                   拿到 cookie 或超时就立刻关掉，用户基本察觉不到。
 *
 * 等的信号是 **cookie 落地**，不是"页面加载完"——挑战页加载完的时候还在转圈呢。
 *
 * 回 true = 解掉了，调用方应该原地重试这一跳。
 */
async function solveChallengeInTab(url, type) {
  const entry = CHALLENGE_COOKIES[type];
  let tabId;
  let onCookie;
  let timer;
  try {
    const tab = await chrome.tabs.create({ url, active: Boolean(entry && entry.focus) });
    tabId = tab.id;
    await dlog("后台解挑战", type, hostOf(url), "标签页", tabId);
    return await new Promise((resolve) => {
      const host = hostnameOf(url); // cookie 的 domain 不带端口
      onCookie = (change) => {
        if (change.removed) return;
        if (
          matchesChallengeDomain(host, change.cookie.domain) &&
          matchesChallengeCookie(type, change.cookie.name)
        ) {
          resolve(true);
        }
      };
      chrome.cookies.onChanged.addListener(onCookie);
      timer = setTimeout(() => resolve(false), CHALLENGE_SOLVE_TIMEOUT_MS);
    });
  } catch (error) {
    await dlog("后台解挑战失败", (error && error.message) || String(error));
    return false;
  } finally {
    if (onCookie) chrome.cookies.onChanged.removeListener(onCookie);
    if (timer !== undefined) clearTimeout(timer);
    if (tabId !== undefined) {
      // 成败都关掉——这个标签页不是开给人看的。
      try {
        await chrome.tabs.remove(tabId);
      } catch (e) {
        /* 已经没了 */
      }
    }
  }
}

/**
 * 要人动手的那种挑战（`mode === INTERACTIVE`），但清关 cookie 这次恰好已经
 * 有效（比如前面刚解过一次、还没过期）——开一个隐形标签页试一次，cookie 有效
 * 的话它应该会自己导航过关、落到最终地址，直接把字节取回来，不用弹给人看。
 *
 * 和 `solveChallengeInTab` 的区别：那边等的是"cookie 从无到有"这个**变化**
 * （`chrome.cookies.onChanged`），这里 cookie 本来就在，不会再有"变化"事件可等，
 * 只能等标签页**自己导航**。
 *
 * ★ **过关往往不是一跳到底，是一串重定向**（实测：`pdfft` → 带着
 *   `crasolve=1&r=…&ts=…` 的 `pdfft` → 真正的下载地址）。只试第一次跳转到的
 *   地址会撞见半路上的中间页——这一页也是`pdfft`，只是多了几个参数，不是
 *   PDF。所以这里**每见到一次新地址就试一次取字节**，不是只试最后一次或第
 *   一次；哪一跳试出了真字节就直接用那一跳。
 *
 * 回 `{kind:"pdf", blob, url}` = 真的解决了；回 `null` = 没能这样解决（cookie
 * 没真生效，或者这次确实需要人），调用方退回"弹给人看"那条路，不是失败。
 */
async function trySolveInteractiveWithExistingClearance(url, type) {
  const host = hostnameOf(url);
  const already = (await chrome.cookies.getAll({})).some(
    (c) => matchesChallengeDomain(host, c.domain) && matchesChallengeCookie(type, c.name)
  );
  if (!already) {
    return null;
  }
  let tabId;
  try {
    const tab = await chrome.tabs.create({ url, active: false });
    tabId = tab.id;
    let lastSeen = url;
    for (let i = 0; i < 25; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 300));
      let liveUrl;
      try {
        liveUrl = (await chrome.tabs.get(tabId)).url;
      } catch (error) {
        return null; // 标签页没了
      }
      if (!/^https?:\/\//.test(liveUrl || "") || liveUrl === lastSeen) {
        continue; // 还没跳到下一跳，接着等
      }
      lastSeen = liveUrl;
      const result = await fetchHop(liveUrl, url);
      if (result.ok && result.isPdf) {
        return { kind: "pdf", blob: result.blob, url: liveUrl };
      }
      // 这一跳不是终点，标签页大概率还会继续跳，接着等下一次变化
    }
    return null; // 7.5 秒内这条链都没跳出真字节，这次大概率真的需要人
  } finally {
    if (tabId !== undefined) {
      try {
        await chrome.tabs.remove(tabId);
      } catch (error) {
        /* 已经没了 */
      }
    }
  }
}

// 认证中间页最多跑多久。会话活着时几秒就跳完；到点还没过去就关掉，照常取一次上报，
// 要不要再试、算不算没登录由服务端数着。
const PROXY_SETTLE_TIMEOUT_MS = 15000;
const PROXY_SETTLE_POLL_MS = 500;

/** 同一时刻只开一个认证标签页：代理会话是整个 profile 共享的，并发的几条 job
 * 等同一个结果就够了，各开一个只会让几次 SAML 往返互相打架。 */
let proxySettling = null;

/**
 * **让代理的认证中间页在真渲染器里跑完。**
 *
 * `Shibboleth Authentication Request` 靠页面脚本自己往下跳，后台 fetch 只会原样
 * 拿回这一页。开一个后台标签页（`active: false`，不抢焦点），等它落到改写过的
 * 代理主机上或者超时，然后关掉。这里不下任何结论——调用方接着照常取一次。
 */
function settleProxyLogin(loginUrl) {
  if (!proxySettling) {
    proxySettling = runProxySettle(loginUrl).finally(() => {
      proxySettling = null;
    });
  }
  return proxySettling;
}

async function runProxySettle(loginUrl) {
  let tabId;
  try {
    tabId = (await chrome.tabs.create({ url: loginUrl, active: false })).id;
    await dlog("代理认证中间页，开后台标签页跑完它", tabId);
    for (let waited = 0; waited < PROXY_SETTLE_TIMEOUT_MS; waited += PROXY_SETTLE_POLL_MS) {
      await new Promise((resolve) => setTimeout(resolve, PROXY_SETTLE_POLL_MS));
      const tab = await chrome.tabs.get(tabId);
      if (tab.status === "complete" && isPastProxyLogin(tab.url, loginUrl)) {
        await dlog("代理认证过了", hostOf(tab.url));
        return;
      }
    }
    await dlog("代理认证标签页到点还没过去");
  } catch (error) {
    await dlog("代理认证标签页出错", (error && error.message) || String(error));
  } finally {
    if (tabId !== undefined) {
      try {
        await chrome.tabs.remove(tabId);
      } catch (e) {
        /* 已经没了 */
      }
    }
  }
}

// ── 挑战页恢复：唯一入口是 `recoverFromChallenge`，下面这几个都是它的零件 ──
//
// **这一整块是 2026-12-08 从"打补丁"改成"理顺"的结果**——原来同一套"搬 cookie
// 再 fetch，必要时先让真实导航跑一遍"的逻辑在三个调用处（`open_visible` 的
// 快路径、`cookies.onChanged`、`awaiting_resume` 的定期重爬）各写了一份，改一处
// 漏改另一处的风险一直都在。现在改成**只有一份判定逻辑**（`recoverFromChallenge`），
// 三个调用处只负责"什么时候该叫它、手里有没有现成标签页"。
//
// 根因链（都是这次实测挖出来的，不是设计推演）：
// 1. **Cloudflare 这类挑战，后台 fetch 和真实导航是两件分开判定的事**：用户在
//    可见标签页里解完 Cloudflare 的 "Just a moment..."，标签页上看到的是真实
//    PDF；但扩展背着他重爬发出的 `fetch(url, {credentials:"include"})` 连续
//    6 次都原样拿回同一张挑战页（job 6/5831 事故）。
// 2. 第一版以为是"要不要走真实导航"的问题，加了背景标签页等它过关——**这一步
//    本身有效**（dlog 真的看到"挑战页过了"），但**紧接着的 fetch 依然 403**。
// 3. 查 Paperpile 真实代码（`/root/ld2-tenancy/refs/
//    paperpile-extension-reverse-engineering.md` 第 155-171 行）才挖到真正
//    根因：Chrome 的分区 cookie（CHIPS）——真实导航落下的清关 cookie 存在
//    "顶层站点 = 那个网站自己"这个分区里，扩展 `fetch()` 的顶层站点是扩展
//    本身，天生读的是**默认（未分区）分区**，看不到那一份。Paperpile 自己在
//    解谜 tab 判定 `"solved"` 之后会先调 `copyPartitionedCookiesForUrl(url)`
//    再重试 fetch，不是靠"再开一个标签页"或者"再 fetch 一次"解决的。
// 4. 补了"搬 cookie"这一步后，实测又踩到第二层：**Cloudflare 每过一次关就
//    重签一次清关 cookie，旧值作废**——只在"刚过关那一刻"搬一次，等真正重试
//    fetch 时搬过去的可能已经是旧值。所以搬 cookie 必须紧贴在每一次 fetch
//    **之前**做，不能只做一次。
// 5. 另有一个纯 UX 事故：第一版不管三七二十一都开一个新的背景标签页去走真实
//    导航，而 `awaiting_resume` 这条路本来就有一个用户正在盯着解验证码的可见
//    标签页——于是用户眼前出现了两份一样的 Cloudflare 验证码。**手里已经有
//    标签页就原地等它，没有才自己开一个**，这条规则和文件头 1143-1146 行"别
//    乱开新窗口"的教训是同一类。

// 等真实导航把挑战页跑过去，最多等这么久（原地等现成标签页、或自己开一个
// 背景标签页，两条路共用同一个超时和轮询间隔）。
const CHALLENGE_SETTLE_TIMEOUT_MS = 20000;
const CHALLENGE_SETTLE_POLL_MS = 500;

/** 标题看起来还停在挑战页上——复用 `extract.js` 判"正文是不是挑战页"那张词表，
 * 不另起一张（文件头的教训：两份判据必然漂移）。 */
function looksLikeChallengeTitle(title) {
  return CHALLENGE_PATTERNS.some((re) => re.test(String(title || "")));
}

/**
 * 把 `url` 分区 cookie 里现在最新的那份，原样搬一份到扩展 `fetch()` 能读到的
 * **默认（未分区）分区**。每次要重试 fetch 之前都要调用这个——不是只调一次
 * （见本节头注释第 4 点：Cloudflare 每过一次关就重签一次清关 cookie，旧值
 * 立刻作废，这个函数的职责就是"保证扩展手里永远是最新那份"）。
 */
async function copyPartitionedCookiesForUrl(url) {
  let topLevelSite;
  try {
    topLevelSite = new URL(url).origin;
  } catch (error) {
    return 0;
  }
  let partitioned;
  try {
    partitioned = await chrome.cookies.getAll({ url, partitionKey: { topLevelSite } });
  } catch (error) {
    // 这个 Chrome 版本/这个 cookie 压根没分区——没什么可搬的，不算错误。
    await dlog("读分区 cookie 失败（可能本来就没分区）", (error && error.message) || String(error));
    return 0;
  }
  let copied = 0;
  for (const cookie of partitioned) {
    try {
      const scheme = cookie.secure ? "https://" : "http://";
      await chrome.cookies.set({
        url: scheme + cookie.domain.replace(/^\./, "") + cookie.path,
        name: cookie.name,
        value: cookie.value,
        domain: cookie.domain,
        path: cookie.path,
        secure: cookie.secure,
        httpOnly: cookie.httpOnly,
        sameSite: cookie.sameSite,
        expirationDate: cookie.expirationDate,
        // 不传 partitionKey：写进**默认（未分区）分区**——扩展 `fetch()` 读的就是这一份。
      });
      copied += 1;
    } catch (error) {
      await dlog("搬分区 cookie", cookie.name, "失败", (error && error.message) || String(error));
    }
  }
  if (copied) {
    await dlog("搬了", copied, "条分区 cookie 到默认分区", hostOf(url));
  }
  return copied;
}

/**
 * 原地等一个**已经存在**的标签页自己走出挑战页——不创建、不关闭任何标签页。
 * 给"这条 job 已经有一个可见标签页"（`open_visible` 开的那个）的场景用。
 */
async function waitForTabChallengeToClear(tabId, timeoutMs) {
  for (let waited = 0; waited < timeoutMs; waited += CHALLENGE_SETTLE_POLL_MS) {
    let tab;
    try {
      tab = await chrome.tabs.get(tabId);
    } catch (error) {
      return false; // 标签页没了
    }
    if (tab.status === "complete" && !looksLikeChallengeTitle(tab.title)) {
      return true;
    }
    await new Promise((resolve) => setTimeout(resolve, CHALLENGE_SETTLE_POLL_MS));
  }
  return false;
}

/** 同一个地址同一时刻只开一个背景标签页去"跑一遍真实导航"，别让并发调用
 * 各开一个互相打架。只给**没有现成标签页**的场景用（见 `recoverFromChallenge`）。 */
const challengeSettling = new Map();

async function openHiddenTabAndWaitForChallengeClear(url) {
  if (challengeSettling.has(url)) {
    return challengeSettling.get(url);
  }
  const promise = runHiddenTabChallengeSettle(url).finally(() => challengeSettling.delete(url));
  challengeSettling.set(url, promise);
  return promise;
}

async function runHiddenTabChallengeSettle(url) {
  let tabId;
  try {
    tabId = (await chrome.tabs.create({ url, active: false })).id;
    await dlog("没有现成标签页，开一个背景标签页跑一次真实导航", tabId, url);
    const cleared = await waitForTabChallengeToClear(tabId, CHALLENGE_SETTLE_TIMEOUT_MS);
    await dlog(cleared ? "背景标签页过了挑战页" : "背景标签页到点还没过去", hostOf(url));
    return cleared;
  } catch (error) {
    await dlog("背景标签页出错", (error && error.message) || String(error));
    return false;
  } finally {
    if (tabId !== undefined) {
      try {
        await chrome.tabs.remove(tabId);
      } catch (e) {
        /* 已经没了 */
      }
    }
  }
}

/**
 * **挑战页恢复的唯一入口。** 三个调用处（`open_visible` 的"清关 cookie 已经在
 * 那儿了"快路径、`cookies.onChanged`、`awaiting_resume` 的定期重爬）全部改成
 * 调这一个函数，不再各自写一份"搬 cookie / 等真实导航 / 再 fetch"。
 *
 * @param job - {job_id, title}
 * @param url - 要取字节的地址
 * @param existingTabId - 这条 job 已经有的可见标签页 id；没有就传 `undefined`
 *   （纯后台链路，比如第一次 `open_hidden` 还没轮到人出场）。
 * @returns `crawlAndReport` 的返回值：`{status: "uploaded"|"reported", observation}`
 */
async function recoverFromChallenge(job, url, existingTabId) {
  await copyPartitionedCookiesForUrl(url);
  let outcome = await crawlAndReport(job, url);
  if (outcome.status === "uploaded" || !looksLikeChallengeTitle(outcome.observation && outcome.observation.title)) {
    return outcome; // 成了，或者挡路的根本不是挑战页（不归这个函数管）
  }
  // 还是撞在挑战页上：让真实导航再跑一次。有现成标签页就原地等它（别让用户
  // 看见第二份一样的验证码），没有才自己开一个背景标签页。
  if (existingTabId !== undefined) {
    await waitForTabChallengeToClear(existingTabId, CHALLENGE_SETTLE_TIMEOUT_MS);
  } else {
    await openHiddenTabAndWaitForChallengeClear(url);
  }
  await copyPartitionedCookiesForUrl(url);
  return crawlAndReport(job, url);
}

/**
 * **取一页，并把"这一页长什么样"记下来。规则路径和通用兜底共用这一个。**
 *
 * 一个地址一次爬取里**只取一次**（`state.pages` 缓存）。这不是优化而是必需：
 * 一家出版商有好几条 rule，它们大多从同一张文章页出发（Paperpile 自己是每条
 * rule 重新取一遍的），不缓存的话 3 条规则就打人家 3 次。
 *
 * 顺带包了三件已经踩出来的事，所以两条路径都不会漏掉：
 *   · 非交互式挑战自己解掉，解完**原地重取**（见 CHALLENGE_HOPELESS_KEY 那段）；
 *   · 403/401/402 的正文照样读进来（= Paperpile 的 `isRestrictedStatusCode`）——
 *     "你没订阅"、"人机验证"这些话正写在那上面；
 *   · 每一眼都更新 `state.lastObservation`，没拿到字节时它就是回报给服务端的东西。
 *
 * 回 `{ok:false}` = 这一页取不到/坏了；`{ok:true, isPdf:true, blob, url}` = 字节在手；
 * `{ok:true, isPdf:false, url, bodyText, observation}` = 是张网页。
 */
async function visitPage(url, referrer, state) {
  if (state.pages.has(url)) {
    return state.pages.get(url);
  }
  let page = { ok: false };
  // 最多两次：第二次只在"刚替它解掉一次挑战"之后发生。
  for (let attempt = 0; attempt < 2; attempt += 1) {
    state.fetches += 1;
    const seq = state.fetches;
    const result = await fetchHop(url, referrer);
    if (!result.ok) {
      await dlog("第", seq, "次取失败", result.error, url);
      state.errors.add("FETCH_FAILED");
      break;
    }
    const { response, isPdf, blob, bodyText } = result;
    const landed = response.url || url;

    if (isPdf) {
      await dlog("第", seq, "次取", response.status, landed, "→ 是 PDF，", blob.size, "字节");
      if (blob.size > MAX_PDF_BYTES) {
        state.errors.add("TOO_LARGE");
        break;
      }
      page = { ok: true, isPdf: true, blob, url: landed };
      break;
    }

    if (!response.ok && !RESTRICTED_STATUS.has(response.status)) {
      await dlog("第", seq, "次取", response.status, hostOf(landed), "→ 坏了，停");
      state.errors.add("HTTP_" + response.status);
      break;
    }

    // 把 response 一起交进去：挑战识别要看状态码和响应头（Cloudflare 的
    // `cf-mitigated: challenge` + 403），光看正文分不出交互与否。
    const observation = extractFromHtml(bodyText, landed, response);
    state.lastObservation = observation;
    // 带上完整落地地址：不然日志里只有主机名，一条链上 `/doi/pdf/` 和
    // `/doi/pdfdirect/` 长得一模一样，看不出在哪儿打转（§20 那个振荡就是因为
    // 日志里看不见地址，查了两轮才定位）。dlog 只落在本地 profile，不经服务端。
    await dlog(
      "第", seq, "次取", response.status, landed,
      "| 候选", observation.found_pdf_links.length,
      "| 验证码", observation.has_captcha,
      "| 要登录", observation.has_auth_prompt
    );

    // **非交互式的挑战自己解掉，不打扰人。** 只有真要人点那个方框的（interactive）
    // 才回报 BLOCKED、让卡片上出按钮。这是 §18.11 从 Paperpile 学到的那一条：
    // 把所有挑战一视同仁地推给用户，就是"非常不顺滑"的根。
    // ★ `canSolveChallenge` 这道闸是 ②.c 加的：词表检测器认出"这是一道关"但**不知道
    //   是哪一家**（`challenge_type: null`），而 `solveChallengeInTab` 靠
    //   `CHALLENGE_COOKIES[type]` 才知道等哪条清关 cookie——表里没有就永远等不到，
    //   白耗一整个超时 × 每一篇。认不出的那种直接交回给人（卡片上出「去解决」）。
    if (
      shouldSolveInBackground({
        attempt,
        mode: observation.challenge_mode,
        type: observation.challenge_type,
        solveCount: state.solveCount,
        maxSolves: MAX_CHALLENGE_SOLVES,
      })
    ) {
      const host = hostnameOf(landed);
      if (challengeHopelessHosts.has(host)) {
        await dlog(host, "上的", observation.challenge_type, "之前就没解开，不等了");
      } else {
        state.solveCount += 1;
        const solved = await solveChallengeInTab(landed, observation.challenge_type);
        rememberChallengeHopeless(host, !solved);
        if (solved) {
          continue; // 带着刚拿到的清关 cookie 再取一次
        }
        await dlog("后台没解开", observation.challenge_type, "交回给人");
      }
    } else if (
      attempt === 0 &&
      observation.challenge_mode === CHALLENGE_MODES.INTERACTIVE &&
      canSolveChallenge(observation.challenge_type)
    ) {
      // 要人动手的那种，但清关 cookie 这次可能早就有效了（比如上一篇刚解过
      // 同一家）——试一次隐形标签页，成了就直接用这份字节，不弹按钮麻烦人；
      // 没成就是真的需要人，退回下面"has_captcha"那条老路。
      //
      // ⛔ 2026-11 中旬一度对 ElsevierCra 禁用过这条路（当时理由见 extract.js
      // 的 CHALLENGE_COOKIES 表里 ElsevierCra 条目的注释），按用户 2026-11-24
      // 的要求撤回：这家在清关 cookie 有效期内本来就能这样自动成功，禁用的那个
      // 理由（§96）测的是另一件事（原地重取同一个还没跳转的地址），不能套到
      // "等标签页自己跳转、取跳转后的新地址"这条机制上。
      const solved = await trySolveInteractiveWithExistingClearance(landed, observation.challenge_type);
      if (solved) {
        await dlog("清关 cookie 已经有效，隐形标签页自己过了关，不用麻烦人");
        page = { ok: true, isPdf: true, blob: solved.blob, url: solved.url };
        break;
      }
    }

    // ★ 瞬时反爬中间页：**原地重试一次**，不解、不惊动人（②.e）。
    //   排在挑战那一段**之后**：挑战页也是薄的，但它 has_captcha=true，
    //   `looksLikeTransientInterstitial` 看到就会回 false，两条路不会抢。
    //   复用的就是这个循环本来的第二跳（`attempt < 2`），不新开重试机制。
    if (attempt === 0 && looksLikeTransientInterstitial(observation)) {
      await dlog("空白中间页，原地重试一次", hostOf(landed));
      continue;
    }

    if (observation.has_captcha) {
      // 要人点的那种、后台没解开的、或者只认出"是一道关"但不知道是哪一家的。
      if (observation.challenge_mode === CHALLENGE_MODES.INTERACTIVE) {
        // 要人点的那种（`ElsevierCra` 实测属于这一类，§96）：说实话，别说成
        // "不知道等哪条 cookie"——我们知道是哪条，只是知道了也没用。
        await dlog("认出", observation.challenge_type, "——这一家要真人手势，后台不试，交回给人");
      } else if (observation.challenge_mode && !canSolveChallenge(observation.challenge_type)) {
        await dlog("认出是一道关但不知道等哪条 cookie，交回给人", observation.challenge_mode);
      }
      state.errors.add("BLOCKED");
    }
    page = { ok: true, isPdf: false, url: landed, bodyText, observation };
    break;
  }
  // ★ **请求地址和落地地址都记一份。** 只记请求地址的话，`doi.org/<doi>` 取完
  // 落在 `www.science.org/...`，下一步（选完规则、或者兜底从落地页起步）拿落地
  // 地址来要，就是一次 cache miss——同一张页白取两遍。实测 job 206 的"第 1 次取"
  // 和"第 2 次取"是同一个地址，就是这么来的。
  state.pages.set(url, page);
  if (page.ok && page.url && page.url !== url) {
    state.pages.set(page.url, page);
  }
  return page;
}

/**
 * **按出版商的步骤链取 PDF**（= Paperpile 的 `executeStep` 链）。
 *
 * 一条 rule = **一次独立尝试**，按表里的顺序试，第一个取到字节的赢；某一步算不出
 * 下一跳就整条放弃、换下一条。这和通用兜底那条"滚雪球式一路往下扫"是两种不同的
 * 东西，区别见 publisher_rules.js 的头注释。
 *
 * 取到了回 `{ok:true,isPdf:true,blob,url}`，没取到回 null（调用方接着走兜底）。
 */
async function crawlByRules(startUrl, state) {
  const publishers = publisherRulesFor(startUrl);
  const chains = [];
  publishers.forEach((publisher) => {
    (publisher.rules || []).forEach((rule) => chains.push({ publisher: publisher.name, steps: rule.steps }));
  });
  if (!chains.length) {
    return null;
  }
  await dlog("认出", publishers.map((p) => p.name).join("/"), "，按规则试", chains.length, "条");

  let index = 0;
  for (const chain of chains) {
    index += 1;
    let url = startUrl;
    let referrer = "";
    let dead = false;
    for (const step of chain.steps) {
      if (step.rewrite) {
        // 纯改写，**一次请求都不发**。算不动就是这条规则不适用。
        const next = applyRewrite(url, step.rewrite);
        if (!next) {
          dead = true;
          break;
        }
        url = next;
        continue;
      }
      // meta / match 都要正文 → 取一次（同一个地址有缓存）。
      const page = await visitPage(url, referrer, state);
      if (!page.ok) {
        dead = true;
        break;
      }
      if (page.isPdf) {
        return page; // 这一步要的正文自己就是 PDF，不用往下走了
      }
      const raw = step.meta
        ? metaPdfUrl(page.bodyText, page.url)
        : step.fn
        ? runPublisherFn(step.fn, page.bodyText, page.url)
        : applyMatch(page.bodyText, step.match, page.url);
      if (!raw) {
        dead = true;
        break;
      }
      // ★★ 从**页面内容**算出来的地址要重新套回代理（⑤.c）。
      //
      //   不做这一下的后果（⑤.a 实测）：Elsevier 跳板页里那个 `redirectURL` 是
      //   URL 编码的，EZproxy 的链接改写器漏掉了它，于是值仍然是裸的
      //   `https://www.sciencedirect.com/…`——跟着它走就**跳出代理域 = 没权限**。
      //   「一条 job 换到代理之后一直走代理」这条铁律在服务端由
      //   `_current_target_url` 守着，扩展这边原来没人守。
      //   `reproxifiedUrl` 在当前跳不在代理域上时原样返回，所以直取路径不受影响。
      const next = reproxifiedUrl(raw, page.url);
      referrer = page.url;
      url = next;
    }
    if (dead) {
      await dlog("规则", index, "走不通");
      continue;
    }
    // 走完所有步骤，手里是一个地址——取它，是 PDF 就赢了。
    await dlog("规则", index, "算出", url);
    const final = await visitPage(url, referrer, state);
    if (final.ok && final.isPdf) {
      await dlog("规则", chain.publisher, "命中");
      return final;
    }
  }
  return null;
}

/**
 * **爬取一篇文章的 PDF：整条链在 service worker 里走完，一个标签页都不开。**
 *
 * 两条路，按顺序：
 *
 *   1. **出版商的步骤链**（`crawlByRules`）。认出是哪一家就按它那几条固定规则走，
 *      `rewrite` 那种连请求都不用发。这是 Paperpile 的做法。
 *   2. **通用兜底**：取一页 → 扫出所有像 PDF 的链接 → 取第一个没走过的 → 再扫。
 *      表里没有这家、或者规则都没走通时用。我们原来只有这一条，它的两个毛病
 *      （在互相指的两个地址之间来回弹 / 有些站点的 PDF 链接压根不在
 *      `citation_pdf_url` 里）正是加第 1 条的理由，见 publisher_rules.js 头注释。
 *
 * 返回二者之一：
 *   · `{ kind:"pdf", blob, url }`              —— 字节已在手
 *   · `{ kind:"stuck", observation, errors }`  —— 没拿到，`observation` 是最后一眼
 *     看到的东西（交给服务端那棵决策树：换代理 / 叫人登录 / 写"没找到"）
 *
 * `errors` 是累积集合而不是抛异常——Paperpile 的 `encounteredErrors` 同样如此。
 * 一条链上可能既撞过付费墙又超时过，最后要一起回报，不能第一个就炸出去。
 */
async function crawlForPdf(startUrl) {
  const state = {
    errors: new Set(),
    pages: new Map(), // 地址 → 那一页（一次爬取里同一个地址只取一次）
    lastObservation: null,
    solveCount: 0, // 这一条链里替人解了几次挑战
    fetches: 0, // 只为日志里那个"第 N 次取"
  };

  // ★ **先取一次起始页，再选规则。**
  //
  // `startUrl` 几乎从来不是出版商的地址：直取那一遍是 `https://doi.org/<doi>`，
  // 换代理那一遍是 `http://proxy.library.vanderbilt.edu/login?url=…`。拿它去匹配
  // 出版商表**永远匹配不上**（第一版就是这么写的，规则引擎上线后一次都没触发，
  // 实测 job 203 照旧走了 5 次取）。取一次拿到落地地址，规则才有东西可认——而且
  // 这一页进了 `state.pages` 缓存，规则路径再要它是白拿，不多打一次人家。
  //
  // Paperpile 不需要这一步，因为它手里本来就有文章页地址；它的 `fn:"Atypon"` 里
  // 那句 `if (!DOI_RE.test(url) || /doi\.org\//i.test(url)) { fetch 一次取落地 }`
  // 就是同一个问题的局部解法。
  const first = await visitPage(startUrl, "", state);
  if (first.ok && first.isPdf) {
    return { kind: "pdf", blob: first.blob, url: first.url };
  }
  const entry = first.ok ? first.url : startUrl;

  if (first.ok && !first.observation.has_captcha) {
    const byRules = await crawlByRules(entry, state);
    if (byRules) {
      return { kind: "pdf", blob: byRules.blob, url: byRules.url };
    }
  }

  // ── 通用兜底 ──────────────────────────────────────────────────────────────
  // `visited` 和 `state.pages` 是两回事：前者是**这一条兜底链**上走过的地址
  // （用来判成环、挑没走过的候选），后者是整次爬取的取页缓存（规则路径取过的
  // 页在这里面，兜底再碰到就是白拿，不多打一次人家）。
  const visited = new Set();
  let url = entry;
  let referrer = "";

  for (let hop = 0; hop < MAX_HOPS; hop += 1) {
    if (visited.has(url)) {
      // 环。规则表撞上互相指的两个地址时会这样，没必要试到步数上限。
      await dlog("第", hop + 1, "跳成环，停", url);
      state.errors.add("LOOP");
      break;
    }
    visited.add(url);

    const page = await visitPage(url, referrer, state);
    if (!page.ok) {
      break;
    }
    if (page.isPdf) {
      return { kind: "pdf", blob: page.blob, url: page.url };
    }
    if (page.observation.has_captcha) {
      // 继续试下一跳只会浪费时间，而且下一跳多半也是挑战页。
      break;
    }
    // ★ 只挑**本次还没走过**的候选。原来是无脑取 `[0]`，于是撞上"两个地址互相指"
    // 的站点会在它们之间来回弹，弹到步数上限才报 LOOP。真实案例（Science/Atypon）：
    // `/doi/pdf/<doi>` 的 meta 指向 `/doi/pdfdirect/<doi>`，而 pdfdirect 那页的 meta
    // 又指回 `/doi/pdf/<doi>`，两边都是 200 的 HTML 付费墙页，谁也不是字节。
    //
    // ★ 候选要先套回代理，再拿去跟 `visited` 比、再拿去取——**和 `crawlByRules`
    //   同一条理由**（见那边调 `reproxifiedUrl` 处的注释）：`found_pdf_links` 是从
    //   页面正文扫出来的，常常是裸的出版商绝对地址，原样取会**跳出代理域**（实测
    //   work 1642：Atypon 规则链试完都没拿到字节，兜底捡到的候选就是裸
    //   `www.neurology.org/doi/pdfdirect/...`，取它必然撞上这台机器自己过不去的
    //   Cloudflare，而同一条地址套回代理域`www-neurology-org.proxy.library.
    //   vanderbilt.edu/doi/pdfdirect/...`其实已经是能用的那版——跟 `crawlByRules`
    //   规则链里 `meta`/`match`/`fn` 抽出来的地址要套、这里扫出来的地址**同样要套**，
    //   没道理只修一半）。`reproxifiedUrl` 在 `page.url` 不像代理域时是无操作，
    //   不走代理的 job 行为不变。先套完再去比 `visited`，不然"套过的"和"原始的"
    //   是两个字符串，判环那条逻辑会失效。
    const next = page.observation.found_pdf_links
      .map((href) => reproxifiedUrl(href, page.url))
      .find((href) => !visited.has(href));
    if (!next) {
      // 候选全都走过了（或一个都没有）= 这条链到头了。
      if (page.observation.found_pdf_links.length) {
        await dlog("第", hop + 1, "跳的候选全都走过了，停", url);
        state.errors.add("NO_NEW_CANDIDATE");
      }
      break;
    }
    referrer = page.url; // 下一跳的来源页就是这一跳的落地页
    url = next;
  }

  // ★ `found_pdf_links` 的契约是"**还值得服务端叫我去取**的地址"，不是"页面上出现过
  // 的地址"。本次已经取过、而且没产出字节的地址必须剔掉——不剔的话服务端看到"有候选"
  // 就判 `pdf_found` 并下发 `fetch <同一个地址>`，而那次 fetch 必然原样再失败一遍；
  // `_MAX_FETCH_ATTEMPTS` 让它重复三遍，最后给出 `fetch_exhausted`——一个既不准确
  // （不是"取不到字节"，是"这个地址根本不是 PDF"）又浪费三次请求的结论。
  // 注意 `errors` 不在服务端的 ObservationPayload 白名单里（是故意的：那是本地诊断），
  // 所以"成环了"这件事只能靠候选列表本身传达。
  let lastObservation = state.lastObservation;
  if (lastObservation) {
    lastObservation = {
      ...lastObservation,
      found_pdf_links: lastObservation.found_pdf_links.filter((href) => !state.pages.has(href)),
    };
  }

  return {
    kind: "stuck",
    // 一次都没成功读到正文时，给一条"什么都没看到"的观察——**必须有**，否则服务端
    // 收不到任何回报，任务会一直吊在 fetching 上（之前就是这么卡死的）。
    observation:
      lastObservation || {
        url: startUrl,
        title: "",
        is_pdf: false,
        has_captcha: state.errors.has("BLOCKED"),
        has_password_field: false,
        has_auth_prompt: false,
        has_paywall: false,
        found_pdf_links: [],
      },
    errors: Array.from(state.errors),
  };
}


/**
 * 关掉那些**已经不在待办列表里**的任务留下的标签页。
 *
 * 正常路径上每条命令都自己收尾（见 step()），这里兜的是异常：上一轮
 * service worker 在 step() 中间被杀、或者用户在卡片上把任务取消了——那条 job
 * 不会再出现在 `/pending` 里，没人再来关它的标签页，它就永远留在用户的浏览器
 * 里。每轮开头扫一遍 session 里的 `tab:<jobId>`，不在待办里的一律关掉。
 */
async function closeFinishedJobTabs(pendingJobIds) {
  const stored = await chrome.storage.session.get(null);
  for (const key of Object.keys(stored)) {
    if (!key.startsWith("tab:")) {
      continue;
    }
    const jobId = Number(key.slice(4));
    if (!pendingJobIds.has(jobId)) {
      await closeTab(jobId);
    }
  }
}

/** 本地先校验再上传：早点失败，省得把一页登录 HTML 传上去。服务端还会再验一遍。 */
function looksLikePdf(bytes) {
  if (!bytes || bytes.length < 5 || bytes.length > MAX_PDF_BYTES) {
    return false;
  }
  return String.fromCharCode(bytes[0], bytes[1], bytes[2], bytes[3], bytes[4]) === "%PDF-";
}

/** 走共享的 `api()`：和其它所有请求一样校验 `response.ok` 再解析 JSON——这里原来
 * 自己手搭了一次 `fetch`，漏了这一步，服务端 500 时 `.json()` 直接抛，字节已经在
 * 手却整个本轮唤醒都没能报上去，下一轮只能从头重新爬一遍。 */
async function upload(jobId, bytes, filename) {
  const form = new FormData();
  form.append("file", new Blob([bytes], { type: "application/pdf" }), filename);
  return api("/upload?job_id=" + jobId, { method: "POST", body: form });
}

function notify(title, message) {
  try {
    chrome.notifications.create({
      type: "basic",
      iconUrl: "icon.png",
      title,
      message,
    });
  } catch (e) {
    /* 没有图标或权限被关掉时不要因此中断流程 */
  }
}

// ── 命令循环 ──────────────────────────────────────────────────────────────

/**
 * 把一条任务**在这一次唤醒里尽量推到底**。
 *
 * 为什么不是"一轮拉一条命令，下一轮再来"：MV3 的闹钟最小粒度就是 30 秒
 * （`when` 给个 2 秒也会被抬上去，实测过），而 service worker 一旦把事件处理完
 * 就会被回收，挂在 `setTimeout` 上的续跑代码跟着一起没。于是一篇文章要
 * 「开文章页 → 换代理再开 → 取字节」三步，就是 90 秒起步——用户看到的"不顺滑"
 * 主要是这个。
 *
 * 真正能控制的是**一次唤醒里干多少活**：只要上一条命令干完、服务端还有下一条
 * 立刻能干的（不是"等人"也不是"结束了"），就接着拉。整条链都在同一个事件处理
 * 里，service worker 自然活着，一篇顺利的文章在一次唤醒里就走完了。
 *
 * 封顶 `MAX_COMMANDS_PER_WAKE` 条：服务端真要是因为某个 bug 一直回同一条命令，
 * 也不至于把浏览器拖住——下一次闹钟照样会再来。
 */
const MAX_COMMANDS_PER_WAKE = 8;

async function step(job) {
  for (let i = 0; i < MAX_COMMANDS_PER_WAKE; i += 1) {
    const command = await api("/next?job_id=" + job.job_id);
    // 调试期的唯一窗口：service worker 的 console 在这个无头容器里是靠
    // `google-chrome --enable-logging=stderr --v=1` 落到 /tmp/ext-chrome.log 的
    // `CONSOLE` 行里看的。不打这几行就只能从服务端日志反推"扩展拿了命令却没回
    // 报"，根本定位不到是哪一步断的。
    await dlog("job", job.job_id, "命令 =", command.op, command.url || "");
    let stop;
    try {
      stop = await runCommand(job, command);
    } catch (error) {
      await dlog("job", job.job_id, "命令", command.op, "抛了:", error && error.message);
      throw error;
    }
    if (stop) {
      return;
    }
  }
}

/** 执行一条命令。返回 true = 这条任务这一轮到此为止（球不在我们这边了）。 */
async function runCommand(job, command) {
  const jobId = job.job_id;

  switch (command.op) {
    case "open_hidden": {
      // 先后台隐形开——大多数文章到这一步就能读到 PDF 链接，不打扰人。
      //
      // `hint === "fresh"`：服务端说"别复用旧标签页"。用户刚在那个标签页上解完
      // 验证码/登录完，它停在过关之后的中转页上，在它上面再观察什么也看不出来；
      // 而且那页留在用户眼前也是垃圾。关掉它，用**刚拿到的 cookie** 重新开文章页。
      if (command.hint === "fresh") {
        await closeTab(jobId);
      }
      // `proxy_settle`：上一眼停在代理认证中间页上。先让它在后台标签页里跑完
      // （和后台解挑战同类：标签页是给浏览器跑脚本用的，不是开给人看的），再照常取。
      if (command.hint === "proxy_settle") {
        await settleProxyLogin(command.url);
      }
      // **整条链在这里走完，一个标签页都不开。**
      //
      // `open_hidden` 字面意思就是"别让用户看见"，所以这里**没有**"看不出东西就
      // 真开个标签页"的退路。开标签页得先有窗口，于是每走一次这条路用户眼前就弹
      // 一个新窗口——用户原话："为啥就只是一个扩展打开文章页的问题，每次都弹出新
      // 窗口啊？"那条退路本身就是 bug，不是没调好。
      //
      // 分工（见计划 §18.2）：扩展负责"从这个地址给我把 PDF 弄回来，弄不到就告诉我
      // 是什么挡住了"；服务端负责"下一个该试哪个地址"（换代理）和"跟用户怎么说"。
      await crawlAndReport(job, command.url);
      return false; // 服务端多半马上就有下一条命令
    }
    case "fetch": {
      // **和 open_hidden 是同一件事**：服务端给了一个它认为是 PDF 的地址，照样
      // 交给爬取引擎——顺利就是一跳拿到字节，不顺利（又是一张 HTML 页）就接着
      // 往下跳。没有单独的"取字节"路径了。
      //
      // 原来这里是先 `chrome.downloads` 下载、失败再开标签页在页面上下文 fetch。
      // 两条路都不需要了：`fetchHop` 自己就带 cookie、跟重定向、透传 referrer，
      // 而 OUP/Silverchair 那种一次性 token 的站点本来就是**不能先在标签页里渲染
      // 一遍**的（渲染那一下 token 就作废，再 fetch 必然 400）。
      await crawlAndReport(job, command.url);
      return false; // 服务端多半马上就有下一条命令
    }
    case "open_visible":
    case "prompt_sso": {
      // 轮到人动手。走到这里说明**用户已经在卡片上点过按钮**了（服务端的
      // `request_resume` 是唯一入口），所以现在把页面顶到他面前是他自己要的。
      //
      // **不关掉它**：他要在上面解验证码/登录。等 job 结束（done/fail）或者
      // 服务端明确说 close_tab 才关。
      const tabId = await openTab(jobId, command.url);
      // 一个标签页最多订阅两件不同的事:「落地主机命中 watch_pattern」（去
      // 登录/SSO）和「清关 cookie 出现」（去解决/验证码）。两者互斥着用，
      // 但写进同一条 watch 记录，别互相覆盖对方刚写的那一半。
      const watch = { jobId };
      if (command.watch_pattern) {
        watch.pattern = command.watch_pattern;
      }
      if (command.challenge_type && canSolveChallenge(command.challenge_type)) {
        watch.challengeType = command.challenge_type;
        watch.host = hostnameOf(command.url);
      }
      if (watch.pattern || watch.challengeType) {
        await TAB_WATCHES.set(tabId, watch);
        await dlog(
          "job", jobId, "订阅了标签页", tabId, "：",
          watch.pattern ? "导航命中 " + watch.pattern : "",
          watch.challengeType ? "清关 cookie（" + watch.challengeType + "）" : ""
        );
      }
      if (watch.challengeType) {
        // **不管先猜一眼有没有用，直接试一次。** 原来这里先拿
        // `chrome.cookies.getAll({})` 猜清关 cookie 是不是已经在了，猜中了才试——
        // 但那个调用不带 `partitionKey`，天生看不见**分区** cookie；而清关 cookie
        // 恰恰经常是分区的（CHIPS，这个模块开头那整段的主题）。猜不中就只订阅
        // `watch`，指望 `tabs.onUpdated`/`cookies.onChanged` 以后来叫它——可这两个
        // 都是**事件**，各自有自己的错过窗口：
        //   · `tabs.onUpdated("complete")`：实测（work 1642，代理会话已经有效，
        //     整页几乎瞬间加载完）这个标签页在上面 `TAB_WATCHES.set` 落地之前就
        //     已经导航完成了——那一次`complete`事件早就打过、错过了，往后这个
        //     标签页不再导航，事件也不会再来第二次，`awaiting_resume` 就此永远
        //     吊着（旧的"猜 cookie"快路径原本是防这个的后手，可惜猜不中分区
        //     cookie，等于防线形同虚设）。
        //   · `cookies.onChanged`：分区清关 cookie 是**导航前**就已经写好的，
        //     不会再"变化"一次让这个监听器逮到。
        // `resolveChallengeTab` 本身就知道怎么处理"没成"（放回 watch 接着等下一次
        // 事件）——所以直接无条件调它一次，比赌一个可能已经永远不会来的事件稳。
        const resolved = await resolveChallengeTab(jobId, tabId, watch);
        if (resolved) {
          await dlog("job", jobId, "打开标签页那一下就直接拿到字节了，不用打扰用户");
          return true;
        }
        // 没能一步到位，这才是真的需要人动手——往下走，和 `pattern` 那条分支
        // 一样通知用户。
      }
      notify(
        command.op === "open_visible" ? "需要你完成人机验证" : "需要你登录",
        job.title + "\n完成之后不用管，这边会自己继续。"
      );
      await dlog("job", jobId, "开了一个可见标签页给人：", command.op);
      return true; // 轮到人了，这一轮别再往下拉
    }
    case "close_tab":
      await closeTab(jobId);
      return true;
    case "done":
    case "fail":
      // 收尾：把开给人的那个标签页关掉（如果还在）。
      await closeTab(jobId);
      await dlog("job", jobId, "结束：", command.op, command.reason || "");
      return true;
    case "wait":
    default: {
      if (command.hint !== "awaiting_resume") {
        // `needs_human`：卡片上有个按钮在等用户点，球不在我们这边，**什么都别做**。
        // 其余 hint（比如服务端自己还在 resolving）同理，不归这边管。
        return true;
      }
      // 这条 job 的标签页已经订阅了清关 cookie（上面 open_visible 那段注册的）
      // 就什么都不做——`chrome.cookies.onChanged` 那个监听器会处理，不背着它
      // 重复猜。
      const watchedTabId = await OPEN_TABS.get(jobId);
      if (watchedTabId !== undefined) {
        const watch = await TAB_WATCHES.get(watchedTabId);
        if (watch && watch.challengeType) {
          return true;
        }
      }
      // 没有能订阅的事件信号：退回背景重爬，但读标签页**当前真实地址**，不是
      // `command.url`（标签页可能已经导航到别处了）。
      let recheckUrl = command.url || job.source_url;
      if (watchedTabId !== undefined) {
        try {
          const tab = await chrome.tabs.get(watchedTabId);
          if (tab.url) {
            recheckUrl = tab.url;
          }
        } catch (error) {
          // 标签页已经没了，用服务端给的地址兜底。
        }
      }
      if (!recheckUrl) {
        return true;
      }
      // 挑战页恢复的全套逻辑（搬分区 cookie / 必要时让真实导航再跑一次 / 重试
      // fetch）都在 `recoverFromChallenge` 里，这里只负责把"有没有现成标签页"
      // 传过去——不归它管的情况（压根不是挑战页卡住的）它会原样把第一次
      // fetch 的结果带回来，行为不变。
      const outcome = await recoverFromChallenge(job, recheckUrl, watchedTabId);
      // **一次唤醒最多复查两次。** 返回 false 的话这一轮剩下的命令额度（8 条）
      // 会全花在反复重爬同一个地址上——人还在登录，几百毫秒重试一次毫无意义，
      // 只是在敲出版商。只有真拿到字节时才接着拉，好让服务端那条 `done` 把
      // 标签页收掉。
      return outcome.status !== "uploaded";
    }
  }
}

/**
 * 爬一遍，然后把结果回报给服务端。**三条命令共用这一个动作**
 * （`open_hidden` / `fetch` / `awaiting_resume` 期间的复查）——它们本来就是同一件事：
 * "从这个地址给我把 PDF 弄回来，弄不到就告诉我是什么挡住了"。
 *
 * 返回 `{status, observation}`——`status` 是 `"uploaded"`（字节已上传，服务端
 * 马上会回 done）或 `"reported"`（没拿到，已把最后一眼回报上去，由服务端决定
 * 下一步）；`observation` 是这一眼看到的页面（`"uploaded"` 时没有，置 `null`）。
 * 调用方自己决定这一轮要不要接着拉——`runCommand` 的 `awaiting_resume` 复查
 * 还要用 `observation.title` 判断"是不是又撞上了挑战页"，所以不能只回一个字符串。
 */
async function crawlAndReport(job, url) {
  const jobId = job.job_id;
  const outcome = await crawlForPdf(url);

  if (outcome.kind === "pdf") {
    const bytes = new Uint8Array(await outcome.blob.arrayBuffer());
    if (looksLikePdf(bytes)) {
      const name = (job.title || "fulltext").slice(0, 80) + ".pdf";
      const result = await upload(jobId, bytes, name);
      await dlog("job", jobId, "上传", bytes.length, "字节 →", result && result.status);
      if (result && result.status === "success") {
        notify("取到了", job.title);
        await notifyOpenTabs();
        return { status: "uploaded", observation: null }; // 服务端这就会回 done，那条分支会把人用的标签页收掉
      }
    }
    // 服务端没收下（校验没过），或者头几个字节不是 %PDF-。按"没拿到"回报，
    // 让服务端那棵决策树接着走（换代理再试 / 叫人登录 / 写"没找到"）。
    await dlog("job", jobId, "拿到字节但没通过校验");
  }

  await api("/observe?job_id=" + jobId, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(outcome.observation),
  });
  await dlog("job", jobId, "上报观察，errors =", (outcome.errors || []).join(",") || "无");
  await notifyOpenTabs();
  return { status: "reported", observation: outcome.observation };
}

/**
 * 清关 cookie 出现了（或者已经在那儿）：用标签页当前真实地址试一次取字节。
 *
 * **cookie 变化不等于挑战真的解开了**——Cloudflare/CRA 这类挑战可能反复签发/
 * 刷新同一个名字的 cookie，中间还没真正放行。所以这次试了没拿到字节的话，
 * 把 `watch` 原样放回去继续等下一次 cookie 变化，不是放弃；只有真拿到字节
 * （`crawlAndReport` 返回 `"uploaded"`）才摘掉 watch、结束等待。
 *
 * `watch` 传 `undefined` 表示这次是一次性尝试（没有后续可等的事件），失败了
 * 就单纯放弃，不留 watch。
 *
 * **同一个 tabId 不会被两次并发进场。** 这个函数有三个独立入口——`tabs.onUpdated`、
 * `cookies.onChanged`、`open_visible` 命令里"清关 cookie 已经在那儿了"的快路径——
 * 三者都是异步触发，谁都不知道另外两个会不会在同一时刻也摸同一个 tabId（比如
 * 清关 cookie 刚好在标签页"导航完成"那一刻落地，两个监听器几乎同时醒来）。不挡
 * 的话会对同一条 job 并发跑两次 `crawlAndReport`，重复 `/observe`/`/upload`。
 * 用模块级 `Set` 挡：检查和写入之间没有 `await`，JS 单线程保证不会有第三条并发
 * 路径插进这两步之间。
 */
const resolvingTabs = new Set();

/**
 * 返回值：这一次有没有真的拿到字节（`"uploaded"`）。
 *
 * `open_visible` 刚开标签页那一下要用这个结果决定"要不要通知用户"——已经
 * 解决了就别打扰人，没解决才告诉他需要他动手（见该处调用）。其余两个调用处
 * （`tabs.onUpdated`/`cookies.onChanged`）不看返回值，纯粹是事件触发，没有
 * "要不要通知"这个决定要做。
 */
async function resolveChallengeTab(jobId, tabId, watch) {
  if (resolvingTabs.has(tabId)) {
    return false; // 已经有一条链在处理这个标签页了，这次直接让它去
  }
  resolvingTabs.add(tabId);
  try {
    let liveUrl;
    for (let i = 0; i < 10; i += 1) {
      try {
        liveUrl = (await chrome.tabs.get(tabId)).url;
      } catch (error) {
        await TAB_WATCHES.delete(tabId); // 标签页已经不在了
        return false;
      }
      if (/^https?:\/\//.test(liveUrl || "")) {
        break;
      }
      liveUrl = undefined;
      await new Promise((resolve) => setTimeout(resolve, 200));
    }
    if (!liveUrl) {
      return false; // 标签页还没落地到一个真实地址，watch 原样留着，下次再试
    }
    // 这次是被"清关 cookie 出现了"直接叫醒的——`tabId` 就是用户正在盯着解
    // 验证码的那个可见标签页。挑战页恢复的全套逻辑在 `recoverFromChallenge`
    // 里，这里直接把这个标签页传过去，不额外开一个（见它的头注释：这正是
    // "开两个一样验证码"那次事故修复的地方）。
    const result = watch && watch.challengeType
      ? await recoverFromChallenge({ job_id: jobId, title: "" }, liveUrl, tabId)
      : await crawlAndReport({ job_id: jobId, title: "" }, liveUrl);
    if (result.status === "uploaded") {
      await TAB_WATCHES.delete(tabId);
      poll();
      return true;
    }
    if (watch) {
      await TAB_WATCHES.set(tabId, watch); // 这次没解开，继续等下一次 cookie 变化
    }
    return false;
  } finally {
    resolvingTabs.delete(tabId);
  }
}

/** 一次唤醒最多同时跑几条 job。各 job 用各自的隐形/可见标签页，按 jobId/tabId 分开
 * 存（OPEN_TABS/TAB_WATCHES），互不读写对方的那一份。
 *
 * ★ 但不是所有共享状态都天然分得开——`dlog`（调试日志）、DNR 的 Referer 规则、
 *   "这家解不开"的记忆（`challengeHopelessHosts`）这三处原来是**模块级共享单例**，
 *   而且不止并发 job 之间会撞：顶层的 `tabs.onUpdated`/`cookies.onChanged` 监听器
 *   本来就能在轮询循环之外独立触发，这几处的并发访问从监听器存在的那一天就有，
 *   不是这次加并发才出现的。三处都已经改成按调用方分开记（dlog 排成一条写入链、
 *   Referer 规则按次发独立 id、hopeless 记忆挪进模块变量避免跨 `await` 的
 *   读-改-写），封顶在这里只是不想同时炸出一堆标签页、同时敲同一家出版商的 WAF。 */
const MAX_CONCURRENT_JOBS = 4;

/** 把 `jobs` 分给最多 `limit` 个并发 worker，每个 worker 领完一条接着领下一条。 */
async function runJobsConcurrently(jobs, limit) {
  const queue = jobs.slice();
  const workerCount = Math.min(limit, queue.length);
  const workers = Array.from({ length: workerCount }, async () => {
    while (queue.length) {
      const job = queue.shift();
      try {
        await step(job);
      } catch (error) {
        await dlog("job", job.job_id, "出错:", error && error.message);
      }
    }
  });
  await Promise.all(workers);
}

/** 跑一轮。返回"隔多久接着跑下一轮"，0 = 没活儿了，回去等闹钟。 */
async function pollOnce() {
  await dlog("醒了，问 /pending");
  const pending = await api("/pending?build=" + EXT_BUILD);
  await dlog("待办", pending.length, "条:", pending.map((j) => j.job_id + "/" + j.reason).join(","));
  // 先收尾再干活：不在待办里的任务不会再有人来关它的标签页。
  await closeFinishedJobTabs(new Set(pending.map((job) => job.job_id)));
  await runJobsConcurrently(pending, MAX_CONCURRENT_JOBS);
  if (!pending.length) {
    return 0;
  }
  // 只剩"等人在那一页上弄完"的时候没必要每 2 秒看一眼——他正在上面操作，而且
  // 观察本身是注入脚本读一次 DOM，没理由催。慢一点，但也别慢到 30 秒：他刚解完
  // 验证码却要再等半分钟才看见动静，正是"不顺滑"的来源。
  // 只剩"等人在那一页上弄完"的时候，**节奏要明显放慢**。他在登录/解验证码，这几分钟
  // 里我们每查一次就是向出版商发一次必然被挡的请求。15 秒一次：他弄完之后最多等 15 秒
  // 就会被发现，而整个过程的请求量是个位数，不会把人家的 WAF 惹毛。
  const onlyWaitingOnHuman = pending.every((job) => job.reason === "awaiting_resume");
  return onlyWaitingOnHuman ? 15000 : CHAIN_DELAY_MS;
}

/**
 * **有活儿就马上再来一轮，没活儿才回去等那个 30 秒的周期闹钟。**
 *
 * 一条取件要走 resolving → 开文章页 → 换代理再开 → 取字节 好几步。每步都等一次
 * 周期闹钟的话一篇要一两分钟，用户盯着卡片上那句话根本看不出它是在动还是卡死了
 * （他的原话："这个速度非常不顺滑"）。
 *
 * **为什么不是 `await setTimeout` 自己接着跑**：试过，没用——实测 50 秒里只拉了
 * 2 次 `/pending`，还是 30 秒一轮。MV3 的 service worker 在事件处理函数返回之后
 * 很快就被回收，挂在 `setTimeout` 上的那半截代码**跟着一起没了**，于是只能等下一
 * 次闹钟把它叫醒。这是 MV3 的硬约束，不是能靠写法绕过去的。
 *
 * 能活下来的只有**闹钟本身**——它存在浏览器那边，service worker 死了照样会把它
 * 叫起来。所以改成：一轮干完，如果还有活儿就下一个一次性闹钟
 * （`POLL_SOON_ALARM`），然后干干净净地返回。
 *
 * 注意 `chrome.alarms` 对**打包过的**扩展有最小延迟限制（短于约 30 秒会被抬到
 * 30 秒），unpacked 的不受限。所以这条优化在开发环境里是秒级的，打包之后退化成
 * 和周期闹钟一样——**不会更差**，因为那个周期闹钟一直都在。
 */
const CHAIN_DELAY_MS = 2000;

/** 跑一轮。返回这一轮是不是真的查到了活儿——`poll_now` 的重试要用这个判断
 * 要不要再试一次，别只看"调用没抛异常"。 */
async function poll() {
  if (busy) {
    return false;
  }
  busy = true;
  let nextDelay = 0;
  try {
    nextDelay = await pollOnce();
  } catch (error) {
    console.warn("[literature-digest] 轮询失败：", error.message);
  } finally {
    busy = false;
  }
  if (nextDelay) {
    chrome.alarms.create(POLL_SOON_ALARM, { when: Date.now() + nextDelay });
  }
  return Boolean(nextDelay);
}

// **在顶层建闹钟，不是只在 onInstalled/onStartup 里建。**
//
// MV3 的 service worker 是被事件唤醒的，而唤醒它的那个事件就是这个闹钟——闹钟
// 要是没建成，整个扩展就彻底不动了，而且**一点动静都没有**（实测：浏览器重启
// 之后 `/pending` 一次都没被请求过，日志里干干净净，看起来像服务端的问题）。
// `onInstalled` 只在装/升级时触发一次，`onStartup` 只在浏览器冷启动时触发，
// 两个都漏掉的场合（扩展被重新加载、SW 崩溃重启）就没人建闹钟了。顶层这行在
// **每次 service worker 启动**时都跑，`alarms.create` 同名覆盖，重复调用无害。
chrome.alarms.create(POLL_ALARM, { periodInMinutes: POLL_PERIOD_MINUTES });
chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create(POLL_ALARM, { periodInMinutes: POLL_PERIOD_MINUTES });
  poll();
});
chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create(POLL_ALARM, { periodInMinutes: POLL_PERIOD_MINUTES });
  poll();
});
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === POLL_ALARM || alarm.name === POLL_SOON_ALARM) {
    poll();
  }
});

// ── 网页 → 扩展的"立刻检查一次"通道 ──────────────────────────────────────
//
// `cs-wakeup.js` 只往**用户配的那个服务器地址**注入（见文件顶部的说明）。地址是
// 用户自己在设置页里填的，不是写死在 manifest 里的固定域名——所以得在运行时用
// `chrome.scripting.registerContentScripts` 动态注册，地址一变就得重新注册一遍，
// 不然旧地址还在监听、新地址上按钮点了没反应。
const WAKEUP_SCRIPT_ID = "ld-wakeup";

async function syncWakeupContentScript() {
  const { serverUrl } = await settings();
  // 先把旧的摘掉，不管是不是真的存在——`unregisterContentScripts` 对不存在的 id
  // 直接成功返回，不用先查一遍"有没有"再决定要不要摘，省一次往返。
  await chrome.scripting.unregisterContentScripts({ ids: [WAKEUP_SCRIPT_ID] }).catch(() => {});
  if (!serverUrl) {
    return; // 还没填服务器地址，没有地方可注册
  }
  let origin;
  try {
    origin = new URL(serverUrl).origin;
  } catch (error) {
    return; // 地址格式不对——options.js 自己的「保存」校验会告诉用户，这里静默跳过
  }
  await chrome.scripting.registerContentScripts([
    { id: WAKEUP_SCRIPT_ID, matches: [origin + "/*"], js: ["cs-wakeup.js"] },
  ]);
}

// 每次 service worker 启动都重新同步一遍（和上面的闹钟同一个理由：SW 被回收
// 重启之后，运行时注册的内容脚本**不会自动留着**，得在顶层重新跑一次）。
syncWakeupContentScript();
// 用户在设置页里改了服务器地址（`options.js` 的「保存」会写
// `chrome.storage.local.serverUrl`）——不等下次 SW 重启，立刻跟着重新注册。
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && "serverUrl" in changes) {
    syncWakeupContentScript();
  }
});

/**
 * `poll_now` 喊到的那一刻，服务端那条 job 未必已经写进去了——网页那个 POST
 * 请求本身只排了个队（比如批量下载建的是 `fulltext_batch` 父 job），真正
 * 给每篇建子 job 是 worker **异步**才做的事，哪怕已经用 SIGUSR1 把 worker
 * 的排队延迟压到了 1 秒多，`poll_now` 还是可能卡在"我已经问了，但那一刻
 * 真的还没有"这个窗口里——第一次 `poll()` 查到空，`pollOnce` 返回的
 * `nextDelay` 是 0，不会排下一次快速重查，于是直接跌回最长 30 秒的周期
 * 闹钟（实测抓到过：批量点下去，卡片隔了十几秒才冒出状态）。
 *
 * 所以这里不是调一次就算完：没查到就等一会儿再查，封顶几次——查到了就交给
 * `poll()` 自己后续的闹钟链，这里不用再管。
 */
async function pollNowWithRetry() {
  for (let attempt = 0; attempt < 4; attempt += 1) {
    const found = await poll();
    if (found) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 1200));
  }
}

// 设置页点"立刻检查一次"、以及网页任意 POST 之后的"立刻检查一次"都走这里。
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message && message.type === "poll_now") {
    pollNowWithRetry().then(() => sendResponse({ ok: true }));
    return true;
  }
  return false;
});

// ── 标签页事件驱动的快路径（见 TAB_WATCHES 的注释 + refs/
// extension-event-driven-watch.md）────────────────────────────────────────
//
// ★★ 必须在**顶层**无条件注册，不能等某个命令跑到才临时加——MV3 的 service
//   worker 被回收之后，Chrome 在事件真的发生时会把这个脚本从头跑一遍，顶层的
//   `addListener` 调用自然又执行了一次，监听器就位之后才派发事件给它。如果
//   改成"只在刚开标签页那一刻临时加一次"，SW 被回收之后这个监听器跟着没了，
//   往后这个标签页导航多少次都没人知道——这正是不能照抄 Paperpile（MV2 常驻
//   页面，监听器加一次就一直在）的原因。
//
// `TAB_WATCHES` 查不到记录（没订阅这条快路径）就什么都不做，不影响其它流程。
//
// ★ 这里不能只摘掉 watch 再调用通用 `poll()` 等它走正常的轮询复查——
//   `features/fulltext/service.py` 里 `REASON_PROXY_LOGIN_AWAITING` 现在回的
//   `Command` 是 `hint=""`（故意换成这边认不出的值），`runCommand` 的 `wait`
//   分支看到非 `"awaiting_resume"` 的 hint 什么都不做（见其注释：那条后台
//   重爬的轮询路径已经被拿掉了，闹钟不该再每轮都敲一次出版商）。换句话说，
//   "判断人弄完了没"这件事现在**完全**由这里负责：标签页刚导航到的 URL
//   就是唯一证据，直接 `POST /observe` 把它报上去，让服务端的
//   `_finish_proxy_test` 当场判通没通——和 Paperpile 的 `d.login` 一模一样，
//   不发一次多余的后台 fetch 去重新确认。
chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  (async () => {
    const watch = await TAB_WATCHES.get(tabId);
    if (!watch) {
      return;
    }
    if (watch.challengeType) {
      // **只在这一跳真正加载完成时才试**，不是 URL 一变就试——过关往往要经过
      // 好几跳重定向（挑战页 → 验证页 → 最终地址），每一跳都会触发一次
      // `changeInfo.url`；跟着每一跳都去试一次字节，会在真正落地之前就把
      // `MAX_RESUME_RECHECKS` 的复查额度烧光（实测踩到：7 秒内 5 次尝试，
      // 全部还在半路上）。`status === "complete"` 每次真正的页面加载只触发
      // 一次，不会被中间跳转重复触发。
      if (changeInfo.status !== "complete") {
        return;
      }
      await resolveChallengeTab(watch.jobId, tabId, watch);
      return;
    }
    if (!changeInfo.url) {
      return; // 只关心 URL 真的变了这一下，加载进度之类的其它变化不理
    }
    // ★ 判据必须是**落地主机名**，不能是整条 URL 里随便哪儿有这段子串。
    //   代理模板是 `.../login?url=$@`（见 service.py 的 `proxy_url`），`$@`
    //   换成目标地址时只做百分号编码——字母数字原样保留，于是标签页
    //   **一开始**打开的那个代理登录地址，查询串里就已经原样带着
    //   "onlinelibrary" 这几个字母（还没登录、用户还没看到登录表单）。按整条
    //   URL 做子串匹配的话，这一下**刚开标签页**就会被误判成"登完了"——
    //   立刻上报、立刻被服务端判定"落地主机不是探针站点"、立刻收尾失败，
    //   用户根本没机会登录（实测会撞见："标签页一闪就关了"）。只看
    //   `hostname` 和 `_finish_proxy_test`（`urlsplit(url).hostname`）的判据
    //   对齐，才不会在代理登录页这一步提前触发。
    let hostname = "";
    try {
      hostname = new URL(changeInfo.url).hostname;
    } catch (error) {
      return; // 解析不出 hostname 的地址（data:、about: 之类）不可能是落地页
    }
    if (!hostname.includes(watch.pattern)) {
      return;
    }
    // 命中之后先摘掉这条 watch——不管接下来上报成不成功：同一个标签页接着
    // 跳转不该再命中一次重复上报，而且 watch 留着的话 Chrome 回收 tabId 后
    // 可能被另一条 job 错误复用（见 `closeTab` 里同样的理由）。
    await TAB_WATCHES.delete(tabId);
    await dlog("job", watch.jobId, "标签页导航命中", watch.pattern, "，直接上报观察，不等下一轮闹钟");
    try {
      await api("/observe?job_id=" + watch.jobId, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: changeInfo.url }),
      });
    } catch (error) {
      // 上报本身失败（网络抖动、job 已经不是这个账号的了……）——不用慌，
      // 这条 job 还卡在 `AWAITING`，服务端那边 5 分钟的耐心钟会兜底判超时，
      // 用户看得到「重试」按钮。这里不重试、不改状态，只记一条日志。
      await dlog("job", watch.jobId, "上报导航观察失败:", error && error.message);
      return;
    }
    // 服务端已经判完通没通（成功转 succeeded、没通转 failed，两种都会让这条
    // job 从 /pending 里消失）。调一次 `poll()`，让它里面的
    // `closeFinishedJobTabs` 发现这条 job 不在待办里了，把刚才开给人的
    // 标签页关掉——这才是"落地那一刻几百毫秒内被关掉"的真正收尾步骤，不是靠
    // `/next` 拿到 `done`/`fail` 命令（这条 job 已经不 pending 了，不会再经过
    // `runCommand`）。
    poll();
  })();
});

chrome.tabs.onRemoved.addListener((tabId) => {
  (async () => {
    const watch = await TAB_WATCHES.get(tabId);
    if (!watch) {
      return;
    }
    // 用户自己把标签页关了：当作"还没弄完"，不主动报失败——交给已有的耐心钟
    // 去判超时，不重新发明一套"取消"语义（和 `prompt_sso`/`open_visible`
    // 原来的设计一致：这条路只负责"人弄完了没"，不负责"人中途改主意了"）。
    await TAB_WATCHES.delete(tabId);
    await dlog(
      "job", watch.jobId, "标签页被用户自己关掉了，没等到",
      watch.pattern || watch.challengeType || "（没订阅任何事件）"
    );
  })();
});

// ── 验证码清关 cookie 的事件驱动快路径 ──────────────────────────────────────
//
// 「去解决」标签页订阅了 `challengeType` 时，这里负责判断"人弄完了没"：
// 清关 cookie 一出现，立刻用标签页**当前真实地址**取字节。状态放
// `chrome.storage.session`、监听器注册在顶层，和 `watch_pattern` 那条路同一套
// 道理——SW 被回收后 cookie 事件真的发生时 Chrome 会把脚本重跑一遍，顶层的
// `addListener` 自然又注册一次。
//
// `chrome.cookies.onChanged` 不带 tabId（cookie 按域记），所以反过来问
// `TAB_WATCHES.list()`，不能像 `tabs.onUpdated` 那样直接查事件自带的 tabId。
chrome.cookies.onChanged.addListener((change) => {
  if (change.removed) {
    return; // 只关心"出现"，不关心"被清掉"
  }
  (async () => {
    const watches = await TAB_WATCHES.list();
    for (const { tabId, watch } of watches) {
      if (!watch || !watch.challengeType) {
        continue; // 这条 watch 是另一种（URL 落地匹配），不归这个监听器管
      }
      if (
        !matchesChallengeDomain(watch.host, change.cookie.domain) ||
        !matchesChallengeCookie(watch.challengeType, change.cookie.name)
      ) {
        continue;
      }
      await dlog("job", watch.jobId, "等到了", watch.challengeType, "的清关 cookie，试一次");
      await resolveChallengeTab(watch.jobId, tabId, watch);
    }
  })();
});

// ── 页面内面板（cs-panel.js）的消息桥 ─────────────────────────────────────
//
// 和上面的取件命令循环完全独立的另一条通道：`cs-panel.js` 在普通页面上检测到
// 论文/书之后，通过这些消息调 `works.py`/`ai.py`/`telegram.py`/
// `attachments.py` 那几个新补的扩展 API（见
// `refs/browser-extension-v3-revival.md` P1/P2）。`api()` 硬编码了
// `/api/extension/fulltext` 前缀（见该函数注释），这里单独一个不带前缀的
// 版本，调用方自己拼完整子路径。

async function apiExt(path, options = {}) {
  const { serverUrl, apiToken } = await settings();
  if (!serverUrl || !apiToken) {
    throw new Error("还没填服务器地址和访问令牌（点扩展图标去设置）");
  }
  const response = await fetch(serverUrl + "/api/extension" + path, {
    ...options,
    headers: {
      Authorization: "Bearer " + apiToken,
      ...(options.headers || {}),
    },
  });
  const body = await response.text();
  const parsed = body ? JSON.parse(body) : null;
  if (!response.ok) {
    const detail = parsed && parsed.detail ? parsed.detail : body.slice(0, 200);
    throw new Error(detail || ("服务端返回 " + response.status));
  }
  return parsed;
}

function metadataToPayload(detected) {
  return {
    item_type: detected.item_type,
    title: detected.title || null,
    authors: detected.authors || [],
    year: detected.year || null,
    container_title: detected.container_title || null,
    abstract: detected.abstract || null,
    doi: detected.doi || null,
    pmid: detected.pmid || null,
    url: detected.url || null,
  };
}

// 徽章：图标右下角一个绿色 ✓——v1 就有这个行为（用户 2026-11-18 要求找回来），
// `setBadgeText`/`setBadgeBackgroundColor` 只有 background/popup 这类特权上下文
// 才能调，content script 碰不到，所以必须经这里。
function setLibraryBadge(tabId, inLibrary) {
  if (!tabId) return;
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#067647" }).catch(() => undefined);
  chrome.action.setBadgeText({ tabId, text: inLibrary ? "✓" : "" }).catch(() => undefined);
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message.type !== "string" || !message.type.startsWith("panel") && message.type !== "get_server_url") {
    return false;
  }

  (async () => {
    try {
      if (message.type === "get_server_url") {
        const { serverUrl } = await settings();
        sendResponse({ serverUrl });
        return;
      }
      if (message.type === "panel_state") {
        const metadata = metadataToPayload(message.payload);
        const query = new URLSearchParams();
        if (metadata.title) query.set("title", metadata.title);
        if (metadata.year) query.set("year", String(metadata.year));
        if (metadata.doi) query.set("doi", metadata.doi);
        if (metadata.pmid) query.set("pmid", metadata.pmid);
        const result = await apiExt("/library/state?" + query.toString());
        // 这条消息永远来自 `cs-panel.js`（content script），`sender.tab` 一定在；
        // popup.js 自己触发的那些消息没有 tab，走的是另一条路径（见该文件）。
        setLibraryBadge(sender.tab?.id, Boolean(result?.in_library));
        sendResponse(result);
        return;
      }
      if (message.type === "panel_add") {
        sendResponse(
          await apiExt("/library/add", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(metadataToPayload(message.payload)),
          })
        );
        return;
      }
      if (message.type === "panel_download") {
        sendResponse(await apiExt("/fulltext/start?work_id=" + message.payload.work_id, { method: "POST" }));
        return;
      }
      if (message.type === "panel_assess") {
        sendResponse(await apiExt("/ai/assess?work_id=" + message.payload.work_id, { method: "POST" }));
        return;
      }
      if (message.type === "panel_ai_tag") {
        sendResponse(await apiExt("/ai/tag?work_id=" + message.payload.work_id, { method: "POST" }));
        return;
      }
      if (message.type === "panel_ai_sections") {
        sendResponse(await apiExt("/ai/sections?work_id=" + message.payload.work_id));
        return;
      }
      if (message.type === "panel_ai_section_save") {
        sendResponse(
          await apiExt(
            "/ai/sections/" + message.payload.section_id + "/save?work_id=" + message.payload.work_id,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ body: message.payload.body }),
            }
          )
        );
        return;
      }
      if (message.type === "panel_send_telegram") {
        sendResponse(
          await apiExt("/telegram/send", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: message.payload.text }),
          })
        );
        return;
      }
      if (message.type === "panel_tag") {
        // `tag_id`（勾现成的）或 `name`（打字新建/选已有）二选一——和后端
        // `ApplyTagPayload` 的形状对齐，这里不能只转发 `name`，不然勾选框
        // 那条路（只带 tag_id）永远凑不出一个合法请求体。
        const body = message.payload.tag_id != null
          ? { tag_id: message.payload.tag_id }
          : { name: message.payload.name };
        sendResponse(
          await apiExt("/tags/create_and_apply?work_id=" + message.payload.work_id, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          })
        );
        return;
      }
      if (message.type === "panel_untag") {
        sendResponse(
          await apiExt(
            "/tags/remove?work_id=" + message.payload.work_id + "&tag_id=" + message.payload.tag_id,
            { method: "POST" }
          )
        );
        return;
      }
      if (message.type === "panel_folder") {
        sendResponse(
          await apiExt("/folders/add_work?work_id=" + message.payload.work_id, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ folder_path: message.payload.folder_path }),
          })
        );
        return;
      }
      if (message.type === "panel_unfolder") {
        sendResponse(
          await apiExt(
            "/folders/remove_work?work_id=" + message.payload.work_id + "&folder_id=" + message.payload.folder_id,
            { method: "POST" }
          )
        );
        return;
      }
      if (message.type === "panel_folders_for_work") {
        sendResponse(await apiExt("/folders/for_work?work_id=" + message.payload.work_id));
        return;
      }
      // 列出已有标签/文件夹——给 popup 里的下拉选择器用，不是叫用户每次手打
      // 名字（旧版 `window.prompt` 的问题，用户反馈"非常不好"）。
      if (message.type === "panel_list_tags") {
        sendResponse(await apiExt("/tags/list"));
        return;
      }
      if (message.type === "panel_tags_for_work") {
        sendResponse(await apiExt("/tags/for_work?work_id=" + message.payload.work_id));
        return;
      }
      if (message.type === "panel_list_folders") {
        sendResponse(await apiExt("/folders/list"));
        return;
      }
      sendResponse({ error: "未知消息类型：" + message.type });
    } catch (error) {
      sendResponse({ error: error.message });
    }
  })();
  return true;
});

// ── 右键「附加到当前文献」（P3，参考 Paperpile `PP_ATTACH_FILE`）────────────
//
// 目标文献的判定：**文献库页面的勾选覆盖 > 右键所在标签页自己检测到的那篇**
// （见 P4）。菜单项常驻可点——在构建期动态算"有没有候选"需要监听标签页切换/
// 导航去保持同步，MV3 下这条同步链路本身就是一类已知的脆弱点；这里改成在
// **点击那一刻**才解析目标，没有候选就弹通知告诉用户，而不是让菜单项的
// 启用状态去追一个随时可能过期的判断。

const ATTACH_MENU_ID = "ld-attach-to-current-work";

function ensureContextMenu() {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create(
      {
        id: ATTACH_MENU_ID,
        title: "附加到当前文献（literature-digest）",
        contexts: ["link", "image"],
      },
      () => void chrome.runtime.lastError // 已存在时的报错不是真错误，吞掉
    );
  });
}

chrome.runtime.onInstalled.addListener(ensureContextMenu);
ensureContextMenu();

async function findLibraryTabSelection() {
  const tabs = await chrome.tabs.query({});
  for (const tab of tabs) {
    if (!tab.url || !/\/l\/[^/]+\/?/.test(new URL(tab.url).pathname)) continue;
    try {
      const response = await chrome.tabs.sendMessage(tab.id, { type: "get_library_selection" });
      if (response && response.work_id) return response;
    } catch (_error) {
      // 这个标签页没有活着的内容脚本（还没刷新/不是我们注入的那份），跳过。
    }
  }
  return null;
}

async function findCurrentTabWork(tabId) {
  try {
    const response = await chrome.tabs.sendMessage(tabId, { type: "get_current_work" });
    return response && response.work_id ? response : null;
  } catch (_error) {
    return null;
  }
}

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== ATTACH_MENU_ID) return;
  const targetUrl = info.linkUrl || info.srcUrl;
  if (!targetUrl) return;

  const selection = await findLibraryTabSelection();
  const current = selection || (tab?.id ? await findCurrentTabWork(tab.id) : null);
  if (!current || !current.work_id) {
    notify("literature-digest", "没有识别到当前文献——先打开文章页，或在文献库里勾选一条。");
    return;
  }

  try {
    const response = await fetch(targetUrl, { credentials: "include" });
    if (!response.ok) throw new Error("取不到这个地址：" + response.status);
    const blob = await response.blob();
    const filename = targetUrl.split("/").pop()?.split("?")[0] || "attachment";
    const { serverUrl, apiToken } = await settings();
    if (!serverUrl || !apiToken) throw new Error("还没填服务器地址和访问令牌");
    const form = new FormData();
    form.append("file", blob, filename);
    const uploadResponse = await fetch(
      serverUrl + "/api/extension/attachments/attach?work_id=" + current.work_id,
      { method: "POST", headers: { Authorization: "Bearer " + apiToken }, body: form }
    );
    if (!uploadResponse.ok) throw new Error("服务端返回 " + uploadResponse.status);
    notify("literature-digest", "已附加到《" + (current.title || "当前文献") + "》");
  } catch (error) {
    notify("literature-digest", "附加失败：" + error.message);
  }
});

// ── 测试缝 ────────────────────────────────────────────────────────────────
// 导出标签页生命周期那几个函数，给 `test_background.mjs` 钉"跑完一批标签页回到
// 跑前"这条纪律（②b 的完成标准「要可测」）。本模块已是 `type: module`（manifest
// 第 19 行 + 它 import extract.js），加 `export` 对 service worker 运行时无副作用：
// 浏览器只是加载它，没人消费这些名字。**不要**把 chrome 胶水逻辑搬进 extract.js——
// 那边只放纯函数；标签页收尾天生要碰 `chrome.tabs`，测试用 mock 喂它。
export { OPEN_TABS, TAB_WATCHES, openTab, closeTab, closeFinishedJobTabs, runCommand };
