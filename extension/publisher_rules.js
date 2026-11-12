/**
 * 出版商规则表：**取 PDF 的步骤链** + **"没权限 / 要登录"的文案**。
 *
 * ★ 这个文件是生成的，不要手改——改 `gen_publisher_rules.py` 的 WANT 再重跑。
 *
 * 来处：Paperpile 1.5.1188 扩展 `bg.js` 里那两张表（436 家出版商配置 + 246 套
 * `rules[].steps[]`）。抽取脚本在 VPS 上的 `/root/pp_extract.py`，产物
 * `/root/pp-rules.json`。
 *
 * ── 为什么要步骤链（而不是每跳重新扫 meta）────────────────────────────────
 *
 * 我们原来的办法是"取一页 → 扫出所有像 PDF 的链接 → 取第一个 → 再扫一遍"，
 * 一路滚下去。两个毛病：
 *
 *   · **会在互相指的两个地址之间来回弹。** Atypon 上 `/doi/pdf/<doi>` 的
 *     `citation_pdf_url` 指向 `/doi/pdfdirect/<doi>`，而后者又指回前者，两边都是
 *     200 的 HTML。实测 Science 那篇把 5 跳额度全耗在这上面（计划 §20）。
 *   · **有些出版商的 PDF 链接压根不在 `citation_pdf_url` 里。** Nature 要按
 *     `class="c-pdf-download__link"` 抓，Frontiers 是把文章页地址加个 `/pdf`，
 *     JCI 是 `/view/<id>` → `/view/<id>/version/1/pdf/render`。通用扫描
 *     在这些站点上是 0 个候选 → 直接判"没找到 PDF"。
 *
 * Paperpile 的做法是**每家一串固定步骤**，一条 rule = 一次独立尝试，按顺序试，
 * 第一个取到字节的赢。`rewrite` 那种一次网络往返都不用。
 *
 * ── 为什么不是整表 436 家 ────────────────────────────────────────────────
 *
 * ★ 一、`pdf_restricted_sigs` 不能合成一张全局表。"Get Access" /
 *   "Restricted access" / "Sign in through your institution" 这类词在**能下载**的
 *   页面上也常驻（侧栏、页脚、导航条）。Paperpile 只拿**命中那一家**的词表去扫
 *   正文，正是为了躲开这个；合成全局表的话，一篇正常 OA 文章会被判成没权限。
 *
 * ★ 二、这张表分两段，性质不一样：
 *   · **逐家在真站点上验过的**那二十来家（Science / Wiley / OUP / Nature /
 *     Atypon …，见计划 §22.5 的验收表）。
 *   · **按规则形状批量收的**纯 `match` 那一批（生成器里的 `WANT_PURE_MATCH`），
 *     一家都没做过实测。收它们的下限是"不变差"：通用兜底（扫 meta）在这些站点
 *     上本来就抓不到候选——它们的 PDF 地址只出现在正文的 href/JS 里，这正是
 *     Paperpile 把它们写成 `match` 规则的原因。规则算错了那一跳失败、照旧落回
 *     通用兜底；算对了就白赚一篇。
 *   调试某个站点时**先看它属于哪一段**：批量收的那些别假设规则是对的。
 *
 * ── 认出主机名的那一步在 extract.js ─────────────────────────────────────
 *
 * 本文件只出**数据**。`publisherRulesFor()` 在 extract.js 里，因为它还要先用
 * `deproxifiedUrl()` 把 EZproxy 改写过的主机名还原回去（`advanced-onlinelibrary-
 * wiley-com.proxy.…` → `advanced.onlinelibrary.wiley.com`）——下面这些正则里的点
 * 大多是转义的，不还原的话在代理域下一条都匹配不上，而代理域恰恰是最需要规则的
 * 地方。放在这里会和 extract.js 循环 import。
 *
 * ── `restricted` 和 `loginRequired` 是两件事，别合并 ─────────────────────
 *
 * 前者（= `pdf_restricted_sigs`）意味着**登录也没用**（学校没订 / 要单独买），
 * 卡片上该写"没有访问权限"并就此收尾；后者（= `login_required_sigs`）意味着
 * 登录就能拿到，该把人指去设置页登代理。Paperpile 自己也分成 `ACCESS_RESTRICTED`
 * 和 `LOGIN_REQUIRED` 两个 error。
 *
 * ── 两张 blocking 词表的扫法不一样，这是有理由的 ────────────────────────────
 *
 * `blockingBody`（= 上游 `blocking_body_sigs`，22 家）和 `BLOCKING_URL_SIGS`
 * （= `blocking_url_sigs`，9 家）回答同一个问题——**这一页是机器人检查的中间页，
 * 不是文章页**。认不出它的后果是报成"这篇没有 PDF"，一句误导的结论。
 *
 *   · `blockingBody` **只拿命中那一家的**去扫正文。和 `restricted` 同一条纪律：
 *     里头有 `Access denied`（ISIScience）这种通用词，合成全局表会把正常页判死。
 *   · `BLOCKING_URL_SIGS` **全局扫最终地址**，而且不限 WANT。两条理由：
 *       ① 挑战地址**匹配不上**那一家的 `urls`——Science Direct 的 `urls` 要求路径
 *         里有 `/science`，挑战页却是 `/craft/capi/cfts/init`。按命中出版商去扫，
 *         等于永远扫不到我们正要抓的那一页。
 *       ② 这 9 条全是**基础设施路径**（`!crawlprevention/governor!` = Atypon/
 *         Silverchair 的爬虫拦截、`/craft/capi/cfts/init` = Elsevier、
 *         `validate.perfdrive.com` = Radware、`tosv2.html`），不可能出现在一个
 *         正常的文章地址里。
 */

const PUBLISHER_RULES = [
  {
    name: "Nature Publishing Group",
    urls: [
      /\bnature.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"[^<>]+class\s*=\s*"[^"]*c-pdf-download__link"/i }] },
      { steps: [{ match: /class\s*=\s*"c-pdf-download__link"[^<>]+href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /To read this story in full you will need to login or make a payment/i,
      /View full access options/i,
      /To read this article in full you may need to log in/i,
      /Already a subscriber?/i,
      /title-buybox">Subscribe to Journal/i,
      /Access through your institution/i,
      /Buy this article/i,
      /Access options/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Springer Link",
    urls: [
      /link\.springer\.com/i,
      /springerlink\.com/i,
      /rd\.springer\.com/i,
      /connect\.springerpub\.com/i,
    ],
    rules: [
      { steps: [{ match: /name="citation_pdf_url"\s*content="([^"]+)"/i }] },
      { steps: [{ match: /href="([^"]+\.pdf\?pdf=button)".+c-pdf-download__link"/i }] },
      { steps: [{ match: /href="([^"]+_reference\.pdf)"[^>]*class="c-pdf-download__link"/i }] },
    ],
    restricted: [
      /Access to this content is restricted to subscribers/i,
      /Access to this resource is secured/i,
      /Get Access/i,
      /Log in to check your access to this article/i,
      /Log in to check access/i,
      /Buy article PDF/i,
      /Buy Chapter/i,
      /to check access/i,
      /Buy print copy/i,
    ],
    loginRequired: [],
    blockingBody: [
      /<title>Client Challenge<\/title>/i,
    ],
  },
  {
    name: "BioMed Central",
    urls: [
      /springeropen\.com/i,
      /biomedcentral\.com/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [
      /<title>Client Challenge<\/title>/i,
    ],
  },
  {
    name: "Wiley",
    urls: [
      /onlinelibrary\.wiley\.com/i,
      /blackwell-synergy\.com/i,
    ],
    rules: [
      { steps: [{ meta: true }, { rewrite: [/(.*)(\/pdf\/)(.*)/i, "$1/pdfdirect/$3"] }] },
      { steps: [{ rewrite: [/(.+)(\/epdf\/)(.+)/i, "$1/pdf/$3"] }] },
    ],
    restricted: [
      /options for accessing this content/i,
      /Log in to get access/i,
      /You do not have access to the full version of this article/i,
      /Get access to the full version of this article/i,
      /Get access to this single chapter/i,
    ],
    loginRequired: [],
    blockingBody: [
      /Your browser will redirect to your requested content shortly/i,
    ],
  },
  {
    name: "Oxford Academic",
    urls: [
      /academic\.oup\.com/i,
      /oxfordartonline\.com/i,
      /oxfordscholarlyeditions\.com/i,
      /oxforddnb\.com/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /You do not currently have access to this article./i,
      /You do not currently have access to this chapter./i,
      /Sign in through your institution/i,
    ],
    loginRequired: [],
    blockingBody: [
      /We are sorry, but we are experiencing unusual traffic at this time./i,
      /Please help us confirm that you are not a robot and we will take you to your content./i,
    ],
  },
  {
    name: "Public Library of Science",
    urls: [
      /currents\.plos\.org/i,
      /journals\.plos\.org/i,
      /plosone\.org/i,
      /plosbiology\.org/i,
      /plosmedicine\.org/i,
      /ploscompbiol\.org/i,
      /plosgenetics\.org/i,
      /plospathogens\.org/i,
      /plosntds\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+=printable)"/i }] },
      { steps: [{ meta: true }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Frontiers In",
    urls: [
      /frontiersin\.org/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(.+)(\/|\/full|\/pdf|\/abstract)$/i, "$1/pdf?pdf=true"] }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Cell Press",
    urls: [
      /cell\.com\//i,
      /10\.1016\/j\.celrep/i,
      /mcponline\.org/i,
      /gynecologiconcology-online\.net/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
    ],
    restricted: [
      /Get Access/i,
      /Choose an option to locate\/access this article/i,
      /please login as a subscribed user or/i,
      /please choose from the options below/i,
      /Purchase one-time access/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "RSC Publishing",
    urls: [
      /\.rsc\.org/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
    ],
    restricted: [
      /paywall__body/i,
      /Buy this article/i,
      /You do not currently have access to this chapter, but see below options to check access via your institution or sign in to purchase/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Sage Publications",
    urls: [
      /sagepub.com/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(.+)doi\/(abs\/|full\/|pdf\/|epdf\/|epub\/)?(.+)/i, "$1doi/pdf/$3?download=true"] }] },
    ],
    restricted: [
      /FULL ACCESS RIGHTS ARE REQUIRED/i,
      /Sorry, you do not have access to this article/i,
      /Online access to the content you have requested requires/i,
      /PAY PER VIEW/i,
      /You do not have access to the full text of this publication/i,
      /2 days access for \$/i,
      /offer-price">24 hours access for/i,
      /You can also purchase online an Individual or Institutional Subscription/i,
      /Access to the content you have requested requires one of the following/i,
      /past 24 hours, you can gain access by logging in with your email address and password below/i,
      /YOU DO NOT HAVE ACCESS TO THE FULL TEXT OF THIS ARTICLE/i,
      /Your current credentials do not allow retrieval of the full text/i,
      /Purchase this article now for immediate electronic delivery and access/i,
      /This article is available to subscribers/i,
      /nnen diesen Beitrag online erwerben/i,
      /or if you have purchased this article through/i,
      /you can purchase this content online through any offer listed below/i,
      /You will be able to gain full access and download the PDF of this article immediately/i,
      /Your current credentials do not allow retrieval of the full/i,
      /your subscription does not provide access to this content/i,
      /If you have personal access to this content/i,
      /If you wish to purchase this article, please visit/i,
      /Subscribe to NEJM/i,
      /PLEASE LOG IN TO ACCESS THE FULL TEXT OF THIS ARTICLE/i,
      /Or purchase it/i,
      /Purchase this article/i,
      /a subscription provided by one of AIP/i,
      /Buy Single Article/i,
      /Please click here for full access options/i,
      /purchase access to view the full text/i,
      /You do not currently have access to this article/i,
      /Get Access/i,
    ],
    loginRequired: [],
    blockingBody: [
      /Your browser will redirect to your requested content shortly/i,
    ],
  },
  {
    name: "eLife",
    urls: [
      /elifesciences.org/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
      { steps: [{ match: /href="(https:\/\/elifesciences\.org\/download[^"]+\.pdf[^"]*)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Silverchair",
    urls: [
      /arvojournals\.org/i,
      /journals\.aai\.org/i,
      /diabetesjournals\.org/i,
      /publications\.aap\.org/i,
      /ashpublications\.org/i,
      /direct\.mit\.edu/i,
      /jaoa\.org/i,
      /allenpress\.com/i,
      /article\.aspx\?[Vv]olume=\d+&page=\d+/i,
      /article\.aspx\?articleid=\d+/i,
      /jamanetwork\.com/i,
      /publications\.chestnet\.org/i,
      /asme\.org/i,
      /pubs\.aip\.org/i,
      /rupress\.org/i,
      /aacrjournals\.org/i,
      /karger\.com/i,
      /geoscienceworld\.org/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
      { steps: [{ match: /data-doctype="contentPdf"[^>]+href="([^"]+pdf[^"]*)"/i }] },
    ],
    restricted: [
      /Full Content is available to subscribers/i,
      /unauthenticated_without_access/i,
      /The full content of \S+ is available to subscribers/i,
      /to gain full access to the content and tools/i,
      /Purchase this Content/i,
      /data-attribute="articleStatus" data-value="Locked"/i,
      /You do not currently have access to this content/i,
      /Access through your institution/i,
    ],
    loginRequired: [
      /Sign in to download this free article PDF/i,
    ],
    blockingBody: [],
  },
  {
    name: "Lancet",
    urls: [
      /thelancet\.com/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
    ],
    restricted: [
      /Get Access/i,
      /Purchase one-time access/i,
      /article-tools__item__purchase/i,
    ],
    loginRequired: [
      /This article is available free of charge/i,
    ],
    blockingBody: [],
  },
  {
    name: "Highwire",
    urls: [
      /pm-research.com/i,
      /bjgp.org/i,
      /ishrs-htforum.org/i,
      /canjsurg.ca/i,
      /medrxiv.org/i,
      /eneuro.org/i,
      /smj.org.sa/i,
      /cancerbiomed.org/i,
      /panafrican-med-journal.com/i,
      /cshlp.org/i,
      /ajhp.org/i,
      /uwpress.org/i,
      /hematologylibrary.org/i,
      /iovs.org/i,
      /amjpathol.org/i,
      /dukejournals.org/i,
      /psychonomic-journals.org/i,
      /ama-assn.org/i,
      /ctsnetjournals.org/i,
      /birjournals.org/i,
      /ctsnetbooks.org/i,
      /jwatch.org/i,
      /chestpubs.org/i,
      /rsmjournals.com/i,
      /biologists.org/i,
      /lyellcollection.org/i,
      /highwire.org/i,
      /aappublications.org/i,
      /gsapubs.org/i,
      /fass.org/i,
      /acrl.org/i,
      /boneandjoint.org.uk/i,
      /endojournals.org/i,
      /sepmonline.org/i,
      /saejournals.org/i,
      /sae.org/i,
      /snmjournals.org/i,
      /aspetjournals.org/i,
      /sgmjournals.org/i,
      /ersjournals.com/i,
      /alphamedpress.org/i,
      /rcpsych.org/i,
      /maneyjournals.org/i,
      /\bgenetics.org/i,
      /aacnjournals.org/i,
      /aacrmeetingabstracts.org/i,
      /ajevonline.org/i,
      /ajnr.org/i,
      /ajsonline.org/i,
      /amjbot.org/i,
      /andrologyjournal.org/i,
      /anesthesia-analgesia.org/i,
      /animalfrontiers.org/i,
      /annclinlabsci.org/i,
      /annfammed.org/i,
      /aotapress.net/i,
      /apta.org/i,
      /ascpjournals.org/i,
      /asnjournals.org/i,
      /aspbjournals.org/i,
      /biolbull.org/i,
      /biolreprod.org/i,
      /bssaonline.org/i,
      /bvapublications.com/i,
      /canmin.org/i,
      /ccjm.org/i,
      /cfp.ca/i,
      /clinchem.org/i,
      /clinmedres.org/i,
      /cmaj.ca/i,
      /cmajopen.ca/i,
      /cro3.org/i,
      /dmphp.org/i,
      /economicgeology.org/i,
      /ecsdl.org/i,
      /eje-online.org/i,
      /endocrineconnections.com/i,
      /endocrinology-journals.org/i,
      /fasebj.org/i,
      /g3journal.org/i,
      /iiarjournals.org/i,
      /jaaos.org/i,
      /jaapl.org/i,
      /jabfm.org/i,
      /jacn.org/i,
      /japmaonline.org/i,
      /jdentaled.org/i,
      /jimmunol.org/i,
      /jleukbio.org/i,
      /jnccn.org/i,
      /jneurosci.org/i,
      /journalofanimalscience.org/i,
      /journalofvision.org/i,
      /jrheum.org/i,
      /jswconline.org/i,
      /jultrasoundmed.org/i,
      /jwildlifedis.org/i,
      /kappanmagazine.org/i,
      /mycologia.org/i,
      /netprints.org/i,
      /oxfordmedicine.com/i,
      /pda.org/i,
      /pdiconnect.com/i,
      /physiciansfirstwatch.org/i,
      /physoc.org/i,
      /plantphysiol.org/i,
      /psychosomaticmedicine.org/i,
      /radiologictechnology.org/i,
      /rcjournal.com/i,
      /rcpjournal.org/i,
      /reproduction-online.org/i,
      /smpte.org/i,
      /highwire.stanford.edu/i,
      /studiesinmycology.org/i,
      /telospress.com/i,
      /theannals.com/i,
      /biorxiv.org/i,
      /jbjs\.org/i,
      /asnneuro\.org/i,
      /biochemj\.org/i,
      /symposia\.biochemistry\.org/i,
      /essays\.biochemistry\.org/i,
      /biochemsoctrans\.org/i,
      /bioscirep\.org/i,
      /clinsci\.org/i,
      /biochemist\.org/i,
      /ijssurgery\.com/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
    ],
    restricted: [
      /Access SAE MOBILUS/i,
      /Access Now/i,
      /You do not currently have access to this content/i,
      /item requires a subscription/i,
      /The content you requested requires/i,
      /Buy Access to/i,
      /free with registration/i,
      /To view this item, select one of the options below/i,
      /id="get-access"/i,
      /For full access to this article, log in/i,
      /You may be able to gain access using your login credentials/i,
      /id="login-pane"/i,
      /You can regain access to a recent Pay per Article purchase/i,
    ],
    loginRequired: [
      /free with registration/i,
    ],
    blockingBody: [
      /We are sorry, but we are experiencing unusual traffic at this time./i,
      /Please help us confirm that you are not a robot and we will take you to your content./i,
      /Your browser will redirect to your requested content shortly/i,
    ],
  },
  {
    name: "American Society for Clinical Investigation",
    urls: [
      /jci\.org/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(.*\/view\/\w+)/i, "$1/version/1/pdf/render"] }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Atypon",
    urls: [
      /embopress.org/i,
      /journals.biologists.com/i,
      /journalofdairyscience.org/i,
      /neurology.org/i,
      /pnas.org/i,
      /physicstoday.scitation.org/i,
      /mededportal.org/i,
      /jcsm.aasm.org/i,
      /annsaudimed.net/i,
      /pubs.asha.org/i,
      /scup.com/i,
      /journals.healio.com/i,
      /auajournals.org/i,
      /science.org/i,
      /atypon/i,
      /ahajournals.org/i,
      /cdnsciencepub.com/i,
      /acs\.org/i,
      /amsciepub\.com/i,
      /reference-global\.com/i,
      /informahealthcare\.com/i,
      /avma\.org/i,
      /apsjournals\.apsnet\.org/i,
      /tandfonline\.com/i,
      /taylorfrancis\.com/i,
      /morganclaypool\.com/i,
      /futuremedicine\.com/i,
      /anesthesiaprogress\.org/i,
      /aapb-biofeedback\.com/i,
      /aami-bit\.org/i,
      /asmjournals\.org/i,
      /journals\.asm\.org/i,
      /castaneajournal\.org/i,
      /cpcjournal\.org/i,
      /hljournals\.org/i,
      /jevtonline\.org/i,
      /joionline\.org/i,
      /journalofparasitology\.org/i,
      /pedpath\.org/i,
      /phycologia\.org/i,
      /pbsw\.org/i,
      /psjournals\.org/i,
      /srmjournals\.org/i,
      /wssajournals\.org/i,
      /nejm\.org/i,
      /nrcresearchpress\.com/i,
      /expert-reviews\.com/i,
      /siam\.org/i,
      /guilfordjournals\.com/i,
      /esajournals\.org/i,
      /natajournals\.org/i,
      /atsjournals\.org/i,
      /ajronline\.org/i,
      /ascelibrary\.org/i,
      /journal\.southerneconomic\.org/i,
      /archivesofpathology\.org/i,
      /future-science\.com/i,
      /jacc\.org/i,
      /joponline\.org/i,
      /journals\.ama\.org/i,
      /iijournals\.com/i,
      /cfapubs\.org/i,
      /ejournals\.duncker-humblot\.de/i,
      /arc\.aiaa\.org/i,
      /ajpe\.org/i,
      /aphapublications\.org/i,
      /qscience\.com/i,
      /www\.science\.com/i,
      /hanser-elibrary\.com/i,
      /gahmj\.com/i,
      /pubsonline\.informs\.org/i,
      /jospt\.org/i,
      /pubs\.rsna\.org/i,
      /birpublications\.org/i,
      /rrjournal\.org/i,
      /aaajournals\.org/i,
      /journals\.ama\.org/i,
      /magonlinelibrary\.com/i,
      /jcronline\.org/i,
      /pubs\.aic\.ca/i,
      /psychiatryonline\.org/i,
      /jwildlifedis\.org/i,
      /jopdentonline\.org/i,
      /vr-elibrary\.de/i,
      /jgme\.org/i,
      /jsad\.com/i,
      /econtent\.hogrefe\.com/i,
      /psychiatryonline\.org/i,
      /icevirtuallibrary\.com/i,
      /journals\.jps\.jp/i,
      /inderscienceonline\.com/i,
      /wageningenacademic\.com/i,
      /jaaha\.org/i,
      /publications\.amsus\.org/i,
      /cerealchemistry\.aaccnet\.org/i,
      /jgi\.camh\.net/i,
      /multiplevoicesjournal\.org/i,
      /akademiai\.com/i,
      /aoucospubs\.org/i,
      /jisne\.org/i,
      /journals.humankinetics.com/i,
      /brepolsonline\.net/i,
      /atsjournals\.org/i,
      /clinicalschizophrenia\.org/i,
      /familiesinsocietyjournal\.org/i,
      /utexaspressjournals\.org/i,
      /\.scitation\.org/i,
      /rsfjournal\.org/i,
      /healthaffairs\.org/i,
      /molbiolcell\.org/i,
      /aom\.org/i,
      /future-science\.com/i,
      /lifescied\.org/i,
      /fasebj\.org/i,
      /journals\.uchicago\.edu/i,
      /royalsocietypublishing\.org/i,
    ],
    rules: [
      { steps: [{ meta: true }, { rewrite: [/(.+)doi\/(?:abs\/|full\/|pdf\/|epdf\/|epub\/|reader\/|pdfdirect\/)?(10\.[^?]+)(\?.*)?$/i, "$1doi/pdf/$2?download=true"] }] },
      { steps: [{ meta: true }] },
      { steps: [{ rewrite: [/(.+)doi\/(?:abs\/|full\/|pdf\/|epdf\/|epub\/|reader\/|pdfdirect\/)?(10\.[^?]+)(\?.*)?$/i, "$1doi/pdf/$2?download=true"] }] },
      { steps: [{ match: /href=[\"']([^\"']*\/doi\/(?:abs|full|pdf|epdf|epub|reader|pdfdirect)\/10\.[^\"']*)[\"']/i }, { rewrite: [/(.+)doi\/(?:abs\/|full\/|pdf\/|epdf\/|epub\/|reader\/|pdfdirect\/)?(10\.[^?]+)(\?.*)?$/i, "$1doi/pdf/$2?download=true"] }] },
      { steps: [{ match: /data-doctype=\"contentPdf\"[^>]+href=\"([^\"]+)\"/i }] },
    ],
    restricted: [
      /Log in to view the full text/i,
      /Informs member login/i,
      /Single article purchase/i,
      /You do not have access to this content currently. Please click 'Get Access' button to see if you or your institution have access to this content/i,
      /Restricted access/i,
      /icon-Icon_Permissions-Locked/i,
      /To read the full-text, please use one of the options below to sign in or purchase access/i,
      /href="#core-collateral-purchase-access"/i,
      /class="icon-download"><\/i>[\s\n]*<span>View full text/i,
      /Access through your institution/i,
      /Log in via your institution/i,
      /title="No access"/i,
      /Get full access to this article/i,
      /You do not currently have access to this content/i,
      /FULL ACCESS RIGHTS ARE REQUIRED/i,
      /Sorry, you do not have access to this article/i,
      /Online access to the content you have requested requires/i,
      /PAY PER VIEW/i,
      /You do not have access to the full text of this publication/i,
      /2 days access for \$/i,
      /offer-price">24 hours access for/i,
      /You can also purchase online an Individual or Institutional Subscription/i,
      /Access to the content you have requested requires one of the following/i,
      /past 24 hours, you can gain access by logging in with your email address and password below/i,
      /YOU DO NOT HAVE ACCESS TO THE FULL TEXT OF THIS ARTICLE/i,
      /Your current credentials do not allow retrieval of the full text/i,
      /Purchase this article now for immediate electronic delivery and access/i,
      /This article is available to subscribers/i,
      /nnen diesen Beitrag online erwerben/i,
      /or if you have purchased this article through/i,
      /you can purchase this content online through any offer listed below/i,
      /You will be able to gain full access and download the PDF of this article immediately/i,
      /Your current credentials do not allow retrieval of the full/i,
      /your subscription does not provide access to this content/i,
      /If you have personal access to this content/i,
      /If you wish to purchase this article, please visit/i,
      /Subscribe to NEJM/i,
      /PLEASE LOG IN TO ACCESS THE FULL TEXT OF THIS ARTICLE/i,
      /Or purchase it/i,
      /Purchase this article/i,
      /a subscription provided by one of AIP/i,
      /Buy Single Article/i,
      /Please click here for full access options/i,
      /purchase access to view the full text/i,
      /You do not currently have access to this article/i,
      /Get Access/i,
      /Pay Per Article Purchase/i,
      /you can gain access by logging in with your email/i,
      /Buy This Article/i,
      /You will be redirected to acponline.org to sign/i,
      /To read the full text, please use one of the options below to sign in or purchase access/i,
      /PDF download + Online access/i,
      /To read the fulltext, please use one of the options below to sign in or purchase access/i,
      /You do not have access to the full text of this content/i,
    ],
    loginRequired: [],
    blockingBody: [
      /We are sorry, but we are experiencing unusual traffic at this time./i,
      /Please help us confirm that you are not a robot and we will take you to your content./i,
      /Your browser will redirect to your requested content shortly/i,
    ],
  },
  {
    name: "Atypon BibTeX",
    urls: [
      /^(?!www\.)([a-zA-Z0-9-]+)\.science\.org/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(doi\/abs|doi\/full|doi\/pdf|doi\/epdf|doi\/epub|doi\/reader)/i, "doi/pdf"] }] },
      { steps: [{ rewrite: [/doi\//i, "doi/pdf/"] }] },
    ],
    restricted: [
      /href="#core-collateral-purchase-access"/i,
      /Get full access to this article/i,
      /View all available purchase options and get full access to this article/i,
    ],
    loginRequired: [],
    blockingBody: [
      /Your browser will redirect to your requested content shortly/i,
    ],
  },
  {
    name: "Atypon PDFDIRECT",
    urls: [
      /ascopubs\.org/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(.+)(\/doi\/abs\/|\/doi\/full\/|\/doi\/pdf\/|\/doi\/)(10\..+)/i, "$1/doi/pdfdirect/$3?t="] }] },
      { steps: [{ meta: true }, { rewrite: [/(.*)(\/pdf\/)(.*)/i, "$1/pdfdirect/$3"] }] },
    ],
    restricted: [
      /FULL ACCESS RIGHTS ARE REQUIRED/i,
      /Sorry, you do not have access to this article/i,
      /Online access to the content you have requested requires/i,
      /PAY PER VIEW/i,
      /You do not have access to the full text of this publication/i,
      /2 days access for \$/i,
      /offer-price">24 hours access for/i,
      /You can also purchase online an Individual or Institutional Subscription/i,
      /Access to the content you have requested requires one of the following/i,
      /past 24 hours, you can gain access by logging in with your email address and password below/i,
      /YOU DO NOT HAVE ACCESS TO THE FULL TEXT OF THIS ARTICLE/i,
      /Your current credentials do not allow retrieval of the full text/i,
      /Purchase this article now for immediate electronic delivery and access/i,
      /This article is available to subscribers/i,
      /nnen diesen Beitrag online erwerben/i,
      /or if you have purchased this article through/i,
      /you can purchase this content online through any offer listed below/i,
      /You will be able to gain full access and download the PDF of this article immediately/i,
      /Your current credentials do not allow retrieval of the full text/i,
      /your subscription does not provide access to this content/i,
      /If you have personal access to this content/i,
      /If you wish to purchase this article, please visit/i,
      /Subscribe to NEJM/i,
      /PLEASE LOG IN TO ACCESS THE FULL TEXT OF THIS ARTICLE/i,
      /Or purchase it/i,
      /Purchase this article/i,
      /a subscription provided by one of AIP/i,
      /Buy Single Article/i,
      /Please click here for full access options/i,
      /purchase access to view the full text/i,
      /You do not currently have access to this article/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Elsevier",
    urls: [
      /\/article\/S\d\d\d\d-\d\d\d.\(\d+\)\d\d\d\d\d-\d\/(abstract|fulltext)/i,
      /\/article\/S\d\d\d\d-\d\d\d.%28\d+%29\d\d\d\d\d-\d\/(abstract|fulltext)/i,
    ],
    rules: [
      { steps: [{ meta: true }] },
    ],
    restricted: [
      /Log in, subscribe or purchase for full access./i,
      /You do not have access to the content that you requested/i,
      /find out if you have full-text access via your institute/i,
      /review your options for gaining access/i,
      /Purchase one-time access/i,
      /Access through your institution/i,
      /get-access__institution-access/i,
    ],
    loginRequired: [],
    blockingBody: [
      /::CLOUDFLARE_ERROR_/i,
      /Request Verification In Progress/i,
    ],
  },
  {
    name: "MDPI",
    urls: [
      /mdpi\.com/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(.+\/\d+)(\/htm|\/pdf)?$/i, "$1/pdf"] }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Annual Reviews",
    urls: [
      /annualreviews\.org/i,
      /physiology.org/i,
    ],
    rules: [
      { steps: [{ rewrite: [/(.+)(doi\/abs|doi\/full|doi\/pdf|doi)(.+)/i, "$1doi/pdf$3?t="] }] },
      { steps: [{ rewrite: [/(.+)\/content\/journals\/(10\..+)/i, "$1/doi/pdf/$2?t="] }] },
    ],
    restricted: [
      /Get Access/i,
      /Choose Your Access Options/i,
      /#article-denial/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Science Direct",
    urls: [
      /sciencedirect\.com.*\/science/i,
      /pdf\.sciencedirectassets\.com/i,
    ],
    rules: [
      { steps: [{ fn: "Elsevier" }] },
    ],
    restricted: [
      /Get Access/i,
      /Purchase PDF/i,
      /Login using your SciVerse credentials/i,
      /title="Purchase/i,
      /Check Access/i,
    ],
    loginRequired: [
      /"entitlementReason":"unsubscribed"/i,
    ],
    blockingBody: [
      /::CLOUDFLARE_ERROR_/i,
      /Request Verification In Progress/i,
      /There was a problem providing the content you requested/i,
    ],
  },
  {
    name: "AEPress",
    urls: [
      /elis\.sk/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]*download_file\.php[^"]*product_id[^"]+)"/i }] },
    ],
    restricted: [
      /Buy PDF/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Academia.edu",
    urls: [
      /academia\.edu/i,
    ],
    rules: [
      { steps: [{ match: /class="js-swp-download-button"[^>]+href="([^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [
      /controller_name = 'signup/i,
      /Download your PDF for free/i,
    ],
    blockingBody: [],
  },
  {
    name: "Actavia",
    urls: [
      /folia.paru.cas.cz/i,
      /cejph.szu.cz/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /PDF will be unlocked/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Advances in Clinical and Experimental Medicine",
    urls: [
      /advances\.umed\.wroc\.pl/i,
      /advances\.umw\.edu\.pl/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+pdf)"\s+class\s*=\s*"btn-pdf"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Baishideng Publishing Group",
    urls: [
      /wjgnet\.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]*DownLoadFile[^"]*)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "CEDRAM",
    urls: [
      /cedram\.org/i,
      /centre-mersenne\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\/article\/[^"]+\.pdf)"/i }] },
      { steps: [{ match: /href\s*=\s*"([^"]*\/item\/[^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "CERN Document Server",
    urls: [
      /cds\.cern\.ch/i,
    ],
    rules: [
      { steps: [{ match: /id="detailedrecordminipanelfile"[\s\S]*?href="([^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "CERN Repository",
    urls: [
      /repository\.cern/i,
    ],
    rules: [
      { steps: [{ match: /id="pdf-file-uri"[^>]*value="([^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "CORE",
    urls: [
      /core\.ac\.uk/i,
    ],
    rules: [
      { steps: [{ match: /"downloadUrl"\s*:\s*"([^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Cambridge University Press",
    urls: [
      /www\.cambridge\.org/i,
    ],
    rules: [
      { steps: [{ match: /citation_pdf_url"\s+content\s*=\s*"([^"]+)"/i }] },
    ],
    restricted: [
      /Get access/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "China National Knowledge Infrastructure",
    urls: [
      /en\.cnki\.com\.cn/i,
      /cnki\.net/i,
    ],
    rules: [
      { steps: [{ match: /name="pdfDown" href="([^"]+pdfdown)[^"]+"/i }] },
    ],
    restricted: [
      /class="loginmain"/i,
      /class="loginmod"/i,
      /Publication Search/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Cogprints",
    urls: [
      /cogprints\.org/i,
    ],
    rules: [
      { steps: [{ match: /content\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Demographic Research",
    urls: [
      /demographic-research\.org/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Digital Humanities Quarterly",
    urls: [
      /dhq\.digitalhumanities\.org/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "EDP Sciences",
    urls: [
      /agronomy-journal.org/i,
      /analusis.edpsciences.org/i,
      /animres.edpsciences.org/i,
      /limnology-journal.org/i,
      /annphys.org/i,
      /ata-journal.org/i,
      /afs-journal.org/i,
      /apidologie.org/i,
      /alr-journal.org/i,
      /aanda.org/i,
      /aas.aanda.org/i,
      /biologie-journal.org/i,
      /bio-conferences.org/i,
      /uniodf-journal.org/i,
      /cahiersagricultures.fr/i,
      /asees.water-quality-journal.org/i,
      /cahiers-myologie.org/i,
      /ctv-jve-journal.org/i,
      /dairy-journal.org/i,
      /rdmbd.org/i,
      /e3s-conferences.org/i,
      /eas-journal.org/i,
      /etp-journal.org/i,
      /ebr-journal.org/i,
      /epjap.org/i,
      /epjam.edp-open.org/i,
      /epjb.epj.org/i,
      /epjd.epj.org/i,
      /epjds.epj.org/i,
      /epje.epj.org/i,
      /epjh.epj.org/i,
      /epj-n.org/i,
      /epj-pv.org/i,
      /epjst.epj.org/i,
      /epjti.epj.org/i,
      /epj-conferences.org/i,
      /epljournal.edpsciences.org/i,
      /esaim-cocv.org/i,
      /esaim-m2an.org/i,
      /esaim-ps.org/i,
      /esaim-proc.org/i,
      /ejess.edpsciences.org/i,
      /water-quality-journal.org/i,
      /europhysicsnews.org/i,
      /fruits-journal.org/i,
      /gse-journal.org/i,
      /hel-journal.org/i,
      /shf-lhb.org/i,
      /hydroecologie.org/i,
      /ijsmdo.org/i,
      /metrology-journal.org/i,
      /itm-conferences.org/i,
      /j3ea.org/i,
      /jcp.edpsciences.org/i,
      /journaldephysique.org/i,
      /jdao-journal.org/i,
      /swsc-journal.org/i,
      /kmae-journal.org/i,
      /mfr.edp-open.org/i,
      /matec-conferences.org/i,
      /mattech-journal.org/i,
      /mmnp-journal.org/i,
      /mechanics-industry.org/i,
      /mbcb-journal.org/i,
      /medecine-nutrition.org/i,
      /medecinesciences.org/i,
      /metallurgical-research.org/i,
      /mmm.edpsciences.org/i,
      /mov-sport-sciences.org/i,
      /nss-journal.org/i,
      /ocl-journal.org/i,
      /ogst.ifpenergiesnouvelles.fr/i,
      /orthodfr.org/i,
      /parasite-journal.org/i,
      /pedagogie-medicale.org/i,
      /perspectives-psy.org/i,
      /photoniques.com/i,
      /psycho-clinique.org/i,
      /quadrature-journal.org/i,
      /radioprotection.org/i,
      /rairo-ro.org/i,
      /rairo-ita.org/i,
      /refletsdelaphysique.fr/i,
      /regenmedres-journal.org/i,
      /rees-journal.org/i,
      /rnd.edpsciences.org/i,
      /odf.edpsciences.org/i,
      /geotechnique-journal.org/i,
      /rgn.publications.sfen.org/i,
      /shs-conferences.org/i,
      /sicot-j.org/i,
      /surgmedtech-journal.org/i,
      /sustainable-buildings-journal.org/i,
      /tsm.astee.org/i,
      /journal-therapie.org/i,
      /vetres.org/i,
    ],
    rules: [
      { steps: [{ match: /citation_pdf_url"\s+content\s*=\s*"([^"]+)"/i }] },
    ],
    restricted: [
      /Online access to the article requires one/i,
      /Purchase access/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "EUDL",
    urls: [
      /eudl\.eu/i,
    ],
    rules: [
      { steps: [{ match: /content\s*=\s*"([^"]+\/pdf\/[^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [
      /You have to be registered/i,
    ],
    blockingBody: [],
  },
  {
    name: "Electronic Physician",
    urls: [
      /ephysician\.ir/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "ElsevierHub",
    urls: [
      /https?:\/\/linkinghub.elsevier.com/i,
    ],
    rules: [
      { steps: [{ match: /name=\"redirectURL\"[^>]*value=\"([^\"]+)\"/i }, { fn: "Elsevier" }] },
      { steps: [{ match: /value=\"(https?%3A%2F%2F[^\"]+)\"[^>]*name=\"redirectURL\"/i }, { fn: "Elsevier" }] },
    ],
    restricted: [
      /Purchase this article for/i,
      /please review your options for gaining access/i,
    ],
    loginRequired: [
      /This article is available free of charge/i,
    ],
    blockingBody: [],
  },
  {
    name: "Eprints",
    urls: [
      /\/\/eprints\./i,
      /\/\/etheses\..*\/\d+\//i,
      /^https?:\/\/[^\/]+\/id\/eprint\/\d+\/?$/i,
      /oro\.open\.ac\.uk/i,
    ],
    rules: [
      { steps: [{ match: /name="eprints.document_url"\s*content\s*=\s*"([^"]+pdf[^"]*)"/i }] },
      { steps: [{ match: /content\s*=\s*"([^"]+pdf[^"]*)"\s*name="eprints.document_url"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "European Digital Mathematics Library",
    urls: [
      /eudml\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*['"]([^'"]+)['"][^>]+>\s*Full\s+\(PDF\)/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "European Review",
    urls: [
      /europeanreview\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+wp-content[^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "FTB",
    urls: [
      /ftb\.com\.hr/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Federal Register",
    urls: [
      /federalregister\.gov/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Free Patents Online",
    urls: [
      /freepatentsonline.com/i,
    ],
    rules: [
      { steps: [{ match: /['"](\S+\.pdf)/i }, { match: /["']([^"']+pdf.sumobrain.com[^"']+)["']/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "German Medical Science",
    urls: [
      /egms\.de/i,
    ],
    rules: [
      { steps: [{ match: /class="format_pdf"[^>]+href="([^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Giovanni Fioriti Editore",
    urls: [
      /fioritieditore.com/i,
      /clinicalneuropsychiatry.org/i,
    ],
    rules: [
      { steps: [{ match: /href=["']([^"']+\.pdf[^"']*)["']/i }] },
    ],
    restricted: [
      /Buy the article/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Google Books",
    urls: [
      /^https?:\/\/books\.google\./i,
      /\.google\..+\/books\?id/i,
      /\.google\..+\/books\/edition\//i,
      /play\.google\..+\/store\/books\/details.*id=/i,
      /market\.android\..+\/details\?id=book-/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+download[^"]+output=pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [
      /type\s*=\s*"hidden"\s+name\s*=\s*"capid"/i,
    ],
  },
  {
    name: "HeinOnline",
    urls: [
      /heinonline\.org/i,
    ],
    rules: [
      { steps: [{ match: /href="(PrintRequest[^"]+)/i }] },
    ],
    restricted: [
      /Purchase access/i,
    ],
    loginRequired: [
      /Access Through Your Institution/i,
    ],
    blockingBody: [],
  },
  {
    name: "Hindawi",
    urls: [
      /hindawi\.com/i,
    ],
    rules: [
      { steps: [{ match: /"(\S+downloads\S+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Histology and Histopathology",
    urls: [
      /hh\.um\.es/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Hong Kong Medical Journal",
    urls: [
      /hkmj.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Hormones",
    urls: [
      /hormones\.gr/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Human Rights Watch",
    urls: [
      /www\.hrw\.org/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"[^>]*class="(?:media-block__doc-file|wr-hero__report-dl)/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "IEEE",
    urls: [
      /ieeexplore\.ieee\.org/i,
    ],
    rules: [
      { steps: [{ match: /"pdfUrl"\s*:\s*"(\/stamp\/stamp.jsp[^"]+)"/i }] },
    ],
    restricted: [
      /"individual":\s*false,.*"institute":\s*false/i,
      /"institute":\s*false,.*"individual":\s*false/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "IET Digital Library",
    urls: [
      /digital-library\.theiet\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+pdf[^"]+)"\s+id\s*=\s*"downloadPdfUrl"/i }] },
    ],
    restricted: [
      /Buy article PDF/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "IWAP",
    urls: [
      /iwaponline\.com/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /You do not currently have access to this content/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Impact Journals",
    urls: [
      /aging-us\.com/i,
      /oncotarget\.com/i,
      /oncoscience\.us/i,
      /genesandcancer\.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]*\/article\/\d+\/pdf[^"]*)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "InTech",
    urls: [
      /intechopen\.com/i,
    ],
    rules: [
      { steps: [{ match: /content="([^"]+citation-pdf-url[^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Indian Orthopaedic Research Group",
    urls: [
      /jocr.co.in/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+show\-pdf[^"]+)"/i }, { match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Ingenta Connect",
    urls: [
      /ingentaconnect\.com/i,
    ],
    rules: [
      { steps: [{ match: /class\s*=\s*"[^"]*pdf[^"]*"[^<>]+data-popup\s*=\s*'([^']+)'/i }] },
    ],
    restricted: [
      /value="Buy now"/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Ingenta Edify",
    urls: [
      /ingentaopen\.com/i,
      /microbiologyresearch\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+deliver[^"]+pdf[^"]+)"/i }] },
      { steps: [{ match: /action\s*=\s*"([^"]+deliver[^"]+pdf[^"]+)"/i }] },
    ],
    restricted: [
      /alt="No Access"/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Inter-Research Science Center",
    urls: [
      /int-res\.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Ivyspring International Publisher",
    urls: [
      /biolsci.org/i,
      /ijbs\.com/i,
      /medsci\.org/i,
      /jcancer\.org/i,
      /thno\.org/i,
      /jgenomics\.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*(?:'|")([^"']+\.pdf)(?:'|")/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "JIACI",
    urls: [
      /jiaci\.org/i,
    ],
    rules: [
      { steps: [{ match: /href=["'](\S+revistas\S+\.pdf)["']/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "JMIR Publications",
    urls: [
      /jmir\.org/i,
      /medicine20\.com/i,
      /researchprotocols\.org/i,
      /i-jmr\.org/i,
    ],
    rules: [
      { steps: [{ match: /pdf_url"\s+content="([^"]+)"/i }] },
    ],
    restricted: [
      /You can purchase a PDF copy of this paper/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "JStage",
    urls: [
      /jst\.go\.jp/i,
    ],
    rules: [
      { steps: [{ match: /(\/article\/\S*?\/_pdf)"/i }] },
    ],
    restricted: [
      /id="sbloginForm"/i,
      /Sign in with Subscription number/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "JStatSoft",
    urls: [
      /jstatsoft\.org/i,
    ],
    rules: [
      { steps: [{ match: /<a class="galley-link btn btn-primary file" role="button" href="(.*)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "John Benjamins",
    urls: [
      /jbe-platform\.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+itemId[^"]+mimeType=pdf[^"]+)"/i }] },
    ],
    restricted: [
      /Buy this article/i,
      /Add to Basket/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Journal of Electronic Publishing",
    urls: [
      /journals\.publishing\.umich\.edu/i,
      /quod\.lib\.umich\.edu/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\/galley\/\d+\/download\/?)">Download PDF/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Journal of Object Technology",
    urls: [
      /jot\.fm/i,
    ],
    rules: [
      { steps: [{ match: /<a class="pdf" href="(.*)">PDF/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "MREPress",
    urls: [
      /ejgo.net/i,
      /jocpd.com/i,
      /jomh.org/i,
      /jofph.com/i,
      /intandro.com/i,
      /signavitae.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Medical Journal of Australia",
    urls: [
      /mja\.com\.au/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+issues[^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /full contents of this page are only available to subscribers/i,
      /accessible to AMA.{0,20}members/i,
      /Login to MJA or subscribe now/i,
    ],
    loginRequired: [
      /Please login with your free MJA account to view this article in full/i,
    ],
    blockingBody: [],
  },
  {
    name: "MedicalJournals.se",
    urls: [
      /medicaljournals\.se/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]*download\.php[^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "MinervaMedica",
    urls: [
      /minervamedica\.it/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+)"[^>]*>\s*PDF/i }, { match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /Purchase access/i,
      /acquista/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "OAEPublish",
    urls: [
      /oaepublish\.com/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf[^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "OECD iLibrary",
    urls: [
      /oecd-ilibrary\.org/i,
      /oecd\.org/i,
    ],
    rules: [
      { steps: [{ match: /id\s*=\s*"[^"]+download-button[^"]+"\s+href\s*=\s*"([^"]+.pdf)"/i }] },
    ],
    restricted: [
      /OECD iLibrary did not recognize you/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "OMICS Publishing Group",
    urls: [
      /omicsonline\.com/i,
      /omicsonline\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+pdfdownload.php[^"]+pdf[^"]+")/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Oncology Nursing Society",
    urls: [
      /cjon\.ons\.org/i,
      /onf\.ons\.org/i,
      /connect\.ons\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+journal-article-pdfs\/[^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "OpenLibHums",
    urls: [
      /www.comicsgrid.com/i,
      /www.19.bbk.ac.uk/i,
      /olh.openlibhums.org/i,
      /poetry.openlibhums.org/i,
      /www.pynchon.net/i,
      /www.mamsie.bbk.ac.uk\//i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+download\/)">Download PDF/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Ovid Insights",
    urls: [
      /insights\.ovid\.com/i,
      /ovidsp\.dc2\.ovid\.com/i,
    ],
    rules: [
      { steps: [{ match: /viewonjournalsite.+href=([^>]+)>/i }, { match: /href="([^"]+pdfs\.journals\.lww\.com[^"]+)"/i }] },
      { steps: [{ match: /ovidFullTextUrlForButtons\s*=\s*"(\S+)"/i }, { match: /src="(\S+\.pdf)"/i }] },
      { steps: [{ match: /ovidFullTextUrlForButtons\s*=\s*"(\S+)"/i }, { match: /id="pdf"\s+href="(\S+Full\+Text\S+)"/i }, { match: /src="(\S+\.pdf)"/i }] },
    ],
    restricted: [
      /The following article requires a subscription/i,
      /journalURL = ""/i,
      /Access Through Institution/i,
      /Access Through your Institution/i,
      /log in/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Pacific Symposium on Biocomputing",
    urls: [
      /psb\.stanford\.edu/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Philosopher's Imprint",
    urls: [
      /quod\.lib\.umich\.edu/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"(\/cgi\/p\/pod\/dod-idx\/[^"]+\.pdf[^"]*)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "PierOnline",
    urls: [
      /pieronline\.jp/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+=pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "ProBiologists",
    urls: [
      /probiologists\.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Project Euclid",
    urls: [
      /projecteuclid\.org/i,
    ],
    rules: [
      { steps: [{ match: /href="(\/journalArticle\/Download[^"]+)"/i }] },
    ],
    restricted: [
      /Full-text: Access denied/i,
      /ACCESS THE FULL ARTICLE/i,
      /Full access may be available with your subscription/i,
      /PURCHASE THIS CONTENT/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Project Muse",
    urls: [
      /muse\.jhu\.edu/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\/pdf)"\s*>\s*Download/i }] },
    ],
    restricted: [
      /Access your Project MUSE content using one of the login options/i,
      /You must be logged in through an institution that/i,
      /You are not currently authenticated/i,
    ],
    loginRequired: [
      /Purchase\/rental options available/i,
    ],
    blockingBody: [],
  },
  {
    name: "Public Health Research and Practice",
    urls: [
      /phrp\.com\.au/i,
    ],
    rules: [
      { steps: [{ match: /href="(\S+.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Redalyc",
    urls: [
      /redalyc\.org/i,
    ],
    rules: [
      { steps: [{ match: /window.open\('(https?:\/\/www.redalyc.org[^']+.pdf)'/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "ResearchGate",
    urls: [
      /researchgate\.net/i,
    ],
    rules: [
      { steps: [{ match: /(https:\/\/www\.researchgate\.net\/[^"]+\.pdf\?_tp=[^"]+)/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [
      /Your browser will redirect to your requested content shortly/i,
      /Verify you are human by completing the action below/i,
    ],
  },
  {
    name: "SciDoc",
    urls: [
      /scidoc\.org/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Semantic Scholar",
    urls: [
      /www\.semanticscholar\.org/i,
    ],
    rules: [
      { steps: [{ match: /paper-link[^<>]+link\s*=\s*"(http[^"]+pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [
      /<head><title>400 Bad Request<\/title><\/head>/i,
    ],
  },
  {
    name: "SharedSciencePublisher",
    urls: [
      /microbialcell\.com/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)" target="_blank"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Social Science Research Network",
    urls: [
      /ssrn.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"(Delivery\.cfm\/[^"]+pdf\?abstractid=[^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [
      /Sign up to enjoy more from SSRN/i,
    ],
    blockingBody: [],
  },
  {
    name: "SumoBrain",
    urls: [
      /www\.sumobrain\.com/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }, { match: /src\s*=\s*"([^"]+\.pdf[^"]*)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "The Ukranian BioChemical Journal",
    urls: [
      /ukrbiochemjournal\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "TheJEO",
    urls: [
      /thejeo.com/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+pdf)"/i }, { match: /href\s*=\s*"(\/download\/[^"]+pdf[^"]+)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Turkish Neuropsychiatric Society",
    urls: [
      /noropsikiyatriarsivi.com/i,
    ],
    rules: [
      { steps: [{ match: /href="([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "Veterinary World",
    urls: [
      /veterinaryworld\.org/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "West Indian Medical Journal",
    urls: [
      /mona.uwi.edu/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [
      /To access the journal articles/i,
    ],
    loginRequired: [],
    blockingBody: [],
  },
  {
    name: "ZoologicalStudies",
    urls: [
      /zoolstud\.sinica\.edu\.tw/i,
    ],
    rules: [
      { steps: [{ match: /href\s*=\s*"([^"]+\.pdf)"/i }] },
    ],
    restricted: [],
    loginRequired: [],
    blockingBody: [],
  },
];

/** 机器人检查的**地址**特征。全局扫最终地址——理由见上面头注释。 */
const BLOCKING_URL_SIGS = [
  /!crawlprevention\/governor!/i,
  /\/craft\/capi\/cfts\/init\//i,
  /validate.perfdrive.com/i,
  /tosv2.html/i,
  /\/craft\/capi\/cfts\/init/i,
];

export { PUBLISHER_RULES, BLOCKING_URL_SIGS };
