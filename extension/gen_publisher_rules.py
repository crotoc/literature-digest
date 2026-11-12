"""从 Paperpile 抽出来的 JSON 生成 publisher_rules.js。

上游数据：VPS 上的 `/root/pp-rules.json`（由 `/root/pp_extract.py` 从那份 9 MB 的
`bg.js` 里抽的，含全部 436 家 + 246 套步骤链）。要加一家就改下面的 WANT，
重跑这个脚本，**不要手改生成出来的 .js**。

    scp root@38.102.124.229:/root/pp-rules.json /tmp/pp-rules.json
    python3 gen_publisher_rules.py /tmp/pp-rules.json
"""
import json
import re
import sys

# 收哪几家：按**这个库真实会撞上的生物医学大户**挑的，不是整表 436 家。
# 理由见生成文件的头注释（词表不能合成全局表 / 每加一家都要在真站点上验一次）。
WANT = [
    "Nature Publishing Group", "Springer Link", "BioMed Central", "Wiley",
    "Oxford Academic", "Public Library of Science", "Frontiers In", "Cell Press",
    "RSC Publishing", "Sage Publications", "eLife", "Silverchair", "Lancet",
    "Highwire", "American Society for Clinical Investigation", "Atypon",
    "Atypon BibTeX", "Atypon PDFDIRECT", "Elsevier", "MDPI", "Annual Reviews",
    # ★ 2026-11-03（②.b）加的。上游把 `Elsevier` 和 `Science Direct` 分成**两个
    #   条目**，而这个库里 10.1016 全落在后者（`urls` 要求路径含 `/science`）。
    #   ② 要搬的 blocking 词表两边都有，少一边等于 sciencedirect.com 上一条都认不出。
    "Science Direct",
]

# ★ 第二张清单：**纯 `match` 的那些家**（步骤链里只有"从正文里用正则抽地址"，
# 没有任何我们跑不了的 `fn`）。和上面 WANT 的性质不一样，这个区别很重要：
#
#   · WANT 是**逐家在真站点上验过**的（Science / Wiley / OUP / Nature …，
#     见计划 §22.5 那张表）。
#   · 下面这些是**按规则形状批量收的，没有一家做过实测**。收它们的理由是
#     "下限是不变差"：通用兜底（扫 `citation_pdf_url` 之类的 meta）在这些
#     站点上本来就抓不到候选——它们的 PDF 地址只出现在正文的 href/JS 里，
#     所以才会被 Paperpile 写成 `match` 规则。规则算错了那一跳就失败，然后
#     照旧落回通用兜底；算对了就白赚一篇。
#
# 所以**调试某个站点时先看它在哪张清单里**：在下面这张里就别假设规则是对的。
WANT_PURE_MATCH = [
    'AEPress',
    'Academia.edu',
    'Actavia',
    'Advances in Clinical and Experimental Medicine',
    'Baishideng Publishing Group',
    'CEDRAM',
    'CERN Document Server',
    'CERN Repository',
    'CORE',
    'Cambridge University Press',
    'China National Knowledge Infrastructure',
    'Cogprints',
    'Demographic Research',
    'Digital Humanities Quarterly',
    'EDP Sciences',
    'EUDL',
    'Electronic Physician',
    'ElsevierHub',
    'Eprints',
    'European Digital Mathematics Library',
    'European Review',
    'FTB',
    'Federal Register',
    'Free Patents Online',
    'German Medical Science',
    'Giovanni Fioriti Editore',
    'Google Books',
    'HeinOnline',
    'Hindawi',
    'Histology and Histopathology',
    'Hong Kong Medical Journal',
    'Hormones',
    'Human Rights Watch',
    'IEEE',
    'IET Digital Library',
    'IWAP',
    'Impact Journals',
    'InTech',
    'Indian Orthopaedic Research Group',
    'Ingenta Connect',
    'Ingenta Edify',
    'Inter-Research Science Center',
    'Ivyspring International Publisher',
    'JIACI',
    'JMIR Publications',
    'JStage',
    'JStatSoft',
    'John Benjamins',
    'Journal of Electronic Publishing',
    'Journal of Object Technology',
    'MREPress',
    'Medical Journal of Australia',
    'MedicalJournals.se',
    'MinervaMedica',
    'Nature Publishing Group',
    'OAEPublish',
    'OECD iLibrary',
    'OMICS Publishing Group',
    'Oncology Nursing Society',
    'OpenLibHums',
    'Ovid Insights',
    'Pacific Symposium on Biocomputing',
    "Philosopher's Imprint",
    'PierOnline',
    'ProBiologists',
    'Project Euclid',
    'Project Muse',
    'Public Health Research and Practice',
    'Redalyc',
    'ResearchGate',
    'SciDoc',
    'Semantic Scholar',
    'SharedSciencePublisher',
    'Social Science Research Network',
    'Springer Link',
    'SumoBrain',
    'The Ukranian BioChemical Journal',
    'TheJEO',
    'Turkish Neuropsychiatric Society',
    'Veterinary World',
    'West Indian Medical Journal',
    'ZoologicalStudies',
]
WANT = WANT + [name for name in WANT_PURE_MATCH if name not in WANT]

# Atypon 的"把任何一种 doi/<形式>/<doi> 规范成能下载的 pdf 形式"。
# `(\?.*)?$` 把原有 query 吃掉再换成 `?download=true`，所以已经是目标形式的地址
# 改写后和原地址相同 → `applyRewrite` 回 null → 这条规则不适用，不会自己打转。
ATYPON_TO_PDF = r"(.+)doi/(?:abs/|full/|pdf/|epdf/|epub/|reader/|pdfdirect/)?(10\.[^?]+)(\?.*)?$"
ATYPON_TO_PDF_REPL = "$1doi/pdf/$2?download=true"

# ★ 手译 Paperpile 的 `fn:"Atypon"`（它一家盖了 science.org / pubs.acs.org /
# tandfonline / pnas / nejm / ahajournals / journals.asm.org / embopress……）。
# 原函数（bg.js 模块 52745）的逻辑：
#     1. 先试 JqMeta（citation_pdf_url）；
#     2. 当前地址里有 DOI → 按 DOI 把 URL 改写成 `<前缀>doi/pdf/<doi>`；
#     3. 否则从 DOM 里找 `a[data-doctype="contentPdf"].article-pdfLink`。
# 第 3 步要 DOM，service worker 里没有——改用等价的正则 `match`。
# 页面上任意一条 `…/doi/<形式>/<doi>` 链接。Science 的新闻页（DOI 落在
# `/content/article/<slug>` 上）**没有 citation_pdf_url**，PDF 入口只是一个
# `<a href="/doi/epdf/<doi>">`——实测 job 209：`{meta}` 回 null，三条规则全在
# 第一步就死了。Paperpile 的 `fn:"Atypon"` 在这张页上同样会失败。
ATYPON_DOI_HREF = (
    r"href=[\"']([^\"']*/doi/(?:abs|full|pdf|epdf|epub|reader|pdfdirect)/10\.[^\"']*)[\"']"
)

HAND_TRANSLATED = {
    "Atypon": [
        # ① ★ 把 meta 给的地址**规范化**成能下载的 pdf 形式。放第一条是因为
        #    Atypon 的 `citation_pdf_url` 往往指向 `/doi/epdf/<doi>`——那是个
        #    HTML 阅读器页，不是文件；而且它的 meta 又指回 `/doi/pdfdirect/`，
        #    pdfdirect 再指回 epdf，来回弹（计划 §20）。真正给字节的是
        #    `/doi/pdf/<doi>?download=true`（实测 job 207）。
        #    meta 本来就是 pdf 形式的站点，规范化之后只是多个无害的 query。
        {"steps": [{"fn": "JqMeta"}, {"rewrite": [ATYPON_TO_PDF, ATYPON_TO_PDF_REPL]}]},
        # ② meta 原样（规范化那条万一把某家搞坏了，这条兜着）。
        {"steps": [{"fn": "JqMeta"}]},
        # ③ 文章页本身就是 `/doi/<doi>` 的站点（pubs.acs.org / pnas.org / nejm.org…）：
        #    不用读 meta，直接按 DOI 算。= Paperpile `fn:"Atypon"` 的第 2 步。
        {"steps": [{"rewrite": [ATYPON_TO_PDF, ATYPON_TO_PDF_REPL]}]},
        # ④ ★ 页面上任何一条 doi 链接 → 规范化。Science 新闻页走的是这一条。
        {"steps": [{"match": ATYPON_DOI_HREF},
                   {"rewrite": [ATYPON_TO_PDF, ATYPON_TO_PDF_REPL]}]},
        # ⑤ 最后兜底：Paperpile `fn:"Atypon"` 第 3 步那个 DOM 选择器
        #    （`a[data-doctype="contentPdf"].article-pdfLink`）的正则版。
        {"steps": [{"match": r"data-doctype=\"contentPdf\"[^>]+href=\"([^\"]+)\""}]},
    ],
    # ★★ Elsevier 跳板页（⑤.b，2026-11-03 实测重写）。
    #
    # 上游那条是 `{"match": "pdfurl\\s*=\\s*\"([^\"]+)\""}`——**今天的跳板页里没有
    # `pdfurl=`**，所以它一条都命中不了。这个库里 106 条 `pdf_not_found` 有
    # **97 条**停在这一页上（标题全是 `Redirecting`）。
    #
    # 实测那一页真正藏地址的地方（计划 6.3 说的就是它）：
    #     <input type="hidden" name="redirectURL"
    #            value="https%3A%2F%2Fwww.sciencedirect.com%2Fscience%2Farticle%2Fpii%2F…">
    # 值是 **URL 编码**的 → `applyMatch` 会自己解一次码；
    # 它指向**裸的** sciencedirect（EZproxy 漏改了它）→ 引擎用 `reproxifiedUrl`
    # 重新套回代理，否则这一跳就跳出代理域、没权限。
    #
    # 落到 SD 文章页之后接 `fn:"Elsevier"`：那一页**既没有 citation_pdf_url
    # 也没有 pdf 链接**（194 KB 实测），地址要从内嵌 JSON 里拼。
    # ★ 必须把这一步写进**同一条链**里——引擎一条规则跑一条链，不会中途重新
    #   按出版商派发。
    "ElsevierHub": [
        {"steps": [
            {"match": r"name=\"redirectURL\"[^>]*value=\"([^\"]+)\""},
            {"fn": "Elsevier"},
        ]},
        # 兜底：有些跳板页把地址放在 value 在前、name 在后的属性顺序里。
        {"steps": [
            {"match": r"value=\"(https?%3A%2F%2F[^\"]+)\"[^>]*name=\"redirectURL\""},
            {"fn": "Elsevier"},
        ]},
    ],
    # ★★ MDPI（2026-11-06 ⑦ 20 篇小样本发现）。上游给 MDPI 的是 `{fn:"MDPI"}`——
    # 没有 JS 实现，被 emit_step 丢掉，于是 MDPI 的 rules 一直是空的 → 推不出任何
    # PDF 候选 → pdf_not_found（库里 21 篇）。而 MDPI 是 OA，PDF 是**确定性地址**：
    # 文章页 `…/<articleId>` 末尾加 `/pdf` 就是文件（实测 w953 回 %PDF-1.7, 5.5 MB）。
    # 和 Frontiers「文章页加 /pdf」同款。`/htm`、`/pdf` 结尾都先收敛回 `/<id>` 再加，
    # 幂等（已经是 /pdf 的改写后相同 → applyRewrite 回 null → 不自己打转）。
    "MDPI": [
        {"steps": [{"rewrite": [r"(.+/\d+)(/htm|/pdf)?$", "$1/pdf"]}]},
    ],
}

# ⛔ ~~FN_NOT_RUNNABLE = {"Elsevier", "MDPI"}~~ —— 2026-11-03（⑤.b）**整个删掉**。
#
# 两条理由：
#   ① **它认错了人。** 注释里写的是「Elsevier 要打它的 API」，但上游 `Elsevier`
#      条目的规则其实是 `{fn:"JqMeta"}`（跑得了，就是 meta）；真正需要站点专属
#      fn 的是**另一个条目** `Science Direct`（`{fn:"Elsevier"}`）。
#   ② **它是多余的。** `emit_step` 对没实现的 fn 回 None，调用方据此把整条规则
#      丢掉——"这个 fn 跑不了"这个问题已经有唯一的住处了。两处各写一遍，就会
#      出现「改了一处漏另一处」。MDPI 的 `{fn:"MDPI"}` 照旧被 emit_step 丢掉。
HEADER = '''/**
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

'''


def js_re(src, flags="i"):
    """把正则的 source 包成 JS 正则字面量。

    **只转义裸斜杠**：上游的 source 里已经有 `\\/` 这种转义过的斜杠，无脑
    `replace("/", "\\/")` 会把它变成 `\\\\/`，node 当场报
    `SyntaxError: Invalid regular expression flags`（因为字面量提前结束了）。
    """
    return "/" + re.sub(r"(?<!\\)/", r"\\/", src) + "/" + flags


def js_str(s):
    return json.dumps(s, ensure_ascii=False)


# 我们在 extract.js 的 PUBLISHER_FNS 里**真的实现了**的站点专属 fn。
# ★ 这份名单必须和那边一致——test_extract.mjs 里有一条测试拿 `hasPublisherFn`
#   去核对生成文件，名单对不上会失败（别各写一份名单还互相漂移）。
IMPLEMENTED_FNS = {"Elsevier"}


def emit_step(step):
    """一步。

    `fn:"JqMeta"` 记成 `{meta:true}`——我们用 metaPdfUrl 实现它。
    其余 `fn` 只有在 `IMPLEMENTED_FNS` 里才记成 `{fn:"<名字>"}`；
    不在里面就回 None，调用方会把**整条规则**丢掉。
    """
    if "rewrite" in step:
        pattern, replacement = step["rewrite"]
        return "{ rewrite: [%s, %s] }" % (js_re(pattern), js_str(replacement))
    if "match" in step:
        return "{ match: %s }" % js_re(step["match"])
    if step.get("fn") == "JqMeta":
        return "{ meta: true }"
    if step.get("fn") in IMPLEMENTED_FNS:
        return "{ fn: %s }" % js_str(step["fn"])
    return None  # 跑不了的 fn


def main(path):
    data = json.load(open(path))
    pub, steps = data["publishers"], data["pdf_rules"]
    lines = [HEADER, "const PUBLISHER_RULES = [\n"]
    stats = []
    for name in WANT:
        cfg = pub.get(name)
        if not cfg:
            print("!! 上游表里没有", name, file=sys.stderr)
            continue
        raw_rules = HAND_TRANSLATED.get(name) or (steps.get(name, {}).get("rules") or [])
        emitted = []
        for rule in raw_rules:
            parts = [emit_step(s) for s in (rule.get("steps") or [])]
            if not parts or any(p is None for p in parts):
                continue  # 这条 rule 里有我们跑不了的 fn，整条丢掉
            emitted.append(parts)

        lines.append("  {\n    name: %s,\n" % js_str(name))
        lines.append("    urls: [\n")
        for u in cfg.get("urls", []):
            lines.append("      %s,\n" % js_re(u))
        lines.append("    ],\n")
        lines.append("    rules: [\n")
        for parts in emitted:
            lines.append("      { steps: [%s] },\n" % ", ".join(parts))
        lines.append("    ],\n")
        for key, field in (("restricted", "pdf_restricted_sigs"),
                           ("loginRequired", "login_required_sigs"),
                           # ★ `blockingBody` = "这一页是机器人检查的中间页，不是文章页"。
                           #   和上面两个**同一条扫法纪律**：只拿命中那一家的去扫正文
                           #   （里头有 `Access denied` 这种通用词，全局扫会判死正常页）。
                           ("blockingBody", "blocking_body_sigs")):
            vals = cfg.get(field) or []
            if not vals:
                lines.append("    %s: [],\n" % key)
                continue
            lines.append("    %s: [\n" % key)
            for v in vals:
                lines.append("      %s,\n" % js_re(v))
            lines.append("    ],\n")
        lines.append("  },\n")
        stats.append((name, len(cfg.get("urls", [])), len(emitted), len(raw_rules)))
    lines.append("];\n\n")

    # ★★ `blocking_url_sigs` 收成**一张全局表**，和上面那几张 per-publisher 词表
    #    不一样。两条理由（都写进 HEADER 了）：
    #      ① 挑战地址恰恰**匹配不上**那一家的 `urls`——Science Direct 的 `urls` 要求
    #         路径里有 `/science`，而挑战页是 `/craft/capi/cfts/init`。按命中出版商
    #         去扫，等于永远扫不到我们正要抓的那一页。
    #      ② 这些都是**基础设施路径**，不可能出现在一个正常文章地址里。
    #    所以也不限 WANT：全局表取上游**全部** 9 家，去重。
    url_sigs, owners = [], []
    for name, cfg in sorted(pub.items()):
        for v in cfg.get("blocking_url_sigs") or []:
            if v not in url_sigs:
                url_sigs.append(v)
            owners.append(name)
    lines.append("/** 机器人检查的**地址**特征。全局扫最终地址——理由见上面头注释。 */\n")
    lines.append("const BLOCKING_URL_SIGS = [\n")
    for v in url_sigs:
        lines.append("  %s,\n" % js_re(v))
    lines.append("];\n\n")
    lines.append("export { PUBLISHER_RULES, BLOCKING_URL_SIGS };\n")
    open("publisher_rules.js", "w").write("".join(lines))
    for name, nurls, ok, total in stats:
        flag = "" if ok == total else "  (%d/%d 条规则能跑)" % (ok, total)
        print("  %-46s urls %4d  规则 %d%s" % (name, nurls, ok, flag))
    print("写出 publisher_rules.js")


main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/pp-rules.json")
