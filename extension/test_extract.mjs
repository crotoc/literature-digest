// extract.js 的单元测试。跑法：`node --test extension/test_*.mjs`（node 自带 test
// runner，
// ★ **不要写 `node --test extension/`**：node 25 起把目录参数当模块解析，报
// `MODULE_NOT_FOUND`，看着像代码坏了而其实是量具的跑法过期了。
// 零依赖——这个项目没有 JS 测试框架，也不该为这几个用例引一个）。
//
// 这里覆盖的每一条都是**实跑踩出来的**，不是凭想象列的边界：出处写在各自的用例名
// 和注释里（计划 §13.4 / §16.2 / §17.3 / §18.1）。改词表或正则之前先跑这个文件。

import { test } from "node:test";
import assert from "node:assert/strict";
import {
  extractFromHtml,
  absoluteUrl,
  detectChallenge,
  matchesChallengeCookie,
  CHALLENGE_COOKIES,
  matchesChallengeDomain,
  hostOf,
  hostnameOf,
  urlFilterFor,
  applyRewrite,
  applyMatch,
  metaPdfUrl,
  deproxifiedUrl,
  publisherRulesFor,
  canSolveChallenge,
  shouldSolveInBackground,
  looksLikeTransientInterstitial,
  elsevierPdfUrl,
  reproxifiedUrl,
  hasPublisherFn,
  isPastProxyLogin,
} from "./extract.js";
import { PUBLISHER_RULES, BLOCKING_URL_SIGS } from "./publisher_rules.js";

const BASE = "https://example.org/doi/10.1000/xyz";

/** 造一张"厚"页面：验证码判定里有"页面很薄才算挑战页"这一条，正文页不能被误判。 */
function thickPage(inner) {
  return `<html><head><title>An Article</title></head><body>${inner}${"<p>正文填充。</p>".repeat(900)}</body></html>`;
}

test("citation_pdf_url：两种属性顺序都要认", () => {
  // Paperpile 的 pdf_body_sigs 就是写了两条正则来覆盖两种顺序。收紧成单一顺序的话，
  // 属性一反就抓不到。
  const a = extractFromHtml(
    thickPage('<meta name="citation_pdf_url" content="/doi/pdf/10.1000/xyz">'),
    BASE
  );
  const b = extractFromHtml(
    thickPage('<meta content="/doi/pdf/10.1000/xyz" name="citation_pdf_url">'),
    BASE
  );
  assert.ok(a.found_pdf_links.includes("https://example.org/doi/pdf/10.1000/xyz"));
  assert.deepEqual(a.found_pdf_links, b.found_pdf_links);
});

test("citation_pdf_url：= 两边有空格也要认", () => {
  const got = extractFromHtml(
    thickPage('<meta  name = "citation_pdf_url"  content = "/x.pdf" />'),
    BASE
  );
  assert.ok(got.found_pdf_links.includes("https://example.org/x.pdf"));
});

test("Wiley：/doi/pdf/ 要在候选里补一条 /doi/pdfdirect/ 并排在前面", () => {
  // 实测 adma.74899：/doi/pdf/<doi> 是 HTML 阅读器页，真文件在 /doi/pdfdirect/<doi>，
  // 而且 Wiley 的下载按钮是 JS 控件，页面上没有对应的 <a href> 可抓。
  // Paperpile 对 Wiley 的规则就是 rewrite ["(.*)(/pdf/)(.*)", "$1/pdfdirect/$3"]。
  const got = extractFromHtml(
    thickPage('<meta name="citation_pdf_url" content="https://onlinelibrary.wiley.com/doi/pdf/10.1002/adma.74899">'),
    "https://onlinelibrary.wiley.com/doi/10.1002/adma.74899"
  );
  assert.equal(
    got.found_pdf_links[0],
    "https://onlinelibrary.wiley.com/doi/pdfdirect/10.1002/adma.74899",
    "pdfdirect 必须是第一候选——服务端取第一个"
  );
});

test("found_pdf_links：正文里提到的无关第三方 PDF 链接要靠域名挡住", () => {
  // 真实撞到的 bug（work 1530，Pushpakom 那篇药物重定位综述）：文章正文讨论的
  // 某个药物，引了药监局产品说明书 PDF，单看"以 .pdf 结尾"完全合法，跟文章
  // 本身毫无关系——文件名上也看不出"补充材料"这类信号，只有域名能拦住它。
  const got = extractFromHtml(
    thickPage(
      '<a href="https://example.org/real.pdf">Download PDF</a>' +
      '<a href="https://www.ema.europa.eu/documents/product-information/' +
      'ketoconazole-hra-epar-product-information_en.pdf">product label</a>'
    ),
    BASE
  );
  assert.ok(got.found_pdf_links.includes("https://example.org/real.pdf"));
  assert.ok(!got.found_pdf_links.some((u) => u.includes("ema.europa.eu")));
});

test("found_pdf_links：href 里带补充材料命名约定（mmc/moesm/supplement）的候选不收", () => {
  const got = extractFromHtml(
    thickPage(
      '<a href="https://example.org/real.pdf">Download PDF</a>' +
      '<a href="https://example.org/mmc1.pdf">Download</a>' +
      '<a href="https://example.org/NIHMS123456-supplement-supp_table1.pdf">Download</a>'
    ),
    BASE
  );
  assert.ok(got.found_pdf_links.includes("https://example.org/real.pdf"));
  assert.ok(!got.found_pdf_links.some((u) => u.includes("mmc1")));
  assert.ok(!got.found_pdf_links.some((u) => u.includes("supplement")));
});

test("验证码：标题是那句话就算，不管页面厚不厚", () => {
  const got = extractFromHtml(
    thickPage("<p>whatever</p>").replace("<title>An Article</title>", "<title>Just a moment...</title>"),
    BASE
  );
  assert.equal(got.has_captcha, true);
});

test("★ 验证码：过完关的正文页里留着 Cloudflare 脚本，不能误判", () => {
  // 这是实测踩爆过的那一条（§13.4②）：原来拿 /captcha/i、/__cf_chl/ 去扫整份 HTML，
  // 于是每一个套了 CF 的出版商正文页都被判成"还在验证码上"，PDF 链接都抓到了还是
  // 过不去。真特征是"页面几乎没有内容"，所以正文命中只在页面很薄时才算。
  const got = extractFromHtml(
    thickPage('<script src="/cdn-cgi/challenge-platform/h/b/__cf_chl_tk=abc"></script>' +
              '<meta name="citation_pdf_url" content="/real.pdf">'),
    BASE
  );
  assert.equal(got.has_captcha, false, "厚正文页不算挑战页");
  assert.ok(got.found_pdf_links.includes("https://example.org/real.pdf"));
});

test("验证码：薄页面 + 挑战词 = 算", () => {
  const got = extractFromHtml(
    '<html><head><title>x</title></head><body>Checking your browser before accessing.</body></html>',
    BASE
  );
  assert.equal(got.has_captcha, true);
});

test("验证码：挑战页的标志性标记（challenge-form / turnstile iframe）", () => {
  const got = extractFromHtml(thickPage('<form id="challenge-form"></form>'), BASE);
  assert.equal(got.has_captcha, true, "标记命中不受页面厚薄影响");
});

test("★★ Cloudflare Turnstile 真渲染出来才算——不是整页随便哪儿提过那个域名就算（work 964 实跑撞过的反例）", () => {
  // 真实案例：Ovid 一篇正常长文章（Cdk5 and aberrant cell cycle activation...），
  // 页面某个和这篇文章无关的分析/表单组件把 Turnstile 的加载脚本地址写进了一段
  // JSON 配置里，域名字符串确实出现了，但没有任何验证码挂件真的渲染在页面上。
  // 旧写法（整页扫 `challenges.cloudflare.com` 子串）会把这个 JSON 配置误判成
  // "有验证码在挡路"，PDF 候选链接都没抽就放弃了。
  const jsonConfigOnly = thickPage(
    '<script>var cfg={"captchaProps":{"cfTurnstileCaptchaScript":' +
      '"https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"}};</script>'
  );
  const got = extractFromHtml(jsonConfigOnly, BASE);
  assert.equal(got.has_captcha, false, "域名只是在某段配置字符串里被提到过，不该判成有验证码");
});

test("★ Cloudflare Turnstile 挂件真渲染出来时仍然要认得出（不是厚页面就放过）", () => {
  const realWidget = thickPage('<div class="cf-turnstile" data-sitekey="x"></div>');
  const got = extractFromHtml(realWidget, BASE);
  assert.equal(got.has_captcha, true, "挂件容器真的渲染出来，哪怕页面很厚也要认得出");
});

test("★★ 页头那个常驻的登录链接**不算**要机构登录（2026-11-03 翻过来的）", () => {
  // 这条用例原来断言的是 `true`——而那正是实跑里的假阳性：PubMed 摘要页页头挂着
  // NCBI 的「Log in」，于是一篇压根不需要机构权限的文章被贴上「机构代理没登录」，
  // 用户去登录也不会有任何变化。
  //
  // 翻过来**不丢区分信息**：真要机构登录还有密码框 / 机构专用措辞 / 那一家自己的
  // loginRequired 词表 / 登录页标题 / 落地主机不在代理域（服务端强证据）五条。
  // 见 extract.js 里 AUTH_WALL_PATTERNS 的头注释。
  const got = extractFromHtml(thickPage('<a href="/login">Sign in</a>'), BASE);
  assert.equal(got.has_auth_prompt, false);
});

test("★ PubMed 摘要页形状：页头有 Log in、正文没有任何机构墙 → 不该判要登录", () => {
  // 实跑里没有 DOI 的那几篇会落到 PubMed 摘要页（来源页推导的第二选择）。
  const page = thickPage(
    '<header><a href="/account/">Log in</a><a href="/signup">Sign up</a></header>' +
      "<h1>Some Article Title</h1>"
  );
  const got = extractFromHtml(page, BASE);
  assert.equal(got.has_auth_prompt, false);
  assert.equal(got.has_password_field, false);
  assert.equal(got.has_paywall, false);
});

test("★ 真的机构墙：按钮上写着机构专用措辞 → 照样判要登录", () => {
  // 这一条是上面那条的对照：去掉裸 "Sign in" 之后，**真阳性必须还在**。
  for (const label of [
    "Access through your institution",
    "Institutional login",
    "Shibboleth",
    "OpenAthens",
  ]) {
    const got = extractFromHtml(thickPage(`<button>${label}</button>`), BASE);
    assert.equal(got.has_auth_prompt, true, label);
  }
});

test("★ 要登录：学校 SSO 第一步只问用户名，没有密码框，得靠标题", () => {
  // 实测 OneVU（§17.3③）：第一页只问 VUnetID，按钮写 "Next"，页面上没有 password
  // 输入框，文字启发式全抓不到——结果被判成"没找到 PDF"。所以标题也要看。
  const page = thickPage('<input name="u"><button>Next</button>').replace(
    "<title>An Article</title>",
    "<title>OneVU - Sign In</title>"
  );
  const got = extractFromHtml(page, BASE);
  assert.equal(got.has_auth_prompt, true);
  assert.equal(got.has_password_field, false, "确实没有密码框——这正是当初漏判的原因");
});

test("没权限：跨站通用的兜底词表", () => {
  for (const line of [
    "Access to the full text of this article requires a subscription",
    "Purchase this article for $42",
    "please review your options for gaining access",
  ]) {
    const got = extractFromHtml(thickPage(`<p>${line}</p>`), BASE);
    assert.equal(got.has_paywall, true, line);
    assert.equal(got.has_auth_prompt, false, "没权限 ≠ 要登录：" + line);
  }
});

test("★ 没权限：按出版商配的词表（Science/Atypon 实测那句）", () => {
  // 实测 work 45（Science，DOI 10.1126/science.aen0168）：文章页和代理页上
  // `/doi/pdf/` 与 `/doi/pdfdirect/` 互相指，两边都是 200 的 HTML 付费墙页。
  // 通用词表一句都抓不到，于是被判成"连试了几次都没取到字节"——既不准确又白跑
  // 三次请求。这句话在 Paperpile 的 Atypon `pdf_restricted_sigs` 里。
  const page = thickPage("<p>Get full access to this article</p>");
  const onAtypon = extractFromHtml(page, "https://www.science.org/doi/pdf/10.1126/science.aen0168");
  assert.equal(onAtypon.has_paywall, true);

  // ★ 同一句话在**别家**站点上不算。按家配表的全部意义就在这儿：这些句子里有
  // "Get Access" / "Restricted access" 这种侧栏常驻词，拿去全局扫必然误判。
  const elsewhere = extractFromHtml(page, "https://journals.plos.org/plosone/article?id=x");
  assert.equal(elsewhere.has_paywall, false, "没命中 Atypon 的站点不该套 Atypon 的词表");
});

test("★ 代理改写过的主机名也要认出是哪家", () => {
  // EZproxy 把 www.science.org 改写成 www-science-org.proxy.library.vanderbilt.edu。
  // 词表按 `science\.org` 这种正则匹配整个 URL，所以改写后的主机名**匹配不到**——
  // 但路径里还留着原站点的痕迹吗？没有。所以这里靠的是 Atypon 那张 116 条表里
  // 的宽正则（`science.org` 没转义点，`-science-org.` 这种命中不了）。
  // 这条测试钉住当前行为：代理域下靠的是**原始目标地址**传进来的那一次观察。
  const got = extractFromHtml(
    thickPage("<p>Get full access to this article</p>"),
    "https://www-science-org.proxy.library.vanderbilt.edu/doi/pdf/10.1126/science.aen0168"
  );
  assert.equal(got.has_paywall, true, "Atypon 的 urls 里有裸 `atypon` 和未转义的点，仍能命中");
});

test("密码框", () => {
  const got = extractFromHtml(thickPage('<input type="password" name="p">'), BASE);
  assert.equal(got.has_password_field, true);
});

test("相对地址按落地页解析，不是按起始页", () => {
  const got = extractFromHtml(
    thickPage('<a href="../files/a.pdf">PDF</a>'),
    "https://host.example/journal/issue/article"
  );
  assert.ok(got.found_pdf_links.includes("https://host.example/journal/files/a.pdf"));
});

test("候选去重并封顶 5 条", () => {
  const many = Array.from({ length: 12 }, (_, i) => `<a href="/p${i}.pdf">x</a>`).join("");
  const dup = '<a href="/same.pdf">a</a><a href="/same.pdf">b</a>';
  const got = extractFromHtml(thickPage(many + dup), BASE);
  assert.ok(got.found_pdf_links.length <= 5);
  assert.equal(new Set(got.found_pdf_links).size, got.found_pdf_links.length, "不许有重复");
});

test("没有任何 PDF 候选时给空数组，不是 undefined", () => {
  // 服务端那棵决策树会读 found_pdf_links[0]，这里给 undefined 会让它崩在别处。
  const got = extractFromHtml(thickPage("<p>nothing here</p>"), BASE);
  assert.deepEqual(got.found_pdf_links, []);
});

test("★ 返回值里不许出现页面正文或 cookie —— 隐私边界", () => {
  // 这条不是风格检查：它是协议。加一句"顺手把 HTML 也带回去方便调试"就会在这里挂。
  const secret = "SENSITIVE-BODY-TEXT-MARKER";
  const got = extractFromHtml(thickPage(`<p>${secret}</p>`), BASE);
  assert.deepEqual(
    Object.keys(got).sort(),
    [
      "challenge_mode",
      "challenge_type",
      "found_pdf_links",
      "has_auth_prompt",
      "has_captcha",
      "has_password_field",
      "has_paywall",
      "is_pdf",
      "title",
      "url",
    ],
    "字段集合变了就要同步改服务端的 ObservationPayload 白名单（否则新字段会被静默丢弃）"
  );
  assert.ok(!JSON.stringify(got).includes(secret), "正文不许出现在回报里");
});

test("标题压掉换行和多余空白，并且有长度上限", () => {
  const got = extractFromHtml(
    thickPage("").replace("<title>An Article</title>", "<title>\n  Long   Title\n</title>"),
    BASE
  );
  assert.equal(got.title, "Long Title");
});

test("坏地址不要让整个抽取炸掉", () => {
  // 有 base 的时候，`new URL(相对地址, base)` 几乎什么都能解析成相对路径——
  // 连带空格的字符串也行。所以这里的契约是"**不抛**"，不是"返回 null"。
  assert.equal(typeof absoluteUrl("ht tp://%%%", BASE), "string");
  // base 本身不是合法 URL 时才会解析失败。
  assert.equal(absoluteUrl("/x.pdf", "不是个 URL"), null);
  const got = extractFromHtml(thickPage('<a href="ht tp://%%%/x.pdf">PDF</a>'), BASE);
  assert.ok(Array.isArray(got.found_pdf_links));
});

test("hostOf：取不出主机名就原样返回，不抛", () => {
  assert.equal(hostOf("https://a.example/b"), "a.example");
  assert.equal(hostOf("не-url"), "не-url");
});

test("urlFilterFor：按可注册域匹配（Referer 规则要盖住重定向的落地域）", () => {
  // 这一跳会跟重定向，落地地址事先不知道，所以按域而不是按完整 URL 匹配。
  // ⚠️ `oup` 只有 3 个字符，于是 `<=3` 那条"两段后缀"启发式误判，多吃了一段
  // 子域，得到 `||academic.oup.com/*`。这是照抄 Paperpile 的已知毛边：结果比预期
  // **窄**，但仍然盖住我们正在取的那个主机，所以不影响正事。要真修得引一份
  // public suffix list，不值得。
  assert.equal(urlFilterFor("https://academic.oup.com/a/b?c=1"), "||academic.oup.com");
  assert.equal(
    urlFilterFor("https://onlinelibrary-wiley-com.proxy.library.vanderbilt.edu/doi/x"),
    "||vanderbilt.edu"
  );
  // co.uk / ac.uk 这类两段后缀：二级标签 <= 3 字符时再往前吃一段。
  assert.equal(urlFilterFor("https://www.tandfonline.co.uk/doi/x"), "||tandfonline.co.uk");
});

test("★ urlFilterFor：IP 字面量整个拿来用，不许按域名切", () => {
  // 实测踩过：拿 172.17.0.1 的回显服务器验证 Referer 规则时，按域名切得出
  // `||17.0.1/*`，规则**静默匹配不到任何请求**，看起来像"DNR 对扩展自己的请求无效"。
  assert.equal(urlFilterFor("http://172.17.0.1:18099/paper.pdf"), "||172.17.0.1");
  assert.equal(urlFilterFor("http://127.0.0.1:8000/x"), "||127.0.0.1");
});

test("urlFilterFor：地址不合法时退回 <all_urls>，不抛", () => {
  assert.equal(urlFilterFor("不是个 URL"), "<all_urls>");
});

// ── 挑战识别（§18.11 照 Paperpile 的检测器表移植）────────────────────────────

test("★ Cloudflare：403 + cf-mitigated 头，cType 决定要不要人动手", () => {
  // 这是实测遇到的那一种（Wiley 的 /doi/pdfdirect/ 端点，§18.10）。
  const body = '<html><head><title>Just a moment...</title></head><body>' +
    '<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1"></script>' +
    '<div>cType: "interactive", cNounce: "x"</div></body></html>';
  assert.deepEqual(
    detectChallenge({ status: 403, body, headers: { "cf-mitigated": "challenge" } }),
    { type: "Cloudflare", mode: "interactive" }
  );
  assert.deepEqual(
    detectChallenge({ status: 403, body: body.replace("interactive", "managed"), headers: {} }),
    { type: "Cloudflare", mode: "unknown" },
    "managed：它自己也说不准，当未知处理"
  );
  assert.deepEqual(
    detectChallenge({ status: 403, body: body.replace('cType: "interactive",', ""), headers: {} }),
    { type: "Cloudflare", mode: "non_interactive" },
    "没有 cType = 不用人点，扩展自己在后台标签页里解"
  );
});

test("★ Cloudflare：200 的正常页面不算挑战，哪怕留着 CF 的脚本", () => {
  // §13.4② 那个 bug 的检测器版：过完关的正文页里 cdn-cgi 的脚本还在。
  const body = '<script src="/cdn-cgi/challenge-platform/h/b/x.js"></script><p>正文</p>';
  assert.equal(detectChallenge({ status: 200, body, headers: {} }), null);
});

test("AWS WAF：靠状态码区分交互与否", () => {
  assert.deepEqual(
    detectChallenge({ status: 202, body: "", headers: { "x-amzn-waf-action": "challenge" } }),
    { type: "AWSWaf", mode: "non_interactive" }
  );
  assert.deepEqual(
    detectChallenge({ status: 405, body: "", headers: { "x-amzn-waf-action": "captcha" } }),
    { type: "AWSWaf", mode: "interactive" }
  );
});

test("Incapsula / Azure WAF / Anubis 等靠正文特征", () => {
  assert.equal(detectChallenge({ status: 200, body: "<div>_Incapsula_Resource</div>" }).type, "Incapsula");
  assert.equal(detectChallenge({ status: 200, body: "<title>Azure WAF</title>" }).type, "MicrosoftCaptcha");
  assert.equal(detectChallenge({ status: 200, body: "anubis_challenge" }).type, "Anubis");
});

test("headers 可以是 Headers 对象，也可以是普通对象", () => {
  const headers = new Headers({ "cf-mitigated": "challenge" });
  assert.equal(detectChallenge({ status: 403, body: "x", headers }).type, "Cloudflare");
});

test("没撞上任何一家就回 null", () => {
  assert.equal(detectChallenge({ status: 200, body: "<p>一篇正常的文章</p>", headers: {} }), null);
  assert.equal(detectChallenge(), null, "什么都不传也不许抛");
});

test("extractFromHtml 把挑战信息带出来，并且仍然算 has_captcha", () => {
  const body = '<html><head><title>x</title></head><body>' +
    '<script src="/cdn-cgi/challenge-platform/x.js"></script>cType: "interactive"</body></html>';
  const got = extractFromHtml(body, BASE, { status: 403, headers: { "cf-mitigated": "challenge" } });
  assert.equal(got.challenge_type, "Cloudflare");
  assert.equal(got.challenge_mode, "interactive");
  assert.equal(got.has_captcha, true);
});

test("不传 response 时挑战字段是 null（老调用方不会炸）", () => {
  const got = extractFromHtml(thickPage("<p>正常</p>"), BASE);
  assert.equal(got.challenge_type, null);
  assert.equal(got.challenge_mode, null);
});

test("清关 cookie：各家认的名字", () => {
  assert.equal(matchesChallengeCookie("Cloudflare", "cf_clearance"), true);
  assert.equal(matchesChallengeCookie("Cloudflare", "cf_chl_rc_ni"), false, "挑战过程中的中间 cookie 不算解完");
  assert.equal(matchesChallengeCookie("Incapsula", "visid_incap_123"), true);
  assert.equal(matchesChallengeCookie("Anubis", "x-auth"), true);
  assert.equal(matchesChallengeCookie("没这家", "随便"), false, "表里没有的一家不许崩");
});

test("清关 cookie：domain 要容忍前导点和父域", () => {
  assert.equal(matchesChallengeDomain("onlinelibrary.wiley.com", ".wiley.com"), true);
  assert.equal(matchesChallengeDomain("onlinelibrary.wiley.com", "onlinelibrary.wiley.com"), true);
  assert.equal(matchesChallengeDomain("a.example.com", ".b.example.com"), true, "兄弟子域：去掉各自第一段再比");
  assert.equal(matchesChallengeDomain("example.com", ".evil.com"), false);
  assert.equal(matchesChallengeDomain("example.com", ""), false);
});

test("★ hostnameOf 不带端口（hostOf 带）——cookie domain 比对只能用前者", () => {
  assert.equal(hostOf("http://127.0.0.1:18099/x"), "127.0.0.1:18099");
  assert.equal(hostnameOf("http://127.0.0.1:18099/x"), "127.0.0.1");
  assert.equal(matchesChallengeDomain(hostnameOf("http://127.0.0.1:18099/x"), "127.0.0.1"), true);
  assert.equal(matchesChallengeDomain(hostOf("http://127.0.0.1:18099/x"), "127.0.0.1"), false,
    "带端口就永远等不到清关 cookie——这正是实测踩的那一下");
});


// ── 步骤原语 + 出版商规则表（计划 §22）─────────────────────────────────────────

test("rewrite：改得动就回新地址，改不动回 null", () => {
  // 回 null 的语义是"这条规则不适用，换下一条"——照 Paperpile 的 processRewrite
  // （`if (c === u) return null`）。回原地址的话会白取一遍同一页。
  const rule = [/(.*)(\/pdf\/)(.*)/i, "$1/pdfdirect/$3"];
  assert.equal(
    applyRewrite("https://x.org/doi/pdf/10.1/a", rule),
    "https://x.org/doi/pdfdirect/10.1/a"
  );
  assert.equal(applyRewrite("https://x.org/doi/10.1/a", rule), null, "没咬住 → null");
  assert.equal(applyRewrite("", rule), null);
  assert.equal(applyRewrite("https://x.org/", null), null, "规则缺失不许抛");
});

test("match：抽第一个捕获组，相对地址按落地页解析", () => {
  const re = /href="([^"]+\.pdf)"[^<>]+class="[^"]*c-pdf-download__link"/i;
  const html = '<a href="/articles/x.pdf" data-x="1" class="u-button c-pdf-download__link">PDF</a>';
  assert.equal(
    applyMatch(html, re, "https://www.nature.com/articles/x"),
    "https://www.nature.com/articles/x.pdf"
  );
  assert.equal(applyMatch("<p>nothing</p>", re, BASE), null);
  assert.equal(applyMatch(html, null, BASE), null, "正则缺失不许抛");
});

test("metaPdfUrl = Paperpile 的 fn:\"JqMeta\"，两种属性顺序都认", () => {
  const a = '<meta name="citation_pdf_url" content="/a.pdf">';
  const b = '<meta content="/b.pdf" name="citation_pdf_url">';
  assert.equal(metaPdfUrl(a, BASE), "https://example.org/a.pdf");
  assert.equal(metaPdfUrl(b, BASE), "https://example.org/b.pdf");
  assert.equal(metaPdfUrl("<p>x</p>", BASE), null);
});

test("★ 规则表：真实文章地址各自认出哪一家", () => {
  const cases = [
    ["https://www.science.org/doi/10.1126/science.aen0168", "Atypon"],
    ["https://www.nature.com/articles/s41593-026-02492-w", "Nature Publishing Group"],
    ["https://onlinelibrary.wiley.com/doi/10.1002/adma.1", "Wiley"],
    ["https://academic.oup.com/bioinformatics/article/1/1/1", "Oxford Academic"],
    ["https://genomebiology.biomedcentral.com/articles/10.1186/s13059-1", "BioMed Central"],
    ["https://www.frontiersin.org/articles/10.3389/fimmu.2026.1/full", "Frontiers In"],
    ["https://www.jci.org/articles/view/123456", "American Society for Clinical Investigation"],
  ];
  for (const [url, expected] of cases) {
    const names = publisherRulesFor(url).map((r) => r.name);
    assert.ok(names.includes(expected), url + " 应该认出 " + expected + "，实际 " + names);
  }
});

test("★ 规则表：EZproxy 改写过的主机名照样认得出", () => {
  // 代理把 www.science.org 改写成 www-science-org.proxy.library.vanderbilt.edu。
  // 一条 job 换到代理之后**整条链都走代理**（计划 §18.10②），所以规则必须在
  // 代理域下也能命中，否则换代理之后就退回通用兜底了。
  const names = publisherRulesFor(
    "https://www-science-org.proxy.library.vanderbilt.edu/doi/10.1126/science.aen0168"
  ).map((r) => r.name);
  assert.ok(names.includes("Atypon"), "实际 " + names);
});

test("★ Atypon 手译的规则把任何 doi/<形式>/ 规范成能下载的 pdf 形式", () => {
  // 实测（job 207）：Atypon 的 `citation_pdf_url` 指向 `/doi/epdf/<doi>`，那是个
  // **HTML 阅读器页**；它的 meta 又指回 `/doi/pdfdirect/`，pdfdirect 再指回 epdf，
  // 来回弹（计划 §20）。真正给字节的是 `/doi/pdf/<doi>?download=true`。
  const atypon = PUBLISHER_RULES.find((r) => r.name === "Atypon");
  const rewrite = atypon.rules.map((r) => r.steps[r.steps.length - 1]).find((s) => s && s.rewrite).rewrite;
  const P = "https://www-science-org.proxy.library.vanderbilt.edu";
  const want = "/doi/pdf/10.1126/science.aen0168?download=true";

  // meta 给的 epdf → 规范成 pdf（这一步就是 Science 的正路）
  assert.equal(applyRewrite(P + "/doi/epdf/10.1126/science.aen0168", rewrite), P + want);
  // 带着 Atypon 自己的 query 也要能规范（原 query 吃掉，换成 download=true）
  assert.equal(
    applyRewrite(P + "/doi/epdf/10.1126/science.aen0168?checkFormatAccess=true", rewrite),
    P + want
  );
  assert.equal(applyRewrite(P + "/doi/pdfdirect/10.1126/science.aen0168?download=true", rewrite), P + want);
  // 文章页本身就是 /doi/<doi> 的站点（pubs.acs.org / pnas.org / nejm.org…）
  assert.equal(
    applyRewrite("https://pubs.acs.org/doi/10.1021/jacs.1", rewrite),
    "https://pubs.acs.org/doi/pdf/10.1021/jacs.1?download=true"
  );
  // ★ 已经是目标形式 → 改写后和原地址相同 → null。**这条是防自转的**：回原地址
  // 的话这条规则会把自己算出来的地址再算一遍，白取一次。
  assert.equal(applyRewrite(P + want, rewrite), null);
});

test("规则表里每条 step 都是引擎认得的三种之一", () => {
  // 生成器只会吐 rewrite / match / meta 三种（跑不了的 fn 整条规则丢掉）。
  // 这条钉住它：手改了生成文件、或者生成器漏了一种，引擎会静默跳过那一步。
  for (const publisher of PUBLISHER_RULES) {
    assert.ok(publisher.urls.length, publisher.name + " 没有 urls");
    for (const rule of publisher.rules) {
      assert.ok(rule.steps.length, publisher.name + " 有一条空规则");
      for (const step of rule.steps) {
        const kinds = Object.keys(step);
        assert.equal(kinds.length, 1, publisher.name + " 的一步里有多个键：" + kinds);
        assert.ok(
          ["rewrite", "match", "meta", "fn"].includes(kinds[0]),
          publisher.name + " 有引擎不认的步骤类型：" + kinds[0]
        );
        // ★ `fn` 那一种还要再问一句：这个 fn 我们**真的实现了**吗。
        //   生成器那边有一份 IMPLEMENTED_FNS，这里拿 extract.js 的
        //   `hasPublisherFn` 去核——两份名单漂移的话这条会失败，
        //   而症状否则是"引擎静默跳过那一步"。
        if (kinds[0] === "fn") {
          assert.ok(hasPublisherFn(step.fn),
            publisher.name + " 用了一个没实现的 fn：" + step.fn);
        }
      }
    }
  }
});


test("★ deproxify：EZproxy 的 dash 模式把点换成了横杠，匹配前得还原", () => {
  // 不还原的话词表里 `onlinelibrary\.wiley\.com` 这种转义过点的正则在代理域下
  // 一条都匹配不上——而付费墙文章全走代理，规则在那儿恰恰最该生效（实测 job 215/216
  // 的 Wiley 两篇一条"认出"都没打印）。
  assert.equal(
    deproxifiedUrl("https://advanced-onlinelibrary-wiley-com.proxy.library.vanderbilt.edu/doi/10.1002/x"),
    "https://advanced.onlinelibrary.wiley.com/doi/10.1002/x"
  );
  assert.equal(
    deproxifiedUrl("https://www-nature-com.proxy.library.vanderbilt.edu/articles/x"),
    "https://www.nature.com/articles/x"
  );
  // 不是代理地址的别乱动：段数不够 4 段，或者第一段没横杠。
  assert.equal(deproxifiedUrl("https://my-site.com/a"), null, "普通带横杠的域名不许被改");
  assert.equal(deproxifiedUrl("https://www.science.org/doi/10.1126/x"), null);
  assert.equal(deproxifiedUrl("not a url"), null, "烂地址不许抛");
});

test("★ 代理域下照样认出出版商（dash 还原之后）", () => {
  const cases = [
    ["https://advanced-onlinelibrary-wiley-com.proxy.library.vanderbilt.edu/doi/10.1002/x", "Wiley"],
    ["https://www-nature-com.proxy.library.vanderbilt.edu/articles/x", "Nature Publishing Group"],
    ["https://academic-oup-com.proxy.library.vanderbilt.edu/bioinformatics/article/1/1/1", "Oxford Academic"],
  ];
  for (const [url, expected] of cases) {
    const names = publisherRulesFor(url).map((r) => r.name);
    assert.ok(names.includes(expected), url + " 应该认出 " + expected + "，实际 " + names);
  }
});

// ── ② 让解挑战器认得出「被挡住了」（2026-11-03）────────────────────────────────
//
// 在这之前，Elsevier/Science Direct 的机器人检查中间页会被报成
// `pdf_not_found`（「这篇没有 PDF」）——一句**误导的结论**：真相是被挡住了。
// 上游那两张 blocking 词表一条都没搬过来（计划第 6.2 步）。

const SD_ARTICLE = "https://www.sciencedirect.com/science/article/pii/S0753332221004337";

test("★ ②：Science Direct 的机器人检查页认出来是「一道关」，不再报成没有 PDF", () => {
  const html = "<html><head><title>ScienceDirect</title></head><body>" +
    "Request Verification In Progress</body></html>";
  const obs = extractFromHtml(html, SD_ARTICLE);
  assert.equal(obs.has_captcha, true, "被挡住了就该是 has_captcha，服务端据此判 captcha_required");
  // ★ `challenge_type` **刻意是 null**：我们只知道这是一道关，不知道是哪一家。
  //   服务端那句人话写着「认不出是哪一家时退回原来那句，不要编一个家名出来」。
  assert.equal(obs.challenge_type, null);
  assert.equal(obs.challenge_mode, "unknown");
});

test("★★ ②：挑战地址匹配不上那家的 urls —— 这就是 url 词表必须全局扫的理由", () => {
  // Science Direct 的 `urls` 要求路径里有 `/science`，而挑战页是 `/craft/capi/cfts/init`。
  const challengeUrl = "https://www.sciencedirect.com/craft/capi/cfts/init";
  assert.equal(
    publisherRulesFor(challengeUrl).length, 0,
    "前提：按命中出版商去扫，这一页压根扫不到任何词表"
  );
  const hit = detectChallenge({ url: challengeUrl, body: "" });
  assert.ok(hit, "全局 url 词表必须认出它");
  assert.equal(hit.via, "url");
  assert.equal(hit.type, null);
});

test("★★ ②：blockingBody 只扫命中那一家 —— 别家的词不许判死这一页", () => {
  // 量的是**扫法的纪律**：Wiley 的 blocking 词出现在一篇 Science Direct 页面上时，
  // 不能把这一页判成被挡住了——因为那条词表归 Wiley，这个地址归 Science Direct。
  //
  // 为什么这条纪律非要有（= 为什么不能把 22 家合成一张全局表）：上游里有
  // `Access denied`（ISIScience）这种**通用到会误伤**的词。那一家不在我们搬的
  // 102 家里，所以这里拿 Wiley 的词来量同一个机制。
  const wiley = PUBLISHER_RULES.find((r) => r.name === "Wiley");
  const word = "Your browser will redirect to your requested content shortly";
  assert.ok(wiley && wiley.blockingBody.some((re) => re.test(word)),
            "前提：这个词确实在别家（Wiley）的词表里");
  assert.equal(
    publisherRulesFor(SD_ARTICLE).some((r) => r.name === "Wiley"), false,
    "前提：这个地址不归 Wiley 管"
  );
  const hit = detectChallenge({ url: SD_ARTICLE, body: "<html>" + "正文 ".repeat(500) + word + "</html>" });
  assert.equal(hit, null, "合成全局词表就会在这里判死一篇正常文章");
});

test("★ ②：正常的 Science Direct 文章页不算被挡住（对照）", () => {
  const html = "<html><head><title>某篇文章 - ScienceDirect</title></head><body>" +
    "正文 ".repeat(500) + "Get Access</body></html>";
  const obs = extractFromHtml(html, SD_ARTICLE);
  assert.equal(obs.challenge_mode, null, "Get Access 是 restricted 词，不是 blocking 词");
});

test("★★ ②：认不出是哪一家就不去开后台标签页（否则每篇白等一个超时）", () => {
  // `solveChallengeInTab` 靠 CHALLENGE_COOKIES[type] 才知道等哪条清关 cookie。
  assert.equal(canSolveChallenge(null), false, "词表检测器报的就是 null");
  assert.equal(canSolveChallenge("BotCheck"), false, "表里没有的家名一律不解");
  assert.equal(canSolveChallenge("Cloudflare"), true, "对照：认得出的那种照旧自动解");
});

test("★ ②：全局 url 词表搬全了上游那 9 家（去重后 5 条）", () => {
  const sources = BLOCKING_URL_SIGS.map((re) => re.source);
  for (const want of ["crawlprevention", "cfts", "perfdrive", "tosv2"]) {
    assert.ok(sources.some((s) => s.includes(want)), `少了 ${want} 那一条`);
  }
});

// ── ②.c 那道闸：要不要自己开后台标签页去解 ───────────────────────────────────

const SOLVE = (over = {}) => shouldSolveInBackground({
  attempt: 0, mode: "non_interactive", type: "Cloudflare",
  solveCount: 0, maxSolves: 3, ...over,
});

test("★★ ②：认不出是哪一家 → 不开后台标签页（否则每篇白等一个超时）", () => {
  assert.equal(SOLVE(), true, "对照：认得出的那种照旧自动解");
  assert.equal(SOLVE({ type: null }), false, "词表检测器报的就是 null");
  assert.equal(SOLVE({ type: "BotCheck" }), false, "清关 cookie 表里没有这家");
});

test("★ ②：另外三个条件各自都能挡住（一个一个量，别只量一个）", () => {
  assert.equal(SOLVE({ attempt: 1 }), false, "只在第一跳试");
  assert.equal(SOLVE({ mode: null }), false, "压根没认出是一道关");
  assert.equal(SOLVE({ mode: "interactive" }), false, "要人点那个方框，别抢");
  assert.equal(SOLVE({ solveCount: 3 }), false, "封顶了");
  assert.equal(SOLVE({ solveCount: 2 }), true, "没到顶就还能试（对照）");
});

test("★★ ②：mode unknown（Cloudflare \"managed\"）即使认得出 type 也不开后台标签页", () => {
  // 修复前的真实事故（Neuron，2026-11-16）：`type: "Cloudflare"` 让它滑过了
  // `canSolveChallenge` 那道闸（认得出这家，有清关 cookie），于是不管 mode 是
  // 不是 unknown 都去开后台标签页，白等满 25 秒——Cloudflare 自己都说不准要不要
  // 人，后台隐藏标签页没人能点那个方框，等了也是白等。
  assert.equal(SOLVE({ mode: "unknown" }), false,
               "不确定要不要人时别赌 25 秒，交回给更快的路径（代理重试/人工解决）");
  assert.equal(SOLVE({ mode: "unknown", type: null }), false, "对照：type 未知那条老路径依然挡得住");
});

test("★ ②：background.js 真的在用这道闸（结构断言，弱判据但接得住整块被删）", async () => {
  // 为什么要这条：background.js 是 service worker 模块，没有测试载体，
  // 上面那些用例只能量到**判断本身**。②.f 的变异探针把闸从调用处摘掉时
  // 51 条全绿——那就是一条"永远不会失败的检查"。这条读源码兜住那个洞。
  const { readFile } = await import("node:fs/promises");
  const src = await readFile(new URL("./background.js", import.meta.url), "utf-8");
  const block = src.slice(src.indexOf("solveChallengeInTab(landed"));
  // ★ 不能只断言"源码里出现过这个名字"：`false && shouldSolveInBackground({` 也
  //   出现过，而那正是"闸被摘掉"的样子（第一版这么写，变异探针直接穿过去了）。
  //   要钉住的是**它就是那个 if 的条件本身**。空白折叠一下，别被缩进绑死。
  const flat = src.replace(/\s+/g, " ");
  assert.ok(flat.includes("if ( shouldSolveInBackground({"),
            "那道闸不再是自动解那个 if 的条件本身 —— 它被摘掉或被别的条件短路了");
  assert.ok(block.length > 0, "找不到 solveChallengeInTab 的调用处");
});

// ── ②.e 瞬时反爬中间页：原地重试一次 ─────────────────────────────────────────
//
// 这两组字段取自**真实的 trace**（2026-11-03，library 3 那 106 条 pdf_not_found）：
// 除了标题以外**一模一样**，而处置完全相反。所以这里的用例不是编的边界。

const MDPI_INTERSTITIAL = {
  url: "https://www.mdpi.com/1422-0067/23/20/12093",
  title: "&nbsp;", is_pdf: false, has_captcha: false, has_password_field: false,
  has_auth_prompt: false, has_paywall: false,
  challenge_type: null, challenge_mode: null, found_pdf_links: [],
};
const ELSEVIER_HUB = { ...MDPI_INTERSTITIAL, title: "Redirecting",
  url: "https://linkinghub.elsevier.com/retrieve/pii/S0301008221000897" };

test("★★ ②.e：MDPI 的空白中间页该重试，Elsevier 跳板页**不该**", () => {
  assert.equal(looksLikeTransientInterstitial(MDPI_INTERSTITIAL), true);
  // 跳板页重试 97 次也还是那一页（那 106 条里 97 条停在它身上）。它要修的是
  // 另一件事——从表单里抽真地址（计划 6.3），不是重试。
  assert.equal(looksLikeTransientInterstitial(ELSEVIER_HUB), false,
               "标题是唯一能把这两种页面分开的字段，别把它也当空白");
});

test("★ ②.e：&nbsp; 的几种写法都算空白（extractFromHtml 不解实体）", () => {
  for (const t of ["&nbsp;", "&#160;", "&#xA0;", "  ", "", "\n\t"]) {
    assert.equal(looksLikeTransientInterstitial({ ...MDPI_INTERSTITIAL, title: t }), true, t);
  }
});

test("★★ ②.e：认出挡路的东西时一律不重试（别和那几条路抢）", () => {
  const cases = {
    is_pdf: { is_pdf: true },
    has_captcha: { has_captcha: true },
    has_paywall: { has_paywall: true },
    has_auth_prompt: { has_auth_prompt: true },
    has_password_field: { has_password_field: true },
    found_pdf_links: { found_pdf_links: ["https://x/y.pdf"] },
  };
  for (const [name, over] of Object.entries(cases)) {
    assert.equal(
      looksLikeTransientInterstitial({ ...MDPI_INTERSTITIAL, ...over }), false,
      `${name} 为真时还去重试，就会和它自己那条路抢`
    );
  }
});

test("★ ②.e：background.js 真的在用它，而且封在第一跳（结构断言）", async () => {
  const { readFile } = await import("node:fs/promises");
  const src = await readFile(new URL("./background.js", import.meta.url), "utf-8");
  const flat = src.replace(/\s+/g, " ");
  assert.ok(flat.includes("if (attempt === 0 && looksLikeTransientInterstitial(observation)) { "),
            "重试没挂上，或者没封在第一跳（不封顶就会原地打转）");
});

// ── ②.d Elsevier 的 `cra` 挑战（2026-11-03 从真页面 + 真 cookie 量出来的）────────

// 这段 HTML 的每个记号都抄自代理域下取 pdfft 地址回来的那 54 KB 页面。
const CRA_PAGE =
  '<html><head><meta name="robots" content="noindex, nofollow">' +
  '<meta http-equiv="refresh" content="0; url=/science/article/pii/S0301008221000897?ref=cra_js_challenge&fr=njs" />' +
  '</head><body><script>window.jsStatus.state="challenge_submission",' +
  'window.location="/science/article/pii/S0301008221000897/pdfft?crasolve=1&r=a551&ts=1793767860943"' +
  '</script><img src="/craft/challenge/pdf/trace/1px?fr=cpcnojs"></body></html>';
const SD_PDFFT = "https://www-sciencedirect-com.proxy.library.vanderbilt.edu" +
  "/science/article/pii/S0301008221000897/pdfft?md5=c3639&pid=1-s2.0-main.pdf&download=true";

test("★★ ②.d：cra 挑战页认得出是 ElsevierCra，而且知道等哪条清关 cookie", () => {
  const hit = detectChallenge({ status: 200, body: CRA_PAGE, url: SD_PDFFT });
  assert.ok(hit, "认不出来的话，这一页会被报成「这篇没有 PDF」");
  assert.equal(hit.type, "ElsevierCra");
  assert.equal(hit.mode, "interactive",
               "§96 实测：这一家非要一次真实用户手势——mode 是这条事实的唯一住处");
  assert.equal(canSolveChallenge("ElsevierCra"), true, "清关 cookie 表里必须有它，否则闸会拦住");
  assert.equal(matchesChallengeCookie("ElsevierCra", "cra-ch-clearance"), true);
  assert.equal(matchesChallengeCookie("ElsevierCra", "cra"), false,
               "★ 计划原来猜的是 `cra`，实测是 `cra-ch-clearance` —— 别把猜的那个也认了");
});

test("★★ ②.d：状态码是 200，别让 Cloudflare 那条检测器（要求 403）抢走", () => {
  const hit = detectChallenge({ status: 200, body: CRA_PAGE, url: SD_PDFFT });
  assert.equal(hit.type, "ElsevierCra");
  // 对照：真的 Cloudflare 挑战（403 + cf 标记）仍然判成 Cloudflare
  const cf = detectChallenge({
    status: 403, body: '<html>cdn-cgi/challenge-platform cType:"managed"</html>',
    headers: { "cf-mitigated": "challenge" }, url: "https://example.com/a",
  });
  assert.equal(cf.type, "Cloudflare");
});

test("★ ②.d：cra 的记号排在词表检测器之前（知道得多的那条先判）", () => {
  // 这一页同时带 cra 记号和 Science Direct 的 blocking 词。该判成 ElsevierCra，
  // 因为只有它知道该等哪条 cookie；判成词表那种（type:null）就自动解不了了。
  const both = CRA_PAGE + "Request Verification In Progress";
  const hit = detectChallenge({ status: 200, body: both, url: SD_PDFFT });
  assert.equal(hit.type, "ElsevierCra", "被词表检测器抢走了，于是从能自动解变成要人点");
});

test("★ ②.d：正常的 SD 文章页不会被 cra 记号误伤（对照）", () => {
  const ok = "<html><head><title>某篇文章 - ScienceDirect</title></head><body>" +
    "正文 ".repeat(500) + '<a href="/science/article/pii/S03/pdfft">PDF</a></body></html>';
  assert.equal(detectChallenge({ status: 200, body: ok, url: SD_PDFFT }), null);
});

// ── ⑤ Elsevier 整链（2026-11-03 夜实测，每个片段都抄自真页面）────────────────

const HUB_HTML =
  '<html><head><title>Redirecting</title>' +
  '<meta HTTP-EQUIV="REFRESH" content="2; url=\'/retrieve/articleSelectSinglePerm?Redirect=x&key=y\'">' +
  '</head><body><form action="/retrieve/articleSelectSinglePerm" method="post">' +
  '<input type="hidden" name="redirectURL" value="https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2FS0301008221000897%3Fvia%253Dihub" id="redirectURL"/>' +
  '<input type="hidden" name="key" value="3af9a475a1136ccc4b6ab5e0a2208027b526b505" id="key"/>' +
  '</form></body></html>';
const HUB_PROXIED = "https://linkinghub-elsevier-com.proxy.library.vanderbilt.edu/retrieve/pii/S0301008221000897";
const SD_JSON =
  'x"pdfDownload":{"isPdfFullText":false,"urlMetadata":{"queryParams":' +
  '{"md5":"c3639123e04bffe4f08a2a4aa9a065d6","pid":"1-s2.0-S0301008221000897-main.pdf"},' +
  '"pii":"S0301008221000897","pdfExtension":"/pdfft","path":"science/article/pii"}},' +
  '"publicationContent":{"publication":{"noElsevierLogo":false}}';
const SD_PROXIED = "https://www-sciencedirect-com.proxy.library.vanderbilt.edu/science/article/pii/S0301008221000897?via%3Dihub";

test("★★ ⑤.b：跳板页里那个 URL 编码过的 redirectURL 要先解码", () => {
  const hub = PUBLISHER_RULES.find((r) => r.name === "ElsevierHub");
  assert.ok(hub && hub.rules.length >= 1, "ElsevierHub 没有规则");
  const step = hub.rules[0].steps[0];
  const next = applyMatch(HUB_HTML, step.match, HUB_PROXIED);
  assert.equal(next, "https://www.sciencedirect.com/science/article/pii/S0301008221000897?via%3Dihub");
  // 不解码会怎样：被当成相对路径拼到 linkinghub 上去，取回来 404
  assert.ok(!String(next).includes("linkinghub"), "没解码——被当成相对路径了");
});

test("★ ⑤.b：上游那条 `pdfurl=` 已经过期，不许再出现在规则里", () => {
  // 2026-11-03 实测今天的跳板页里没有 `pdfurl=`；留着它只会白跑一跳。
  const hub = PUBLISHER_RULES.find((r) => r.name === "ElsevierHub");
  const sources = hub.rules.flatMap((r) => r.steps.map((st) => (st.match || st.rewrite || [""])[0] || String(st.match || "")));
  assert.ok(!sources.some((x) => String(x).includes("pdfurl")), "还在用过期的 pdfurl= 规则");
});

test("★★ ⑤.c：从页面内容算出的绝对地址要重新套回代理", () => {
  const bare = "https://www.sciencedirect.com/science/article/pii/S03?via%3Dihub";
  assert.equal(
    reproxifiedUrl(bare, HUB_PROXIED),
    "https://www-sciencedirect-com.proxy.library.vanderbilt.edu/science/article/pii/S03?via%3Dihub",
    "跳出代理域就没权限了"
  );
  // 已经在同一个代理域里 → 别套娃
  const already = "https://www-sciencedirect-com.proxy.library.vanderbilt.edu/x";
  assert.equal(reproxifiedUrl(already, HUB_PROXIED), already);
  // 当前跳不在代理域上 → 原样，别把直取路径也拐进代理
  assert.equal(reproxifiedUrl(bare, "https://linkinghub.elsevier.com/retrieve/pii/S03"), bare);
  // 坏地址不许抛
  assert.equal(reproxifiedUrl("not a url", HUB_PROXIED), "not a url");
});

test("★★ ⑤.d：SD 的 PDF 地址从内嵌 JSON 拼，而且留在代理域里", () => {
  const got = elsevierPdfUrl(SD_JSON, SD_PROXIED);
  assert.equal(
    got,
    "https://www-sciencedirect-com.proxy.library.vanderbilt.edu/science/article/pii/" +
    "S0301008221000897/pdfft?md5=c3639123e04bffe4f08a2a4aa9a065d6" +
    "&pid=1-s2.0-S0301008221000897-main.pdf&download=true"
  );
  // ★ 2026-11-03 实测：这个地址真的会回东西（200），而且**那一页就是 cra 挑战页**
  //   —— 所以 ②.d 那条检测器是这条链的最后一环。
});

test("★★ ⑤.d：缺字段就别拼半截地址出来", () => {
  const half = 'x"pdfDownload":{"urlMetadata":{"queryParams":{"md5":"abc"},"pii":"S1","path":"p"}}';
  assert.equal(elsevierPdfUrl(half, SD_PROXIED), null, "缺 pdfExtension/pid 还拼，就会取回 404");
  assert.equal(elsevierPdfUrl("<html>没有那段 JSON</html>", SD_PROXIED), null);
  assert.equal(elsevierPdfUrl('x"pdfDownload":{坏的 JSON', SD_PROXIED), null, "解析失败要回 null，不许抛");
});

test("★ ⑤.d：括号配对解析，不受后面那些同名字段干扰", () => {
  // 计划 6.3 警告过：贪婪正则会把 md5 和 pid 从**不同地方**各抓一个，拼出 404。
  // 这里在后面再塞一组假的 md5/pid，括号配对版本不该被它影响。
  const noisy = SD_JSON + '{"queryParams":{"md5":"deadbeef","pid":"wrong.pdf"}}';
  const got = elsevierPdfUrl(noisy, SD_PROXIED);
  assert.ok(got.includes("md5=c3639123e04bffe4f08a2a4aa9a065d6"), "抓到了后面那个假 md5");
  assert.ok(!got.includes("deadbeef"));
  assert.ok(!got.includes("wrong.pdf"));
});

test("★ ⑤：ElsevierHub 的链条把 fn:Elsevier 写在**同一条规则**里", () => {
  // 引擎一条规则跑一条链，不会中途重新按出版商派发。少了这一步，
  // 链条会停在 SD 文章页上——而那一页没有 citation_pdf_url 也没有 pdf 链接。
  const hub = PUBLISHER_RULES.find((r) => r.name === "ElsevierHub");
  for (const rule of hub.rules) {
    assert.equal(rule.steps.length, 2, "链条不是两步");
    assert.equal(rule.steps[1].fn, "Elsevier");
  }
});

test("★★ ⑤：引擎真的在用这两件（结构断言 —— background.js 没有测试载体）", async () => {
  // 为什么要这条：②.f/⑤.f 的变异探针两次都在同一个地方穿过去——把调用处摘掉，
  // 69 条单测一条都不失败。`background.js` 是 service worker 模块，import 就要
  // chrome stub，所以只能读它的源码。弱判据，但接得住"整块被删/被短路"。
  // ★ 断言的是**形状**不是名字：第一版只断言"源码里出现过这个名字"，而
  //   `false && 名字(…)` 也出现过（②.f 踩过）。
  const { readFile } = await import("node:fs/promises");
  const src = await readFile(new URL("./background.js", import.meta.url), "utf-8");
  const flat = src.replace(/\s+/g, " ");
  assert.ok(flat.includes("const next = reproxifiedUrl(raw, page.url);"),
            "⑤.c：引擎没把中途算出的地址套回代理 —— 这一跳会跳出代理域");
  assert.ok(flat.includes("step.fn ? runPublisherFn(step.fn, page.bodyText, page.url)"),
            "⑤.d：引擎不认 fn 这种步骤 —— 链条会静默停在 SD 文章页");
});

// ── ⑤.e 收尾：实测过"后台解不了"的那一家，别再白烧标签页（§96）────────────

test("★★ ⑨.a：cra 报 interactive，于是后台一次都不试（检测器→闸，连起来量）", () => {
  // 前提断言：这一家仍然是**认得出**的、而且我们**知道**等哪条 cookie——
  // 不然下面那条就可能是因为"压根没认出"才回 false，量到的是另一件事。
  const hit = detectChallenge({ status: 200, body: CRA_PAGE, url: SD_PDFFT });
  assert.equal(hit && hit.type, "ElsevierCra", "前提：这一页认得出是 cra");
  assert.ok(canSolveChallenge("ElsevierCra"), "前提：清关 cookie 表里有它");

  // ★ 判据**接在检测器的输出上**，不是手写一个 mode 字符串：有人把检测器那行
  //   改回 NON_INTERACTIVE，这一条就红。手写 "interactive" 的话它量的是自己
  //   （§39.J17 的第四种假阴性：判据匹到了自己）。
  assert.equal(
    shouldSolveInBackground({
      attempt: 0,
      mode: hit.mode,
      type: hit.type,
      solveCount: 0,
      maxSolves: 5,
    }),
    false,
    "实测后台解不了（§96：人清过的那一篇，SW fetch 回来的还是挑战页），别试"
  );
});

test('★★ ⑨.b：ElsevierCra 不该被单独挡住"清关 cookie 已经有效，试一次隐形标签页"这条路（2026-11-24 撤回）', () => {
  // 一度对这一家加过 `swFetchIgnoresClearance` 之类的标记，单独禁用了
  // `trySolveInteractiveWithExistingClearance` 这条路——理由（§96）测的是"原地
  // 重取同一个还没跳转的挑战入口地址"，但 `trySolveInteractiveWithExistingClearance`
  // 实际做的是"等标签页自己跳转、取跳转后的新地址"，不是同一件事。用户实测过
  // 这家在清关 cookie 有效期内本来就能这样自动成功，禁用是错的，已撤回：
  // 这家和其它家一样，只要在 `CHALLENGE_COOKIES` 表里就值得试，没有第二道闸。
  assert.ok(canSolveChallenge("ElsevierCra"), "还在表里，没被摘掉");
});

test("★ ⑨.b：background.js 走的是 canSolveChallenge，不是某个只对 ElsevierCra 收紧过的闸（结构断言）", async () => {
  const { readFile } = await import("node:fs/promises");
  const src = await readFile(new URL("./background.js", import.meta.url), "utf-8");
  const flat = src.replace(/\s+/g, " ");
  assert.ok(flat.includes("challenge_mode === CHALLENGE_MODES.INTERACTIVE && canSolveChallenge(observation.challenge_type)"),
            "清关 cookie 已经有效这条路没有用 canSolveChallenge，可能又把 ElsevierCra 单独挡住了");
});

test("别家确认非交互式的关照旧后台解——这道闸按住的是要人点的和说不准的那两种", () => {
  assert.equal(
    shouldSolveInBackground({
      attempt: 0,
      mode: "non_interactive",
      type: "Cloudflare",
      solveCount: 0,
      maxSolves: 5,
    }),
    true,
    "Cloudflare 的 cf_clearance 后台标签页是能拿到的，不许被这条闸误伤"
  );
});

test("★ ⑨.a：「要不要人动手」只有一个住处——cookie 表里不许再留第二份", () => {
  // ⑤.e 曾经在这张表里加过 `gestureRequired`，和检测器的 `mode` 各说一套、
  // 答案还相反。这条钉住"不许回到两个住处"：表里只准回答"等哪条 cookie"。
  for (const [type, entry] of Object.entries(CHALLENGE_COOKIES)) {
    assert.equal(
      "gestureRequired" in entry,
      false,
      type + " 的清关 cookie 表里又出现了 gestureRequired —— 回到两个住处了"
    );
  }
});

test("代理认证中间页：只有落到改写过主机名的代理子域上才算过了", () => {
  const login = "http://proxy.library.vanderbilt.edu/login?url=https://doi.org/10.1/x";
  assert.equal(isPastProxyLogin("https://doi-org.proxy.library.vanderbilt.edu/10.1/x", login), true);
  for (const url of [
    login,
    "https://login.proxy.library.vanderbilt.edu/login?url=https://doi.org/10.1/x",
    "https://login.proxy.library.vanderbilt.edu/Shibboleth.sso/SAML2/POST",
    "https://onevu.vanderbilt.edu/app/x/sso/saml",
    "",
  ]) {
    assert.equal(isPastProxyLogin(url, login), false, url);
  }
});
