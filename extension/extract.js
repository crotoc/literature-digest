// 从一段 HTML 文本里读出那几个元数据。**这个文件是纯函数，不碰任何 chrome API**，
// 所以能在 node 里直接测（见 test_extract.mjs）——整个引擎里唯一有判定逻辑的部分
// 就是这里，它值得有测试。
//
// 为什么是正则而不是 DOM：MV3 的 service worker 里**没有 DOM**（`DOMParser` 不存在），
// 而整条爬取链就是在 service worker 里跑的。Paperpile 也是这么做的——它的规则表里
// 全是 `match` 正则和 `rewrite` 改写，离屏文档只用来读 `matchMedia`（深色模式），
// 不解析 DOM。详见计划 §18.1。
//
// **只读元数据，不留正文。** 返回值里不许出现页面正文或 cookie——这是协议的一部分，
// 不是实现细节。加一句"顺手把 HTML 也带回去方便调试"就是违反协议。

// 判定用的词表。**现在只有这一份**——曾经还有一份跑在真 DOM 上的（注入标签页的
// observe.js），两份必然漂移，已经整个删掉了：判断"用户解完验证码了吗"改成在后台
// 重爬一遍（过关记的是 profile 的 cookie，不是那个标签页），于是 DOM 那条路不需要了。
//
// 抄 Paperpile 的地方：它每家出版商的配置里都有 `pdf_restricted_sigs` /
// `login_required_sigs` 两张**正文文案**表，判"拿不到全文"靠扫这些句子，不是看有没有
// 密码框。**按出版商分的那张表现在我们也有了**（`publisher_rules.js`，从它的 bg.js 里
// 抽出来的，见那个文件的头注释）；这里这两张只是**跨站通用的兜底**，命中不了任何一家
// 时才用。抄得保守一点：误报一次就是让用户白点一次"去登录"。
import { PUBLISHER_RULES, BLOCKING_URL_SIGS } from "./publisher_rules.js";

const CHALLENGE_PATTERNS = [
  /just a moment/i,
  /checking your browser/i,
  /verify (you are|you're) human/i,
  /enable javascript and cookies to continue/i,
  /__cf_chl/,
  /captcha/i,
];
// 「这一页本身就是登录页」——用在 **title** 上。学校的登录页标题就是
// "OneVU - Sign In"，而第一步只问用户名、没有密码框（实测，见 test_extract.mjs）。
// 标题上出现 "Sign in" 基本只有一种解释，所以这里收得宽。
const AUTH_TITLE_PATTERNS = [
  /sign in/i,
  /log ?in/i,
  /institutional (access|login)/i,
  /shibboleth/i,
  /athens/i,
  /access through your institution/i,
];

// 「页面上有一道要机构身份的墙」——用在**按钮/链接文字**上。
//
// ★★ **这里刻意不收裸的 `sign in` / `log in`**（2026-11-03 去掉）。
//   旧版收了，于是**任何页头挂着登录链接的站点都命中** —— 实测 PubMed 摘要页上
//   那个常驻的 NCBI「Log in」就让 `has_auth_prompt` 为真，于是一篇压根不需要机构
//   权限的文章被贴上「机构代理没登录」，而用户去登录也不会有任何变化。
//   这正是 `PAYWALL_PATTERNS` 头上那条规则说的事：**全局扫的词表宁可漏，不能误，
//   别收侧栏常驻词。** 旧版的 AUTH_PATTERNS 违反的是它邻居自己写下的规则。
//
// ★ 去掉它**不丢任何区分信息**，因为「真要机构登录」还有五条线索，没有一条依赖
//   裸 "Sign in"：
//     ① 页面上有密码框（`has_password_field`）；
//     ② 下面这几条机构专用措辞，它们不会出现在普通页头上；
//     ③ 命中那一家自己的 `loginRequired` 词表（上游 15 家，按家扫正文）；
//     ④ 登录页的**标题**（上面那张表）；
//     ⑤ 套了代理之后落地主机不在代理域 —— 服务端的强证据，比页面文字硬
//        （见 `features/fulltext` 的 `_record_proxy_session_verdict`）。
//   而「页面上写明没权限」那种整句由 `PAYWALL_PATTERNS` 管，服务端的判定顺序里
//   它**排在要登录之前**，所以也不靠这里。
const AUTH_WALL_PATTERNS = [
  /institutional (access|login)/i,
  /shibboleth/i,
  /athens/i,
  /access through your institution/i,
];

// 补充材料常见的命名方式——href 里出现这些词就不当正文 PDF 候选，和
// `adapters/resolvers/generic_html.py` 的 `_SUPPLEMENTAL_RE` 是同一张表，
// 两边各自维护一份是因为一个跑在 service worker 里（没有 DOM，只能看 href
// 字符串，摸不到链接旁边的说明文字），一个跑在 Python 里能解析完整标签。
// `mmc`/`moesm` 不加 `\b`：真实文件名长这样——`..._MOESM2_ESM.pdf`——前后
// 挨着的都是下划线，正则的 `\w` 本来就包含下划线，`\b` 在这里永远匹配不上。
const SUPPLEMENTAL_HREF_RE =
  /suppl|supporting[\s_-]?information|appendix|additional[\s_-]?file|mmc\d|moesm\d/i;

function looksSupplemental(href) {
  return Boolean(href) && SUPPLEMENTAL_HREF_RE.test(href);
}

// 付费墙 / 没权限的正文文案，**跨站通用的兜底**（按家的那份在 publisher_rules.js）。
// 只收那种不可能出现在可下载页面上的整句，别收 "Get Access" 这类侧栏常驻词——
// 全局扫的词表宁可漏，不能误：误判一次就是把一篇本来能下的文章判成没权限。
const PAYWALL_PATTERNS = [
  /requires? a subscription/i,
  /purchase (this|the) (article|pdf|content)/i,
  /full (content|text) is available to subscribers/i,
  /current credentials do not allow retrieval of the full text/i,
  /review your options for gaining access/i,
  /get access to the full version of this article/i,
  /buy (this )?article/i,
];

// ── 挑战识别（照 Paperpile 的检测器表，见计划 §18.11）────────────────────────
//
// **"是不是挑战页"和"要不要人动手"是两个问题。** 前者决定我们取不到字节，后者决定
// 是自己在后台标签页里解掉（非交互式：浏览器跑完那段 JS 就会写下清关 cookie），还是
// 必须把页面推到用户面前让他点那个方框（交互式）。把两者混成一个 `has_captcha`，
// 结果就是每一次挑战都去打扰人——用户说的"非常不顺滑"就是这么来的。
//
// 判定要用到**响应头和状态码**（Cloudflare 的 `cf-mitigated: challenge` + 403），
// 所以这个函数不像 `extractFromHtml` 那样只吃正文。
const CHALLENGE_MODES = { INTERACTIVE: "interactive", NON_INTERACTIVE: "non_interactive", UNKNOWN: "unknown" };

function headerGet(headers, name) {
  if (!headers) return null;
  if (typeof headers.get === "function") return headers.get(name);
  const hit = Object.keys(headers).find((k) => k.toLowerCase() === name);
  return hit ? headers[hit] : null;
}

const CHALLENGE_DETECTORS = [
  // Cloudflare：403 + （`cf-mitigated: challenge` 响应头 或 挑战平台的脚本路径）。
  // `cType` 从正文里抠：interactive = 那个要勾的方框；managed = 它自己也说不准。
  ({ status, body, headers }) => {
    if (status !== 403) return null;
    const mitigated = (headerGet(headers, "cf-mitigated") || "").toLowerCase();
    if (mitigated !== "challenge" && !/cdn-cgi\/challenge-platform/i.test(body)) return null;
    const cType = (body.match(/cType['"]?\s*:\s*['"]([^'"]+)['"]/) || [])[1];
    const mode =
      cType === "interactive" ? CHALLENGE_MODES.INTERACTIVE
      : cType === "managed" ? CHALLENGE_MODES.UNKNOWN
      : CHALLENGE_MODES.NON_INTERACTIVE;
    return { type: "Cloudflare", mode };
  },
  // AWS WAF：状态码本身就区分了交互与否。
  ({ status, headers }) => {
    const action = (headerGet(headers, "x-amzn-waf-action") || "").toLowerCase();
    if (status === 202 && action === "challenge") return { type: "AWSWaf", mode: CHALLENGE_MODES.NON_INTERACTIVE };
    if (status === 405 && action === "captcha") return { type: "AWSWaf", mode: CHALLENGE_MODES.INTERACTIVE };
    return null;
  },
  ({ status, lower, headers }) => {
    const server = (headerGet(headers, "server") || "").toLowerCase();
    return (status === 403 && server.includes("microsoft-azure-application-gateway")) ||
      lower.includes("<title>azure waf</title>") || lower.includes("/appgwazwaf/") || lower.includes("appgw_azwaf")
      ? { type: "MicrosoftCaptcha", mode: CHALLENGE_MODES.NON_INTERACTIVE }
      : null;
  },
  ({ lower }) =>
    (lower.includes("_incapsula_resource") || lower.includes("incapsula incident id")) &&
    !lower.includes('href="/journalarticle/download')
      ? { type: "Incapsula", mode: CHALLENGE_MODES.NON_INTERACTIVE }
      : null,
  ({ lower }) =>
    lower.includes(".bunny-shield/") || lower.includes("shield-challenge.js")
      ? { type: "BunnyShield", mode: CHALLENGE_MODES.NON_INTERACTIVE }
      : null,
  ({ lower }) =>
    lower.includes("anubis_challenge") || lower.includes("techarohq/anubis")
      ? { type: "Anubis", mode: CHALLENGE_MODES.NON_INTERACTIVE }
      : null,
  ({ lower }) =>
    lower.includes("<altcha-widget") || lower.includes("<title>security challenge</title>")
      ? { type: "ALTCHA", mode: CHALLENGE_MODES.NON_INTERACTIVE }
      : null,
  ({ lower }) =>
    /class=["'][^"']*frc-captcha/.test(lower) || lower.includes("api.friendlycaptcha.com")
      ? { type: "FriendlyCaptcha", mode: CHALLENGE_MODES.UNKNOWN }
      : null,
  ({ lower }) =>
    lower.includes("function leastfactor(") && lower.includes('onload="go()"')
      ? { type: "JSCookieChallenge", mode: CHALLENGE_MODES.NON_INTERACTIVE }
      : null,
  // ★ Elsevier / Science Direct 的 `cra` JS 挑战。排在词表检测器**之前**：它认得出
  //   具体是哪一家、于是知道该等 `cra-ch-clearance`，能自动解；词表只知道"是一道关"。
  //
  //   这几个记号是 2026-11-03 从**真页面**上读到的（代理域下取那个 pdfft 地址，
  //   回来的 54 KB 根本不是 PDF 阅读器）：
  //       <meta http-equiv="refresh" content="0; url=…?ref=cra_js_challenge&fr=njs">
  //       window.location = "…/pdfft?crasolve=1&r=…&ts=…"
  //       window.jsStatus.state = "challenge_submission"
  //       /craft/challenge/pdf/trace/1px?fr=cpcnojs
  //   ⚠️ 它们**不在**上游那两张 blocking 词表里（Paperpile 把 `ref=cra_js_challenge`
  //   写在代码里，不在配置里），所以 ②.b 搬完词表之后这一页仍然认不出来。
  //   ★ 注意状态码是 **200**，不是 403——所以 Cloudflare 那条检测器（要求 403）
  //   不会抢在前面。
  ({ body }) => {
    if (!/ref=cra_js_challenge|crasolve=1|jsStatus\.state\s*=\s*["']challenge_submission["']|\/craft\/challenge\//i.test(body)) {
      return null;
    }
    // ★★ `INTERACTIVE` 是**实测事实**，不是"看起来像"：§96 量到这一家非要一次
    //   真实用户手势（后台标签页 120 秒不动；可见标签页 3 秒走到 cfts/init 就停）。
    //   **「要不要人动手」只有这一个住处**——就是这个 `mode`。扩展的
    //   `shouldSolveInBackground` 和服务端的 `_captcha_label` 都只读它。
    //   ⛔ 2026-11-06 之前这里写的是 `NON_INTERACTIVE`，同时 cookie 表里又标着
    //   `gestureRequired: true`：**同一个问题两个住处、答案相反**。症状是卡片上
    //   对用户说假话（"自动过关没成功"——其实压根没试过）。
    return { type: "ElsevierCra", mode: CHALLENGE_MODES.INTERACTIVE, via: "cra" };
  },
  // ★★ 词表检测器（②.b 搬来的上游 `blocking_body_sigs` / `blocking_url_sigs`）。
  //
  // **必须排在最后。** 前面那几条按状态码 + 响应头认得出**具体是哪一家**挑战供应商，
  // 于是知道该等哪条清关 cookie、能自动解；词表只知道"这是一道关"，知道得更少。
  // 排前面会把本来能自动解的 Cloudflare 抢成"认不出"。
  //
  // 返回 `type: null` 是**刻意的**，不是偷懒：服务端那句人话写着「认不出是哪一家时
  // 退回原来那句，不要编一个家名出来」（`_captcha_label`）。于是卡片上说的是
  // 「需要人机验证」+ 给「去解决」按钮——而在这之前，这一页会被报成
  // 「这篇没有 PDF」，一句误导的结论。`mode: unknown` 配上
  // `canSolveChallenge()` 那道闸，就不会去开一个注定等不到 cookie 的后台标签页。
  ({ body, url }) => {
    const targets = [String(url || "")];
    const clean = deproxifiedUrl(url);
    if (clean) targets.push(clean);
    if (BLOCKING_URL_SIGS.some((re) => targets.some((t) => re.test(t)))) {
      return { type: null, mode: CHALLENGE_MODES.UNKNOWN, via: "url" };
    }
    // 正文词表**只拿命中那一家的**去扫（和 restricted/loginRequired 同一条纪律）。
    const hit = publisherRulesFor(url).find((rule) =>
      (rule.blockingBody || []).some((re) => re.test(body))
    );
    if (hit) return { type: null, mode: CHALLENGE_MODES.UNKNOWN, via: "body:" + hit.name };
    return null;
  },
];

/**
 * 这一跳撞上的是哪种挑战？撞上了回 `{type, mode}`，没撞上回 null。
 *
 * `headers` 可以是 `Headers` 对象，也可以是普通对象（测试里方便）。
 * `url` 是**最终落地地址**——词表检测器里那张全局 url 表要扫它。
 */
function detectChallenge({ status = 0, body = "", headers = null, url = "" } = {}) {
  const context = { status, body, lower: body.toLowerCase(), headers, url };
  for (const detect of CHALLENGE_DETECTORS) {
    const hit = detect(context);
    if (hit) return hit;
  }
  return null;
}

// ── 各家的"清关 cookie"（照 Paperpile 的同名表，见计划 §18.11）────────────────
//
// 非交互式挑战的解法是：在后台标签页里打开那一页，让**真渲染器**跑完它那段 JS，
// 跑完浏览器就会在那个域上写下一条 cookie。所以"解完了没有"这个信号不是"页面加载
// 完了"，而是"**这个域上出现了对应名字的 cookie**"——前者会在挑战还在转圈时就触发。
//
// `focus: true` 表示这一家必须开在前台才肯跑（Azure WAF 实测如此，Paperpile 的表里
// 只有它标了）。其余都后台静默解，用户看不见。
const CHALLENGE_COOKIES = {
  ALTCHA: { cookie: (n) => n === "human_token" },
  Anubis: { cookie: (n) => n.endsWith("-auth") },
  AWSWaf: { cookie: (n) => n === "aws-waf-token" },
  BunnyShield: { cookie: () => true },
  Cloudflare: { cookie: (n) => n === "cf_clearance" },
  CryptoPoW: { cookie: (n) => n === "POWSESS" },
  FriendlyCaptcha: { cookie: () => true },
  Incapsula: { cookie: (n) => n.startsWith("visid_incap_") || n === "reese84" },
  JSCookieChallenge: { cookie: () => true },
  MicrosoftCaptcha: { cookie: (n) => n.endsWith("_azwaf_jsclearance"), focus: true },
  // ★ Elsevier / Science Direct 自己那道 `cra` 挑战（②.d，2026-11-03 **实测**出来的）。
  //   计划里原来写的是「Elsevier 的 `cra`（Akamai）」——**名字猜错了**。
  //   做法：开一个 `active:false` 后台标签页打开那个 pdfft 地址，前后比 cookie 的
  //   **名字**差集（不读值），新出现的恰好一条：
  //       cra-ch-clearance @ www-sciencedirect-com.proxy.library.vanderbilt.edu
  //   同一跑还量到了挑战链的形状：
  //       /pdfft?… → ?ref=cra_js_challenge → pdf-sciencedirectassets-com…/craft/capi/cfts/init
  //   最后那一跳正是上游 `blocking_url_sigs` 里那条 `/craft/capi/cfts/init`（②.b 搬了）。
  //   ★★ 2026-11-05 量到底了（决策史 §96）：**这道关后台解不了，而且人工也救不了
  //   我们**。真实用户手势能让 `cra-ch-clearance` 3 秒落地、人也能在标签页里拿到
  //   PDF；但**人刚亲手清过的那一篇**，SW 里 fetch 同一个地址回来的还是 53 KB 挑战页。
  //   ⛔ **这里原来写的解释是错的**（2026-11-06 纠）：原文说它靠 `Sec-Fetch-Dest`
  //   （`document` vs `empty`，脚本禁止设置的那类头）区分。读 Paperpile 的码之后
  //   确认不是——它的关卡在 URL 里那个**算出来的答案**上（`crasolve` 整套加密），
  //   而 `sec-ch-ua` 也不是 forbidden header。
  //   ★ **观察仍然成立，解释是错的**。既然解释错了，"人清过之后 SW 还是拿到挑战页"
  //   这条读数就还没有机制上的说法，而它只测过一次——值得复测（⑨.d）。
  //   Paperpile 能过是因为 `crasolve` 把答案一起算了——明确不做。
  //   顺带：这道关其实是**两段**的，第二条 cookie 是 `CraftCapiVerify`（落在
  //   `pdf-sciencedirectassets-com…`）。这里**不加它**——加了也过不去，而
  //   "一个永远不起作用的开关比没有更糟"。
  //   ★ 「要不要人动手」**不在这张表里**：它的住处是检测器报的 `mode`
  //     （`ElsevierCra` 报 `INTERACTIVE`，见上面那条检测器）。这张表只回答
  //     "等哪条清关 cookie" 这一个问题。两个问题分开放，别再像 ⑤.e 那样
  //     给同一个事实开第二个住处。
  //   ⛔ **2026-11 中旬一度对这一家加过 `swFetchIgnoresClearance` 标记，整段
  //   禁用了 `trySolveInteractiveWithExistingClearance`**，理由是 §96 量到
  //   "重新 fetch 同一个还没跳转过的挑战入口地址"不行。但用户 2026-11-24 指出：
  //   这家在清关 cookie 有效期内**本来就能自动下载成功**，是那次改动把这条路堵
  //   死的——§96 测的是"原地重取同一个地址"，和 `trySolveInteractiveWithExisting
  //   Clearance` 实际做的"**等标签页自己跳转、取跳转后的新地址**"不是同一件事，
  //   当时把两者混为一谈了。按用户要求撤回那次改动，这家和其它家一样正常走
  //   `canSolveChallenge` 这道闸。
  ElsevierCra: { cookie: (n) => n === "cra-ch-clearance" },
};

/**
 * 这一家的清关 cookie 我们知不知道——**知道才值得开后台标签页去解**。
 *
 * ★ 没有这道闸的后果（②.c 开工前就看见了）：`solveChallengeInTab` 靠
 *   `CHALLENGE_COOKIES[type]` 才知道等哪条 cookie，表里没有这一家就**永远等不到**，
 *   白耗一整个超时——而且是每一篇都耗一次。词表检测器报的正是 `type: null`，
 *   所以这道闸不是防御性编程，是那条新路径的必需品。
 */
function canSolveChallenge(type) {
  return Boolean(type) && Object.prototype.hasOwnProperty.call(CHALLENGE_COOKIES, type);
}

/**
 * 这一页是不是**瞬时反爬中间页**——原地重试一次就过去的那种。纯函数，好测。
 *
 * 判据是**标题是空白的**，加上"什么挡路的东西都没认出来、也一个候选都没找到"。
 *
 * ★ 为什么是标题：2026-11-03 把这个库里 106 条判成 `pdf_not_found` 的 trace 的
 *   最后一次观察按落地主机分了组，拿到两种长得几乎一样、但**处置完全相反**的页面——
 *
 *     MDPI 的中间页     `title: "&nbsp;"`     —— 重试一次就成（实测 work 929）
 *     Elsevier 跳板页   `title: "Redirecting"` —— 重试 97 次也还是那一页
 *
 *   两边的其它白名单字段**一模一样**（is_pdf/has_captcha/has_paywall/has_auth_prompt
 *   全 false，`found_pdf_links` 全空）。所以能把它们分开的只有标题：真页面总有个
 *   标题，瞬时中间页渲染出来的是个占位符。
 *   跳板页要修的是**另一件事**（从表单里抽真地址，计划 6.3），不是重试。
 *
 * `&nbsp;` 要当空白算——`extractFromHtml` 不解 HTML 实体，取回来就是那六个字符。
 */
function looksLikeTransientInterstitial(observation = {}) {
  if (observation.is_pdf || observation.has_captcha) return false;
  if (observation.has_paywall || observation.has_auth_prompt) return false;
  if (observation.has_password_field) return false;
  if ((observation.found_pdf_links || []).length) return false;
  const title = String(observation.title || "")
    .replace(/&nbsp;|&#160;|&#xa0;/gi, " ")
    .replace(/\s+/g, "")
    .trim();
  return title === "";
}

/**
 * 这一跳要不要**自己开后台标签页**去解这道关。纯函数，好测。
 *
 * ★ 为什么把这几个条件搬出 background.js：它们原来是 background.js 里的一个
 *   `if`，而**那个文件没有测试载体**（service worker 模块，import 就要 chrome
 *   stub）。于是「认不出是哪一家就不要开标签页」这条完成标准只能在
 *   `canSolveChallenge` 那一层量到，闸在调用处被摘掉也没人会失败——②.f 的变异
 *   探针把这个洞量出来了（4/5，活下来的就是它）。
 *   搬成纯函数之后：**判断**本身全有判据，调用处只剩一个表达式。
 *   残留的洞（有人把整个 `if` 删了）靠 test_extract.mjs 末尾那条**结构断言**兜，
 *   它读 background.js 的源码，是弱判据，但能接住"整块被删掉"。
 */
function shouldSolveInBackground({ attempt, mode, type, solveCount, maxSolves }) {
  if (attempt !== 0) return false;              // 只在第一跳试，别每跳都开一个
  if (!mode) return false;                      // 压根没认出是一道关
  if (mode === CHALLENGE_MODES.INTERACTIVE) return false;  // 要人点那个方框，别抢
  // `UNKNOWN`（比如 Cloudflare 的 `cType: "managed"`）是 Cloudflare **自己也
  // 说不准**要不要人动手——如果它这次确实要人，一个 `active:false` 的后台
  // 标签页原理上永远等不到清关 cookie，`CHALLENGE_SOLVE_TIMEOUT_MS`（25 秒）
  // 就白等满。实测这条真会撞上（Neuron/Cloudflare "managed"，2026-11-16）：
  // 25.58 秒烧在这儿，紧接着代理路径 190 毫秒就诊断出真正原因（SSO 过期）。
  // 不确定时交回给更快的路径（服务端自动代理重试，或人工「去解决」），别赌。
  if (mode === CHALLENGE_MODES.UNKNOWN) return false;
  if (!canSolveChallenge(type)) return false;   // 不知道等哪条清关 cookie → 白等
  return solveCount < maxSolves;                // 封顶，别无限开
}

/** 这条 cookie 是不是「<type> 这一家的清关 cookie」。 */
function matchesChallengeCookie(type, cookieName) {
  const entry = CHALLENGE_COOKIES[type];
  return entry ? entry.cookie(cookieName) : false;
}

/**
 * cookie 的 domain 算不算落在我们正在解的那个主机上。
 *
 * cookie 的 domain 常常带前导点（`.wiley.com`），而且挑战可能把 cookie 写在父域上，
 * 所以不能用字符串相等。最后那条"去掉各自第一段再比"是 Paperpile 的写法，用来接住
 * "写在兄弟子域上"的情况。
 */
function matchesChallengeDomain(host, cookieDomain) {
  const domain = String(cookieDomain || "").replace(/^\./, "");
  if (!domain) return false;
  if (host === domain || host.endsWith("." + domain)) return true;
  if (host.split(".").length < 3) return false;
  return host.split(".").slice(1).join(".") === domain.split(".").slice(1).join(".");
}

function absoluteUrl(href, base) {
  try {
    return new URL(href, base).href;
  } catch (e) {
    return null;
  }
}

/** 从一段 HTML 文本里读出那几个元数据。**只读元数据，不留正文。** */
// ── 认出这是哪家出版商 ────────────────────────────────────────────────────────

/**
 * **把 EZproxy 改写过的主机名还原回去**（= Paperpile 的 `deproxify`）。
 *
 * EZproxy 的 dash 模式把 `advanced.onlinelibrary.wiley.com` 改写成
 * `advanced-onlinelibrary-wiley-com.proxy.library.vanderbilt.edu`——**点变成了横杠**。
 * 于是词表里 `onlinelibrary\.wiley\.com` 这种把点转义过的正则在代理域下一条都
 * 匹配不上，而**代理域恰恰是最需要规则的地方**（付费墙文章全走代理）。
 *
 * 实测 job 215/216：Wiley 两篇在代理域下一条"认出"都没打印，全靠通用兜底。
 * Atypon 当时能命中纯属巧合——它那条 `science.org` 的点没转义，`.` 正好匹配到 `-`。
 *
 * 只在**匹配**时用还原后的地址；算出来的下一跳仍然基于真实（带代理的）地址，
 * 否则就跳出代理域了（一条 job 换到代理之后要一直走代理，见计划 §18.10②）。
 *
 * 判据保守：主机名至少 4 段、且第一段带横杠。`my-site.com` 这种只有 2 段，
 * 不会被误当成代理地址。认不出就回 null。
 */
function deproxifiedUrl(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  const labels = parsed.hostname.split(".");
  if (labels.length < 4 || !labels[0].includes("-")) {
    return null;
  }
  const restored = labels[0].replace(/-/g, ".");
  if (!restored.includes(".")) {
    return null;
  }
  parsed.hostname = restored;
  return parsed.toString();
}

/**
 * 我们**真的实现了**的站点专属 fn（= 上游 `fn:"<名字>"` 那一类步骤）。
 *
 * 上游有 21 个 fn，`JqMeta`（98 处）我们用 `metaPdfUrl` 实现、在生成器里直接
 * 变成 `{meta:true}`；其余 20 个里**现在只实现了 `Elsevier`**（⑤.d）。
 * ★ 没实现的那些，生成器会把**整条规则丢掉**（`emit_step` 回 None）——
 *   所以这里只负责"实现了的"，不负责"该不该跑"，一个问题一个住处。
 */
const PUBLISHER_FNS = { Elsevier: elsevierPdfUrl };

/** 跑一个站点专属 fn；没实现就回 null（引擎据此判这条规则不适用）。 */
function runPublisherFn(name, html, baseUrl) {
  const fn = PUBLISHER_FNS[name];
  return fn ? fn(html, baseUrl) : null;
}

/** 这个 fn 我们实现了吗。生成器和测试都要问它，别各写一份名单。 */
function hasPublisherFn(name) {
  return Object.prototype.hasOwnProperty.call(PUBLISHER_FNS, name);
}

/**
 * **把一个绝对地址重新套回代理**（= `deproxifiedUrl` 的反方向）。
 *
 * ★ 为什么需要它（⑤.a 实测）：Elsevier 跳板页藏真地址的那个隐藏域是 URL 编码的，
 *   **EZproxy 的链接改写器漏掉了它**——套代理取回来的那一页里，`redirectURL` 仍然
 *   是裸的 `https://www.sciencedirect.com/…`。跟着它走就**跳出代理域 = 没权限**，
 *   而「一条 job 换到代理之后要一直走代理」是这条链的铁律（服务端那边由
 *   `_current_target_url` 守着，扩展这边原来没人守）。
 *
 * ★ 这是**通用缺口**，不止 Elsevier：任何规则从页面内容里算出的绝对地址都有这个毛病。
 *
 * 规则：
 *   · 当前跳**不在**代理域上 → 原样返回（别乱套，那会把直取路径也拐进代理）
 *   · 下一跳已经在**同一个**代理域上 → 原样返回（别套娃）
 *   · 否则把下一跳的主机名按 dash 模式改写：`www.sciencedirect.com` →
 *     `www-sciencedirect-com.<代理域>`（dash 模式已实测：`linkinghub-elsevier-com.proxy…`）
 */
function reproxifiedUrl(nextUrl, currentUrl) {
  let next;
  let current;
  try {
    next = new URL(nextUrl);
    current = new URL(currentUrl);
  } catch (e) {
    return nextUrl;
  }
  const labels = current.hostname.split(".");
  // 和 `deproxifiedUrl` 同一条保守判据：至少 4 段、第一段带横杠。
  if (labels.length < 4 || !labels[0].includes("-")) {
    return nextUrl;
  }
  const proxyDomain = labels.slice(1).join(".");
  if (next.hostname === proxyDomain || next.hostname.endsWith("." + proxyDomain)) {
    return nextUrl; // 已经在代理域里了
  }
  next.hostname = next.hostname.replace(/\./g, "-") + "." + proxyDomain;
  return next.toString();
}

/**
 * 这个地址归哪几家管。可能命中多家——取并集，按表里的先后顺序试。
 *
 * **真实地址和还原后的地址都拿去匹配**（见 `deproxifiedUrl`）。
 */
function publisherRulesFor(url) {
  const targets = [String(url || "")];
  const clean = deproxifiedUrl(url);
  if (clean) {
    targets.push(clean);
  }
  return PUBLISHER_RULES.filter((rule) =>
    rule.urls.some((re) => targets.some((target) => re.test(target)))
  );
}

// ── 步骤原语（= Paperpile 的 `executeStep` 里那三种 step）────────────────────────
//
// Paperpile 每家出版商配的是一串**固定**步骤（`rules[].steps[]`，见
// publisher_rules.js），每一步只有三种：
//
//   · `rewrite` —— 纯改写地址，**不发请求**（Frontiers 的"文章页 URL 加个 /pdf"
//     就是一步到位，一次网络往返都不用）；
//   · `match`   —— 取回正文，用正则抽出下一跳（Nature 的 `c-pdf-download__link`
//     这种：PDF 链接**不在** `citation_pdf_url` 里，只能按它的 class 抓）；
//   · `fn`      —— 少数站点的 JS 兜底。它那 20 个里 `JqMeta` 占 98 处，就是读
//     `citation_pdf_url`，我们用 `metaPdfUrl` 实现，表里记成 `{meta:true}`；
//     其余 19 个各站一个，依赖 cheerio 和它自己的 fetchClient，没法照搬。
//
// 这三个都是纯函数，所以能单测。真正发请求的那半边在 background.js 的 `visitPage`。

/** `citation_pdf_url` 的两种属性顺序都要认（= `fn:"JqMeta"`）。 */
function metaPdfUrl(html, baseUrl) {
  // `=` 两边允许空格——Paperpile 的 `pdf_body_sigs` 就是这么写的。收紧成
  // `name="citation_pdf_url" content="..."` 的话，属性顺序一反就抓不到。
  const meta =
    html.match(
      /<meta[^>]*name\s*=\s*["']\s*citation_pdf_url\s*["'][^>]*content\s*=\s*["']([^"']+)["']/i
    ) ||
    html.match(
      /<meta[^>]*content\s*=\s*["']([^"']+)["'][^>]*name\s*=\s*["']\s*citation_pdf_url\s*["']/i
    );
  return meta ? absoluteUrl(meta[1], baseUrl) : null;
}

/**
 * 按 `[正则, 替换串]` 改写地址。**没改动就回 null**——照 Paperpile
 * （`processRewrite` 里 `if (c === u) return null`）：规则没咬住这个地址，
 * 说明这条 rule 不适用，该换下一条，而不是拿原地址再取一遍。
 */
function applyRewrite(url, rewrite) {
  const [pattern, replacement] = rewrite || [];
  if (!pattern || typeof replacement !== "string" || !url) {
    return null;
  }
  const next = String(url).replace(pattern, replacement);
  return next === url ? null : next;
}

/**
 * 从正文里用正则抽第一个捕获组当下一跳，相对地址按**落地页**解析。
 *
 * ★ 捕获到的值如果是**被百分号编码过的绝对地址**（`https%3A%2F%2F…`），先解一次码。
 *   不新开一种 step 类型，就在这里认——判据窄到不可能误伤：一个正常的 href 不会
 *   以 `https%3A%2F%2F` 开头。
 *   为什么需要它：Elsevier 跳板页藏真地址的那个隐藏域就是编码过的（⑤.a 实测）
 *       <input type="hidden" name="redirectURL"
 *              value="https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2F…">
 *   不解码的话 `new URL()` 会把它当成**相对路径**，拼出
 *   `linkinghub…/retrieve/https%3A%2F%2F…`，取回来当然是 404。
 */
function applyMatch(html, pattern, baseUrl) {
  if (!pattern) {
    return null;
  }
  const hit = String(html || "").match(pattern);
  if (!hit || !hit[1]) {
    return null;
  }
  let value = hit[1];
  if (/^https?%3a%2f%2f/i.test(value)) {
    try {
      value = decodeURIComponent(value);
    } catch (e) {
      /* 坏的 % 序列：当原样处理，交给 absoluteUrl 去判 */
    }
  }
  return absoluteUrl(value, baseUrl);
}

/**
 * **Science Direct 的 PDF 地址**：从文章页内嵌的 JSON 里拼出来（= 上游 `fn:"Elsevier"`）。
 *
 * ★ 为什么非得这样：⑤.a 实测代理域下的 SD 文章页（194 KB，200）**既没有
 *   `citation_pdf_url`、也没有任何 pdf 链接**。通用层在这一家身上是 0 个候选。
 *   真东西在一段 JSON 里：
 *       "pdfDownload":{"isPdfFullText":false,"urlMetadata":{
 *           "queryParams":{"md5":"c3639…","pid":"1-s2.0-S0301008221000897-main.pdf"},
 *           "pii":"S0301008221000897","pdfExtension":"/pdfft","path":"science/article/pii"}}
 *   拼法（照 Paperpile）：`/{path}/{pii}{pdfExtension}?md5=…&pid=…&download=true`
 *
 * ★ **用括号配对 + JSON.parse，不用贪婪正则。** 计划 6.3 抄下来的那条贪婪正则在
 *   195 KB 的文档上会把 md5 和 pid 从**不同地方**各抓一个，拼出无效地址（404）。
 *   这一页上 `pdfDownload` 只出现 1 次，但判据不该依赖"只出现一次"这个巧合。
 *
 * ★ 地址按**当前页**解析（`baseUrl`）：当前页在代理域上，拼出来的就留在代理域里。
 *   跳出代理域就没权限了（一条 job 换到代理之后要一直走代理）。
 */
function elsevierPdfUrl(html, baseUrl) {
  const key = '"pdfDownload":';
  const start = String(html || "").indexOf(key);
  if (start < 0) {
    return null;
  }
  let depth = 0;
  let end = -1;
  for (let i = start + key.length; i < html.length; i += 1) {
    const ch = html[i];
    if (ch === "{") {
      depth += 1;
    } else if (ch === "}") {
      depth -= 1;
      if (depth === 0) {
        end = i + 1;
        break;
      }
    }
  }
  if (end < 0) {
    return null;
  }
  let meta;
  try {
    meta = JSON.parse(html.slice(start + key.length, end));
  } catch (e) {
    return null;
  }
  const url = (meta && meta.urlMetadata) || {};
  const query = url.queryParams || {};
  if (!url.path || !url.pii || !url.pdfExtension || !query.md5 || !query.pid) {
    return null; // 缺一个就别拼半截地址出来
  }
  const rel = `/${url.path}/${url.pii}${url.pdfExtension}` +
    `?md5=${encodeURIComponent(query.md5)}` +
    `&pid=${encodeURIComponent(query.pid)}&download=true`;
  return absoluteUrl(rel, baseUrl);
}

function extractFromHtml(html, finalUrl, response = null) {
  const titleMatch = html.match(/<title[^>]*>([\s\S]{0,300}?)<\/title>/i);
  const title = titleMatch ? titleMatch[1].replace(/\s+/g, " ").trim() : "";

  // ★ `cf-turnstile` 是 Cloudflare 官方文档里 Turnstile 挂件容器的 class 名
  //   （真渲染出来的那个验证码框）——**不能**改回"整页随便哪儿出现
  //   `challenges.cloudflare.com` 这串域名就算命中"的旧写法。真实撞过的反例
  //   （work 964，Ovid 的 Cdk5 一文）：页面是一篇正常的长文章（正文 5 万+
  //   字符），里面某个和这篇文章毫不相关的分析/表单组件把 Turnstile 的**加载
  //   脚本地址**写进了一段 JSON 配置（`"captchaProps":{"cfTurnstileCaptchaScript":
  //   "https://challenges.cloudflare.com/..."}`）——域名字符串确实出现了，但
  //   没有任何验证码挂件真的渲染在页面上挡着用户。旧写法把"这个域名被提到过"
  //   当成"有验证码在挡路"，整篇文章因此被误判成 has_captcha，连 PDF 候选链接
  //   都没抽就放弃了。和 `g-captcha`/`h-captcha` 用的是同一条纪律：认**挂件
  //   容器真的渲染出来的 class**，不认"脚本地址在正文某处出现过"——后者只能
  //   证明"这页加载过这个库"，不能证明"这页现在正拿它挡用户"，第 643 行那段
  //   注释讲的是同一类风险，只是当时只堵了词表检测器那一半，没堵到这边。
  const hasChallengeMarkup =
    /id=["']challenge-form["']|id=["']cf-challenge-running["']|class=["'][^"']*\b(?:[gh]-captcha|cf-turnstile)\b/i.test(
      html
    );
  // 挑战页的两个真特征：标题就是那句话，以及整页**几乎没有可读内容**。
  //
  // **不要拿这些词去扫整份 HTML 就下结论**——过完验证的正文页里仍然留着 Cloudflare
  // 的脚本（`__cf_chl`、`captcha` 字样随处可见），那样每个套了 CF 的出版商页面都会
  // 被判成"还在验证码上"，任务永远停在 captcha_required（实测踩过，§13.4②）。
  //
  // 量的是**可见文字**，不是 HTML 字节数。挑战页的特点正是"一大坨脚本 + 几乎没有
  // 文字"，按字节数量会把它算成"厚的"；反过来一篇十几 KB 的短文章页会被算成"薄的"
  // 而误判（test_extract.mjs 里有这个用例）。1200 这个阈值沿用之前那份 DOM 实现
  // （`body.innerText.length < 1200`）——它是实跑验过的。
  const visibleText = html
    .replace(/<(script|style|noscript)\b[\s\S]*?<\/\1>/gi, " ")
    .replace(/<[^>]*>/g, " ")
    .replace(/&[a-z#0-9]+;/gi, " ")
    .replace(/\s+/g, " ")
    .trim();
  const looksThin = visibleText.length < 1200;
  const hasChallengeText =
    CHALLENGE_PATTERNS.some((re) => re.test(title)) ||
    // 薄页面才看正文。注意扫的是整份 HTML（挑战页的线索如 `__cf_chl` 在脚本里，
    // 不在可见文字里），"薄"这个前提已经由 visibleText 把正文页挡在外面了。
    (looksThin && CHALLENGE_PATTERNS.some((re) => re.test(html)));

  // 链接/按钮的文字（登录入口的措辞），顺带标题——学校的登录页标题就是
  // "OneVU - Sign In"，而页面上第一步只问用户名，没有密码框。
  const clickableText = (html.match(/<(?:a|button)\b[^>]*>([\s\S]{0,120}?)<\/(?:a|button)>/gi) || [])
    .join(" | ")
    .replace(/<[^>]*>/g, " ");
  // 这个地址归哪几家出版商管——只拿命中那几家的词表去扫正文（见 publisher_rules.js
  // 头注释里"不能合成全局表"那一条）。
  const publishers = publisherRulesFor(finalUrl);

  // **"没权限"和"要登录"是两件事**，别合成一个标志：
  //   · 没权限（restricted）= 登录也没用，学校没订 / 要单独买 → 这一篇就此收尾；
  //   · 要登录（login）    = 登录就能拿到 → 把人指去设置页登机构代理。
  // Paperpile 自己也是分成 ACCESS_RESTRICTED / LOGIN_REQUIRED 两个 error 的。
  const hasPaywall =
    publishers.some((rule) => rule.restricted.some((re) => re.test(html))) ||
    PAYWALL_PATTERNS.some((re) => re.test(html));
  // **两张表各扫一处，不是同一张表扫两遍**（见它们各自的头注释）：标题上的
  // "Sign in" 基本只有一种解释，按钮文字上的则到处都是。
  const hasAuthPrompt =
    AUTH_TITLE_PATTERNS.some((re) => re.test(title)) ||
    AUTH_WALL_PATTERNS.some((re) => re.test(clickableText)) ||
    publishers.some((rule) => rule.loginRequired.some((re) => re.test(html)));

  const links = [];
  const metaUrl = metaPdfUrl(html, finalUrl);
  if (metaUrl && !looksSupplemental(metaUrl)) {
    links.push(metaUrl);
  }
  const relPdf = html.match(
    /<link[^>]+rel=["']alternate["'][^>]+type=["']application\/pdf["'][^>]*href=["']([^"']+)["']/i
  );
  if (relPdf) {
    const relHref = absoluteUrl(relPdf[1], finalUrl);
    if (relHref && !looksSupplemental(relHref)) {
      links.push(relHref);
    }
  }
  // ★ 正文里随手扫出来的 `href` 这一级是最不可信的来源——真实撞到的 bug
  //   （work 1530，Pushpakom 那篇药物重定位综述）：文章讨论的某个药物，正文里
  //   引了药监局的产品说明书 PDF、出版商自己财报的 PDF，单看"以 .pdf 结尾"
  //   完全合法，但跟这篇文章毫无关系——拦得住的只有"域名跟文章自己的域名
  //   对不上"这一条，补充材料那几个关键词（mmc/moesm/supplement）拦不住
  //   它，因为它压根不是补充材料，是正文里提到的别的文献。
  //   `metaUrl`/`relPdf` 是出版商自己写的标签，哪怕跨域（补充材料常挂在
  //   CDN 子域名）也还是在说"这是我这篇文章的资源"，不做这道域名限制。
  const articleHost = hostOf(finalUrl);
  const hrefs = html.match(/href=["']([^"']+)["']/gi) || [];
  hrefs.forEach((raw) => {
    const href = absoluteUrl(raw.slice(6, -1), finalUrl);
    if (!href || !/\.pdf(\?|#|$)|\/pdf\/|\/pdfdirect\/|\/epdf\/|type=printable/i.test(href)) {
      return;
    }
    if (looksSupplemental(href)) {
      return;
    }
    if (articleHost && hostOf(href) !== articleHost) {
      return;
    }
    links.push(href);
  });
  // Wiley：`/doi/pdf/<doi>` 是 HTML 阅读器页，真文件在 `/doi/pdfdirect/<doi>`，
  // 而且它的下载按钮是 JS 控件，页面上抓不到对应的链接。见 observe.js 同一段注释。
  const direct = [];
  links.forEach((href) => {
    if (href && /\/doi\/pdf\//.test(href)) {
      direct.push(href.replace("/doi/pdf/", "/doi/pdfdirect/"));
    }
  });

  const challenge = detectChallenge({
    status: response ? response.status : 0,
    body: html,
    headers: response ? response.headers : null,
    url: finalUrl,
  });

  return {
    url: finalUrl,
    title,
    is_pdf: false,
    // 两条线合并：词表/标题那套启发式（覆盖 200 的挑战页，比如 `Just a moment...`）
    // 和检测器表（要看状态码和响应头，分得出交互与否）。
    has_captcha: hasChallengeMarkup || hasChallengeText || challenge !== null,
    // **要不要人动手**由这两个字段回答，不要再从 has_captcha 猜。null = 没撞上
    // 检测器表里的任何一家（可能仍然 has_captcha=true，那是启发式命中的）。
    challenge_type: challenge ? challenge.type : null,
    challenge_mode: challenge ? challenge.mode : null,
    has_password_field: /<input[^>]+type=["']password["']/i.test(html),
    has_auth_prompt: hasAuthPrompt,
    // 出版商自己写明了"你没有这篇的访问权限"。和 has_auth_prompt 不同，**它是终态**：
    // 再换一条路、再登一次都没用，服务端据此直接收尾（reason=access_restricted），
    // 而不是把任务吊在"去登录"上等一个永远不会有用的点击。
    has_paywall: hasPaywall,
    found_pdf_links: Array.from(new Set(direct.concat(links).filter(Boolean))).slice(0, 5),
  };
}

function hostOf(url) {
  try {
    return new URL(url).host;
  } catch (e) {
    return url;
  }
}

/**
 * 主机名，**不带端口**——和 cookie 的 domain 比对只能用这个。
 *
 * `hostOf` 回的是 `host`（含端口，给日志看的）。拿 `127.0.0.1:18099` 去和 cookie 的
 * domain `127.0.0.1` 比永远不相等，于是"等清关 cookie"永远等不到（实测踩过）。
 */
function hostnameOf(url) {
  try {
    return new URL(url).hostname;
  } catch (e) {
    return url;
  }
}

/**
 * 取可注册域，拼成 DNR 的 `urlFilter`（照 Paperpile 的 `getChromeUrlFilter`）。
 *
 * 为什么不按完整 URL 匹配：这一跳会**跟重定向**（`redirect: "follow"`），落地
 * 地址事先不知道，而 Referer 恰恰是在重定向之后那一下才被校验的。按可注册域匹配
 * 才能覆盖 `academic.oup.com` → `watermark02.silverchair.com` 之外的同域跳转。
 *
 * `n.length <= 3` 那条是为了 `co.uk` / `ac.uk` 这类两段后缀——够用的近似，不值得
 * 为它引一份 public suffix list。
 *
 * **结尾不写 `/*`**（Paperpile 写了）：`||host/*` 要求域名后紧跟 `/`，带端口的地址
 * （`host:18099/x`）就匹配不上，规则静默失效。出版商都用默认端口所以 Paperpile 碰
 * 不到，我们拿本地回显服务器验证时一头撞上。`||host` 本身就是"这个域或它的子域"。
 */
function urlFilterFor(url) {
  try {
    const { hostname } = new URL(url);
    // IP 字面量没有"可注册域"可言，按域名去切会切出 `17.0.1` 这种匹配不上任何东西的
    // 东西（实测踩过：拿 172.17.0.1 的回显服务器验证时规则静默不生效）。整个拿来用。
    if (/^\d+\.\d+\.\d+\.\d+$/.test(hostname) || hostname.startsWith("[")) {
      return `||${hostname}`;
    }
    const [tld, sld, third] = hostname.split(".").reverse();
    let domain = `${sld}.${tld}`;
    if (sld && sld.length <= 3 && third) {
      domain = `${third}.${domain}`;
    }
    return `||${domain}`;
  } catch {
    return "<all_urls>";
  }
}

/**
 * 后台标签页是不是已经走过了代理认证：落在**改写过主机名**的代理子域上
 * （`www-xxx-com.<代理主机>`）。停在代理自己的登录端点、`login.` 子域、
 * Shibboleth 回调，或者代理域外的学校登录页上，都还不算。
 *
 * 认不出的代理形态（不改写主机名的）一律回 false——调用方等满超时再取，只是慢些。
 */
function isPastProxyLogin(tabUrl, loginUrl) {
  try {
    const tab = new URL(tabUrl);
    const proxyHost = new URL(loginUrl).hostname;
    return (
      tab.hostname.endsWith("." + proxyHost) &&
      !tab.hostname.startsWith("login.") &&
      !/\/login\/?$|\/Shibboleth\.sso\//i.test(tab.pathname)
    );
  } catch (e) {
    return false;
  }
}

export {
  isPastProxyLogin,
  applyMatch,
  deproxifiedUrl,
  publisherRulesFor,
  applyRewrite,
  metaPdfUrl,
  CHALLENGE_PATTERNS,
  AUTH_TITLE_PATTERNS,
  AUTH_WALL_PATTERNS,
  PAYWALL_PATTERNS,
  CHALLENGE_MODES,
  CHALLENGE_COOKIES,
  matchesChallengeCookie,
  matchesChallengeDomain,
  absoluteUrl,
  detectChallenge,
  canSolveChallenge,
  shouldSolveInBackground,
  looksLikeTransientInterstitial,
  elsevierPdfUrl,
  reproxifiedUrl,
  runPublisherFn,
  hasPublisherFn,
  extractFromHtml,
  hostOf,
  hostnameOf,
  urlFilterFor,
};
