"""批量操作：一条分发路由。

`action` 决定调哪个 feature；分发器只泛化地认一个状态字符串——`"failed"`，
别的一概算成功，所以新 feature 的成功状态字符串可以任取。（原来还认
`"skipped"`，2026-10-30 批量取全文进 worker 之后那一档没有生产者了，见下面
数 `failed` 那一段的注释。）选区两种模式见 `batch_action_route` 自己的 docstring。

**两种回法**：默认 303 重定向回列表页（没有 JS 的那条路，一个字都没改）；
页面上的 JS 多带一个 `fragment=true`，这时回 JSON 并只换列表区和侧栏两块，
不整页刷新。分发器因此多了一个 `_done()` 收口——11 个 action × 6 条出口路径
各自判一次"要不要片段"的话，漏一条就是"某个操作还是会整页刷新"这种只能靠点
才发现的 bug。细节见 `app/pages/library/fragments.py`。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.pages.library.fragments import list_fragment_response
from app.pages.library.guards import (
    _require_library,
)
from app.pages.library.state import (
    ListState,
    _back_to_list,
    _back_to_list_with_error,
    _back_to_list_with_notice,
    list_state,
)
from app.shell.deps import (
    ai_llm_resolve,
    ai_llm_transport,
    blob_store,
    current_account,
    db,
)
from domain.accounts import AccountDTO
from domain.folders import FolderNotFound
from domain.tags import TagDisabled, TagGroupNotFound, TagNotFound
from features.ai_enrichment import (
    NO_AI_PROFILE_ERROR,
    AiEnrichmentError,
    default_ai_profile_id,
    enqueue_bulk_review,
    enqueue_bulk_tag,
)
from features.fulltext import enqueue_bulk_fulltext
from features.library_browse import resolve_selection
from features.metadata_lookup import REFRESH_SOURCES, enqueue_bulk_refresh_metadata
from features.organizing import (
    DUPLICATE_SCOPE_NOTE,
    bulk_add_tag,
    bulk_add_to_folder,
    bulk_duplicate,
    bulk_remove_ai_tags,
    bulk_remove_from_folder,
    bulk_remove_tag,
    bulk_restore,
    bulk_soft_delete,
    create_tag_and_apply,
    purge_works,
)

router = APIRouter()


BATCH_ACTIONS = (
    "add_tag", "remove_tag", "remove_ai_tags", "add_folder", "remove_folder", "delete", "restore",
    "purge", "ai_assess", "ai_tag", "fulltext", "refresh_metadata", "duplicate",
)


def _require_target_id(value: str, label: str) -> int:
    value = value.strip()
    if not value.isdigit():
        raise HTTPException(status_code=400, detail=f"没有选 {label}")
    return int(value)


@router.post("/l/{slug_and_id}/batch")
def batch_action_route(
    request: Request,
    slug_and_id: str,
    action: str = Form(...),
    # 页面上的 JS 带这个；没有 JS 的时候没人带，于是照旧 303 重定向
    fragment: bool = Form(False),
    work_ids: list[int] = Form([]),
    selection_mode: str = Form("explicit"),
    # 「全选所有筛选结果（N）」里那个 N 是页面上显示的 total，而 total 受
    # `state` 里每一个筛选条件影响；把整个 state 传进 `resolve_selection`，
    # 否则用户看到"全选所有筛选结果（3）"却对全库执行了批量操作。
    target_tag_id: str = Form(""),
    target_tag_name: str = Form(""),
    target_folder_id: str = Form(""),
    refresh_source: str = Form(""),
    confirm_purge: bool = Form(False),
    confirm_remove_ai_tags: bool = Form(False),
    state: ListState = Depends(list_state),
    account: AccountDTO | None = Depends(current_account),
    session=Depends(db),
    store=Depends(blob_store),
    transport=Depends(ai_llm_transport),
    resolve=Depends(ai_llm_resolve),
):
    """批量操作——两种选区（「两处已定」第 2 条）：

    - `selection_mode="explicit"`（默认）：`work_ids` 是页面上被勾中的
      checkbox 原样提交回来的。混进不属于这个库的 id 不需要在这一层单独
      挡——`features.organizing` 每个 `bulk_*` 函数内部的 `_check_work_scope`
      对每一项单独校验，校验失败只记一条 "failed" outcome、不中断其余
      项、不抛到这一层，和 `features/dedupe_review` 那次一样,是"feature
      自己已经做对了,页面层不需要再包一层"的情况。
    - `selection_mode="all_filtered"`：页面上"全选所有筛选结果"按钮把
      `work_ids` 换成当前的 `tag_ids`/`folder_id`/`view` 筛选条件，这一层
      调 `features.library_browse.resolve_selection` 在**同一个请求**里
      用一次查询把筛选条件展开成显式 id 列表——之后走的是和 explicit
      完全一样的代码路径，`bulk_*` 全程只认 id 列表，不需要认识筛选条件
      （和侧栏筛选那次强调的"id 不过浏览器"是同一条设计：这里 id 确实
      没经过浏览器，是在服务端当场展开的）。`resolve_selection` 展开出来
      的 id 已经保证属于这个库，不会再混进别库的 id。

    只有 `target_tag_id`/`target_folder_id` 本身不属于这个库时才是顶层
    直接抛 `ValueError`（这两个值只有一份，不是逐项校验），这一层需要
    接住。
    """
    if account is None:
        return RedirectResponse("/login", status_code=303)
    library_id = _require_library(session, account.id, slug_and_id)

    def _done(done_state: ListState, *, notice: str | None = None, error: str | None = None):
        """这条路由**唯一**的正常出口。

        每条出口都写一遍 `if fragment: ... else: ...` 的话，六条里漏一条就是
        "某个操作还是会整页刷新"——而那只能靠人去点才发现，测试里看不出来。
        所以收成一个。
        """
        if fragment:
            return list_fragment_response(
                request, session=session, account=account, slug_and_id=slug_and_id,
                library_id=library_id, state=done_state, notice=notice, error=error,
            )
        if error is not None:
            return _back_to_list_with_error(slug_and_id, done_state, error=error)
        if notice is not None:
            return _back_to_list_with_notice(slug_and_id, done_state, notice=notice)
        return _back_to_list(slug_and_id, done_state)

    if action not in BATCH_ACTIONS:
        raise HTTPException(status_code=400, detail=f"不认识的批量操作：{action!r}")

    if selection_mode == "all_filtered":
        try:
            work_ids = resolve_selection(
                session, library_id=library_id, mode="all_filtered",
                **state.scope,
            )
        except (
            ValueError,
            TagNotFound,
            TagGroupNotFound,
            FolderNotFound,
        ) as error_detail:
            # 报错的是筛选条件自己，带着它回去只会让列表页也 400
            return _done(state.without_filters(), error=str(error_detail))
    elif selection_mode != "explicit":
        raise HTTPException(status_code=400, detail=f"不认识的 selection_mode：{selection_mode!r}")

    if not work_ids:
        return _done(state, error="没有选中任何文献")

    try:
        if action == "add_tag":
            # 标签▾ 那个"一个框"既搜索也新建：搜到了就点列表里的三态行
            # （走 target_tag_id），搜不到就点底部的"新建标签"（走
            # target_tag_name）。按名字这条不需要新后端——
            # `create_tag_and_apply` 本来就收 work_ids 列表，批量语义
            # 已经在 features/tagging 里，页面层只是把名字转过去。
            if target_tag_name.strip():
                _, result = create_tag_and_apply(
                    session, account_id=account.id, library_id=library_id,
                    work_ids=work_ids, name=target_tag_name,
                )
            else:
                tag_id = _require_target_id(target_tag_id, "标签")
                result = bulk_add_tag(
                    session, account_id=account.id, library_id=library_id, work_ids=work_ids, tag_id=tag_id
                )
        elif action == "remove_tag":
            tag_id = _require_target_id(target_tag_id, "标签")
            result = bulk_remove_tag(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids, tag_id=tag_id)
        elif action == "remove_ai_tags":
            # §10.4「可撤销的不拦，不可撤销的拦」：摘掉关联没有回收站，而这个
            # 动作配上「全选所有筛选结果」可以一下打到整库，所以要勾确认。
            # 删到回收站那种不拦，是因为那条路本来就能 Restore。
            if not confirm_remove_ai_tags:
                return _done(state, error="撤掉 AI 加的标签需要先勾选确认，这个操作无法撤销")
            result = bulk_remove_ai_tags(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids
            )
        elif action == "add_folder":
            folder_id = _require_target_id(target_folder_id, "文件夹")
            result = bulk_add_to_folder(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids, folder_id=folder_id
            )
        elif action == "remove_folder":
            folder_id = _require_target_id(target_folder_id, "文件夹")
            result = bulk_remove_from_folder(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids, folder_id=folder_id
            )
        elif action == "delete":
            result = bulk_soft_delete(session, account_id=account.id, library_id=library_id, work_ids=work_ids)
        elif action == "restore":
            result = bulk_restore(session, account_id=account.id, library_id=library_id, work_ids=work_ids)
        elif action == "duplicate":
            # 和卡片 ⋯ 菜单里的「复制一份」走同一个
            # `features/organizing.duplicate_one_work`，复制范围只有一处定义。
            result = bulk_duplicate(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids
            )
        elif action == "ai_assess":
            connection_id = default_ai_profile_id(session, account_id=account.id)
            if connection_id is None:
                return _back_to_list_with_error(
                    slug_and_id, state,
                    error=NO_AI_PROFILE_ERROR,
                )
            # 和卡片上那个「AI 点评」走同一条路（按设置页选中的模板生成
            # 多个小节）——两个入口各一套提示词必然漂。
            #
            # ★ 2026-10-24 起这一条**只排队，立刻返回**，由 `app/worker/` 跑。
            #   它是全站第一条这么做的路径（§10.2 那条"一切同步"的出路）。
            #   配置校验仍然在这个请求里做，所以"没配 AI 连接""一个模板都没勾"
            #   这类错还是当场就报——排进队列再在十分钟后失败的话，用户看到的
            #   是一个莫名其妙失败的任务。
            #
            # ★ 它**不能走下面那段按 `result.outcomes` 数成败的收尾**：这会儿
            #   一篇都还没跑，outcomes 必然是空的，照那段走会报"0 篇成功"。
            #   所以这里自己返回。
            job = enqueue_bulk_review(
                session, account_id=account.id, library_id=library_id,
                work_ids=work_ids, connection_id=connection_id,
            )
            return _done(
                state,
                notice=(
                    f"已排队：{len(work_ids)} 篇交给后台跑了（任务 #{job.id}）。"
                    f"点评写好会自己出现在卡片的 🤖 里，这一页会每几秒刷一次进度。"
                ),
            )
        elif action == "ai_tag":
            # 和卡片上那个「AI 标签」走同一条路（按设置页选中的标签模板，
            # 一次请求综合全部角度），和上面 `ai_assess` 是**两个独立的
            # 批量入口**——理由同单篇那两个按钮：没有"顺带"关系，两边都要
            # 能单独跑。配置校验（没配 AI 连接 / 一个标签模板都没勾）同样
            # 当场报，不排队；同样只排队立刻返回，不走下面按 outcomes 数
            # 成败的收尾（这会儿一篇都还没跑）。
            connection_id = default_ai_profile_id(session, account_id=account.id)
            if connection_id is None:
                return _back_to_list_with_error(
                    slug_and_id, state,
                    error=NO_AI_PROFILE_ERROR,
                )
            job = enqueue_bulk_tag(
                session, account_id=account.id, library_id=library_id,
                work_ids=work_ids, connection_id=connection_id,
            )
            return _done(
                state,
                notice=(
                    f"已排队：{len(work_ids)} 篇交给后台打标签了（任务 #{job.id}）。"
                    f"打完会自己出现在标签里，这一页会每几秒刷一次进度。"
                ),
            )
        elif action == "fulltext":
            # 每篇 source_url 从已有 DOI/PMID 自动推导，没有可用标识符的
            # 文献记一条失败 outcome（不是中断整个批量）——和打标签/加
            # 文件夹那类瞬时批量不同，这是"长流程批量"：每篇一个独立的
            # fulltext job，失败的那几篇能单独看、单独重试。
            #
            # ★ 2026-10-30 起这一条**只排队，立刻返回**，由 `app/worker/` 跑
            #   （和「AI 点评所选」「补元数据」同一个形状）。在那之前整条流水线
            #   是在这个请求里同步跑完的：一篇要解析候选页、真下一个 PDF，几秒到
            #   几十秒，选 N 篇就阻塞 N × 几秒，而那段时间整段攥着 SQLite 的写锁
            #   （§12.2）；选太多还会撞反向代理的超时。当时没有后台 worker，所以
            #   只能同步；现在有了。
            #
            # ★ **批量不交给扩展**（2026-11-02 起，用户定）。以前这里会判「这个账号
            #   装没装扩展」、装了就让撞墙的那几篇停下来等人。取消的理由是用户的：
            #   登了机构 SSO 之后人机验证**仍然是一个一个的**，所以几百篇里撞墙的
            #   那些会变成几百条人工待办，而人不可能逐条处理。现在撞墙即失败，
            #   卡片上照旧显示「X 挡住了」，用户看到了自己再点一次批量就行
            #   （已有 PDF 记 `skipped`，所以重跑是幂等的）。
            #   **「等扩展」只剩单篇那条路**（`routes_fulltext.py`）。
            #
            # ★ **后置改名（§63）不在这里了**，跟着这条 job 走，由
            #   `app/worker/registry._run_bulk_fulltext` 做（那里也是 app 层，所以
            #   「跨 feature 的组合只住 app」这条没变）。留在这里的话它会在排队的
            #   瞬间对一批还不存在的附件跑一遍，一个都改不到，而且不报错。
            #
            # ★ 它**不能走下面那段按 `result.outcomes` 数成败的收尾**：这会儿一篇
            #   都还没跑，outcomes 必然是空的，照那段走会报"0 篇成功"。
            #
            # ★ **自动切批**（2026-11-02，用户定）：选多少篇都行，
            #   `enqueue_bulk_fulltext` 自己按 `FULLTEXT_BATCH_SIZE` 切成几条 job，
            #   回来的是**一串**。worker 一条跑完才跑下一条，所以 482 篇是 25 批
            #   依次跑，而不是一条会撞租约的巨型 job。这里**不自己算批数、不自己
            #   切**——「一次最多几篇」只住在 `features/fulltext` 那一个常量上。
            jobs = enqueue_bulk_fulltext(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids
            )
            # 每张卡片上那一小块状态由 `/fulltext/states` 轮询（§16.3），导航栏上
            # 那条「后台正在跑」由 `/activity` 轮询（2026-10-30 收口，见
            # `app/pages/activity`）。两条都在，所以这句话是实话。
            #
            # ★ 一批时不提批数（「分 1 批」是句废话），多批时报批数而不是把 25 个
            #   任务号全列出来——用户要知道的是"会分几次跑"，而单条任务号在横幅
            #   和 `/activity` 上都查得到。
            batched = "" if len(jobs) == 1 else f"分 {len(jobs)} 批依次跑，"
            return _done(
                state,
                notice=(
                    f"已排队：{len(work_ids)} 篇交给后台取全文了"
                    f"（{batched}任务 #{jobs[0].id} 起）。"
                    f"每张卡片上的状态会自己更新。"
                ),
            )
        elif action == "refresh_metadata":
            # ★ 2026-10-29 起这一条**只排队，立刻返回**，由 `app/worker/` 跑
            #   （和「AI 点评所选」同一个形状，那是 2026-10-24 立下的）。
            #   在那之前它是在这个请求里逐篇同步查完的：一篇一次外部查询、
            #   PubMed 侧还有 0.34s 的限流，选 50 篇就是十几秒，而这十几秒整段
            #   攥着 SQLite 的写锁——web 进程那边用户点任何要写库的东西都卡住
            #   （§12.2 记过这个真实事故）。当时没有后台 worker，所以只能同步；
            #   现在有了。
            #
            # ★ 「没选来源」这类一次性校验仍然**当场报**，不排队——十分钟后失败
            #   的那条 job 看起来莫名其妙，而原因是他点之前就能改掉的那种。
            #
            # ★ 它**不能走下面那段按 `result.outcomes` 数成败的收尾**：这会儿一篇
            #   都还没跑，outcomes 必然是空的，照那段走会报"0 篇成功"。
            #   所以这里自己返回（和 `ai_assess` 同一条理由）。
            if refresh_source not in REFRESH_SOURCES:
                raise ValueError("没有选补全元数据的来源（自动/Crossref/PubMed）")
            job = enqueue_bulk_refresh_metadata(
                session, account_id=account.id, library_id=library_id,
                source=refresh_source, work_ids=work_ids,
            )
            # ★ 2026-10-30 之前这里刻意**不**说"会自己刷"：批量点评那条有自己的
            #   轮询接口，补元数据这条没有，而承诺一个不存在的刷新比不承诺糟。
            #   现在 `/activity` 不认 kind（`app/pages/activity`），所以这条和别的
            #   后台任务一样会出现在导航栏的横幅上、跑完自己把列表换掉——这句话
            #   因此可以改成实话。**提示语和轮询能力是一对**，改一个要看另一个。
            return _done(
                state,
                notice=(
                    f"已排队：{len(work_ids)} 篇交给后台补元数据了（任务 #{job.id}）。"
                    f"跑完这一页会自己把补上的字段显示出来。"
                ),
            )
        else:  # "purge"
            if not confirm_purge:
                return _done(state, error="彻底删除需要先勾选确认，这个操作无法撤销")
            result = purge_works(
                session, account_id=account.id, library_id=library_id, work_ids=work_ids, blob_store=store
            )
    except (ValueError, TagDisabled, AiEnrichmentError) as error_detail:
        # ★★ 这个元组里**非 ValueError 的那几个**都是被一条一条加进来的，而每一条
        # 都对应一次用户点出来的 502。`AiEnrichmentError` 是 2026-10-24 加的
        # 第三条：一个点评模板都没建就点「AI 点评所选」，改之前**整站回 502**
        # （而卡片上那个单篇入口早就有一句人话，所以只有批量这个口是坏的）。
        #
        # 三次都是同一个形状——某个 feature 的一次性校验抛的是 `AppError` 的子类
        # 而不是 `ValueError`。所以这个写法是可疑的：真正对症的改法是直接接
        # `AppError`（这里 catch 的本来就全是"进逐项循环之前的一次性校验"）。
        # 没顺手改是因为那会把 `NotFound` 之类也一并变成提示条，波及面超出这一轮
        # ——但下一个人要是又来加第四条，就该改成 `AppError` 了。
        #
        # `TagDisabled`：选中几篇、点标签▾ 里一个已经停用的标签（那一屏 HTML
        # 可能是停用之前渲染的）。`bulk_add_tag` 在建 job **之前**就拒了，所以
        # 它跑到这个 except 块里来——它继承 `AppError` 不是 `ValueError`，不写
        # 进这个元组就是 500。
        # target_tag_id/target_folder_id 不属于这个库、或 refresh_metadata
        # 没选来源，才会走到这里——这些都是在 `_run_batch`/逐项循环之前
        # 就做的一次性校验，直接抛出。
        # `purge_works` 对"文献还没进回收站"的校验（`WorkNotInTrash`）发生
        # 在 `apply_one` 内部，`_run_batch` 自己会 catch 住（它继承
        # `AppError`，和逐项的 ValueError 走的是同一条 catch），变成一条
        # failed outcome，不会跑到这个 except 块——下面的 failed 计数
        # 分支才是处理它的地方，这里不需要也不应该单独接 WorkNotInTrash。
        return _done(state, error=str(error_detail))

    failed = sum(1 for outcome in result.outcomes if outcome.status == "failed")
    #: ★ 这里原来还数一档 `skipped`（"这篇已经有 PDF 了"/"已经有一条在跑的"），
    #: 并在提示里写「N 篇跳过（已经有 PDF 或者已经在下了）」。2026-10-30 批量取
    #: 全文进了 worker 之后，**`skipped` 这档在这条尾巴上没有生产者了**——
    #: `features/fulltext` 是全仓库唯一产出 `status="skipped"` 的地方，而它现在
    #: 只排队、走的是上面那个早返回。
    #:
    #: 所以那一档删掉，不留一个永远是 0 的计数和一句永远不会出现的提示
    #: （§39.J17：永远不会发生的分支和没有分支一样，只是更难看出来）。顺带：
    #: 那句提示里本来就写着 PDF，一句 **fulltext 专属**的话长在一段号称通用的
    #: 尾巴上——这正是它只服务那一条路的证据。
    #:
    #: 「跳过不是成功也不是失败」这个判断**没有消失，只是换了住处**：
    #:   - `features/fulltext` 的 job counts 里 `skipped` 和 `done` 分开记
    #:     （`test_bulk_counts_skipped_separately` 钉着）；
    #:   - 每张卡片自己的取件状态由 `/fulltext/states` 轮询出来，比一次性的提示条
    #:     留得更久。
    #: 哪天又有一条**同步**批量会产出 skipped，这一档要连着测试一起加回来。
    done = len(result.outcomes) - failed

    if failed:
        return _done(state, error=f"批量操作完成：{done} 篇成功，{failed} 篇失败")
    if action == "duplicate" and done:
        # 复制的范围（复制了标签/文件夹、没复制标识符和附件）必须说一句，和单篇
        # 那个入口一样——静默跳回去的话用户只看到篇数变多，不知道副本缺什么。
        return _done(state, notice=f"已复制 {done} 份（{DUPLICATE_SCOPE_NOTE}）")
    return _done(state)


# ── 批量点评的进度（给列表区顶上那一条做局部刷新）────────────────────────────
