"""features/fulltext 服务层：编排 resolvers、fetchers、fileprobe、storage。

一次"在线查找 PDF"就是：从文章页推导 PDF 候选
（`adapters/resolvers/generic_html`）→ 逐个候选试直链下载
（`adapters/fetchers/direct`，内部已经做了 fileprobe 校验）→ 存进
`caps/blobstore` → 挂成 `domain/attachments` 的一个附件。

**同步还是排队，按入口分，而这不是口味**：

- **单篇**（卡片上那个「在线查找 PDF」、附件面板里手填 URL）**同步跑完**：
  一篇就是一次取件，而用户正盯着那一张卡片等它变。排队化的话点下去什么
  都不动、要等轮询，为了省几秒的写锁换一个更差的交互。
- **批量**（`enqueue_bulk_fulltext` + `run_bulk_fulltext_job`）**只排队**，
  2026-10-30 起由 `app/worker/` 跑。选 N 篇同步跑就是阻塞 N × 几秒，而那段
  时间整段攥着 SQLite 的写锁（§12.2），还会撞反向代理的超时。

批量入口**不再有篇数上限，改成自动切批**（2026-11-02，用户定）：
`enqueue_bulk_fulltext` 把选中的 N 篇按 `FULLTEXT_BATCH_SIZE` 切开，一条 job
装一批，返回**一串** job。理由还是 worker 的租约——handler 的 `timeout_seconds`
必须 < `LEASE_SECONDS`，一篇最坏按一分钟算，3600 秒只装得下 60 篇上下——但保证
这件事的方式从"拦住调用方"换成了"切给自己"。（`metadata_lookup` 那条一篇约一秒，
3600 秒装得下几千篇，所以它排队化之后上限连同理由一起删了，也不需要切。）

**状态怎么记**：`domain/jobs` 的状态词汇是固定的五个
（queued/running/succeeded/failed/cancelled），它刻意不认识任何具体
kind。所以 fulltext 这条流水线的细粒度阶段（resolving/fetching/
validating/...）记在 `reason` 里和 trace 的 step 里，**不是**当成
status 传给 `transition`——`contract.py` 里那句"12 态状态机（via
domain/jobs.status + reason）"说的就是这个。之前这里把阶段名直接当
status 传，`transition` 第一行就会 `ValueError: 未知状态 'resolving'`，
这条路从来没跑通过。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy.orm import Session

from adapters.fetchers.direct import Done as _FetchDone
from adapters.fetchers.direct import fetch_pdf as _direct_fetch_pdf
from adapters.fetchers.extension import Command
from adapters.resolvers.generic_html import resolve as _resolve_candidates
from caps.redact import PLACEHOLDER
from domain.accounts.contract import has_browser_extension
from domain.attachments import create_attachment, list_attachments_for_work
from domain.connections import (
    ConnectionDTO,
    ConnectionNotFound,
    create_connection,
    delete_connection,
    get_connection,
    list_connections,
    record_check_result,
    set_default_connection,
    update_connection,
)
from domain.jobs import (
    REASON_WAITED_TOO_LONG,
    REASON_WORKER_LOST,
    TERMINAL_STATUSES,
    JobDTO,
    JobNotFound,
    create_job,
    get_job,
    list_jobs,
    transition,
    update_counts,
)
from domain.traces import add_step, create_trace, finalize_trace, find_trace_for_job
from domain.works import get_work, list_identifiers
from infra.db import bind_library
from infra.errors import AppError
from infra.worker_wake import wake_worker

JOB_KIND_FULLTEXT = "fulltext"
JOB_KIND_BULK_FULLTEXT = "fulltext_batch"

#: 一条批量取全文的 job 里最多装几篇。★ **这是「一次最多几篇」唯一的住处。**
#:
#: 2026-11-02 从 `app/api/v1/exe.py` 的 `MAX_FULLTEXT` 搬到这里，而且**语义换了**：
#: 从「选超了就拒绝」变成「选超了就切成几条 job」。用户：「提交多少无所谓，但是还是
#: 分批跑，这样中间有间隔，不容易出问题」。
#:
#: 换之前那个数住在 **API 层**，于是网页批量那道门根本没有闸——同一个问题两个住处，
#: 其中一个是空的。把它搬到这一层之后两个调用方自动同一个行为，这正是「一个问题只有
#: 一个住处」。
#:
#: 这个数的大小仍然由**租约**定（理由没变，只是现在由谁来保证变了）：handler 的
#: `timeout_seconds`（3600，见 `app/worker/registry`）必须 < `loop.LEASE_SECONDS`
#: （3900），而一篇最坏按一分钟算 → 一条 job 最多装 60 篇上下。20 是留了余量的数
#: （出版商慢、代理慢、重定向多跳）。**这个数和那个 `timeout_seconds` 是一对**，有
#: 测试钉着这个乘积（`test_a_full_batch_fits_inside_the_handler_timeout`）。
#:
#: ★ **切批之后，「选太多」这件事结构上不可能了**，不是靠谁记得去校验：482 篇进来
#:   就是 25 条 job，每条自己装得进自己的租约。worker 只有一个、`claim_next_job`
#:   先进先出，所以这 25 条是**一条跑完才跑下一条**——用户要的那个「中间有间隔」就是
#:   这个，不需要再加一个 sleep（在 handler 里睡觉是拿租约换间隔）。
FULLTEXT_BATCH_SIZE = 20

# 单篇和批量父 job 共用这张表。按架构约定"显式转移表由各 feature 自己声明、
# 作为数据传给 jobs.transition(..., allowed=...)"，所以这里是本模块自己的
# 那一份；`contract.py` 只**再导出**它，不再抄一遍——以前抄了一遍，这轮加
# `running→running` 时两份就立刻对不上了（contract 那份会拒掉交接给扩展的
# 那次转移）。
#
# `running → running` 不是手滑：无身份直取撞墙之后这条 job 不结束，而是
# **停在原地换一个 reason**（`fetching` / `captcha_required` / `awaiting_resume`…），等
# 浏览器扩展用用户自己的登录态接着取。`domain/jobs` 的状态词汇只有五个，
# "在等别人动手"属于 running 的一种，不是新状态。
# `cancelled` 是用户主动放弃时用的（等不到人、也不想再等了）。
FULLTEXT_TRANSITIONS = {
    "queued": {"running"},
    "running": {"running", "blocked", "succeeded", "failed", "cancelled"},
    # `blocked` = 停下来等人点那个按钮（2026-10-30）。出去的三条边：
    #   → running    人解完了，扩展接着取（`REASON_RESUME_REQUESTED`）
    #   → failed     等够了（`expire_overdue_jobs`），或者代理模板在这中间被清空
    #   → cancelled  用户自己撤
    # **刻意没有 `blocked → succeeded`**：等人期间不可能直接成功，真成功一定先
    # 回 `running` 走取字节那一步。也**刻意没有 `blocked → blocked`**：只有一个
    # 人工结论（见 `HUMAN_ACTION_REASONS`），没有"换一个等人的理由"这种事。
    "blocked": {"running", "failed", "cancelled"},
}

# job.reason 的词汇。**直接取自设计文档**
# （refs/fulltext-job-browser-context.md 的 FulltextJob 状态 +
# refs/v2-module-architecture.md「页面梳理③」那张状态表），别另起一套名字：
# 页面、扩展、诊断三边都按这些值对话。
#
#   resolving        服务端自己推候选（无身份直取这一段）
#   fetching         已交给扩展：下发 open_hidden，等它 observe
#   captcha_required 扩展看到验证码 → **停在这里，等用户在卡片上点「去解决」**
#   auth_required    没验证码但也没 PDF → 启发式判定要机构权限 → 同样等用户点
#   resume_requested 用户点了那个按钮 → 下一轮把挡路的那一页顶到他面前
#   awaiting_resume  页面已经在用户面前了，扩展每轮重新观察一次，等他弄完
#   recheck          挡路的东西没了 → 关掉那个标签页，重新隐形打开文章页再看
#   pdf_found        扩展在页面上找到了 PDF → 下发 fetch
#   no_candidate     候选用尽，确实没有
#
# **为什么 captcha_required 不直接弹**（2026-10-13 按用户要求改）：浏览器窗口
# 是用户的，自己跳出来一个标签页会打断他手上的事；而且验证码本来就只有他能解，
# 他没打算现在解的时候弹出来只是添乱。所以改成：卡片上出现一个「去解决」按钮，
# **他点了才弹**。Paperpile 的 `Not signed in to proxy` 也是这个形态——就地给个
# 可点的提示，不抢窗口。
REASON_RESOLVING = "resolving"
REASON_FETCHING = "fetching"
REASON_CAPTCHA_REQUIRED = "captcha_required"
REASON_AUTH_REQUIRED = "auth_required"
REASON_RESUME_REQUESTED = "resume_requested"
REASON_AWAITING_RESUME = "awaiting_resume"
REASON_RECHECK = "recheck"
REASON_PDF_FOUND = "pdf_found"
REASON_NO_CANDIDATE = "no_candidate"
REASON_FETCH_EXHAUSTED = "fetch_exhausted"
REASON_PROXY_RETRY = "proxy_retry"
# 代理那一跳停在认证中间页上，让扩展在后台标签页里跑完它再看一次（见 `MAX_PROXY_SETTLES`）。
REASON_PROXY_SETTLE = "proxy_settle"
REASON_PDF_NOT_FOUND = "pdf_not_found"
# 出版商页面上明写着"你没有这篇的访问权限"（Paperpile 的 `pdf_restricted_sigs`，
# 我们那份按家配的词表在 extension/publisher_rules.js）。**和"要登录"必须分开**：
# 要登录是登一次就通，没权限是登了也没用（学校没订这刊/这篇要单独买），卡片上的
# 说法和用户该做的事都不一样。
REASON_ACCESS_RESTRICTED = "access_restricted"
REASON_RESUME_TIMED_OUT = "resume_timed_out"
# 碰上一道**在服务端这边根本过不了**的人机验证——不是"等人点一下就过"，是
# 这台服务器上的浏览器怎么都过不去。目前只有一家：Elsevier/ScienceDirect 的
# `cra`（`craft/capi/cfts`）。
#
# ★ 为什么直接判死、不再走「去解决」那条路（2026-11-08 实测定的）：cra 的清关
#   （`cra-ch-clearance` cookie）只在**用户本人那台非自动化浏览器**里才会发生。
#   实测把服务端那个扩展用的真 Chrome 开到代理 PDF 页、**完整渲染等 40 秒**，标题
#   一直是 "Security verification"、content-type 一直是 text/html、clearance cookie
#   一个都不落——**可见渲染的 tab 都过不了，后台 fetch 更不可能**（§96 只测了后台
#   fetch，这次把"当场在开着的页上抓"也排除了）。所以让用户点「去解决」是**让他解
#   一道我们这边永远收不到结果的关**：他在自己浏览器里点过了，我们这边照样是挑战页，
#   复查 6 次全失败，最后还冒一句"那一页一直没通过"冤枉他。与其如此，**第一次经代理
#   观察就认出 cra、当场诚实收尾**（和用户 2026-11-08 "第一遍找不到就停，不重试"一致）。
#   Paperpile 能过是因为它实现了 `crasolve`（在加密 URL 里算答案），本项目明确决定不做。
# 仍是一个合法的终态字符串，但**只为渲染历史 trace 保留**：2026-11-09 之前
# `ElsevierCra` 被当成"服务端过不了、人也救不了"而一观察到就直接判死，DB 里留着
# 这种 `final_reason=cra_unsolvable` 的记录，所以 label / TERMINAL_FAILURES 还得认它。
# **新任务不再产出它**——用户 2026-11-09 实测：同一篇的 ElsevierCra，自己在浏览器里
# 点一下就过、就看到全文。所以它现在和别家验证码一样走 `captcha_required`→「去解决」
# → resume 那条人工路（见 `classify_observation`）。那条"直接判死"的黑名单删了。
REASON_CRA_UNSOLVABLE = "cra_unsolvable"

# 卡片上给「重试」按钮的那几种失败。见 `FulltextWorkState.can_retry`：
# 这里只收"尝试失败"，不收"结论"（`access_restricted` / `pdf_not_found`）。
#
# ★ `waited_too_long` / `worker_lost` 也在里面（2026-11-08 补）：它们的那句人话
#   写着"想要就再点一次 / 可以再点一次重试"，可原来**不在这个集合里**，于是卡片上
#   只有那句话、没有按钮——文案承诺了一个不存在的控件。两个都是"尝试没走完"
#   （等人超时 5 分钟 / worker 中途没了），换个时机再来一次确实可能不一样，是
#   "尝试失败"不是"结论"，该给按钮。
RETRYABLE_FAILURE_REASONS = frozenset({
    REASON_FETCH_EXHAUSTED,
    REASON_RESUME_TIMED_OUT,
    REASON_WAITED_TOO_LONG,
    REASON_WORKER_LOST,
    "user_cancelled",
})

# 机构代理这条路的几个结局（2026-10-14 按用户要求把"登录"从取件流程里摘出来，
# 见 §19）。`auth_required` 那套"在流程里等人登录"已经废弃：
#   proxy_probe           设置页点了「测试」，正在用用户的浏览器连一次代理
#   proxy_login           设置页点了「去登录」，正在用用户的浏览器开一个真标签页
#   proxy_ok              测试/登录通过（profile 里的代理会话还活着）
#   proxy_not_signed_in   代理没登录——**终态失败**，卡片指向设置页，不等人
#   no_proxy_configured   这篇要机构权限，但设置里压根没配代理——同样是终态
REASON_PROXY_PROBE = "proxy_probe"
# 「去登录」和单篇文章卡片上「去解决」是**同一个两步模式**，不是巧合：
#   REASON_PROXY_LOGIN          刚点了按钮，这一轮才允许抢用户的窗口
#   REASON_PROXY_LOGIN_AWAITING 标签页已经顶过去了，往后只在后台悄悄复查
# 对应 `REASON_RESUME_REQUESTED → REASON_AWAITING_RESUME`。**必须是两步，
# 不能图省事只用一个 reason 从头跑到尾**：命令是 `job.reason` 的纯函数，如果
# 一直停在"刚点了按钮"这一档，扩展每轮醒来（15~30 秒一次）都会撞见同一个
# reason、于是每轮都重新 `openTab`——而 `openTab` 对**已经开着**的标签页做的事
# 是「聚焦过去」（见它自己的注释）。后果：用户正在那个标签页上打密码/填 MFA，
# 隔几秒就被抢一次窗口焦点，等于一边登录一边被打断，而且**根本没有人去问过
# "登完了没"**——`open_visible`/`prompt_sso` 那个 case 只开标签页，从不调
# `/observe`，第一版就是卡在这里：标签页反复抢焦点，5 分钟耐心钟到点，
# 判一个"等太久了"，不管用户到底登完没有。
#
# 复查谁来问、问哪条地址：进了 `AWAITING` 这一档，`next_command_for_job` 给的
# 是 `Command(op="wait", hint="awaiting_resume", url=探针地址)`——和 CRA 验证码
# 的后台复查**原样复用同一个 hint 字符串**，背景 JS 一行都不用改：它看到这个
# hint 就去后台静默重爬一次、报回 `/observe`，这边 `_finish_proxy_test` 接着判
# 通没通（见 `record_observation` 里那段 dispatch）。
#
# 和「测一下」（`REASON_PROXY_PROBE`）判的是同一张表、**唯一的差别**是要不要
# 开真标签页给人看——登录要真人走 SSO，必须 `open_visible`；测试只是悄悄问
# 一声"现在通不通"，不该打扰人。
#
# 以前「去登录」是设置页模板里一个裸 `<a href=... target=_blank>`：点开的标签页
# 不归任何 job 管，登完也没人关——用户原话："这个认证的sso...没有关闭"。改成
# 走 job 之后，标签页就并入「去解决」早就验证过的那条生命周期
# （`openTab`/`closeTab` 按 job_id 记，job 到终态自动关）。
REASON_PROXY_LOGIN = "proxy_login"
REASON_PROXY_LOGIN_AWAITING = "proxy_login_awaiting"
REASON_PROXY_OK = "proxy_ok"
REASON_PROXY_NOT_SIGNED_IN = "proxy_not_signed_in"
REASON_NO_PROXY_CONFIGURED = "no_proxy_configured"

# ── 机构代理（EZproxy）────────────────────────────────────────────────────
#
# 用户要的那条路：文章页上既没有验证码、也没找到 PDF（= 多半没权限）时，别急着
# 叫人去登录——**先通过机构代理再开一次**。
#
# 形态是照着真实 Paperpile 抄的（2026-10-13 用 DOM dumper 核对了
# `app.paperpile.com/settings/proxy-connection`，不是凭印象）：设置页里
# 「Proxy connection — Access restricted PDFs using your institution or
# library's proxy server.」下面是一条条机构，每条就是一个**带 `$@` 占位符的
# 地址模板**，外加 `Test proxy` / `Sign in` 两个按钮。Vanderbilt 那条是：
#
#   Vanderbilt University    http://proxy.library.vanderbilt.edu/login?url=$@
#
# 请求这个地址之后代理会把你送到 `academic-oup-com.proxy.library.vanderbilt.edu/...`
# ——用户说的那个形态是**落地之后的主机名**，存的东西是上面这条模板。模板更通用：
# 前缀式（login?url=）和主机改写式的代理都能用一条模板表达。
#
# 没登录过代理的时候，Paperpile 在卡片上显示的就是 `Not signed in to proxy`
# （我们这边对应 `需要机构登录` + 「去登录」按钮，点了打开代理登录页）。
# 一条代理 = `domain/connections` 上 `kind="download_proxy"` 的一行。这个 kind
# 早在 §27.1 就预留着、一直没人用，现在它有真实消费者了。
#   name         机构名（从 caps/proxylist 挑的，或者自己起的）
#   config       {"template": "http://proxy.library.xxx.edu/login?url=$@"}
#   enabled      这条能不能用
#   is_default   不特别指定时用哪条 = 取件时真正生效的那条
#   last_check_* 「测一下」的结论（2026-10-23 之前存在 settings 的 proxy_test_result）
#
# `enabled` 和 `is_default` 是**两件事**（§39.G1）：前者回答「这条能不能用」，
# 后者回答「用哪条」。把生效的那条停用掉，取件会退到别的启用着的那条。
PROXY_CONNECTION_KIND = "download_proxy"
PROXY_PLACEHOLDER = "$@"
_STEP_PROXY_TRIED = "proxy_tried"

# 「去登录 / 测代理」打开哪个页面——**抄自 Paperpile 扩展的源码**
# （`page-proxy.js` 的 `testProxy`/`loginProxy`，2026-10-13 从容器里那份已安装的
# 扩展里读出来的，不是猜的）：
#
#   const d = {url:"https://onlinelibrary.wiley.com/", regexp:/^https?:\/\/onlinelibrary.wiley.com/}
#   const p = {url:"https://www.sciencedirect.com/",  regexp:/^https?:\/\/www.sciencedirect.com/}
#   getLoginUrl = (template, target) => template.replace(/\$@/, target)
#
# 也就是：**把 Wiley Online Library 的首页套进代理模板**去开。OpenAthens 型的代理
# 换成 ScienceDirect。成功的判据是"最后落地的那个地址仍然是 Wiley"——注意它那条
# 正则里的点没转义，所以 EZproxy 改写之后的
# `onlinelibrary-wiley-com.proxy.library.vanderbilt.edu` 照样命中。没登录的话会停在
# 学校的登录页（另一个主机），于是判失败。
#
# 为什么是 Wiley：它是个一定存在、一定需要机构权限、而且重定向行为稳定的站点，
# 拿它当"这个代理通不通"的探针比拿用户正在取的那篇文章准——那篇可能本来就是 OA、
# 也可能本来就取不到，分不清是代理的问题还是文章的问题。
PROXY_PROBE_URL = "https://onlinelibrary.wiley.com/"
PROXY_PROBE_HOST_PATTERN = "onlinelibrary"  # 落地主机里还带着它 = 过了代理

# 会话死了被踢出代理域时、落地主机若带这些字样 = 学校的 IdP（会话真死），
# 而不是 EZproxy 放行回源的出版商源站（会话还活着）。见 `_next_step_when_no_pdf`
# 里那段「off_proxy 要分两种」（2026-11-06 ⑦ 第二次实跑：aging-us 放行回源毒死一批）。
_PROXY_IDP_HOST_TOKENS = ("okta", "shibboleth", "idp", "wayf", "sso", "adfs")

# 「测试代理」这条任务。**代理会话在用户浏览器的 profile 里，服务端没有**，所以
# 测试只能让扩展去跑——复用现成的那条命令循环（pending → next → open_hidden →
# observe），一行协议都不用改，扩展也不用重发。
#
# 它不属于任何一篇文献，而 `traces.work_id` / `library_id` 是非空列（没有外键），
# 所以用 0 当"不针对任何文献"的哨兵。页面只按真实 work_id 查状态，0 撞不上。
JOB_KIND_PROXY_TEST = "proxy_test"
_PROBE_WORK_ID = 0
_PROBE_LIBRARY_ID = 0


def _host_in_proxy_domain(host: str, template: str) -> bool:
    """这个主机名是不是已经在代理域里了（含子域，形如 `xxx-com.proxy.library.*`）。

    `proxy_url` 判"别套娃"用的就是这条；`_latest_observed_url` 落在代理域外面
    时该怎么办（见 `_next_step_when_blocked` 的 `REASON_RESUME_REQUESTED` 分支）
    也靠它判断——两处问的是同一件事，不能各写一遍各判各的。
    """
    if not host or not template:
        return False
    proxy_host = urlsplit(template if "//" in template else "https://" + template).hostname or ""
    return bool(proxy_host) and (host == proxy_host or host.endswith("." + proxy_host))


def proxy_url(url: str, template: str) -> str | None:
    """把一个地址套进机构代理模板。纯函数，好测。

    `template` 就是设置页里存的那条，必须含 `$@`。目标地址做百分号编码——
    出版商的文章地址自己常常带 query（`?doi=...`），不编码会和代理自己的参数
    串在一起。
    """
    if not url or not template or PROXY_PLACEHOLDER not in template:
        return None
    target_host = urlsplit(url).hostname or ""
    proxy_host = urlsplit(template if "//" in template else "https://" + template).hostname or ""
    if not target_host or not proxy_host:
        return None
    if _host_in_proxy_domain(target_host, template):
        return None  # 已经在代理里了（落地主机形如 academic-oup-com.<代理域>），别套娃
    # **不做百分号编码**：Paperpile 那边就是 `template.replace(/\$@/, target)`
    # 直接塞进去的（见上面抄下来的 `getLoginUrl`），EZproxy 认的也是这个形式。
    return template.replace(PROXY_PLACEHOLDER, url)


def _went_through_proxy(trace) -> bool:
    """这条 job 换到机构代理那条路上去了吗？

    ★ 这是「有没有试过代理」**唯一的住处**。同一个谓词原来在四处各写了一遍
      （决策树、额度用完的补救、算当前该爬哪个地址、以及下面那条会话判定），
      四份都写对了，但它正是那种"改一处漏三处"的形状。
    """
    return any(step.step_type == _STEP_PROXY_TRIED for step in trace.steps)


def _record_proxy_session_verdict(db: Session, account_id: int, *, ok: bool, landed: str) -> None:
    """把「代理会话此刻通不通」写进它**唯一的住处**。

    那个住处是 `domain/connections` 上生效那条 `download_proxy` 的
    `last_check_ok` / `last_checked_at` / `last_check_message`——设置页读的就是它
    （`proxy_test_status`），「测一下代理」写的也是它（`_finish_proxy_test`）。
    **不新开字段、不新开表**：取件撞墙和点按钮去测，回答的是同一个问题。

    ★★ **只有强证据有资格调这个函数。**（2026-11-03，实跑之后加的）
      上一轮 175 篇白跑，病根不是没地方记这个事实，而是**取件撞墙时谁都不往这里
      写**：会话死了只活在 175 条子 job 的 reason 里，没有任何人读它。

      强弱是这么分的——

        强 `ok=False`  套了代理之后**落地主机不在代理域**：代理把我们踢到学校
                       登录页了。这不看页面文字，只看落在哪儿。
        强 `ok=True`   套了代理之后**真取到了 PDF 字节**。
        弱（不写）     页面上有密码框 / 有登录字样。它有实测过的假阳性
                       （PubMed 页上常驻那个 NCBI「Log in」链接就能让它为真），
                       **一篇假阳性不能有权力把整批停掉**。

      还有一种看起来像证据其实不是的：**服务端直取成功**。那条路
      （`initiate_fulltext_download` 里的 `_direct_fetch_pdf`）压根没经过代理，
      取到了只说明这篇是 OA，和代理会话死活无关。所以这个函数不在那条路上调。

    测到一半把代理删了就没地方记，静默跳过——和 `_finish_proxy_test` 一样。
    """
    proxy = active_proxy(db, account_id)
    if proxy is None:
        return
    record_check_result(db, proxy.id, ok=ok, message=landed)


# 走到这几个 reason 就是**这条任务结束了**，连同写进 trace 的那句人话。
# 共同点：剩下该做的事都不在这条任务里（去设置页登录 / 这篇就是没有 PDF），
# 把它吊在"等人点"的状态上只会让卡片上挂一个点了也没用的按钮。
TERMINAL_FAILURES = {
    "pdf_not_found": "文章页和机构代理上都没有找到可下载的 PDF",
    "access_restricted": "出版商页面上写着没有访问权限：机构订阅大概不覆盖这篇，或者要单独购买",
    "proxy_not_signed_in": "机构代理没有登录：浏览器里的代理会话过期了，去设置页重新登录一次",
    "no_proxy_configured": "这篇要机构权限，但设置里还没有配机构代理",
    "cra_unsolvable": (
        "这家用的人机验证只有你本人的浏览器能过，服务端这边怎么都过不去；"
        "重试也是同一结果，这篇得你自己在浏览器里打开保存"
    ),
}

# 同一条 job 最多下发几次 `fetch`。见 `next_command_for_job` 里那段注释：
# 取不到 → 重新观察 → 又回到 pdf_found，不封顶就是死循环。
_MAX_FETCH_ATTEMPTS = 3

# 「我自己不再推进它，最多等多久」——传给 `transition(..., patience_seconds=...)`，
# 到点由 `expire_overdue_jobs` 钉成一个**可见的失败**（见 `domain/jobs`）。
#
# ★ 两个数都**刻意取得宽松**，因为这一层**不在每次下发命令时刷新租约**。不刷新是
#   为了少一个机制：只要上限明显大于一次合法会话的长度，就不可能误杀。
#   算一下合法会话能有多长：扩展 30 秒轮一次（`POLL_PERIOD_MINUTES = 0.5`），
#   等人那段最多复查 `MAX_RESUME_RECHECKS = 40` 次 → **约 20 分钟**；再加上
#   `_MAX_FETCH_ATTEMPTS`/`_MAX_CANDIDATES` 那几次下载。所以 2 小时留了 6 倍余量。
#   哪天真要改成"每次下发命令都刷新"，先问它买到了什么——现在买不到任何东西。
PATIENCE_FOR_EXTENSION_SECONDS = 2 * 60 * 60
# 「测一下代理」比取件短得多：它是**单跳**（开一个探针页、回报一次），没有取件那条
# 20 分钟的复查循环。所以不该跟着取件用 2 小时——那会让一次卡住的测试把设置页上的
# 按钮按住 2 小时（见 `_live_proxy_test`）。5 分钟已经宽松十几倍。
PATIENCE_FOR_PROXY_TEST_SECONDS = 5 * 60
# 等人点那个「去解决」按钮。**5 分钟**（用户 2026-11-03 改定，原来是 24 小时）。
#
# 原话：「这种每一条 jobs 如果超过一定时间比如 5 分钟，就判失败，取消。后面需要我
# 自然会再开 jobs。」
#
# ★ 改它的理由不是「等久了浪费」，是**重开一条 job 比维护一个长期待办便宜**：
#   等一天的那条占着「等你处理」那个栈，而用户第二天回来时那一页早就过期了
#   （代理会话本身只活 1 小时 45 分钟，见决策史 §88.1）——于是他点开一个必然失败的
#   标签页。而「再点一次取全文」只是一个动作。**队列不该当待办清单用。**
#
# ★ 和它配套的那句人话在 `FULLTEXT_STAGE_LABELS[REASON_WAITED_TOO_LONG]`：改了这个数
#   就得改那句话，否则卡片上会承诺一个它不打算守的等待时间。两处是一对。
PATIENCE_FOR_HUMAN_SECONDS = 5 * 60
_STEP_FETCH_ISSUED = "fetch_issued"

# ── 「等人在那一页上弄完」的上限 ───────────────────────────────────────────
#
# 用户在卡片上点过按钮之后，那一页就摆在他面前，扩展每 30 秒在后台重爬一次问
# 「挡路的还在不在」（`POLL_PERIOD_MINUTES = 0.5`）。**这件事原来没有任何上限**，
# 于是 job 154 实测出这个结局：人点过 Cloudflare 了，文章页 200，但 PDF 地址自己
# 又一道挑战一直没过——任务就永远停在 `awaiting_resume`，每 30 秒敲一次出版商，
# 不会结束，也没人会发现（卡片上一直写着"等你在那一页上弄完…"，看起来完全正常）。
#
# ★ 为什么从 40（≈20 分钟）砍到 6（≈3 分钟）（2026-11-08 用户要求）：这个上限只盖
#   **过人机验证**这一件事——SSO 机构登录早就从这条路摘走了（走设置页，见 1740 附近
#   那段），所以当初"留宽好让人慢慢走 VUnetID+Okta 几分钟"的理由**已经不成立**。过
#   交互式验证码通常几十秒。（真正过不去的 Elsevier `cra` 从 2026-11-08 起**根本走不到
#   这个循环**：`classify_observation` 一认出 cra 就判 `cra_unsolvable` 终态了，见
#   `REASON_CRA_UNSOLVABLE`。所以这个 6 次上限现在只盖"别家交互式验证码、人慢了点还
#   没点完"那种，给够几十秒就收手。）**人过关正常的那条路不受影响**：他一过关，下一次
#   复查（≤30 秒）`_still_blocking` 就翻 False → 直接 `recheck` 去取，根本碰不到这个
#   上限。上限只管"一直没过去"的收手时机。
#
# ★ 砍短的代价：人慢吞吞过验证码（3 分钟还没点完）会被判超时。可接受——落到
#   `resume_timed_out`，卡片给「重试」按钮，再点一次就是（它在 RETRYABLE 里）。
#
# 每点一次按钮重新计数（算的是**最后一个** `resume_opened` 之后的观察数），所以
# "解了一次、又撞上第二道关、再点一次"这种情况每一轮都有自己的额度。
MAX_RESUME_RECHECKS = 6
_STEP_RESUME_OPENED = "resume_opened"

# ── 代理认证中间页：先别下结论 ─────────────────────────────────────────────
#
# 实测（2026-12-07，trace 1992/1993 等一整批）：用户 SSO 明明登着，代理那一跳
# `<代理>/login?url=<目标>` 回来的却是标题 `Shibboleth Authentication Request` 的
# 中间页——它要靠页面脚本自己往下跳，而扩展的后台 fetch **不执行脚本**，于是观察
# 永远停在这一页上，被弱证据那一支判成「代理没登录」。
#
# 所以这种观察不下结论：让扩展开一个**后台标签页**把它跑完（代理会话 cookie 随之
# 落下），再后台取一次。最多这么试几次，还停在那儿才判没登录——仍然只判这一篇，
# **不写**全局结论（见 `_record_proxy_session_verdict`）。
MAX_PROXY_SETTLES = 2
_STEP_PROXY_SETTLE = REASON_PROXY_SETTLE  # 同名：卡片的步骤短句直接查得到

# 这些 reason 下的 job 才归扩展管（`/pending` 只列这些）。
#
# `captcha_required` / `auth_required` **故意不在这里**：那两个是"球在用户那边"，
# 扩展这时候没事可干，列出来只会让它每 30 秒空转一次、还白开一个标签页。
# 用户点了按钮变成 `resume_requested`，球才回到扩展手里。
EXTENSION_REASONS = (
    REASON_FETCHING,
    REASON_RESUME_REQUESTED,
    REASON_AWAITING_RESUME,
    REASON_RECHECK,
    REASON_PROXY_RETRY,
    REASON_PROXY_SETTLE,
    REASON_PDF_FOUND,
    REASON_PROXY_PROBE,
    REASON_PROXY_LOGIN,
    REASON_PROXY_LOGIN_AWAITING,
)

# **球在用户那边**（卡片上有一个「去解决」按钮等着他点）的 reason。
#
# 以前这里还有 `auth_required`——"需要机构登录"也被当成"等他点一下"，于是任务
# 吊在那儿每 15 秒复查一次，等他在弹出来的页面里走完 SSO。用户要求把这件事
# **解耦**（2026-10-14）：代理登录是**账号级、一次性**的设置，不该是每篇文章
# 流程的一部分。真实 Paperpile 也是这么做的——卡片上只写一句
# `Not signed in to proxy`，登录和「Test proxy」都在设置页里。
#
# 所以现在只剩人机验证：那个确实是**每篇级别**的（这一篇这一刻被挡了），而且
# 实测点一下就能过（§18.8）。
#
# ★ **2026-10-30 之后它只有一个用处**：在 `record_observation` 里**决定**这条 job
#   该落到 `blocked` 还是 `running`（全站唯一一处，搜它就能找到）。
#   「球在不在用户那边」此后一律问 `status == "blocked"`，不要再回来问这张表——
#   那就又变成同一个问题两个住处了。
HUMAN_ACTION_REASONS = (REASON_CAPTCHA_REQUIRED,)

# 分类器给出的"路被挡住了"的两种结论。**和上面那个不是一回事**：这个回答的是
# "观察下来像是被挡住了"，要接着走 `_next_step_when_blocked` 那棵决策树；
# `HUMAN_ACTION_REASONS` 回答的是"现在等着用户点按钮"。混用过一次，见 §18.10①。
_BLOCKED_CONCLUSIONS = (REASON_CAPTCHA_REQUIRED, REASON_AUTH_REQUIRED)

MAX_PDF_BYTES = 50_000_000
_PDF_MEDIA_TYPES = ["application/pdf"]

# 一篇最多试几个候选就放弃——resolver 可能从一个文章页上扒出十几个像
# PDF 的链接，挨个下载会把一次请求拖到分钟级。按优先级试前几个就够了。
_MAX_CANDIDATES = 3


@dataclass(frozen=True)
class FulltextOutcome:
    """一次单篇下载的结果。`stage` 是失败时停在哪一步，成功时是 "stored"。

    `status` 里的 "skipped" 对 `app` 层的批量分发器而言等同于"没失败"
    （它只泛化地看 `status == "failed"`），这是刻意的：已经有 PDF 不算错。
    """

    work_id: int
    status: str  # "succeeded" | "skipped" | "awaiting_extension" | "failed"
    job_id: int
    stage: str
    attachment_id: int | None = None
    reason: str | None = None


def _resolve_source_url(db: Session, work_id: int) -> str | None:
    """从该文献已有的标识符推导下载来源 URL：DOI 优先（doi.org 直链，
    会被出版商重定向到文章页，交给 resolvers 推导 PDF 候选），PMID 次选
    （PubMed 文章页）。都没有就返回 None——批量时这篇记一条失败 outcome，
    不中断其余项，不是在这里瞪着某个单一 scheme 硬凑。
    """
    by_scheme = {identifier.scheme: identifier.value for identifier in list_identifiers(db, work_id)}
    if "doi" in by_scheme:
        return f"https://doi.org/{by_scheme['doi']}"
    if "pmid" in by_scheme:
        return f"https://pubmed.ncbi.nlm.nih.gov/{by_scheme['pmid']}/"
    return None


def _existing_pdf_attachment_id(db: Session, work_id: int) -> int | None:
    for attachment in list_attachments_for_work(db, work_id):
        if attachment.content_type == "application/pdf":
            return attachment.id
    return None


def _pdf_filename(db: Session, work_id: int) -> str:
    work = get_work(db, work_id)
    year = f"{work.year}-" if work.year else ""
    title = (work.title or f"work-{work_id}").strip()
    # 文件名只做最低限度的收敛：路径分隔符和首尾点会让 blobstore 之外的
    # 消费者（下载时的 Content-Disposition、导出 ZIP 的目录结构）出问题。
    safe = "".join("-" if ch in '/\\:*?"<>|' else ch for ch in title).strip(". ")
    return f"{year}{safe[:120]}.pdf"


def initiate_fulltext_download(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_id: int,
    blob_store,
    source_url: str | None = None,
    parent_job_id: int | None = None,
    skip_if_has_pdf: bool = True,
    transport=None,
) -> FulltextOutcome:
    """跑一次全文下载。

    `source_url` 不传就按这篇已有的 DOI/PMID 推导（卡片上的"在线查找
    PDF"和工具栏的批量下载都走这条）；传了就用传进来的那个（附件面板里
    手填 URL 的兜底入口走这条）。

    `skip_if_has_pdf` 默认跳过"已经有 PDF 附件"的文献：批量下载同一批
    选中项点两次会给每篇再挂一份一模一样的附件（blobstore 按内容去重，
    所以字节只有一份，但 attachment 行会多出来一条，还会把原来那条
    main 降级成 other）。手填来源 URL 那个入口要传 False —— 那是用户
    明确指定了换一个来源重取，不该被跳过。

    **直取撞墙之后交不交给扩展，这个函数自己决定**（⑥.b，2026-11-05）：
    问 `domain/accounts.has_browser_extension` 那一个住处。装了扩展就把 job 停在
    `running + reason="awaiting_extension"`，等扩展用用户自己的登录态（机构 SSO /
    出版商账号 / 人工过验证码）接着取——这就是 README 里那条"直链优先：先试
    direct fetcher，再转 extension"；没装就当场判失败（否则 job 会永远挂在
    running 上等一个不会来的客户端）。
    ★ **这里不开形参给调用方传。** 以前是 `escalate_to_extension: bool`，于是
    「这个账号装了扩展吗」每个调用方各算一遍：单篇那条路算了（页面 guard），
    批量那条路 §84 之后压根不算（于是批量永远拿不到机构会话）。
    一个问题两个算法 = 两个住处，正是总原则要防的病；⑥ 把它收成一个。

    `transport` 只在测试里传，原样转给两个 adapter —— 它们的形参叫
    `transport_mock`，名字是历史遗留，含义就是"替换掉真实 HTTP"。
    """
    # **同一篇只许有一条在跑的取件任务。**
    #
    # 不加这道闸的后果是实测出来的：用户连点两下"在线查找 PDF"（或者点了之后
    # 又跑了一次批量），两条 job 各自让扩展去开同一篇文章的页面，于是浏览器里
    # 堆出好几个一模一样的标签页；两条都跑完还会给这篇挂两份字节完全相同的
    # 附件，并把先前那条 `main` 降级成 `other`（attachment 8/9 就是这么来的）。
    #
    # 这里**不落新 job**：和 `already_has_pdf` 不一样，"已经在取了"不是一个需要
    # 事后回查的新结论——要回查就看那条正在跑的。返回它的 job_id，页面层因此能
    # 把用户指回同一张卡片上的那条状态。
    # **只挡"还在跑的"那一条。** `latest_states_for_works` 现在也会返回失败/取消
    # 掉的那次（卡片要显示结果），拿它当"有没有在跑"用会把重试也一起挡掉——
    # 取消一条再点一次，什么都不会发生（实测踩到过）。
    running = latest_states_for_works(db, account_id=account_id, work_ids=[work_id]).get(work_id)
    if running is not None and running.is_in_flight:
        return FulltextOutcome(
            work_id=work_id,
            status="skipped",
            job_id=running.job_id,
            stage=running.reason,
            reason="这篇已经有一条正在进行的取件任务了，没有重复开始",
        )

    if skip_if_has_pdf:
        existing = _existing_pdf_attachment_id(db, work_id)
        if existing is not None:
            # 还是落一条 job：用户确实点了，"因为已经有 PDF 所以没动"是个
            # 需要能回查的结论，不是什么都没发生。
            job = create_job(
                db,
                account_id=account_id,
                library_id=library_id,
                kind=JOB_KIND_FULLTEXT,
                parent_job_id=parent_job_id,
            )
            transition(db, job.id, "running", reason=REASON_RESOLVING, allowed=FULLTEXT_TRANSITIONS)
            transition(db, job.id, "succeeded", reason="already_has_pdf", allowed=FULLTEXT_TRANSITIONS)
            db.commit()
            return FulltextOutcome(
                work_id=work_id,
                status="skipped",
                job_id=job.id,
                stage="stored",
                attachment_id=existing,
                reason="这篇已经有 PDF 附件了，跳过",
            )

    if source_url is None:
        source_url = _resolve_source_url(db, work_id)

    job = create_job(
        db, account_id=account_id, library_id=library_id, kind=JOB_KIND_FULLTEXT, parent_job_id=parent_job_id
    )

    if source_url is None:
        reason = "没有可用的 DOI/PMID，无法自动推导下载来源，请到附件面板手动填写来源 URL"
        transition(db, job.id, "running", reason=REASON_RESOLVING, allowed=FULLTEXT_TRANSITIONS)
        # job.reason 是 String(64)，放不下人话——短码记在 job 上，完整说明
        # 回给调用方（页面层拿去显示），详细文本进 trace（那边是 Text）。
        transition(db, job.id, "failed", reason="no_identifier", allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        return FulltextOutcome(
            work_id=work_id, status="failed", job_id=job.id, stage="resolving", reason=reason
        )

    trace = create_trace(
        db,
        account_id=account_id,
        library_id=library_id,
        work_id=work_id,
        job_id=job.id,
        source_url=source_url,
    )
    transition(db, job.id, "running", reason=REASON_RESOLVING, allowed=FULLTEXT_TRANSITIONS)
    # ⚠️ 这个 commit 不是可有可无的收尾，是**必须在联网之前**把写事务放掉。
    # 这条流水线是在请求里同步跑完的，下面的 resolve/fetch 会占住几秒到几十
    # 秒；SQLite（dev 默认后端）在写事务未提交期间会挡住其它连接，于是用户
    # 在下载期间点任何别的东西都会 `database is locked`。顺带还有个好处：
    # job 行立刻可见，不用等整条流水线跑完才知道"它在跑"。
    db.commit()

    def park(stage: str, reason: str) -> FulltextOutcome:
        """直取撞墙但还有救：把 job 停在"等扩展接手"，**不 finalize trace**
        ——扩展接手之后还要往同一条 trace 上追加步骤（诊断要连得起来）。
        """
        add_step(db, trace_id=trace.id, step_type=stage, error_message=reason)
        # 交给扩展了，自己不再推进它 → 说出最多等多久（没有扩展在跑的账号上，
        # 这条 job 原来会永久挂在 `running` 上，§79.1）。
        transition(
            db,
            job.id,
            "running",
            reason=REASON_FETCHING,
            allowed=FULLTEXT_TRANSITIONS,
            patience_seconds=PATIENCE_FOR_EXTENSION_SECONDS,
        )
        db.commit()
        return FulltextOutcome(
            work_id=work_id,
            status="awaiting_extension",
            job_id=job.id,
            stage=stage,
            reason=f"{reason}。已交给浏览器扩展，用你自己的登录态接着取",
        )

    def fail(stage: str, reason: str) -> FulltextOutcome:
        # ★ 问的是唯一那个住处，单篇/批量同一个答案（⑥.b）。
        if has_browser_extension(db, account_id):
            return park(stage, reason)
        add_step(db, trace_id=trace.id, step_type=stage, error_message=reason)
        # 列宽约束：trace.final_reason 是 String(256)，job.reason 是
        # String(64)。完整文本只在 trace step 的 error_message（Text）里和
        # 返回给调用方的 outcome 里，job 上只留阶段名。
        finalize_trace(db, trace.id, final_status="failed", final_reason=reason[:256])
        transition(db, job.id, "failed", reason=stage, allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        return FulltextOutcome(
            work_id=work_id, status="failed", job_id=job.id, stage=stage, reason=reason
        )

    # ★★ **这个 try 的边界就是"job 已经提交成 running"到"job 到终态"之间那段
    #   同步窗口**（上面 653-658 那条注释说的"别带着写事务等 HTTP"，正是这段）。
    #   `job`/`trace` 行此刻已经落盘，`leased_until` 按设计是 NULL——"我自己在
    #   同步跑，没人需要等"（见 `domain.jobs.transition` 的说明）。这个承诺只有
    #   在"自己"真的跑到终态才成立；中途任何没被 `fail()`/`park()` 接住的异常
    #   （比如排队到真跑之间文献被删掉，`_pdf_filename` 里的 `get_work` 抛
    #   `WorkNotFound`）都会让它失约，job 永久停在 running、`leased_until` 又是
    #   NULL，`expire_overdue_jobs` 按设计不扫它——变成一条谁都捞不回的僵尸任务。
    #   这里不是另开一套"僵尸检测"机制去定期捞它们，而是守住"自己跑的就该自己
    #   收尾"这条承诺本身：任何异常都先把 job 切成 `failed`，再原样往外抛——
    #   调用方（页面层 / `run_bulk_fulltext_job`）看到的异常类型、信息一个字都
    #   不变，只是 job 行不会再卡在一个没人会来救的状态上。
    try:
        candidates = _resolve_candidates(source_url, transport_mock=transport)
        add_step(
            db,
            trace_id=trace.id,
            step_type="resolving",
            action=source_url,
            observation={"candidate_count": len(candidates)},
        )
        if not candidates:
            return fail("resolving", "从这个来源页上没有推导出任何 PDF 候选链接")
        db.commit()  # 同上：下面每个候选都要联网，别带着写事务去等 HTTP

        attempts: list[str] = []
        for candidate in candidates[:_MAX_CANDIDATES]:
            result = _direct_fetch_pdf(
                candidate.url,
                max_bytes=MAX_PDF_BYTES,
                allowed_media_types=_PDF_MEDIA_TYPES,
                transport_mock=transport,
            )
            if isinstance(result, _FetchDone):
                add_step(db, trace_id=trace.id, step_type="fetching", action=candidate.url)
                break
            attempts.append(f"{candidate.source}: {result.reason}")
            add_step(
                db, trace_id=trace.id, step_type="fetching", action=candidate.url, error_message=result.reason
            )
            db.commit()  # 还要去试下一个候选，同样不能带着写事务等 HTTP
        else:
            return fail("fetching", "所有候选链接都取不到 PDF —— " + "；".join(attempts))

        # fetchers/direct 内部已经过了 caps/fileprobe 的 magic/大小/类型校验，
        # 这里不重复探一遍，直接落盘。
        db.commit()  # §12.2：落盘几十 MB（远端存储时还要联网），别带着写事务
        put_result = blob_store.put(result.bytes)
        #: ★ 本模块**不认识命名模板**，落盘就用这条取件路自己的默认名。按用户的
        #: 模板改名是**后置**的一步，由 app 层在拿到 `attachment_id` 之后调
        #: `features.uploading.rename_attachment_to_template`——跨 feature 的组合
        #: 是 app 的职责（§25.4），本模块 import 不到 uploading（lint 规则 4）。
        attachment = create_attachment(
            db,
            library_id=library_id,
            work_id=work_id,
            filename=_pdf_filename(db, work_id),
            digest=put_result.digest,
            size=put_result.blob.size,
            content_type="application/pdf",
            role="main",
        )
        add_step(
            db,
            trace_id=trace.id,
            step_type="uploading",
            observation={"attachment_id": attachment.id, "size": put_result.blob.size},
        )
        finalize_trace(db, trace.id, final_status="succeeded")
        transition(db, job.id, "succeeded", reason="stored", allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        return FulltextOutcome(
            work_id=work_id,
            status="succeeded",
            job_id=job.id,
            stage="stored",
            attachment_id=attachment.id,
        )
    except Exception:
        db.rollback()
        _transition_if_not_terminal(db, job.id, "failed", reason="internal_error")
        db.commit()
        raise


@dataclass(frozen=True)
class BulkFulltextResult:
    job: JobDTO
    outcomes: tuple[FulltextOutcome, ...]


def enqueue_bulk_fulltext(
    db: Session,
    *,
    account_id: int,
    library_id: int,
    work_ids: Sequence[int],
) -> tuple[JobDTO, ...]:
    """排批量取全文的任务，**立刻返回**，由 `app/worker/` 跑。

    形状照 `features.metadata_lookup.enqueue_bulk_refresh_metadata`（而那条照
    `enqueue_bulk_review`，2026-10-24 全站第一条）。

    ★ **批量和单篇走同一套**（2026-11-05 起，⑥）。装了扩展的账号，批量撞墙的
      那几篇也交给扩展（`initiate_fulltext_download` 自己问
      `domain/accounts.has_browser_extension`，这里什么都不用传、也不冻结）。
      ⛔ 2026-11-02–11-04 之间这里写的是「批量从不交给扩展」（§84）。**那半条已撤**：
      机构会话只住在浏览器 profile 里（3.4b / §94），批量不走扩展就等于永远拿不到
      它——实测 239 篇取不到的里面只有 10 篇能靠服务端直取。
      ★ §84 的**原意没被推翻**：用户要的是「批量不产生人工待办」（「超时了就超时
      了」「子任务自己停了就完了」）。那一次的手段是"不许用扩展"，当时还没有耐心钟；
      现在有了（`PATIENCE_FOR_HUMAN_SECONDS` = 5 分钟），挡住的那篇自己超时成
      `failed / waited_too_long`，卡片上不留要人点的东西。**手段换了，原意照旧。**
      ★ **决定在跑的时候问，不在排队的时候冻结。** 以前 payload 里有过一个
      `escalate_to_extension` 键，于是一条两周前排的队能决定今天的行为（§84 删它
      删对了）。现在不存这个键：worker 跑到那一篇时现问现答。

    ★ **`counts` 有五个键**：`total/done/skipped/failed/awaiting`。
      `awaiting` = 这一批里交给扩展、还在它手上的篇数。
      ⛔ 这里原来写「没有 `awaiting`，多留一个永远是 0 的键会误导」——那是在
      "批量不走扩展"的前提下说的，前提没了。现在它**可达**，而且不算它就会让
      `total == done + skipped + failed` 这条算术**静默地不成立**。

    ★ **`counts` 在排队的那一刻就写好 `total`**，其余四个是 0——分母在排队时已经
      是已知的，等 worker 跑起来才写的话队列里那段时间进度条没有分母。

    ★ **为什么它不再同步跑**：一篇要解析候选页、真下一个 PDF（最大
      `MAX_PDF_BYTES`），几秒到几十秒，而整段攥着 SQLite 的写锁（§12.2）。
      2026-10-24 之前全站没有 worker，所以只能同步 + 在调用方加一个篇数上限。

    ★★ **自动切批**（2026-11-02，用户定：「改一下 download 的逻辑，多选的情况下
      自动分批」）。选中 N 篇 → `ceil(N / FULLTEXT_BATCH_SIZE)` 条 job，一条装一批，
      **返回一串**（调用方因此必须按复数处理）。

      - 换掉的是什么：以前「一次最多 20 篇」是 `app/api/v1` 里一个 413。网页那道门
        没有这个闸，所以 482 篇能排成一条 job——然后在第 3600 秒被 worker 自己的
        扫租约标成 `worker_lost`（②那套机器），跑到一半的那批显示成"失败"而不是
        "没跑完"，事后分不清哪些是真失败、哪些压根没轮到。
      - 为什么切批就够：worker 只有一个，`claim_next_job` 先进先出，所以这几条是
        **一条跑完才跑下一条**，每条各自装得进自己那 3600 秒。
      - 为什么不在这儿睡觉凑「间隔」：handler 里的 sleep 花的是租约的钱。批与批之间
        天然就有间隔——上一批的最后一篇和下一批的第一篇之间隔着一次抢占。

    ★ **一批的 `counts.total` 是这一批的篇数，不是总数。** 横幅上那句话由
      `app/pages/activity.progress_text` 把同一个人话名字下的几条 job **加起来**，
      所以 25 条各报自己那 20 篇，用户看到的仍然是「取全文 37 / 482」。每条都抄一份
      全局总数的话那句话会变成 25 × 482。

    ★ **选中 0 篇 → 0 条 job**（返回空元组）。以前它会排一条 `total=0`、立刻成功的
      job；切批之后"N 篇 → ceil(N/20) 条"这条算术对 0 的答案就是 0，而一条什么都不
      干的 job 没有任何消费方。调用方自己决定怎么跟用户说（网页那边本来就在更早的
      地方挡掉了空选中）。
    """
    ids = [int(work_id) for work_id in work_ids]
    jobs = tuple(
        create_job(
            db,
            account_id=account_id,
            kind=JOB_KIND_BULK_FULLTEXT,
            library_id=library_id,
            counts={"total": len(chunk), "done": 0, "skipped": 0, "failed": 0, "awaiting": 0},
            payload={"work_ids": chunk},
        )
        for chunk in (
            ids[start : start + FULLTEXT_BATCH_SIZE]
            for start in range(0, len(ids), FULLTEXT_BATCH_SIZE)
        )
    )
    # 这里提前 commit：worker 认领 job 靠查 `status='queued'`，查到之前这几行必须
    # 已经落盘；等请求收尾时的那次 commit 才生效的话，下面 `wake_worker()`
    # 把 worker 叫醒它也看不到新 job，等于白叫醒一次，照样落回那 2 秒一轮。
    db.commit()
    wake_worker()
    return jobs


def run_bulk_fulltext_job(
    db: Session, job: JobDTO, *, blob_store, transport=None
) -> BulkFulltextResult:
    """worker 的 handler：把排队好的那条批量取全文跑完。

    进来的时候 `job` 已经是 `running` 了（`claim_next_job` 抢的时候就改了），
    参数在 `job.payload` 里（`enqueue_bulk_fulltext` 放进去的）。

    每篇一个独立子 job（挂在这个父 job 下），这样失败的那几篇能单独看单独重试，
    和 `features/organizing` 那种"只留一个父 job + counts"的瞬时批量不是同一
    粒度规则。

    每篇的 source_url 都按自己的 DOI/PMID 推导——批量没法让用户逐篇填不同的来源
    URL。推导不出来的记一条失败 outcome，不中断其余项。

    已经有 PDF 的那几篇记一条 `skipped`（不算失败也不算这次取到的），否则对同一批
    选中项点两次会给每篇多挂一份重复附件。

    ★ **撞墙的那几篇交给扩展**（2026-11-05 起，⑥，用户定）。这条 handler
    **什么都不用传**：`initiate_fulltext_download` 自己问
    `domain/accounts.has_browser_extension`，于是单篇和批量拿到**同一个答案**
    （完成标准 1/2）。装了扩展 → 子 job 停在 `running + awaiting_extension`，
    计进 `awaiting`；没装 → 当场 `failed`，和以前一样。
    ⛔ 2026-11-02–11-04 之间这里写的是「撞墙的那几篇直接记失败……`awaiting_extension`
    在批量上不可达，所以连计数一起删了」。**那一半已撤（§95）**，理由见分支 PLAN 的
    ⑥ 施工表；那个状态现在可达，计数也跟着回来了。

    ★ **批量仍然不产生人工待办**（§84 的原意，完成标准 4）。靠的不是"不许用扩展"，
    而是**耐心钟**：挡住的那几篇走 `blocked` → `PATIENCE_FOR_HUMAN_SECONDS`（5 分钟）
    → `expire_overdue_jobs` 钉成 `failed / waited_too_long`。
    而且批量路径**不开可见标签页**——`open_visible` 只在 `resume_requested` 那一支，
    那是单篇卡片上「去解决」点出来的；批量从不走那条。

    ★ **老 job 的 payload 里可能还留着 `escalate_to_extension`**（2026-11-02 之前排
    的队）。这里**照旧刻意不读它**：交不交给扩展现在是跑的时候现问现答，读一条两周前
    排的队里冻结的值，等于让那一刻的"装没装扩展"决定今天的行为。

    ★★ **逐篇 catch `(AppError, ValueError)`，而这是排队化逼出来的。**
      同步版本一个 try 都没有，因为在**一个请求里**跑完时"这批文献还在不在"不是个
      问题。排队之后多了一个时间窗：排队到真跑之间文献可以被 `rm` 软删掉，而
      `_pdf_filename` 里那个 `get_work`（**存附件那一步**才调到，行为上是"PDF 都下
      完了"之后）会抛 `WorkNotFound`——它继承 `NotFound`/`AppError`，**不是**
      `ValueError`，于是会把整条 job 炸掉：20 篇里第 3 篇被删了，后面 17 篇一篇都不
      跑。同一个洞 2026-10-29 在 `metadata_lookup` 那条上是实跑抓到的（§76.9②），
      这条是照着那次的教训先堵的。
      **worker handler 的 catch 宽度和同步函数不是同一个问题。**

    ★ 炸掉的那一篇**也落一条子 job**。和"已经有 PDF 所以没动"同一条理由（见
      `initiate_fulltext_download` 里那段注释）：用户确实点了，"这篇在排队期间没了"
      是一个需要能事后回查的结论，不是什么都没发生。而 `FulltextOutcome.job_id`
      要的就是那条子 job——拿父 job 的 id 顶上去是另一个意思。

    ★ **每篇 commit 一次**（§12.2）+ 让 `counts` 的进度边跑边可见。
    """
    payload = job.payload or {}
    work_ids = [int(work_id) for work_id in payload.get("work_ids", [])]
    account_id = job.account_id
    library_id = job.library_id
    assert library_id is not None, "批量取全文的 job 一定带 library_id"

    total = len(work_ids)

    # ★★ **代理会话已知是死的 → 这一批一篇都不取**（2026-11-03，实跑之后加的）。
    #
    # 上一轮的病：会话在 23:23 死掉，之后又空转了一个半小时、白跑 175 篇，
    # 而「会话死了」这个事实当时只活在那 175 条子 job 的 reason 里，没有任何人读它。
    # `_record_proxy_session_verdict` 负责把它**写**进唯一的住处，这道闸负责**读**。
    #
    # ★ 判据只有一条：`last_check_ok is False`。
    #   - **必须是 `is False`，不能写 `not ...`**：没测过的时候它是 `None`，
    #     `not None` 为真——那会把一个刚配好代理、还没测过的账号整批拦死。
    #   - 不比时间、不数 cookie、不问「上次是多久以前测的」。多一个条件就多一个
    #     会给出不同答案的住处。
    #
    # ★ **后面那 24 批不用额外机制。** 它们各自开跑时读的是同一笔持久事实，
    #   所以会一起拦住——秒级失败，而不是各烧 20 篇。
    #
    # ★ 判 `failed` 而不是 `blocked`（用户 2026-11-03 定，和 §84 一致）：
    #   `blocked` 在批量上**走不通**——`claim_next_job` 只抢 `queued`，
    #   `blocked → running` 只有 `request_resume` 一条路而它是单篇「去解决」那条
    #   （要读 trace、开标签页），批量父 job 没有 trace。所以判 `blocked` 的实际
    #   结局是坐满耐心、然后被 `expire_overdue_jobs` 钉成 `waited_too_long`——
    #   用户看到「等太久了」而不是「代理没登录」，比直接失败更差。
    #
    # 开闸只有一个动作：去设置页重新登录 + 点「测一下代理」。或者任何一篇**经代理**
    # 取成功——那条也会把 `ok=True` 写回同一个住处（见 `record_upload`）。
    # ★ **每篇照样落一条子 job + trace，尽管一个字节都没取。** 三条理由，
    #   前两条是这个 handler 自己早就立下的（见下面那段「炸掉的那一篇也落一条子
    #   job」）：
    #   ① 用户确实点了，「这一批没取、因为代理会话死了」是一个**需要能事后回查**
    #      的结论，不是什么都没发生；
    #   ② 每篇一条独立子 job，于是**失败的那几篇能单独看、单独重试**；
    #   ③ ★ **卡片要靠 trace 才算得出状态**（`latest_states_for_works` 是按
    #      `find_trace_for_job` 找 work_id 的）。不落 trace 的话，网页刚承诺过
    #      「每张卡片上的状态会自己更新」，而 20 张卡片上**什么都不会变** ——
    #      比不承诺更糟。
    #   代价只有数据库行：`_resolve_source_url` 是纯查库，一个 HTTP 都不发。
    #   行数也没比以前多——没有这道闸的时候，这 20 篇照样会各自落一条子 job，
    #   只不过每条都先去撞一次墙。
    proxy = active_proxy(db, account_id)
    if proxy is not None and proxy.last_check_ok is False:
        outcomes = []
        # ★ **在等人的那几篇要放过**（2026-11-03 实跑抓到的）。闸排在逐篇循环**之前**，
        #   所以它绕过了循环里那道「这篇还有没有一条正在进行的取件任务」的检查。
        #   后果实测看得见：4 条 `blocked / captcha_required` 里有 2 篇在这一批里，
        #   闸给它们各记了一条更新的 `proxy_not_signed_in`，于是卡片按"最近一次"
        #   显示成「机构代理没登录」，**把那个「去解决」按钮埋掉了**——而那一篇
        #   其实只差用户点一下验证码，和代理会话死活无关。
        #   一次查一整批（`latest_states_for_works` 本来就是批量接口，不是每篇一查）。
        in_flight = {
            work_id: state
            for work_id, state in latest_states_for_works(
                db, account_id=account_id, work_ids=work_ids
            ).items()
            if state.is_in_flight
        }
        for work_id in work_ids:
            waiting = in_flight.get(work_id)
            if waiting is not None:
                outcomes.append(FulltextOutcome(
                    work_id=work_id, status="skipped", job_id=waiting.job_id,
                    stage=waiting.reason,
                    reason="这篇已经有一条正在进行的取件任务了，没有重复开始",
                ))
                continue
            child = create_job(
                db, account_id=account_id, library_id=library_id,
                kind=JOB_KIND_FULLTEXT, parent_job_id=job.id,
            )
            trace = create_trace(
                db, account_id=account_id, library_id=library_id, work_id=work_id,
                job_id=child.id, source_url=_resolve_source_url(db, work_id) or "",
            )
            add_step(
                db, trace_id=trace.id,
                step_type=REASON_PROXY_NOT_SIGNED_IN,
                error_message=TERMINAL_FAILURES[REASON_PROXY_NOT_SIGNED_IN],
            )
            transition(db, child.id, "running", reason=REASON_RESOLVING, allowed=FULLTEXT_TRANSITIONS)
            transition(
                db, child.id, "failed",
                reason=REASON_PROXY_NOT_SIGNED_IN, allowed=FULLTEXT_TRANSITIONS,
            )
            outcomes.append(FulltextOutcome(
                work_id=work_id, status="failed", job_id=child.id,
                stage=REASON_RESOLVING, reason=REASON_PROXY_NOT_SIGNED_IN,
            ))
        skipped = sum(1 for o in outcomes if o.status == "skipped")
        # `awaiting: 0` 不是摆设：这一批**刻意一篇都不交给扩展**（会话已知是死的，
        # 交过去也只会每篇撞一次登录页），所以它为 0 是个结论，而且 `total` 还是
        # 等于四栏之和。
        update_counts(db, job.id, {
            "total": total, "done": 0, "skipped": skipped, "failed": total - skipped,
            "awaiting": 0,
        })
        parent = transition(
            db, job.id, "failed", reason=REASON_PROXY_NOT_SIGNED_IN, allowed=FULLTEXT_TRANSITIONS
        )
        db.commit()
        return BulkFulltextResult(job=parent, outcomes=tuple(outcomes))

    outcomes: list[FulltextOutcome] = []
    done = 0
    skipped = 0
    failed = 0
    awaiting = 0
    for work_id in work_ids:
        try:
            outcome = initiate_fulltext_download(
                db,
                account_id=account_id,
                library_id=library_id,
                work_id=work_id,
                blob_store=blob_store,
                parent_job_id=job.id,
                transport=transport,
            )
        except (AppError, ValueError) as exc:
            db.rollback()
            child = create_job(
                db,
                account_id=account_id,
                library_id=library_id,
                kind=JOB_KIND_FULLTEXT,
                parent_job_id=job.id,
            )
            transition(db, child.id, "running", reason=REASON_RESOLVING, allowed=FULLTEXT_TRANSITIONS)
            transition(db, child.id, "failed", reason=str(exc), allowed=FULLTEXT_TRANSITIONS)
            outcome = FulltextOutcome(
                work_id=work_id, status="failed", job_id=child.id,
                stage="resolving", reason=str(exc),
            )
        outcomes.append(outcome)
        # ★ **四种结局各记一栏，`total` 必须等于四栏之和**（⑥.c，完成标准 3）。
        #   以前这里是 `if succeeded / elif skipped / else failed`，那个 `else`
        #   会把 `awaiting_extension` 也算成失败——交给扩展的那一篇在那一刻既没
        #   成功也没失败，记成失败就是在说一件没发生的事，而且父 job 会跟着变
        #   `failed`。所以这里**按名字分栏，不留兜底的 else 吞掉新状态**。
        if outcome.status == "succeeded":
            done += 1
        elif outcome.status == "skipped":
            skipped += 1
        elif outcome.status == "awaiting_extension":
            awaiting += 1
        else:
            failed += 1
        update_counts(
            db,
            job.id,
            {
                "total": total,
                "done": done,
                "skipped": skipped,
                "failed": failed,
                "awaiting": awaiting,
            },
        )
        db.commit()

    # ★ **父 job 的终态只回答"这一批派完了吗"**，不回答"字节拿到了吗"。
    #   交给扩展的那几篇还在扩展手上，它们各自的子 job 会自己走到终态（取到字节，
    #   或者坐满耐心钟被钉成 `waited_too_long`）。所以 `awaiting` **不算失败**：
    #   把它算进去的话，一批 20 篇全交给扩展会立刻显示"批量失败"，而实际上它正常
    #   在跑。失败就是失败那几篇（没装扩展、或者排队期间文献被删这类）。
    parent = transition(db, job.id, "failed" if failed else "succeeded", allowed=FULLTEXT_TRANSITIONS)
    db.commit()
    return BulkFulltextResult(job=parent, outcomes=tuple(outcomes))


@dataclass(frozen=True)
class PendingFulltextJob:
    """一条在等人/等扩展的取件任务，发给扩展用的最小信息。

    **只给扩展它干活必须知道的东西**：去哪个页面、为谁取、现在卡在哪一步。
    不给候选链接列表——页面在扩展手里，`citation_pdf_url` 它自己从 DOM 上
    读更准（服务端那次是没登录态时读到的，很可能是挑战页）。
    """

    job_id: int
    work_id: int
    library_id: int
    title: str
    source_url: str
    reason: str  # EXTENSION_REASONS 之一


def list_pending_for_extension(db: Session, *, account_id: int) -> tuple[PendingFulltextJob, ...]:
    """这个账号下所有"直取没拿到、等扩展接手"的取件任务。

    扩展是**主动拉**的（它自己决定什么时候有空干活、哪个标签页去开），
    服务端不推、也不保持连接——这是 `app/api/extension` 这一层从一开始
    就定的形态。
    """
    pending: list[PendingFulltextJob] = []
    # 两种任务都归扩展跑：取件，和设置页点的那个「测一下代理」。后者不属于任何
    # 一篇文献（work_id 是哨兵 0），但走的是同一条命令循环。
    for kind in (JOB_KIND_FULLTEXT, JOB_KIND_PROXY_TEST):
        for job in list_jobs(db, account_id=account_id, kind=kind, status="running"):
            if job.reason not in EXTENSION_REASONS:
                continue  # running 但不是在等人的，是正在跑的那一瞬间，别抢
            trace = _trace_for_job(db, job.id)
            if trace is None:
                continue
            if kind == JOB_KIND_PROXY_TEST:
                title = "机构代理连通性测试"
            else:
                work = get_work(db, trace.work_id)
                title = work.title or f"work-{trace.work_id}"
            pending.append(
                PendingFulltextJob(
                    job_id=job.id,
                    work_id=trace.work_id,
                    library_id=trace.library_id,
                    title=title,
                    source_url=trace.source_url,
                    reason=job.reason,
                )
            )
    return tuple(pending)


def _trace_for_job(db: Session, job_id: int):
    """trace 在账号库、它指的文献在 `trace.library_id` 那个文库库：拿到就把会话指过去。"""
    trace = find_trace_for_job(db, job_id)
    if trace is not None and trace.library_id is not None:
        bind_library(db, trace.library_id)
    return trace


def _require_owned(db: Session, job_id: int, account_id: int):
    """按账号核对 job 归属，不属于就当作不存在。

    **每个扩展入口都要过这一关**：扩展带的是 api_token，一个有效 token 不等
    于可以对任意 job id 动手；job id 是连续整数，不核对等于谁都能看/改别人的
    任务。报"不存在"而不是"不是你的"，免得把"这个 id 存在"也泄露出去。

    ★ **"不存在"必须包括 `get_job` 自己抛的 `JobNotFound`**，不能让它原样
      穿过去——它和"不是你的"是两种不同的异常/响应，调用方（路由层）如果只
      catch 其中一种，两种情况在 HTTP 层会露出不同的状态码/响应体，持有有效
      token 的人就能靠这个差异二分法探出哪些 job id 真的存在，正是上一段注释
      说的那个洞。两种"查不到"必须是**同一个**异常，这里收口。
    """
    try:
        job = get_job(db, job_id)
    except JobNotFound:
        raise ValueError(f"job 不存在：{job_id}") from None
    if job.account_id != account_id:
        raise ValueError(f"job 不存在：{job_id}")
    return job


def cancel_fulltext_job(db: Session, job_id: int, *, account_id: int) -> None:
    """用户放弃等待（装不上扩展、或者就是不想要这篇的 PDF 了）。"""
    job = _require_owned(db, job_id, account_id)
    if job.status in TERMINAL_STATUSES:
        return
    transition(db, job_id, "cancelled", reason="user_cancelled", allowed=FULLTEXT_TRANSITIONS)
    db.commit()


def classify_observation(observation: Mapping) -> str:
    """把扩展报上来的页面元数据判成下一个 reason。**纯函数，没有副作用。**

    设计里特意把这一步放在服务端（"判定观察量（纯函数）"归服务端，扩展只负责
    "看"）：这样"什么算 gotcha"的启发式改了**不用重新发一版扩展**，也能单独
    写测试。

    判定顺序是有讲究的：

    0. 这一页**自己就是 PDF** → `recheck`。挡路的一个都没有，相反是"已经到地方
       了"；但这个地址多半是一次性 token（OUP/Silverchair），拿它去 fetch 必然
       失败，所以回文章页重新取一个新鲜链接。**这条必须排在最前面**：PDF 页上
       既没有验证码也没有 PDF 链接，掉到第 3 条上就会冒出一句假的"需要机构
       登录"（实测 job 115）。
    1. 有验证码 → `captcha_required`。验证码挡在最前面，这时候页面上看到的
       任何"PDF 链接"都不可信（挑战页本身也可能有链接）。**所有家一视同仁**，
       包括 Elsevier 的 `ElsevierCra`：它要人点一下，走「去解决」→ resume
       （2026-11-09 用户实测一点就过、就看到全文；别信 2026-11-08 那句"服务端/人
       都过不去"，已撤）。
    2. 找到了 PDF 链接 → `pdf_found`，下一步就是让扩展带 cookie 去取。
    3. 剩下的全算 `auth_required`。"没有验证码、也没找到 PDF ⇒ 多半是没有
       机构权限"是**启发式**，不是事实——设计文档里把它明确标成服务端状态机
       的启发式判断，所以它只会让流程走到"提示你去登录 SSO"，不会直接判死。
    """
    if observation.get("is_pdf"):
        return REASON_RECHECK
    if observation.get("has_captcha"):
        # 有验证码 → 交给人：`captcha_required`→「去解决」→ resume（在真窗口里打开挡路的
        # 那一页，人点一下过了，后台拿清关后的会话重开取 PDF）。**所有家一视同仁**，
        # 包括 Elsevier 的 `ElsevierCra`：2026-11-08 曾把它单拎出来当"服务端/人都过不去"
        # 直接判死、不给「去解决」，2026-11-09 用户实测**自己点一下就过、就看到全文**——
        # 那一刀是错的，撤了（历史终态 `cra_unsolvable` 仍保留，只为渲染旧 trace）。
        return REASON_CAPTCHA_REQUIRED
    if observation.get("found_pdf_links"):
        return REASON_PDF_FOUND
    return REASON_AUTH_REQUIRED


def record_observation(db: Session, job_id: int, observation: dict, *, account_id: int) -> None:
    """记录扩展上报的页面观察到 trace，并按 `classify_observation` 推进状态。

    观察里只有**页面元数据**（url/title/有没有验证码/有没有密码框/发现的 PDF
    链接），**没有 cookie、没有页面正文**——这条边界是扩展协议的一部分，别为了
    "调试方便"往里塞正文。`domain/traces.add_step` 还会再过一遍脱敏。
    """
    _require_owned(db, job_id, account_id)
    trace = _trace_for_job(db, job_id)
    if not trace:
        raise ValueError(f"No trace for job {job_id}")

    add_step(db, trace_id=trace.id, step_type="observation", observation=observation)

    job = get_job(db, job_id)
    if job.status != "running" or job.reason not in EXTENSION_REASONS:
        db.commit()
        return

    if job.reason in (REASON_PROXY_PROBE, REASON_PROXY_LOGIN_AWAITING):
        # 「去登录」要到 `AWAITING` 这一档才会有观察进来——`REASON_PROXY_LOGIN`
        # 那一档只负责弹标签页，自己从不上报（见 REASON_PROXY_LOGIN 定义处的
        # 注释）。两者落地判断是同一张表。
        _finish_proxy_test(db, job, trace, observation, account_id=account_id)
        return

    wanted = classify_observation(observation)
    if job.reason == REASON_AWAITING_RESUME:
        # 页面正摆在用户面前。这时候的观察只回答一个问题：**挡路的东西还在不在。**
        #
        # **"还在不在"要把验证码和登录页一起算。** 只判验证码的话会出这个事（实测）：
        # 用户刚点开机构登录页、还在输用户名，那一眼是"没有验证码、但要登录"，于是
        # 这里判成"他弄完了" → `recheck` → 下发 `open_hidden(hint="fresh")` → 扩展
        # 按约定 `closeTab`，**把用户正在输密码的那个标签页关掉**，然后又退回
        # auth_required。用户看到的就是"登录页自己关了、退回去了"。
        #
        # 反过来不用担心卡死：登录成功之后复查会落到真正的文章页，那一页能抓到
        # PDF 候选或者本身就是 PDF，`_still_blocking` 给 False，照样往下走——即使
        # 页面上还挂着"Log in"这种常驻链接。
        #
        # **这里读的是观察里的原始标志，不是 `classify_observation` 的结论。**
        # 分类器回答的是"下一步该干什么"（没验证码、没 PDF → 换代理再试 /
        # 判定要登录），而这一刻要回答的只是"挡路的还在不在"——两个问题不一样，
        # 混用会让一个干干净净的中转页（既没验证码也没 PDF 链接）被判成"还在被挡"，
        # 于是任务永远停在 awaiting_resume。
        if _still_blocking(observation):
            # **`trace` 是 DTO，是进函数那一刻的快照**（`domain/traces` 不往外给
            # ORM 对象），所以它里面没有刚刚 `add_step` 进去的这一条。重新取一份
            # 再数，不然永远差一。
            if _rechecks_since_resume(_trace_for_job(db, job_id) or trace) >= MAX_RESUME_RECHECKS:
                # 等够久了，收手。不收手的话这条任务会永远每 15 秒敲一次人家的
                # 403（实测 job 154），而卡片上一直写着"等你在那一页上弄完…"，
                # 从外面完全看不出它已经没救了。
                where = urlsplit(observation.get("url") or "").hostname or "那一页"
                add_step(
                    db,
                    trace_id=trace.id,
                    step_type=REASON_RESUME_TIMED_OUT,
                    error_message=f"等了 {MAX_RESUME_RECHECKS} 次复查，{where} 上挡路的东西一直没过去",
                )
                finalize_trace(db, trace.id, final_status="failed", final_reason=REASON_RESUME_TIMED_OUT)
                transition(
                    db, job_id, "failed", reason=REASON_RESUME_TIMED_OUT, allowed=FULLTEXT_TRANSITIONS
                )
                db.commit()
                return
            db.commit()  # 还在弄，别动状态（一动卡片上又会冒出一个按钮）
            return
        # 解完了。不要就地根据这一页的内容下结论——用户现在停在的多半是验证码
        # 过完之后的那个中转页/PDF 本身，上面既没有 citation_pdf_url 也没有登录
        # 入口，照着判会得出"要登录"这种假结论。先把这个标签页关掉，带着**刚拿到
        # 的 cookie** 重新隐形打开文章页，再看到底是能取了还是要 SSO。
        wanted = REASON_RECHECK

    if wanted in _BLOCKED_CONCLUSIONS:
        wanted = _next_step_when_blocked(db, trace, observation, account_id=account_id, blocked=wanted)

    if wanted in TERMINAL_FAILURES:
        # 到此为止。**不要把任务吊在某个"等人点一下"的状态上**——该让人做的事
        # （去设置页登录代理）不在这条任务里，卡片上写清楚就行。
        add_step(
            db,
            trace_id=trace.id,
            step_type=wanted,
            error_message=TERMINAL_FAILURES[wanted],
        )
        finalize_trace(db, trace.id, final_status="failed", final_reason=wanted)
        transition(db, job_id, "failed", reason=wanted, allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        return

    if wanted != job.reason:
        # ★★ **status 回答「球在谁那边」，reason 回答「为什么」**（2026-10-30）。
        #   `captcha_required` 是唯一一个"停下来等人点按钮"的结论，它要落在
        #   `blocked` 上。以前两种都写 `running`，于是"在等人"和"worker 正在跑"
        #   在外面长得一模一样，实测能在 `running` 上停好几天。
        #
        # ★ **`awaiting_resume` 刻意仍然是 `running`。**用户那会儿正开着标签页在
        #   解，而扩展有自己的复查循环（`MAX_RESUME_RECHECKS`）在推进它、而且会
        #   自己超时——它没有停住。`blocked` 要守的性质是"没有任何循环在推它"。
        to_status = "blocked" if wanted in HUMAN_ACTION_REASONS else "running"
        transition(
            db,
            job_id,
            to_status,
            reason=wanted,
            allowed=FULLTEXT_TRANSITIONS,
            # 切 `blocked` 时 `patience_seconds` 是必填的（`transition` 会抛）。
            # 回 `running` 的那一支不给：扩展还在推它，而**不给就不动租约**，
            # park 设的那个上限继续往下走。
            patience_seconds=(
                PATIENCE_FOR_HUMAN_SECONDS if to_status == "blocked" else None
            ),
        )
    db.commit()


def list_proxies(db: Session, account_id: int) -> list[ConnectionDTO]:
    """这个账号配过的所有机构代理（**含停用的**）。设置页那张卡片要全列出来——
    它是唯一能把一条代理再启用回来的地方，滤掉停用的等于让停用悄悄变成不可逆。"""
    return list_connections(db, account_id=account_id, kind=PROXY_CONNECTION_KIND)


def active_proxy(db: Session, account_id: int) -> ConnectionDTO | None:
    """取件此刻真正会用的那条代理，一条都没有就是 None。

    规则和 `features/{metadata_lookup,discovery}` 挑数据源凭据的那份一样：
    **在启用着的里面挑 `is_default`，没设过默认就用第一条启用的。**

    那个兜底不是可有可无的：只配了一条代理的人，不该因为没点过「设为默认」就
    发现代理悄悄不生效——而「悄悄不生效」正是这条路上最难查的那种故障（页面上
    一切正常，只是每篇文章都取不到，而且理由写的是别的）。
    """
    candidates = [row for row in list_proxies(db, account_id) if row.enabled]
    defaults = [row for row in candidates if row.is_default]
    rows = defaults or candidates
    return rows[0] if rows else None


def proxy_template_of(proxy: ConnectionDTO | None) -> str:
    """一条代理记录里的地址模板。`config` 是自由 dict，所以这里兜一下类型。"""
    if proxy is None:
        return ""
    raw = proxy.config.get("template") if isinstance(proxy.config, dict) else None
    return raw.strip() if isinstance(raw, str) else ""


def proxy_template(db: Session, account_id: int) -> str:
    """现在生效的那条代理模板，没配就是空字符串。

    **签名和含义都没变**，变的只是它从哪儿读：2026-10-23 之前是 `domain/settings`
    里一个账号级单值，现在是 `domain/connections` 上那条生效的 `download_proxy`。
    取件流程里那几个调用方因此一行都不用改。
    """
    return proxy_template_of(active_proxy(db, account_id))


def _clean_proxy_template(template: str) -> str:
    """存之前只检查一件事：有没有 `$@`。

    代理通不通要连上去才知道，而且代理的登录态只在用户自己的浏览器里（服务端
    看不到），所以那是「测一下」和取件流程的事，不在保存的时候假装验证过。
    """
    value = (template or "").strip()
    if not value:
        raise ValueError("代理地址不能为空")
    if PROXY_PLACEHOLDER not in value:
        raise ValueError(f"代理地址里必须有 {PROXY_PLACEHOLDER} 占位符（文章地址会填到那个位置）")
    return value


def _own_proxy(db: Session, *, account_id: int, proxy_id: int) -> ConnectionDTO:
    """这条代理是不是这个账号的。不是就当它不存在——**不区分「没有」和「不是你的」**
    （和 `app/pages/library._require_library` 同一套）。"""
    proxy = get_connection(db, proxy_id)
    if proxy.account_id != account_id or proxy.kind != PROXY_CONNECTION_KIND:
        raise ConnectionNotFound(f"这个账号下没有 id={proxy_id} 的机构代理")
    return proxy


def add_proxy(db: Session, *, account_id: int, name: str, template: str) -> ConnectionDTO:
    """加一条代理。名字留空就用模板里的主机名兜底。

    **这个账号的第一条自动设成生效的那条。** 否则绝大多数人（只配一条学校代理）
    加完会发现代理不工作，而页面上看不出是少做了「设为默认」这一步。
    """
    value = _clean_proxy_template(template)
    label = (name or "").strip() or urlsplit(value).hostname or "机构代理"
    first = not list_proxies(db, account_id)
    proxy = create_connection(
        db,
        account_id=account_id,
        kind=PROXY_CONNECTION_KIND,
        name=label,
        config={"template": value},
        is_default=first,
    )
    db.commit()
    return proxy


def update_proxy(
    db: Session, *, account_id: int, proxy_id: int, name: str, template: str
) -> ConnectionDTO:
    """改名字和地址。

    **`enabled` / `is_default` 不在这儿改**——它们各有自己的按钮。混进这个部分
    更新里的话，用户只改了个名字就会悄悄把它停用掉、或者从生效上摘下来（§42.3②
    踩过的同款）。
    """
    proxy = _own_proxy(db, account_id=account_id, proxy_id=proxy_id)
    value = _clean_proxy_template(template)
    label = (name or "").strip() or proxy.name
    updated = update_connection(db, proxy.id, name=label, config={"template": value})
    db.commit()
    return updated


def set_proxy_enabled(
    db: Session, *, account_id: int, proxy_id: int, enabled: bool
) -> ConnectionDTO:
    """启用 / 停用。

    **传目标值，不是「翻一下」**（§39.G2）：这个按钮是从一屏可能已经过期的 HTML
    上点的，翻转的语义依赖「现在是什么状态」，于是两次快点、或者两个标签页同时
    点，结果取决于到达顺序。§49 那一轮四个按钮就是栽在这上面的。
    """
    proxy = _own_proxy(db, account_id=account_id, proxy_id=proxy_id)
    updated = update_connection(db, proxy.id, enabled=bool(enabled))
    db.commit()
    return updated


def set_active_proxy(db: Session, *, account_id: int, proxy_id: int) -> ConnectionDTO:
    """把这一条设成生效的那条（同一个 kind 下原来那条自动让位）。同样是传目标。"""
    proxy = _own_proxy(db, account_id=account_id, proxy_id=proxy_id)
    updated = set_default_connection(db, proxy.id)
    db.commit()
    return updated


def delete_proxy(db: Session, *, account_id: int, proxy_id: int) -> str:
    """删掉一条，返回它的名字给提示文案用。

    删掉生效的那条之后 `active_proxy()` 会自己退到别的启用着的那条——所以这里
    不需要再挑一条补上，也**不该**替用户挑（他可能就是想暂时不走代理）。
    """
    proxy = _own_proxy(db, account_id=account_id, proxy_id=proxy_id)
    delete_connection(db, proxy.id)
    db.commit()
    return proxy.name


def _seconds_since(moment: "datetime | None", now: "datetime | None" = None) -> float:
    """这个时刻到 `now`（默认此刻）过了多少秒。

    `None`（没记时间）当成「刚刚」（0 秒）：宁可让一条失败**照常显示**，也不要因为
    缺时间戳把它悄悄藏掉。naive 时间按 UTC 读（和 `_time_ago` 同一套，因为库里
    `updated_at` 存的就是 naive UTC）。`now` 可注入，好让按时间衰减的那几处可测
    （house style，见 `domain/jobs.expire_overdue_jobs` 的 `now=`）。
    """
    if moment is None:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - moment).total_seconds()


def _time_ago(iso: str) -> str:
    """把一个 ISO 时间戳说成"多久以前"。认不出来就原样返回，不要吞掉。"""
    try:
        then = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or "不知道什么时候"
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = (datetime.now(UTC) - then).total_seconds()
    if seconds < 0:
        return "刚刚"
    for limit, unit, name in ((60, 1, "秒"), (3600, 60, "分钟"), (86400, 3600, "小时")):
        if seconds < limit:
            value = int(seconds // unit)
            return "刚刚" if value <= 0 else f"{value} {name}前"
    return f"{int(seconds // 86400)} 天前"


@dataclass(frozen=True)
class ProxyTestStatus:
    """设置页「机构代理」那张卡片要显示的东西。

    `ok` 是**上一次测试**的结论，不是此刻的真相——代理会话随时可能过期。所以
    页面上要连 `tested_at` 一起显示，让人看得出这个结论有多新。
    """

    template: str = ""
    running: bool = False  # 正在测（扩展还没回报）
    tested_at: str = ""  # ISO 8601，空 = 从来没测过
    ok: bool = False
    landed_host: str = ""  # 上一次测试最后落在哪个主机，失败时这个最说明问题

    @property
    def label(self) -> str:
        if not self.template:
            return "还没配代理"
        if self.running:
            return "正在测…"
        if not self.tested_at:
            return "还没测过"
        # **结论后面一定要带时间**：代理会话随时会过期，"通了"本身不说明此刻通不通，
        # 得让人看得出这个结论是几分钟前的还是昨天的。用**相对时间**而不是绝对
        # 时间——服务端不知道用户在哪个时区（`tested_at` 存的是 UTC），写一个
        # 绝对时刻只会误导人。
        when = _time_ago(self.tested_at)
        if self.ok:
            return f"上次测试：通了（{when}）"
        where = f"，落在 {self.landed_host}" if self.landed_host else ""
        return f"上次测试：没登录（{when}{where}）"


def _live_proxy_test(
    db: Session, account_id: int, *, reasons: tuple[str, ...] = (REASON_PROXY_PROBE,)
) -> JobDTO | None:
    """这个账号**此刻真的有**一条在跑的、reason 落在 `reasons` 里的任务吗？
    没有就回 None。

    ★ 这是「有没有正在跑的」唯一的住处。2026-10-30 之前 `proxy_test_status` 和
      `start_proxy_test` **各写了一份**同样的谓词，而两份都写的是
      `status == "running"`——于是一条卡死的 job 把设置页上的按钮永久按住：点一下
      只会得到「已经在测了，等几秒刷新一下」，而那个"几秒"是 10 天（§79.1）。

    `reasons` 默认只有 `proxy_probe`（「测一下」）；「去登录」传
    `(proxy_login, proxy_login_awaiting)`——它是两步状态机（见
    `REASON_PROXY_LOGIN` 定义处的注释），任何一步在跑都算"正在登"。两个按钮
    各自只问自己那一组 reason 是否还在跑，不会互相锁住（点了「去登录」不该让
    「测一下」的按钮也显示"已经在测了"，反之同理）。

    三个条件，各答一问：

      非终态              它还没结束（不枚举 running/blocked，照 `TERMINAL_STATUSES` 算）
      reason 对得上       只数调用方问的这一组，不是别的 proxy_test 阶段
      耐心还没用完         ★ 过了耐心的那条**不算还在跑**——扫描早晚会把它钉成失败，
                           但不该让用户等那一刻才允许重来

    最后那一条是这道闸和 `expire_overdue_jobs` 的分工：扫描负责**把事实写下来**
    （一个可见的失败），这里负责**现在就别拦着用户**。两边用的是同一个
    `leased_until`，所以不会给出互相矛盾的答案。
    """
    moment = datetime.now(UTC)
    for job in list_jobs(db, account_id=account_id, kind=JOB_KIND_PROXY_TEST):
        if job.status in TERMINAL_STATUSES:
            continue
        if job.reason not in reasons:
            continue
        deadline = job.leased_until
        if deadline is not None:
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=UTC)
            if deadline < moment:
                continue  # 耐心用完了，不算还在测
        return job
    return None


def proxy_test_status(db: Session, account_id: int) -> ProxyTestStatus:
    """设置页要显示的代理状态：**生效那条**的上一次测试结论 + 有没有正在测。"""
    proxy = active_proxy(db, account_id)
    running = _live_proxy_test(db, account_id) is not None
    return ProxyTestStatus(
        template=proxy_template_of(proxy),
        running=running,
        tested_at=proxy.last_checked_at.isoformat() if proxy and proxy.last_checked_at else "",
        ok=bool(proxy.last_check_ok) if proxy else False,
        landed_host=(proxy.last_check_message or "") if proxy else "",
    )


def start_proxy_test(db: Session, *, account_id: int) -> str:
    """开一条「测一下代理通不通」的任务，交给扩展去跑。返回给页面显示的一句话。

    **为什么必须让扩展跑**：代理会话（EZproxy 的 cookie）在用户浏览器那个
    profile 里，服务端这边一个字节都没有。所以服务端自己去连代理只会看到登录页，
    那不是用户的真实状态。Paperpile 的 `Test proxy` 同样是在扩展里发这一下。

    走的是**现成的那条命令循环**（`/pending` → `/next` → `open_hidden` →
    `/observe`），所以扩展一行代码都不用改。
    """
    template = proxy_template(db, account_id)
    if not template:
        return "还没填代理地址，先把图书馆给的那条地址存上"
    probe = proxy_url(PROXY_PROBE_URL, template)
    if probe is None:
        return f"这条代理地址里没有 {PROXY_PLACEHOLDER} 占位符，测不了"
    if _live_proxy_test(db, account_id) is not None:
        return "已经在测了，等几秒刷新一下"

    job = create_job(db, account_id=account_id, kind=JOB_KIND_PROXY_TEST)
    # ★ 交给扩展去测，自己不再推进它 → 必须说出最多等多久。**那 40 条卡死的
    #   `proxy_test` 就是从这一行漏出去的**：没有耐心，扩展又没来（smoke 脚本建的
    #   一次性账号上压根没装扩展），于是它们在 `running` 上停了 10 天（§79.1）。
    transition(
        db,
        job.id,
        "running",
        reason=REASON_PROXY_PROBE,
        allowed=FULLTEXT_TRANSITIONS,
        patience_seconds=PATIENCE_FOR_PROXY_TEST_SECONDS,
    )
    create_trace(
        db,
        account_id=account_id,
        library_id=_PROBE_LIBRARY_ID,
        work_id=_PROBE_WORK_ID,
        job_id=job.id,
        source_url=probe,
    )
    db.commit()
    return "开始测了，扩展最多半分钟会回报结果"


def _finish_proxy_test(db: Session, job, trace, observation: Mapping, *, account_id: int) -> None:
    """扩展把探针页的落地地址报回来了——判这次测试通没通。

    **判据照 Paperpile**（`page-proxy.js` 的 `testProxy`）：看最后落在的那个
    地址**还是不是探针站点**。没登录的话代理会把你踢到学校的登录页（另一个
    主机），一眼就分得出来。

    为什么不是"落地主机属不属于代理域"：那只对 EZproxy 这种**改写主机名**的代理
    成立（`onlinelibrary-wiley-com.proxy.library.vanderbilt.edu`）。OpenAthens
    那类代理落地之后主机名还是出版商自己的，按代理域判会把成功判成失败。
    "还是不是探针站点"两种都认。
    """
    landed = urlsplit(observation.get("url") or "").hostname or ""
    ok = PROXY_PROBE_HOST_PATTERN in landed
    proxy = active_proxy(db, account_id)
    if proxy is not None:
        # `last_check_message` 这一栏对 download_proxy 存的是**落地主机名**，不是
        # 一句话——失败时它最说明问题；给人看的那句话是 `ProxyTestStatus.label`
        # 渲染时现拼的（要带相对时间，存不住）。测到一半把代理删了就没地方记，跳过。
        record_check_result(db, proxy.id, ok=ok, message=landed)
    finalize_trace(
        db,
        trace.id,
        final_status="succeeded" if ok else "failed",
        final_reason=REASON_PROXY_OK if ok else REASON_PROXY_NOT_SIGNED_IN,
    )
    transition(
        db,
        job.id,
        "succeeded" if ok else "failed",
        reason=REASON_PROXY_OK if ok else REASON_PROXY_NOT_SIGNED_IN,
        allowed=FULLTEXT_TRANSITIONS,
    )
    db.commit()


#: 两步都算"正在登"——点了按钮但扩展还没来开标签页，和标签页已经开了在等人，
#: 对用户来说是同一件事（按钮都该显示"已经在……"而不是让他又开一条）。
_LOGIN_LIVE_REASONS = (REASON_PROXY_LOGIN, REASON_PROXY_LOGIN_AWAITING)


def start_proxy_login(db: Session, *, account_id: int) -> str:
    """设置页「去登录」：开一条任务，交给扩展打开一个**真实可见**的标签页让人登。

    和 `start_proxy_test` 共用大半份代码——job/trace 怎么建、`/observe` 回来
    之后怎么判通没通（`_finish_proxy_test`）、标签页怎么开/怎么收，全部复用。
    分叉的地方有两处，都在 `next_command_for_job`：
      1. 第一轮要不要开真标签页——登录要真人去走 SSO，必须 `open_visible`；
         测试只是悄悄问一声"现在通不通"，不该打扰人。
      2. 开完之后转成 `REASON_PROXY_LOGIN_AWAITING`——往后只在后台悄悄复查，
         不再反复抢那个标签页的焦点（见该 reason 定义处的注释，那是第一版
         在这里踩的坑）。

    这不是两条平行流程，是同一条流程的**一个分支**：标签页的开/关复用的是
    单篇文章卡片「去解决」早就验证过的那套"job 追踪、openTab/closeTab 按
    job_id 收"的机制，不是另起一个独立于 job 生命周期之外的裸链接（那条裸
    链接版本的毛病就是标签页永远没人管、也没人关——用户原话："这个认证的
    sso...没有关闭"）。
    """
    template = proxy_template(db, account_id)
    if not template:
        return "还没填代理地址，先把图书馆给的那条地址存上"
    probe = proxy_url(PROXY_PROBE_URL, template)
    if probe is None:
        return f"这条代理地址里没有 {PROXY_PLACEHOLDER} 占位符，登不了"
    if _live_proxy_test(db, account_id, reasons=_LOGIN_LIVE_REASONS) is not None:
        return "已经开着一个标签页在等你登录了，去那边看看"

    job = create_job(db, account_id=account_id, kind=JOB_KIND_PROXY_TEST)
    transition(
        db,
        job.id,
        "running",
        reason=REASON_PROXY_LOGIN,
        allowed=FULLTEXT_TRANSITIONS,
        # 这是**等人**，不是等扩展悄悄连一下，耐心钟用那条「等人」的尺子，
        # 不是「测代理」的尺子（两个值现在恰好都是 5 分钟，但语义不同，别共用
        # 同一个常量——改任何一个都不该牵连另一个）。
        patience_seconds=PATIENCE_FOR_HUMAN_SECONDS,
    )
    create_trace(
        db,
        account_id=account_id,
        library_id=_PROBE_LIBRARY_ID,
        work_id=_PROBE_WORK_ID,
        job_id=job.id,
        source_url=probe,
    )
    db.commit()
    return "标签页马上会弹出来，去把登录走完——走完这边会自己收掉它"


def proxy_login_running(db: Session, account_id: int) -> bool:
    """「去登录」那个按钮是不是正等着扩展开标签页/等用户登完，给页面轮询用。"""
    return _live_proxy_test(db, account_id, reasons=_LOGIN_LIVE_REASONS) is not None


def _is_same_login_request(url: str, asked_for: str) -> bool:
    """落地地址是不是**我们自己要去的**那条代理登录地址。

    不能按字符串全等比：浏览器会把地址规范化（http 升 https、DOI 里的 `<>` 之类
    做百分号编码），差一个编码就会被当成「停在代理登录页上」那条强证据。
    """
    if not url or not asked_for:
        return False
    landed, asked = urlsplit(url), urlsplit(asked_for)
    return (
        landed.hostname == asked.hostname
        and landed.path == asked.path
        and unquote(landed.query) == unquote(asked.query)
    )


def _next_step_when_blocked(
    db: Session, trace, observation: Mapping, *, account_id: int, blocked: str
) -> str:
    """路被挡住了（验证码 / 看起来要登录）—— 下一步到底该干什么。

    顺序是用户定的那棵树，加上实测之后的一处加强：

      1. **先用机构代理再开一次**，一条 job 只试一次（记在 trace 的
         `proxy_tried` 步骤上）。
         - 没权限的情况下这是显然的：浏览器里已经有代理会话的话，这一下就直接
           看到全文，比叫人去登录快得多，而且 OA 文章、学校订了的刊根本不用人动手。
         - **撞上验证码的情况下也走这条**：代理是从学校的服务器去取的，
           Cloudflare 那道人机验证多半根本不会出现。实测 OUP 和 Wiley 的文章页
           都套着 Cloudflare，不先试代理的话**每一篇都要人去点一次验证码**——
           这正是用户说的"非常不顺滑"。先试代理，试不通再找人。
      2. 代理也试过了，还是挡着 → 回到原来的结论：有验证码就 `captcha_required`
         （卡片上「去解决」），有登录入口就 `auth_required`（「去登录」，按钮打开
         的是**代理的登录页**）。
      3. 验证码没有、登录入口也没有、PDF 也没有 → `pdf_not_found`，直接写
         "没找到"，别让任务吊着等一个永远不会有用的点击。
    """
    template = proxy_template(db, account_id)
    already_tried = _went_through_proxy(trace)
    if not already_tried and _proxy_target_url(trace, template):
        return REASON_PROXY_RETRY

    # **代理把我们踢到别的主机上了 = 代理这边要登录。**
    #
    # 这一条不看页面文字，只看落地在哪儿——和 Paperpile 判"代理通不通"的方式
    # 一样（它比对最终 URL 还是不是目标站点）。文字启发式在这儿是不够的：学校的
    # OneVU 登录页第一步只问 VUnetID，**没有密码框**，按钮写的是 "Next"，
    # `has_password_field` / `has_auth_prompt` 两个都是 false，于是被判成
    # "pdf_not_found"——明明只是需要登录一下（实测 job 121）。
    if already_tried and template:
        proxy_host = urlsplit(template if "//" in template else "https://" + template).hostname or ""
        landed_parts = urlsplit(observation.get("url") or "")
        landed = landed_parts.hostname or ""
        landed_path = landed_parts.path or ""
        if proxy_host and landed:
            # 形状一：被踢到代理域**外面**去了（11-03 那次事故的形状，落在 Okta 上）。
            off_proxy = not landed.endswith(proxy_host)
            # ★★★ 但「出了代理域」要分两种，只有一种是会话死了（2026-11-06 ⑦ **第二次**
            #   实跑抓到，一次就毒死 228 篇）：
            #   (a) 被踢到**本校自己的登录主机**上 = 会话真死了。实测那台是
            #       `onevu.vanderbilt.edu`——和代理 `proxy.library.vanderbilt.edu`
            #       **同一个注册域**（vanderbilt.edu）；或带 okta/idp/shibboleth 字样
            #       （学校可能把 IdP 架在 *.okta.com 上）。
            #   (b) 被放行回**别的出版商源站**上 = 会话好端端的。EZproxy 对**没配 stanza
            #       的主机 / OA 主机**不改写、直接放回源站——实测一篇 aging-us 落在裸
            #       `www.aging-us.com`，`off_proxy` 为真，旧代码据此写了全局 ok=False，
            #       把同批另外 228 篇连坐秒失败（会话其实活着，探针当时仍落在
            #       `onlinelibrary-wiley-com.proxy…`）。
            #   判据：落地主机和代理**同注册域**（本校）或长得像 IdP 才算死；落在外域
            #   出版商源站上不写全局结论，往下走正常的付费墙/要登录/没找到判断。
            def _reg_domain(host: str) -> str:
                return ".".join(host.rsplit(".", 2)[-2:])

            bounced_to_institution = off_proxy and (
                _reg_domain(landed) == _reg_domain(proxy_host)
                or any(tok in landed for tok in _PROXY_IDP_HOST_TOKENS)
            )
            # ★★ 形状二：**还在代理域里，但停在代理自己的登录端点上**
            #   （2026-11-06 ⑦ 实跑撞到并精确量到的形状）。
            #
            #   实测读数：会话死掉之后取 `www-sciencedirect-com.proxy…/article/…`
            #   回 200 / 1584 字节 / 落地 **`login.proxy.library.vanderbilt.edu/login`**
            #   / 标题 `Shibboleth Authentication Request`。那个主机**在**代理域里
            #   （是它的子域），所以只认形状一的话这一整类死法量不到 ——
            #   后果实测看得见：36 篇各自报了「代理没登录」，而全局结论从来没被写过，
            #   ①.c 那道闸一直开着，整批 245 篇照旧往死会话上撞。
            #
            #   ★ 为什么这一条仍然是**强**证据：它不看页面文字（文字那条有 PubMed
            #     假阳性，见 ①.d），只看**落地路径是代理自己的 `/login`**。会话活着
            #     的时候我们**不会停在**那儿——EZproxy 会接着跳到
            #     `www-xxx-com.<代理域>`，落地路径是文章路径。
            #   ★ 还要排掉一种**不是证据**的情况：**我们自己要去的那个地址**。
            #     代理那一跳导航去的就是 `<代理>/login?url=<目标>`，路径也是
            #     `/login`——只看路径的话，代理刚迈出第一步就会被判成「会话死了」
            #     （第一版就是这样，3 条既有测试当场红）。会话活着时 EZproxy 会把
            #     我们从登录地址接着送到 `www-xxx-com.<代理域>/<文章路径>`，
            #     **停在登录页上**才是死了。
            asked_for = _proxy_target_url(trace, template) or ""
            on_proxy_login = (
                not off_proxy
                and landed_path.rstrip("/").endswith("/login")
                and not _is_same_login_request(observation.get("url") or "", asked_for)
            )
            if bounced_to_institution or on_proxy_login:
                # ★ **强证据**：顺手把「代理会话此刻不通」写进它唯一的住处，批量那道
                #   闸读的就是这一笔（见 `_record_proxy_session_verdict`）。这一条和
                #   下面那条文字启发式返回同一个 reason，但**证据强度不一样**，所以
                #   只有这一条写全局结论。
                # ★ 存的是**落地主机名**（那个字段的文档和设置页都按主机名读）。
                #   第一版我顺手改成了「主机名+路径」，钉它的断言当场红——
                #   顺手改一个字段的含义，就是给同一个问题造了第二个答案。
                _record_proxy_session_verdict(db, account_id, ok=False, landed=landed)
                return REASON_PROXY_NOT_SIGNED_IN

    # 还停在**我们自己打开的**代理登录地址上、页面是认证中间页而不是登录表单：
    # 先别下结论，让扩展跑完它再看（见 `MAX_PROXY_SETTLES`）。有密码框的是真登录页，
    # 有验证码/付费墙文字的各走各的老路。
    if (
        already_tried
        and blocked == REASON_AUTH_REQUIRED
        and observation.get("has_auth_prompt")
        and not observation.get("has_password_field")
        and not observation.get("has_paywall")
        and _is_same_login_request(
            observation.get("url") or "", _proxy_target_url(trace, template) or ""
        )
        and sum(1 for step in trace.steps if step.step_type == _STEP_PROXY_SETTLE)
        < MAX_PROXY_SETTLES
    ):
        return REASON_PROXY_SETTLE

    if blocked == REASON_CAPTCHA_REQUIRED:
        return REASON_CAPTCHA_REQUIRED
    if observation.get("has_paywall"):
        # 出版商自己写明了没权限。**排在"要登录"前面**：代理都试过了还是这句话，
        # 说明不是会话的问题，而是机构订阅不覆盖这篇——再把人指去登录只会让他
        # 白跑一趟，然后回来看到同一句话。实测 Science（Atypon）就是这一类：
        # `/doi/pdf/` 和 `/doi/pdfdirect/` 两个地址都是 200 的付费墙 HTML。
        return REASON_ACCESS_RESTRICTED
    if observation.get("has_password_field") or observation.get("has_auth_prompt"):
        # 要机构权限。**到此为止，不在这条任务里等人登录**（见 HUMAN_ACTION_REASONS
        # 那段）：代理会话是整个浏览器 profile 共享的一次性设置，登一次这一篇和
        # 后面所有篇都通，所以把人指到设置页去一次解决，比每篇吊十分钟强。
        return REASON_PROXY_NOT_SIGNED_IN if template else REASON_NO_PROXY_CONFIGURED
    return REASON_PDF_NOT_FOUND


def next_command_for_job(db: Session, job_id: int, *, account_id: int) -> Command:
    """告诉扩展下一步做什么。**整条流程的编排在这里，扩展无状态。**

    这是设计里最关键的一次翻转（见 refs/v2-module-architecture.md「页面梳理③
    拆解③」）：旧实现把编排放在扩展的 background.js 里，于是 service worker
    被浏览器杀掉就得自己持久化状态，那套持久化写了两遍、是旧代码最脆的地方。
    状态放服务端之后，扩展被杀无所谓——重连问一句"我该干什么"就行。

    返回的是 `adapters/fetchers/extension.Command`，四条原语（开/关/显示 tab、
    观察、带 cookie 取、上传）之外多一个 `wait`：它不是浏览器动作，是"现在轮
    不到你，等人动手"，省得扩展把"没事干"误当成"干完了"。
    """
    # ★ **两种"查不到"必须走到同一个 `return`**——`get_job` 对真不存在的 id 抛
    #   `JobNotFound`，下面那道所有权检查对存在但不是你的 id 走的是另一条路；
    #   两者原来一个穿异常出去（最终变成 404）、一个正常 200 返回
    #   `Command(op="fail")`，持有有效 token 的人靠这个响应形状差异就能二分出
    #   哪些 job id 真的存在——和下面注释里"job id 是连续整数，区分了等于告诉
    #   对方哪些 id 存在"说的是同一件事，只是这里原来漏了 `JobNotFound` 这一半。
    try:
        job = get_job(db, job_id)
    except JobNotFound:
        return Command(op="fail", reason="unknown_job")
    if job.account_id != account_id:
        # 不区分"不存在"和"不是你的"——job id 是连续整数，区分了等于告诉对方
        # 哪些 id 存在。
        return Command(op="fail", reason="unknown_job")
    if job.status == "succeeded":
        return Command(op="done")
    if job.status in ("failed", "cancelled"):
        return Command(op="fail", reason=job.reason or "unknown_error")
    if job.status == "blocked":
        # 球在用户那边（卡片上有「去解决」按钮）。扩展什么都别做，连重新观察都
        # 不要——那会把挑战页反复刷新，还可能把他正在解的那一个刷掉。
        # ★ 这一条**必须在下面那道 `!= "running"` 之前**：`blocked` 不是
        #   `running`，排在后面的话会被答成 `job_not_started`（加 `blocked` 的
        #   那次真这么错了一轮，test_command_loop_walks_the_designed_path 抓到）。
        return Command(op="wait", hint="needs_human")
    if job.status != "running":
        # 到这里只剩 `queued`：worker 还没捡起来。
        return Command(op="wait", hint="job_not_started")

    # ★★ **代理会话已知是死的 → 不再给扩展派活**（2026-11-06，⑦ 实跑之后加的）。
    #
    # ①.c 那道闸只在**批开跑**时读一次。那在它写下来的时候是够的——当时批量是在
    # handler 里逐篇取。**⑥ 把批量改成「秒级派件 + 扩展慢慢取」之后这个前提没了**：
    # 实测 13 批 245 篇在几分钟内全派完（父 job 全部 `succeeded / awaiting=20`），
    # 之后两个多小时的实际取件**没有任何闸守着**。会话死掉之后 36 篇各自报了
    # 「代理没登录」，201 篇还挂在扩展手上一篇篇往死会话上撞，最后是人手工 cancel
    # 才停下来。
    #
    # 所以同一笔持久事实要在**派命令**这一层也读一次：闸从「批级」下沉到「命令级」。
    # · 判据和 ①.c **一模一样**（`last_check_ok is False`，**必须是 `is False`**：
    #   没测过的时候是 `None`，`not None` 为真会把刚配好代理的账号全拦死）。
    # · 读的是**同一个住处**，不新增字段、不新增状态、不新增 reason。
    # · `blocked` 的 job 在上面就返回了（球在用户那边），不会走到这儿。
    # · ★ **代理探针自己要放过**（2026-11-06 ⑦ 实跑抓到）：这道闸原来写成
    #   「`last_check_ok is False` 就失败」，可 `proxy_test` 的探针也走这条命令循环，
    #   于是闸把**唯一能重新开闸的那个动作**也秒拦了——设置页点「测一下代理」永远
    #   回 `proxy_not_signed_in`，`last_checked_at` 一动不动（会话真的恢复了也测不出
    #   来），和第 854 行写的「开闸只有一个动作：点测一下代理」自相矛盾。探针放过去，
    #   它的 `/observe` 会如实把 ok=True/False 写回同一个住处，死会话照样判 False，
    #   不会凭空开闸。
    proxy = active_proxy(db, account_id)
    if (proxy is not None and proxy.last_check_ok is False
            and job.reason not in (REASON_PROXY_PROBE, *_LOGIN_LIVE_REASONS)):
        transition(db, job_id, "failed", reason=REASON_PROXY_NOT_SIGNED_IN,
                   allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        return Command(op="fail", reason=REASON_PROXY_NOT_SIGNED_IN)

    trace = _trace_for_job(db, job_id)
    if trace is None:
        return Command(op="fail", reason="no_trace")

    req_id = f"{job_id}-{len(trace.steps)}"
    if job.reason == REASON_PROXY_PROBE:
        # 设置页的「测试」：让扩展用**用户自己的浏览器**去连一次代理的探针页，
        # 看最后落在哪儿。走的是和取件完全一样的一条命令（后台 fetch，不开标签页）。
        return Command(op="open_hidden", url=trace.source_url, req_id=req_id, hint="fresh")
    if job.reason == REASON_PROXY_LOGIN:
        # 设置页的「去登录」：和单篇卡片上「去解决」共用同一套"job 追踪、
        # openTab/closeTab 按 job_id 收"的机制（见 case open_visible/prompt_sso
        # 的注释）——不是另开一条独立于 job 生命周期之外的裸链接。真人要在这
        # 个标签页上走完 SSO，所以必须是 `open_visible`，不能是 `open_hidden`。
        #
        # ★ 这一步**只做一次**：发完命令立刻把 reason 切到 `AWAITING`，否则
        #   扩展下一轮醒来还会撞见同一个 `REASON_PROXY_LOGIN`、于是每轮都重新
        #   `openTab`——对已经开着的标签页，`openTab` 做的事是"聚焦过去"
        #   （见它自己的注释）。用户正在那页上打密码/填 MFA，隔几秒被抢一次
        #   窗口焦点，等于一边登录一边被打断（第一版就是这么栽的）。
        transition(
            db, job_id, "running", reason=REASON_PROXY_LOGIN_AWAITING, allowed=FULLTEXT_TRANSITIONS
        )
        db.commit()
        # `watch_pattern`：标签页自己导航到 host 含有这段子串的地址，扩展就直接
        # 认定"人弄完了"，立刻复查+收尾，不必等下一轮轮询闹钟（见
        # refs/extension-event-driven-watch.md）。和 `_finish_proxy_test` 判断
        # 通没通用的是**同一个常量**（`PROXY_PROBE_HOST_PATTERN`）——两处判据
        # 不一致的话会出现"扩展说通了、服务端复查说没通"的自相矛盾。
        return Command(
            op="open_visible",
            url=trace.source_url,
            req_id=req_id,
            watch_pattern=PROXY_PROBE_HOST_PATTERN,
        )
    if job.reason == REASON_PROXY_LOGIN_AWAITING:
        # 标签页已经顶过去了，往后完全靠**标签页事件**（`chrome.tabs.onUpdated`
        # 命中 `watch_pattern`）触发复查，不再走闹钟轮询后台重爬。`hint` 故意换成
        # 背景 JS 认不出来的值（不是 `"awaiting_resume"`）：`wait` 分支的默认
        # 处理看到认不出的 hint 就什么都不做（和 `resolving`/`needs_human` 这类
        # "球不在扩展手上"的状态一个待遇）——于是闹钟轮询到这条 job 时不会再
        # 发出一次多余的后台 fetch。真正的复查由 `background.js` 的
        # `chrome.tabs.onUpdated` 监听器直接 `POST /observe` 触发，见
        # refs/extension-event-driven-watch.md「还没做完」第 1/2 条。
        return Command(op="wait", hint="", url=trace.source_url)
    if job.reason == REASON_FETCHING:
        # 先后台隐形开，别打扰人——大多数文章到这一步就已经能读到 PDF 链接。
        return Command(op="open_hidden", url=trace.source_url, req_id=req_id)
    if job.reason == REASON_RESUME_REQUESTED:
        # 用户在卡片上点了「去解决」，现在才允许抢他的窗口，把**挡路的那一页**
        # 打开给他。
        #
        # 这里原来还有一条 `prompt_sso` 分支（打开代理登录页、然后吊着等他走完
        # SSO）。已经删掉：机构登录是账号级的一次性设置，现在走设置页那条路
        # （见 HUMAN_ACTION_REASONS 那段）。能走到这里的只剩人机验证。
        #
        # 优先要**最近观察到**的那一页（OUP 那种：文章页早过了 Cloudflare，PDF
        # 地址另有一道关卡，弹文章页等于让人看一个没问题的页；换过代理之后更要紧，
        # 挡住人的是代理改写过主机名之后落地的那一页，见 `_latest_observed_url`）。
        # 它内部已经把脱敏的 query 砍掉、只留 host+path，PMID 41309196 实测过
        # 这条够用——真拿不到（host/path 本身都没有）才退到 `_current_target_url`
        # 重新拼：和 `awaiting_resume` 复查用的是同一个函数，弹给人看的和后台
        # 复查的必须是同一条地址，不能落到裸的 `trace.source_url`（没走代理，
        # 看到的还是没权限那版，CRA 都遇不到）。
        #
        # ★ 但"已经换过代理"的 job，`_latest_observed_url` 这一下不能照单全收。
        #   实测（work 1642，Neurology/Atypon）：套代理那次 fetch 落地在**裸**
        #   `www.neurology.org`（不是代理改写过主机名的那版）——同一条代理地址
        #   直接从 service worker 发一次是立刻就通的，job 那一次撞上的显然是
        #   Cloudflare/EZproxy 一次性的瞬时没放行（Ray ID 每次都变，等了整整
        #   5 分钟都没过）；而代理域自己的那道题 1-2 分钟内多半会自己过。把这个
        #   偶然落在裸域名上的观察原样弹给用户，等于把人送进一道大概率永远不会
        #   出现可点控件的死循环，比退回去重新拼一条真正走代理的地址还糟。
        #   只在"落到了代理域外面"时才不采信，落在代理域**里面**（OUP 那种更深一层
        #   的路径）仍然照原样采信，不是整条规则反过来。
        latest = _latest_observed_url(trace)
        if latest and _went_through_proxy(trace):
            template = proxy_template(db, account_id)
            if template and not _host_in_proxy_domain(urlsplit(latest).hostname or "", template):
                latest = None
        blocked_url = latest or _current_target_url(db, trace, account_id)
        # 打一个记号：从这一步起的观察都是"等人弄完"的复查，`record_observation`
        # 数它们来决定什么时候收手（见 `MAX_RESUME_RECHECKS`）。
        add_step(db, trace_id=trace.id, step_type=_STEP_RESUME_OPENED, action=blocked_url)
        transition(db, job_id, "running", reason=REASON_AWAITING_RESUME, allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        # 告诉扩展挡住这篇的是哪一家验证码，好让它订阅对应的清关 cookie。
        challenge_type = (_latest_observation(trace) or {}).get("challenge_type") or ""
        return Command(
            op="open_visible", url=blocked_url, req_id=req_id, hint="gotcha",
            challenge_type=challenge_type,
        )
    if job.reason == REASON_RECHECK:
        # 人弄完了：**关掉那个标签页，用新拿到的 cookie 重新隐形开文章页。**
        # `hint="fresh"` 就是"别复用旧标签页"——旧的那个停在验证码过完之后的
        # 中转页上，在它上面重新观察什么也看不出来。
        transition(db, job_id, "running", reason=REASON_FETCHING, allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        return Command(
            op="open_hidden", url=_current_target_url(db, trace, account_id), req_id=req_id, hint="fresh"
        )
    if job.reason in (REASON_PROXY_RETRY, REASON_PROXY_SETTLE):
        # 换机构代理地址再开一次（见 `_next_step_when_no_pdf`）。同样 hint="fresh"：
        # 上一个标签页停在没权限的那版文章页上，留着没用。
        proxied = _proxy_target_url(trace, proxy_template(db, account_id))
        if proxied is None:
            # 代理模板在这中间被改掉/清空了。直接收尾，别卡死——没有代理可用的话
            # 这条任务再怎么等也不会有进展。
            finalize_trace(db, trace.id, final_status="failed", final_reason=REASON_NO_PROXY_CONFIGURED)
            transition(
                db, job_id, "failed", reason=REASON_NO_PROXY_CONFIGURED, allowed=FULLTEXT_TRANSITIONS
            )
            db.commit()
            return Command(op="fail", reason=REASON_NO_PROXY_CONFIGURED)
        # `proxy_settle`：同一条地址，但扩展要先开后台标签页把认证中间页跑完再取。
        # ★ 用 `open_hidden` + hint 而不是 `wait`：没重新加载的旧版扩展不认识这个
        #   hint，会当普通 `open_hidden` 取一次照常上报，次数用完就收尾；换成 `wait`
        #   它会什么都不做，任务一直吊到耐心钟到点。
        settling = job.reason == REASON_PROXY_SETTLE
        step_type = _STEP_PROXY_SETTLE if settling else _STEP_PROXY_TRIED
        add_step(db, trace_id=trace.id, step_type=step_type, action=proxied)
        transition(db, job_id, "running", reason=REASON_FETCHING, allowed=FULLTEXT_TRANSITIONS)
        db.commit()
        hint = REASON_PROXY_SETTLE if settling else "fresh"
        return Command(op="open_hidden", url=proxied, req_id=req_id, hint=hint)
    if job.reason == REASON_PDF_FOUND:
        pdf_url = _latest_pdf_candidate(trace)
        if pdf_url is None:
            return Command(op="fail", reason=REASON_NO_CANDIDATE)
        # **下发次数封顶。** 取字节失败时扩展会导航到 PDF 地址再观察一次，于是
        # 又回到 pdf_found——两边各自都"对"，合起来就是一个死循环：每 30 秒开一个
        # 新标签页、消耗一次出版商的一次性 token，永远不结束（实测踩到）。
        # 试到第 N 次还没拿到字节，就是结构性取不到，停下来告诉用户，别空转。
        attempts = sum(1 for step in trace.steps if step.step_type == _STEP_FETCH_ISSUED)
        if attempts >= _MAX_FETCH_ATTEMPTS:
            # **取不到字节 ≠ 没有别的路可走：先把机构代理试了再说。**
            #
            # 实测（2026-10-14，Nature Neuroscience 和 Science 的付费墙文章）：文章页
            # 上**有** `citation_pdf_url`，所以 `classify_observation` 直接判
            # `pdf_found`，根本走不到 `_next_step_when_blocked` 那棵"要不要换代理"的
            # 决策树。而那个链接是假的——`.../xxx.pdf` 回的是付费墙 HTML，它的
            # `citation_pdf_url` 又指向自己，扩展原地成环。于是连试三次、报
            # `fetch_exhausted`，**一次代理都没试过**，而经代理取恰恰是能成的
            # （同一批里 Wiley 那两篇就是这么取到的）。
            #
            # 所以这里补一条：额度用完了但代理还没试过 → 换代理从头来一遍。
            if _proxy_target_url(trace, proxy_template(db, account_id)) and not _went_through_proxy(
                trace
            ):
                transition(
                    db, job_id, "running", reason=REASON_PROXY_RETRY, allowed=FULLTEXT_TRANSITIONS
                )
                db.commit()
                # 直接把代理那一跳给出去，别回一个 `wait` 让扩展白跑一轮——
                # 代理那条分支的记账（`proxy_tried` 这一步）就在下面，复用它。
                return next_command_for_job(db, job_id, account_id=account_id)
            add_step(
                db,
                trace_id=trace.id,
                step_type=_STEP_FETCH_ISSUED,
                error_message=f"连续 {attempts} 次都没取到字节，停止重试",
            )
            finalize_trace(db, trace.id, final_status="failed", final_reason=REASON_FETCH_EXHAUSTED)
            transition(db, job_id, "failed", reason=REASON_FETCH_EXHAUSTED, allowed=FULLTEXT_TRANSITIONS)
            db.commit()
            return Command(op="fail", reason=REASON_FETCH_EXHAUSTED)
        # 只记"下发过一次 fetch"，**不记 URL**：URL 里可能有一次性 token，而
        # trace 是会被人翻出来看的诊断记录（`caps/redact` 的理由同）。
        add_step(db, trace_id=trace.id, step_type=_STEP_FETCH_ISSUED)
        db.commit()
        return Command(op="fetch", url=pdf_url, req_id=req_id)
    if job.reason == REASON_AWAITING_RESUME:
        # 页面摆在用户面前，他在上面解验证码/登录。扩展每隔一会儿在**后台**重爬一次
        # 看通了没有——**爬哪个地址由这里给**，不能让扩展自己猜。
        #
        # 猜的后果（实测踩过）：挡住我们的是**机构代理那条路**（直取早被 Cloudflare
        # 403 挡了），扩展却一直去重爬那个直取地址，于是用户 SSO 登完之后服务端永远
        # 收不到"通了"的信号，任务卡死在 awaiting_resume，trace 里堆了 97 条
        # observation，还在一直敲出版商的 403。
        #
        # 规则：**哪条路被挡住就复查哪条路。** 见 `_current_target_url`。
        return Command(
            op="wait", hint="awaiting_resume", url=_current_target_url(db, trace, account_id)
        )
    # resolving：服务端自己还在跑（无身份直取那一段），这一瞬间不归扩展管。
    return Command(op="wait", hint=job.reason or "")


def request_resume(db: Session, job_id: int, *, account_id: int) -> str:
    """用户在卡片上点了「去解决」/「去登录」：把球交回给扩展。

    这是**唯一**能让扩展抢窗口的入口。没有它，`captcha_required` /
    `auth_required` 会一直停着——这正是要的：验证码只有人能解，没人表示"我现在
    要解"之前，弹出来只是打断他。

    返回一句给页面显示的话（这一层不碰 HTTP，也不碰模板）。
    """
    job = _require_owned(db, job_id, account_id)
    # ★★ 这两道闸在 2026-10-30 加 `blocked` 时必须跟着改，否则**「去解决」整个
    #    失效**：能被 resume 的 job 现在一律是 `blocked`，而老写法
    #    （`status != "running"` → "已经结束了"）会把每一次点击都答成结束。
    #    判据分工：第一道问「结束了没」（`TERMINAL_STATUSES`），第二道问
    #    「球在不在用户那边」（`status == "blocked"`，一个字段一个答案）。
    if job.status in TERMINAL_STATUSES:
        return "这条任务已经结束了"
    if job.status != "blocked":
        # 已经在处理中（比如用户连点两下，或者两个标签页都开着同一个库）。
        return "这条任务正在处理中"
    # ★★ **必须重新给 `patience_seconds`，不能让它空着。** `domain.jobs.transition`
    #   离开 `blocked` 时无条件清掉 `leased_until`（那段"等人点按钮"的耐心是
    #   上一段的，不该带着旧截止时间背书接下来由扩展推进的这一段）——但清掉
    #   之后如果这里不重新给一个，这条 job 就会变成一条**没有任何租约**的
    #   `running`：扩展本该马上接手（`next_command_for_job` 看到
    #   `REASON_RESUME_REQUESTED` 会让它去开标签页），但"扩展会不会真的接手"
    #   本身就不是能保证的事（用户点了「去解决」之后关掉了浏览器、或者扩展
    #   那会儿正好被卸载/停用）——和 `park()` 当初加 `PATIENCE_FOR_EXTENSION_
    #   SECONDS` 要堵的是**同一个洞**（见那边 §79.1 的说明），只是入口换了：
    #   那边堵的是"一开始就没装扩展"，这里不堵的话会在"刚才明明有扩展、这会儿
    #   不知道怎么就没反应了"这条路上重新把洞打开。
    transition(
        db, job_id, "running",
        reason=REASON_RESUME_REQUESTED, allowed=FULLTEXT_TRANSITIONS,
        patience_seconds=PATIENCE_FOR_EXTENSION_SECONDS,
    )
    db.commit()
    return "好了，浏览器扩展马上会把那个页面打开给你（最多半分钟）"


# 每个阶段在卡片上显示成什么话。**一处定义**：卡片、JSON 轮询接口、以后可能的
# 任务列表页都读这一份，别在模板里再拼一遍中文。
#
# 为什么要到"步"这个粒度：原来卡片上只有三选一（需要验证 / 需要登录 / 正在取…），
# 用户看到的就是一个转了三分钟的"正在取…"，既不知道走到哪也不知道错在哪——他的
# 原话是"我都不知道你进行哪一步也不知道错误在哪里"。
FULLTEXT_STAGE_LABELS = {
    REASON_RESOLVING: "正在找来源…",
    "awaiting_extension": "交给浏览器扩展了，等它来接…",
    REASON_FETCHING: "扩展正在打开文章页…",
    REASON_PDF_FOUND: "找到 PDF 了，正在下载…",
    REASON_CAPTCHA_REQUIRED: "需要人机验证",
    # `auth_required` 已经不再是任何 job 的 reason（只剩 classify_observation
    # 的一个中间结论），所以这里没有它的文案——有的话反而会让人以为还存在
    # "在流程里等人登录"那条路。
    REASON_RESUME_REQUESTED: "马上把那一页打开给你…",
    REASON_AWAITING_RESUME: "等你在那一页上弄完…",
    REASON_RECHECK: "重开文章页再看一次…",
    REASON_PROXY_RETRY: "换机构代理再试一次…",
    REASON_PROXY_SETTLE: "等机构代理认证跳转…",
    REASON_PDF_NOT_FOUND: "没找到可下载的 PDF",
    REASON_ACCESS_RESTRICTED: "没有访问权限——机构订阅大概不覆盖这篇",
    REASON_PROXY_NOT_SIGNED_IN: "机构代理没登录",
    REASON_NO_PROXY_CONFIGURED: "要机构权限，还没配代理",
    REASON_PROXY_PROBE: "正在测代理…",
    REASON_PROXY_LOGIN: "正在等你登录…",
    REASON_PROXY_LOGIN_AWAITING: "正在等你登录…",
    REASON_PROXY_OK: "代理通了",
    REASON_RESUME_TIMED_OUT: "等太久了，那一页一直没通过——可以再点一次重试",
    # challenge_type 认得出是哪一家时，`FulltextWorkState.label` 会换成点名的说法；
    # 这句是认不出家名时的兜底。**不给「重试」**（不在 RETRYABLE 里）：服务端过不了，
    # 再点也是同一结果。
    REASON_CRA_UNSOLVABLE: "这家的验证服务端过不了，这篇得你自己在浏览器里打开存",
    "stored": "已存下",
    # ★ `record_upload` 上传校验不过（`FileProbeError`）时写的 reason，原来
    #   这张表里没它——没映射会原样显示英文单词 `validating`，和这张表里其它
    #   失败态都有中文文案这条纪律不一致。
    "validating": "扩展传回来的文件不是能打开的 PDF",
    # ★ `initiate_fulltext_download` 的异常安全网（见那个 try/except 的注释）
    #   兜底写的 reason——job 已经提交成 running 之后，中途任何没被正常业务
    #   分支接住的异常都会落到这条文案，而不是让 job 永久卡在 running 上。
    "internal_error": "处理过程中出了点问题，可以再点一次重试",
    REASON_FETCH_EXHAUSTED: "连试了几次都没取到字节",
    # ★ 这两个 reason 是 `domain/jobs` 的 `expire_overdue_jobs` 写上去的，不是
    #   取件自己的阶段，所以**不在 `FULLTEXT_STAGES` 里**（那张表是本模块的阶段
    #   词汇）。文案放这儿是因为卡片要显示它：认不出来的 reason 会被原样显示，
    #   用户会在卡片上看到 `waited_too_long` 这种东西。
    REASON_WAITED_TOO_LONG: "等了 5 分钟没动静，已经停了——想要就再点一次",
    REASON_WORKER_LOST: "后台进程中途没了——可以再点一次重试",
    REASON_NO_CANDIDATE: "这个来源页上没有 PDF 链接",
    "no_identifier": "没有 DOI/PMID，推导不出来源",
    "already_has_pdf": "本来就有 PDF，没有重复取",
    "user_cancelled": "已取消",
}

# 扫多少条历史 job 就停。卡片要显示"上一次取件的结果"（失败了得留个话），所以
# 不能只看 running 的那几条；但 `list_jobs` 没有 limit，一个用过很久的账号可能
# 有几千条 fulltext job，每条还要再查一次 trace。所以：按时间倒序扫，**每篇都
# 找到了就提前退出**，最多扫这么多条——再往前的结果早就不是"最近一次"了。
_STATE_SCAN_LIMIT = 200

# 失败的那次在卡片上**只留一会儿**，过了就当它不存在、卡片回到空白（右端又是
# 「Add PDF」）。用户 2026-11-09 定的：「之前错误的状态无论过多久一直显示在那儿，
# 这也有问题；失败状态差不多显示 1 分钟就回到空状态，大不了再跑一遍。」
#
# ★ 只盖**终态失败**（failed/cancelled）。进行中（running）/等人（blocked）不受这个
#   限制——它们是"现在正发生的事"，该一直显示到落定。成功的那次本来就不显示（有
#   PDF 按钮）。
# ★ 页面侧有个配套机制（index.html：只要卡片上还挂着一条失败状态就把轮询指纹顶变
#   一轮），好让那条"到点清掉"的轮询真的会跑到——否则调度器早在失败后十几秒就按
#   "指纹不变"停了，到 60 秒也没人来清。两处是一对：改这个数不影响那边的正确性，
#   但「失败显示多久」这件事的唯一真相在这个常量上。
FAILED_CARD_TTL_SECONDS = 60

CHALLENGE_MODE_INTERACTIVE = "interactive"


def _captcha_label(challenge_type: str, challenge_mode: str) -> str:
    """被人机验证挡住时卡片上那句话。

    **为什么要分两种说法**：扩展现在会先自己试着过关——非交互式的挑战（页面上
    没有要点的东西，只是一段 JS）由它开一个后台标签页跑完、拿到清关 cookie 就
    原地重试（见计划 §18.11③）。所以能走到"要人动手"这一步的只有两种：

    - `interactive`：挑战本身就要人点，扩展压根没试——**点名是哪一家**，再说
      "要你自己点一下"。`ElsevierCra` 就走这一支（2026-11-09 起不再被判死，见
      `classify_observation`）：卡片上显示「ElsevierCra 挡住了，要你自己点一下」+
      「去解决」按钮。
      ★ 点名这一条是用户 2026-11-06 要的（原话「做成显示遇到了 cra 挑战」）：
      原来这一支退回那句笼统的"需要人机验证"，用户看不出挡他的是谁。
    - 其余（非交互式 / 认不出来）：**扩展已经自动试过并且失败了**。这时候还说
      "需要人机验证"会误导人去找哪里要点——实际上他只要点「去解决」，那一页在
      真窗口里多半自己就过了（§18.8 实测）。所以要说清楚是"自动过关没成功"。

    认不出是哪一家（`challenge_type` 空）时退回原来那句，不要编一个家名出来。
    """
    if not challenge_type:
        return FULLTEXT_STAGE_LABELS[REASON_CAPTCHA_REQUIRED]
    if challenge_mode == CHALLENGE_MODE_INTERACTIVE:
        return f"{challenge_type} 挡住了，要你自己点一下"
    return f"{challenge_type} 挡住了，自动过关没成功"


# `trace.steps` 里有几个 step_type 从没当成 job.reason 用过
# （`_STEP_PROXY_TRIED`/`_STEP_RESUME_OPENED`/`_STEP_FETCH_ISSUED`），这里补上
# 它们的短句。其余 step_type 直接查 `FULLTEXT_STAGE_LABELS`。`"observation"`
# 不给短句：每一轮判断都会留一条，不去重会刷屏，而它想说的话由紧随其后的
# reason/结论说过了。
FULLTEXT_STEP_LABELS = {
    _STEP_RESUME_OPENED: "把页面打开给你…",
    _STEP_PROXY_TRIED: "换机构代理再试一次…",
    _STEP_FETCH_ISSUED: "正在下载字节…",
}


def _recent_step_labels(trace, limit: int = 6) -> tuple[tuple[int, str], ...]:
    """这条 job 最近走过的几步，`(step_id, 短句)` 对，供卡片按序闪一遍。

    `step_id` 单调递增，调用方拿它当游标判断"这条见过没有"。认不出短句的
    step_type 跳过；挨着的两步短句相同时只留一条。
    """
    picked: list[tuple[int, str]] = []
    for step in trace.steps:
        label = FULLTEXT_STEP_LABELS.get(step.step_type) or FULLTEXT_STAGE_LABELS.get(step.step_type)
        if not label:
            continue
        if picked and picked[-1][1] == label:
            continue  # 挨着的两步说的是同一句话，别重复闪两次
        picked.append((step.id, label))
    return tuple(picked[-limit:])


@dataclass(frozen=True)
class FulltextWorkState:
    """一篇文献上**最近一次**取件任务现在是什么样，给卡片渲染用。

    包含已经结束的任务：失败的那次如果不在卡片上留一句话，用户除了页面顶部
    一闪而过的横幅之外就再也看不到它了（`fetch_exhausted` 实测就是这么消失的）。
    成功的那次不用显示——卡片上那个 PDF 按钮就是结果。
    """

    work_id: int
    job_id: int
    reason: str
    status: str = "running"
    updated_at: str = ""  # ISO 8601，页面拿它显示"x 秒前"，让人看得出还活着
    # 挡路的那道关是哪一家、要不要人动手（扩展上报的 `challenge_type`/`challenge_mode`）。
    # 只有 `captcha_required` 的时候才有意义，别的 reason 下是空串。
    challenge_type: str = ""
    challenge_mode: str = ""
    # 失败时**最后一眼看到的那个地址**（host+path，已经按 `_safe_diagnostic_url`
    # 砍掉 query）。只给失败用：用户的原话"没有访问权限了,中间啥都不出了么,也不
    # 知道你进到哪一步咋样了"——`access_restricted`/`pdf_not_found` 这类终态结论
    # 原来只有一句固定文案，看不出卡在哪个页面上。非失败状态下留空，不往卡片上
    # 加这种调试细节（正常走着的时候没必要）。
    observed_url: str = ""
    # 最近走过的几步，`(step_id, 短句)` 对，新的在后（见 `_recent_step_labels`）。
    trail: tuple[tuple[int, str], ...] = ()

    @property
    def label(self) -> str:
        """卡片上显示的那句话。认不出来的 reason 就原样显示，不要吞掉。"""
        if self.reason == REASON_CAPTCHA_REQUIRED:
            return _captcha_label(self.challenge_type, self.challenge_mode)
        if self.reason == REASON_CRA_UNSOLVABLE and self.challenge_type:
            # 点名是哪一家（和 `_captcha_label` 同理）：用户 2026-11-06 要的「显示遇到了
            # cra」。认不出家名时走 FULLTEXT_STAGE_LABELS 里那句兜底。
            return f"{self.challenge_type} 验证服务端过不了，这篇得你自己在浏览器里打开存"
        base = FULLTEXT_STAGE_LABELS.get(self.reason, self.reason or "正在取…")
        if self.is_failure and self.observed_url:
            # 终态失败才带——"等你在那一页上弄完…" 这种进行中的话不需要，页面
            # 本来就摆在用户眼前。失败之后页面已经被扩展关掉了，这是唯一还能
            # 告诉用户"卡在哪"的地方。
            return f"{base}（卡在 {self.observed_url}）"
        return base

    @property
    def is_in_flight(self) -> bool:
        """这一篇**还有一条没结束的**取件任务。

        ★ 2026-10-30 从 `is_running`（`status == "running"`）改过来，因为加了
          `blocked` 之后"在等人"不再是 `running`，而它**同样**是一条没结束的
          任务。按老定义，一篇卡在验证码上的文献会被判成"没有在跑"，于是
          `initiate_fulltext_download` 那道闸放行 → 同一篇并行两条取件任务 →
          两份字节相同的附件 + 先前那条 `main` 被降级成 `other`（attachment
          8/9 就是这么来的那个老 bug，见那道闸上面的注释）。

        ★ 判据是 `TERMINAL_STATUSES`，不是枚举"running 或 blocked"——和
          `domain.jobs.list_active_jobs` 同一条纪律：哪天再加一种非终态状态，
          这里不改也对。
        """
        return self.status not in TERMINAL_STATUSES

    @property
    def is_settling(self) -> bool:
        """worker 此刻正**主动**推进这一篇，状态几十秒内就会变——卡片得继续轮询盯到它落定。

        和 `is_in_flight` 的分别就在这里：in_flight 把「等人点的 `blocked`」和「等浏览器
        来接的 `awaiting_extension`」也算进去，而那两种会在**同一个状态上停很久**（等人、
        等扩展——可能好几天），页面不该一直轮询盯着（见 base.html 调度器「指纹连几轮不变
        就停」那段）。settling 只收「机器正在动」的那几步（resolving/fetching/proxy_probe…）：

          - `blocked`：status 不是 `running`，自然落不进来（等人，卡片出按钮就够了）。
          - `awaiting_extension`：status 是 `running` 但在等浏览器，**显式排除**。

        页面拿这个布尔决定「指纹要不要每轮都变」，从而盯着 `fetching` 落定成终态/`blocked`，
        不再卡在「扩展正在打开文章页…」上不动（2026-11-08 用户撞上的那个 bug：两篇同时
        停在 `fetching`，合并指纹连 3 轮不变 → 调度器放弃 → 之后转 `failed` 卡片再没人刷）。
        """
        return self.status == "running" and self.reason != "awaiting_extension"

    @property
    def is_failure(self) -> bool:
        return self.status in ("failed", "cancelled")

    @property
    def needs_human(self) -> bool:
        """卡片上要不要出「去解决」按钮。**一个字段一个答案**（2026-10-30）。

        原来是 `status == "running" and reason in HUMAN_ACTION_REASONS`——两个
        条件，而其中 `running` 还同时表示"worker 正在跑"。现在 `blocked` 这个
        状态本身就是"停下来等人点按钮"，见 `domain/jobs` 的状态表。
        """
        return self.status == "blocked"

    @property
    def can_retry(self) -> bool:
        """这次失败再点一次有意义吗。

        分的是"尝试失败"和"结论"：取字节连试几次都没成、等人等超时、被取消，
        换个时间/换个代理会话确实可能不一样；而"没有访问权限"和"这个来源页上
        就是没有 PDF"是结论，再点一次得到的是同一句话——给按钮等于骗人。

        代理没登录/没配不走这里：那两种在卡片上给的是一条**去设置页**的链接
        （见 `kind`），登完回来再点才有意义。
        """
        return self.is_failure and self.reason in RETRYABLE_FAILURE_REASONS

    @property
    def kind(self) -> str:
        """给模板分支用的：`captcha` / `proxy` / `working`。

        **只有 `proxy` 会让模板换一种控件**（一条去设置页的链接，而不是按钮）；
        要不要出「去解决」按钮看的是 `needs_human`，不是这个。所以终态失败
        （`pdf_not_found` / `access_restricted` / `resume_timed_out`）落到
        `working` 上是对的：它们在卡片上不换控件。至于要不要给一个「重试」按钮，
        看的是 `can_retry`（`access_restricted` 这种是结论，点什么都不会变；
        `fetch_exhausted` 这种是尝试失败，可以再来一次）。
        """
        if self.reason == REASON_CAPTCHA_REQUIRED:
            return "captcha"
        if self.reason in (REASON_PROXY_NOT_SIGNED_IN, REASON_NO_PROXY_CONFIGURED):
            # 卡片上给的是一条**去设置页**的链接，不是"点了就弹窗"的按钮——
            # 机构登录是账号级的一次性设置（见 HUMAN_ACTION_REASONS 那段）。
            return "proxy"
        return "working"


def latest_states_for_works(
    db: Session, *, account_id: int, work_ids: Sequence[int], now: "datetime | None" = None
) -> dict[int, FulltextWorkState]:
    """这些文献各自**最近一次**取件任务现在是什么样。

    成功的那条不返回——卡片上的 PDF 按钮就是结果，再挂一句"已存下"是噪音。
    失败/取消的**只在 `FAILED_CARD_TTL_SECONDS` 内返回**：刚失败的要让用户看到为什么
    没成，但过了就当它不存在、卡片回空（用户 2026-11-09，见那个常量）。

    代价：按时间倒序扫 job，**每篇都找到了就提前退出**，最多扫
    `_STATE_SCAN_LIMIT` 条（见那里的说明）。`now` 可注入，好测"失败到点消失"。
    """
    wanted = set(work_ids)
    states: dict[int, FulltextWorkState] = {}
    for scanned, job in enumerate(
        list_jobs(db, account_id=account_id, kind=JOB_KIND_FULLTEXT)
    ):
        if len(states) == len(wanted) or scanned >= _STATE_SCAN_LIMIT:
            break
        trace = _trace_for_job(db, job.id)
        if trace is None or trace.work_id not in wanted or trace.work_id in states:
            continue
        if job.status == "succeeded":
            # 占掉这一篇的位置（它就是"最近一次"），但不往外给——有 PDF 按钮了。
            states[trace.work_id] = None  # type: ignore[assignment]
            continue
        if job.status in ("failed", "cancelled") and (
            _seconds_since(job.updated_at, now) > FAILED_CARD_TTL_SECONDS
            or _existing_pdf_attachment_id(db, trace.work_id) is not None
        ):
            # 失败/取消：过了显示期限就和成功一样**占位但不往外给**（卡片回到
            # 空白，占位而不是 `continue` 不占，否则会继续往更旧的 job 上找，
            # 翻出一条更早的失败来显示，等于没清）。
            #
            # ★ 不等到过期也会清：耐心钟判了终态之后扩展才回传成功是个真实
            #   会发生的 race（见 `record_upload` 那条注释）——job 行可能还停在
            #   `failed/waited_too_long`，但字节已经真的在了，不该在 TTL 窗口内
            #   对用户显示一条已经不成立的失败。
            #
            # ★★ **这条 PDF 存在性检查只能用在"已经判定失败/取消"的分支里**，
            #   不能对 `running`/`blocked` 也生效（曾经这样写过、是真实 bug）：
            #   一篇已有旧 PDF 的文献手动重新抓取（`initiate_fulltext_download`
            #   的 `skip_if_has_pdf=False` 路径）期间，这里如果对非终态 job 也
            #   占位成 `None`，`initiate_fulltext_download` 自己的去重检查读到的
            #   就是"没有正在跑的 job"，于是允许第二个并发请求再次对同一篇文献
            #   启动抓取——正是那条去重检查本来要挡住的重复 job。
            states[trace.work_id] = None  # type: ignore[assignment]
            continue
        # trace 这里本来就查过了，顺手把最后一眼看到的那道关带上——卡片要靠它
        # 分辨"要你点一下"和"自动过关没成功"（见 `_captcha_label`）。
        last = _latest_observation(trace) or {}
        states[trace.work_id] = FulltextWorkState(
            work_id=trace.work_id,
            job_id=job.id,
            reason=job.reason or "",
            status=job.status,
            updated_at=job.updated_at.isoformat() if job.updated_at else "",
            challenge_type=last.get("challenge_type") or "",
            challenge_mode=last.get("challenge_mode") or "",
            observed_url=_safe_diagnostic_url(last.get("url")),
            trail=_recent_step_labels(trace),
        )
    return {work_id: state for work_id, state in states.items() if state is not None}


def history_for_work(
    db: Session, *, account_id: int, work_id: int, limit: int = 20
) -> tuple[FulltextWorkState, ...]:
    """这一篇**历次**取件任务，新的在前。给单篇视图的「取件历史」用。

    和 `latest_states_for_works` 的三点不同，每一点都是因为用途不同：

    1. **成功的也返回。** 那边是卡片上的一句状态字，成功了有 PDF 按钮摆着，
       再写一句"已存下"是噪音；这边是历史，"什么时候成的"正是要看的东西。
    2. **返回全部，不只最近一条。** "试了三次、前两次被 Cloudflare 挡住、
       第三次换代理成了"——这条线索只有列出来才看得见。
    3. 只问一篇，所以可以一直扫到 `limit` 条为止，不需要那边"每篇都找到就
       提前退出"的那套提前退出逻辑。

    代价仍然有界：按时间倒序扫 job，最多扫 `_STATE_SCAN_LIMIT` 条（见那里的
    说明），每条再查一次 trace。
    """
    entries: list[FulltextWorkState] = []
    for scanned, job in enumerate(list_jobs(db, account_id=account_id, kind=JOB_KIND_FULLTEXT)):
        if len(entries) >= limit or scanned >= _STATE_SCAN_LIMIT:
            break
        trace = _trace_for_job(db, job.id)
        if trace is None or trace.work_id != work_id:
            continue
        last = _latest_observation(trace) or {}
        entries.append(
            FulltextWorkState(
                work_id=work_id,
                job_id=job.id,
                reason=job.reason or "",
                status=job.status,
                updated_at=job.updated_at.isoformat() if job.updated_at else "",
                challenge_type=last.get("challenge_type") or "",
                challenge_mode=last.get("challenge_mode") or "",
                observed_url=_safe_diagnostic_url(last.get("url")),
            )
        )
    return tuple(entries)


def _is_actionable_url(url) -> bool:
    """这个 URL 还能拿去真的打开/下载吗？

    **trace 是会脱敏的。** `domain/traces.add_step` 把观察里 `url` 这类键当 URL
    处理、**整段丢掉 query**（`caps/redact` 的 URL_KEY_NAMES），因为 query 里
    常常带会话 id、一次性 token——落进数据库的诊断记录里是要命的。这条规则是对的，
    不能为了方便就去关掉它。

    但状态机**不能拿脱敏之后的 URL 去办事**：`https://…/btag758.pdf?token=<redacted>`
    拿去 fetch，出版商只会回一句 "Token provided is not valid"，而日志上看起来像是
    token 过期了——实测在这上面绕了一大圈。所以凡是从 trace 里取 URL 的地方都过
    这一关：带占位符的一律当"没有"，宁可退回文章页重新找，也不要拿个残的去试。
    """
    return bool(url) and PLACEHOLDER not in url


def _safe_diagnostic_url(url: str | None) -> str:
    """把观察里的地址变成能在失败卡片上露出来的诊断文本：只要 host+path，不要 query。

    和 `_is_actionable_url` 的分别：那边问"这条能拿去 fetch 吗"（必须是完整地址，
    带占位符就整条作废，宁可退回别处重拼）；这里问"这条能给人看一眼卡在哪个页面
    上吗"——砍掉 `?<redacted>` 之后剩下的 host+path 是真实地址（`caps/redact`
    只脱敏 query，见 `_latest_observed_url` 的说明），没有半条可用的理由不给看。
    拿不到 host（裸字符串、解析不出 netloc）就干脆不给，别往卡片上挂一句看不懂
    的半截字符串。
    """
    if not url:
        return ""
    path_only = url.split("?", 1)[0] if PLACEHOLDER in url else url
    if not path_only or PLACEHOLDER in path_only:
        return ""
    parts = urlsplit(path_only)
    return f"{parts.netloc}{parts.path}" if parts.netloc else ""


def _still_blocking(observation: dict) -> bool:
    """用户正在弄的那一页上，挡路的东西还在不在。

    只在 `awaiting_resume` 期间用。验证码/登录入口在，就是还没完事——不管页面上
    扫到了什么候选链接。Elsevier 的验证码挑战页（`.../craft/capi/cfts/init`，
    标题"Security verification"）自己页面里就嵌着"验证过了该跳去哪个 PDF"的
    候选链接（query 带 `ref=craft_challenge`），同时 `has_captcha` 也是 `True`：
    候选链接不能推翻验证码还在的事实，否则会把挑战页自带的候选链接误判成
    "已经通了"，关掉用户正在解的标签页重开一次，撞回同一道验证码，卡片上就是
    反复要求「去解决」。
    """
    return bool(
        observation.get("has_captcha")
        or observation.get("has_auth_prompt")
        or observation.get("has_password_field")
    )


def _resolved_source_url(trace) -> str | None:
    """这条 job 直取那一跳最终落地的地址——`trace.source_url` 的"解析版"。

    `trace.source_url` 永远是 `https://doi.org/<doi>`（或 PMID 摘要页）这种**入口**
    地址，不是出版商真正的文章地址。拿它直接去套代理模板 (`proxy_url`) 会拼出
    `<代理>/login?url=https://doi.org/<doi>`——而 doi.org 本身通常不在机构代理
    配置的"资源清单"里：代理认的是 www.neurology.org 这类**已订阅的出版商域名**，
    doi.org 的跳转多半落在清单之外，代理对清单外的域名不改写主机名，于是这条
    `login?url=` 转一圈之后还是停在**裸**的出版商域名上，没有变成
    `www-neurology-org.proxy.library.vanderbilt.edu` 那版。

    实测（work 1642，Neurology/Atypon）：job 反复在这个裸域名上撞 Cloudflare——
    而这台机器的数据中心 IP 在 Cloudflare 眼里显然比机构代理服务器的 IP 可疑得多，
    等了整整 5 分钟那道"Just a moment"都没放行；换一条确实走代理的地址（主机已经
    改写过），同一道题 1-2 分钟自己就过了。根因不是验证码解不开，是喂给代理模板
    的地址选错了，代理没能把它认成"该改写的那个"。

    直取那一跳（`crawlForPdf` 里 `visitPage(startUrl, ...)`）早就替我们把 doi.org
    解析完了——trace 里**最早**那一条 `observation` 记的就是解析出来的出版商地址
    （这里是 `www.neurology.org/doi/10.1212/WNL...`）。拿**这一条**去套代理模板，
    代理才认得出主机在它的资源清单里，能正确改写成代理域。

    只看最早那一条（不是 `_latest_observed_url` 的"最近"）：一旦换过代理，后面的
    观察记的就是代理域本身，拿代理域再去套一遍代理模板只会被 `proxy_url` 的防
    套娃判断挡掉退回 `None`，对调用方没有意义——这条 job 第一次直取落地的那个
    出版商地址，从头到尾都是对的目标，不随后面换没换代理而变。

    只要 host+path，不要 query：`domain/traces.add_step` 把 `url` 这个键当 URL
    脱敏（整段丢掉 query），落进数据库的是 `…/login?<redacted>` 这种带占位符的
    半截地址——host/path 不脱敏，砍掉 `?` 之后的部分就是真实、可信的（和
    `_safe_diagnostic_url`/`_latest_observed_url` 同一条判据），喂给 `proxy_url`
    拼登录地址完全够用（EZproxy 的 `login?url=` 只要认得出目标主机，不需要原始
    query）。
    """
    for step in trace.steps:
        if step.step_type != "observation":
            continue
        url = (step.observation or {}).get("url")
        if not url:
            continue
        path_only = url.split("?", 1)[0]
        if _is_actionable_url(path_only):
            return path_only
    return None


def _direct_proxy_url(url: str, template: str) -> str | None:
    """不经 `/login?url=` 那趟重定向，直接把主机名改写成代理域的形式。

    和 `extension/extract.js` 里 `reproxifiedUrl` 算法一样（故意保持一致：那边是
    扩展在**已经进了代理域**之后，给规则链下一跳接着套代理用的；这里是服务端在
    **压根还没进代理域**时，一步直接拼出代理会用的那个主机名）——都是"点换横杠、
    拼上代理域后缀"，EZproxy 的资源命名规矩本来就是这样
    （`academic-oup-com.<代理域>`、`www-neurology-org.<代理域>`，这次实测的那篇
    就是后者）。

    `/login?url=...` 这条路要走一遍 EZproxy 自己的重定向/SAML 握手才能落地，
    实测（work 1642，Neurology/Atypon）这一跳**不稳定**：同一条地址，发出去的
    请求有时候正确落在改写过主机名的那版，有时候又弹回裸域名——分不清是 EZproxy
    自己的哪一步出的岔子，但两头都不归我们管。直接拼出改写过的主机名跳过这一整段，
    只要浏览器 profile 里**已经有**代理会话（cookie 是代理那个域名自己发的，不是
    靠这次请求现挂的），访问改写过的主机名和访问裸域名一样是一次最朴素的 GET，
    没有重定向链可以半路走岔——实测这条路径这次一次都没失手过。

    代价是只在**已经有**有效会话时才管用；真要从零建立会话（第一次登录这个代理，
    或者会话已经过期）还是得走 `/login?url=` 那条、让 EZproxy 自己发起 SAML 握手。
    所以这里只是**换了优先顺序**：先试直拼的，不行再退回登录重定向那条
    （`_proxy_target_url` 里体现）。
    """
    if not url or not template or PROXY_PLACEHOLDER not in template:
        return None
    parsed = urlsplit(url)
    target_host = parsed.hostname or ""
    proxy_host = urlsplit(template if "//" in template else "https://" + template).hostname or ""
    if not target_host or not proxy_host:
        return None
    if _host_in_proxy_domain(target_host, template):
        return None  # 已经是代理域了，不用再改写
    netloc = target_host.replace(".", "-") + "." + proxy_host
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urlunsplit((parsed.scheme or "https", netloc, parsed.path, parsed.query, parsed.fragment))


def _proxy_target_url(trace, template: str) -> str | None:
    """套代理模板该拿哪个地址做目标——**整个模块唯一住处**，不能散着写。

    `proxy_url(trace.source_url, template)` 原来在好几处各自调用（决策树判断该不该
    换代理、`_is_same_login_request` 比对"问的是不是自己刚问过的那条"、真正下发给
    扩展的 `open_hidden` 命令），都拿 `trace.source_url` 当目标——四处散着写，改一处
    漏三处的那种形状（和 `_went_through_proxy` 当年的理由一样）。`_resolved_source_url`
    的说明里那条根因（doi.org 不在代理资源清单里）只要有一处仍拿 `trace.source_url`
    去套代理模板，这一处的"问的是哪条""落地在哪条"就会和其它几处各说各话，重新
    炸出同一类"复查代理、重爬直取"的自相矛盾。

    **先试直拼主机名（`_direct_proxy_url`），不行再退回 `/login?url=` 那条**——
    见 `_direct_proxy_url` 的说明，这是实测更稳的那条路，`/login?url=` 留着当
    建立会话用的后备，不是被取代。
    """
    base = _resolved_source_url(trace) or trace.source_url
    return _direct_proxy_url(base, template) or proxy_url(base, template)


def _current_target_url(db: Session, trace, account_id: int) -> str:
    """这条任务现在该爬哪个地址——**一条 job 一旦换到代理那条路，就一直走代理。**

    不能用 `_latest_observed_url`：代理地址带 query（`?url=…`），而 trace 是脱敏
    存的，取回来是 `…/login?<redacted>`，拿去 fetch 必然失败（见 `_is_actionable_url`）。
    所以按"有没有换过代理"这个事实重新拼一遍，不去读观察里的地址。

    两个地方都要用它，少一个就会出现"复查代理、重爬直取"这种自相矛盾（实测踩过）：

    - `awaiting_resume` 的复查：用户在代理登录页上登完，要去敲的是代理那条路；
    - `recheck` 之后的重爬：直取那条路本来就是被 Cloudflare 403 挡住才换的代理，
      人弄完了再退回去敲它，只会又判成"需要人机验证"，把用户绕回原地。
    """
    if _went_through_proxy(trace):
        return _proxy_target_url(trace, proxy_template(db, account_id)) or trace.source_url
    return trace.source_url


def _rechecks_since_resume(trace) -> int:
    """最后一次"把那一页开给人"之后，后台复查了多少次。

    数的是 `observation` 步，从尾往前数到**最后一个** `resume_opened` 为止——
    用户可能解完第一道关又撞上第二道、再点一次按钮，每一轮都该有自己的额度。
    找不到记号（老数据）就把整条 trace 的观察都算上，宁可早收手也不要无限打转。
    """
    count = 0
    for step in reversed(trace.steps):
        if step.step_type == _STEP_RESUME_OPENED:
            break
        if step.step_type == "observation":
            count += 1
    return count


def _latest_observed_url(trace) -> str | None:
    """扩展最近一次**看到**的地址——叫人动手的时候要弹的就是这一页。

    叫人动手的时候，最想给的是"卡住的那一页"，不一定是文章页：OUP 实测，文章页
    早就过了 Cloudflare，但 PDF 那个地址另有一道关卡，扩展会把标签页导航过去
    再观察。这时候还把 `trace.source_url`（文章页）顶给用户，就是叫人去看一个
    没有问题的页面。换过代理之后更要紧：挡住人的往往是代理**改写过主机名**之后
    落地的那一页（`www-sciencedirect-com.proxy.library.vanderbilt.edu/...`），
    不是裸的出版商地址——弹错了人根本看不到那道验证码。

    **只看最近这一次观察，不接着往回找更早那一次**（2026-11-09 实测踩中：早期
    实现是"往回翻历史找第一条没被脱敏的"，翻出的是换代理**之前**直取那一跳记下
    的地址——比掉回 `trace.source_url` 还糟，连代理都没走）。

    **query 会被脱敏，但 host/path 不会——所以只砍 query，不整条扔。**
    `caps/redact` 对 `url` 这个键名的值按 `keep="path"` 脱敏：scheme/host/path
    原样保留，只把 query 换成 `?<redacted>`（`caps/redact/service.redact_url`）。
    真实文章链接几乎都带 query（一次性 token 之类），尤其走过代理之后。砍掉那段
    `?<redacted>` 剩下的 host+path 是**真实、可信**的——人用它打开那一页看验证码，
    不是拿它去自动 fetch 字节（那需要完整 query，另一条分支会走
    `_current_target_url` 重新拼一条真能用的代理地址，不读这条）。
    2026-11-09 第一版图省事直接把带占位符的整条拒收、退到 `_current_target_url`
    的通用 `/login?url=...` 包法，实测会卡在代理自己的登录页上转不出来
    （job 4074：`resume_opened` 弹出 `.../login?url=https://doi.org/...`，
    之后两轮复查都还停在 `proxy.library.vanderbilt.edu/login`——没有重新走到
    改写过主机名的那一页，验证码也没再出现）。弹"卡住的那一页"本身，而不是
    让它重新跑一遍从登录开始的整条链路，才是对的。
    """
    if not trace.steps:
        return None
    url = (trace.steps[-1].observation or {}).get("url")
    if not url:
        return None
    if PLACEHOLDER not in url:
        return url
    path_only = url.split("?", 1)[0]
    return path_only if _is_actionable_url(path_only) else None


def _latest_observation(trace) -> dict | None:
    """最近一次观察的内容本身（判断挡路的是验证码还是登录）。"""
    for step in reversed(trace.steps):
        if step.observation:
            return step.observation
    return None


def _latest_pdf_candidate(trace) -> str | None:
    """最近一次观察里报上来的第一个 PDF 链接。

    候选存在 trace 的观察步骤里，不另开一张表：它本来就是"扩展在那个页面上
    看到了什么"的一部分，诊断的时候要和当时的 url/title 一起看才有意义。
    """
    for step in reversed(trace.steps):
        for link in (step.observation or {}).get("found_pdf_links") or ():
            if _is_actionable_url(link):
                return link
    return None


def _transition_if_not_terminal(db: Session, job_id: int, status: str, *, reason: str) -> None:
    """切状态之前先问一句"这条 job 是不是已经到终态了"。

    `transition` 不许从终态再往外切（没有回头箭），终态上硬调会抛
    `InvalidTransition`——而 job 被耐心钟判成终态（`waited_too_long`/
    `resume_timed_out`）之后，扩展那边不知道服务端已经放弃等它，仍然可能带着
    一个迟到的结果（成功的字节，或者一次校验失败）回传。这条判断原来只长在
    `record_upload` 成功那一个分支里，另外两个失败分支（trace 没了 / 校验不过）
    各自直接调 `transition`——同一条 race，只是被"迟到的是坏结果"这个方向
    触发，一样会抛 `InvalidTransition`，所以收进一个函数，三处共用。
    """
    job = get_job(db, job_id)
    if job.status not in TERMINAL_STATUSES:
        transition(db, job_id, status, reason=reason, allowed=FULLTEXT_TRANSITIONS)


def record_upload(
    db: Session, job_id: int, file_bytes: bytes, filename: str, blob_store, *, account_id: int
) -> int | None:
    """扩展带着用户登录态取到 PDF 之后回传——和上面那条自动流水线是两条
    不同的取件路径，但落盘这一段是一样的。

    返回挂上的那条附件 id，没挂上（校验不过 / 找不到 trace）时是 `None`。
    ★ 调用方要用它来做**后置改名**（见 `app/shell/naming.py`）：本模块不认识
    命名模板，和上面 `initiate_fulltext_download` 返回 `attachment_id` 是同一个
    理由。
    """
    from caps.fileprobe import FileProbeError, check_upload

    _require_owned(db, job_id, account_id)
    trace = _trace_for_job(db, job_id)
    if not trace:
        _transition_if_not_terminal(db, job_id, "failed", reason="trace_not_found")
        db.commit()
        return

    try:
        check_upload(file_bytes, max_bytes=MAX_PDF_BYTES, allowed_media_types=_PDF_MEDIA_TYPES)
    except FileProbeError as exc:
        finalize_trace(db, trace.id, final_status="failed", final_reason=str(exc)[:256])
        _transition_if_not_terminal(db, job_id, "failed", reason="validating")
        db.commit()
        return

    put_result = blob_store.put(file_bytes)
    #: `filename` 是扩展带回来的真实下载文件名，直接当名字也当原名。
    #: 模板改名同样是后置的——见上面那条取件路的说明。
    attachment = create_attachment(
        db,
        library_id=trace.library_id,
        work_id=trace.work_id,
        filename=filename,
        digest=put_result.digest,
        size=put_result.blob.size,
        content_type="application/pdf",
        role="main",
    )
    if _went_through_proxy(trace):
        # ★ **强证据，另一个方向**：经代理真取到了字节 = 这一刻代理会话是通的。
        #   写回同一个住处，于是**一篇取成就把批量那道闸打开了**，不必再让用户
        #   去设置页点一次「测一下代理」。
        #   `landed` 存落地主机名（这一栏对 download_proxy 存的就是主机名）。
        #
        # ★ 用 `_current_target_url` 而**不是** `~~_latest_observed_url~~`。后者
        #   2026-11-03 实跑错了一次（work 1215，Wiley）：那条 trace 是
        #   `resolving / resolving / observation / proxy_tried`——**观察步排在套代理
        #   之前**，于是"最近一次观察"是直取那一跳的 `alz-journals.onlinelibrary.wiley.com`，
        #   一个**不在代理域**的主机。而同一栏在 `ok=False` 方向表示的恰恰是"落地主机
        #   不在代理域所以判死"，于是一栏会有两个相反的意思。
        #   而且代理地址在 trace 里是脱敏存的（`…/login?<redacted>`），观察步**根本不
        #   可能**是代理那一跳——见 `_current_target_url` 的说明。这里已经在
        #   `_went_through_proxy` 为真的分支里，它必定拼出代理那条路的地址。
        landed = urlsplit(_current_target_url(db, trace, account_id)).hostname or ""
        _record_proxy_session_verdict(db, account_id, ok=True, landed=landed)
    finalize_trace(db, trace.id, final_status="succeeded")
    # ★ job 可能已经被耐心钟判成终态了（`expire_overdue_jobs` 判的
    #   `waited_too_long`/`resume_timed_out`）——扩展那边不知道服务端已经放弃
    #   等它，字节还是真取到了才回传。原来这里接的是一个兜底 `except Exception`，
    #   于是 `InvalidTransition` 被吞掉、回给扩展一句"failed"，而附件/trace
    #   在那之前已经 flush 过，请求收尾时照样 commit——实测抓到过这个结果：
    #   PDF 真的存上了，trace 也记着成功，但 job 行和卡片上显示的还是那条
    #   "等太久了"的旧终态，永远不会再变。`_transition_if_not_terminal` 提前
    #   判一下，终态就不碰 job 了（字节/trace 已经是对的），不终态才正常切到
    #   succeeded——避免这趟 race 再把一次真实的成功报成失败。
    _transition_if_not_terminal(db, job_id, "succeeded", reason="stored")
    db.commit()
    return attachment.id
