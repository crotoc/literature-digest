import json

import httpx
import pytest

from caps.bibformats import Person
from domain.ai_reviews import (
    create_template,
    list_sections,
    list_templates,
    save_section_body,
)
from domain.jobs import claim_next_job, get_job, list_child_jobs
from domain.tags import create_tag, list_tags_for_work, list_work_tags, set_tag_enabled
from domain.works import create_work, list_provenance, update_work
from features.ai_enrichment import (
    JOB_KIND_BULK_ASSESS,
    NO_TEMPLATE_ERROR,
    AiEnrichmentError,
    compile_review_template,
    create_ai_profile,
    enqueue_bulk_review,
    review_work,
    run_bulk_review_job,
)

ACCOUNT = 1
#: `_profile` 用的那把假密钥。抽成常量是为了"payload 里不许有它"那条断言
#: 能真的比对，而不是另写一个字面量（两份必然漂）。
API_KEY = "sk-test"
_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _openai_transport(payload: dict):
    content = json.dumps(payload)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _error_transport(status_code: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": "nope"})

    return httpx.MockTransport(handler)


def _profile(db):
    return create_ai_profile(
        db, account_id=ACCOUNT, provider="openai_compat", name="p", model="gpt-4o-mini", api_key=API_KEY
    )


def _template(db, name, instruction="写点什么", **kwargs):
    return create_template(db, account_id=ACCOUNT, name=name, instruction=instruction, **kwargs)


def _payload(sections: dict, tags=None) -> dict:
    """模型该回什么样：`sections` 是 {模板 id 或 key: 正文}。"""
    return {
        "sections": [
            {"key": key if isinstance(key, str) else f"t{key}", "body": body}
            for key, body in sections.items()
        ],
        "tags": list(tags or []),
    }


def _review(db, library_id, work_id, profile, transport, **kwargs):
    return review_work(
        db, account_id=ACCOUNT, library_id=library_id, work_id=work_id,
        connection_id=profile.id, period="2026-10", transport=transport,
        resolve=_FAKE_RESOLVE, **kwargs,
    )


# ── 按模板点评 ───────────────────────────────────────────────────────────


def test_review_writes_one_section_per_selected_template(db, library_id):
    """★ 一次请求写出全部小节（用户 2026-10-20 要的就是这个），小节落在
    domain/ai_reviews 里（可以被用户改），整份结果再追加一条 provenance 当历史。"""
    work = create_work(db, library_id=library_id, title="Deep learning for neuro-oncology")
    update_work(db, work.id, authors=[Person(given="A", family="Smith")], year=2024)
    first = _template(db, "一句话结论")
    second = _template(db, "方法与数据")
    profile = _profile(db)

    result = _review(db, library_id, work.id, profile, _openai_transport(
        _payload({first.id: "它说 X 有用。", second.id: "小鼠，n=12。"}, tags=["deep-learning"])))

    assert [s.heading for s in result.sections] == ["一句话结论", "方法与数据"]
    assert [s.body for s in result.sections] == ["它说 X 有用。", "小鼠，n=12。"]
    assert result.skipped_headings == ()
    assert result.missing_headings == ()

    stored = list_sections(db, work_id=work.id)
    assert [s.heading for s in stored] == ["一句话结论", "方法与数据"]
    assert all(s.edited is False for s in stored)

    # 标签照常进 domain/tags（和手动打的标签完全一样）
    assert {t.name for t in list_tags_for_work(db, work.id)} == {"deep-learning"}

    # 历史仍然只追加
    provenance = list_provenance(db, work.id)
    assert len(provenance) == 1
    assert provenance[0].source == "ai_review"
    assert provenance[0].payload["sections"][0]["heading"] == "一句话结论"

    from domain.usage import get_usage

    assert get_usage(db, account_id=ACCOUNT, period="2026-10", kind="ai_enrichment") == 1


def test_reviewing_without_any_template_says_what_to_do_and_creates_nothing(db, library_id):
    """★ 一个模板都还没建 → 报错，而且**一行都不写库**。

    2026-10-21 之前这里会自动填一份"推荐模板"。那套跟着设置页那个按钮一起删了
    ——改成"自然语言描述 + AI 编译"之后它多余了，而且留着等于"界面上看不见、
    却会在背后往库里写三行"。

    这条同时钉住那句话**把下一步说出来**（去哪儿、填什么）：只说"没有模板"的话
    用户不知道该干什么，而这正好是他第一次点这个按钮的那一刻。

    `_error_transport(500)` 在这里根本不会被碰到，所以它顺带证明了"没发请求"。
    """
    work = create_work(db, library_id=library_id, title="T")
    profile = _profile(db)
    assert list_templates(db, account_id=ACCOUNT) == []

    with pytest.raises(AiEnrichmentError) as exc:
        _review(db, library_id, work.id, profile, _error_transport(500))

    assert str(exc.value) == NO_TEMPLATE_ERROR
    assert "设置页" in str(exc.value) and "AI 写要求" in str(exc.value)
    assert list_templates(db, account_id=ACCOUNT) == []


def test_a_section_the_user_edited_is_not_overwritten_by_default(db, library_id):
    """★ 用户改了半天的字被下一次点评悄悄盖掉是最糟的默认值——而"重新点评"这个
    动作本身看不出会有这个后果。跳过了哪几节要报出来。"""
    work = create_work(db, library_id=library_id, title="T")
    template = _template(db, "一句话结论")
    profile = _profile(db)
    _review(db, library_id, work.id, profile, _openai_transport(_payload({template.id: "模型第一版"})))
    section = list_sections(db, work_id=work.id)[0]
    save_section_body(db, section.id, body="我自己改的")

    result = _review(db, library_id, work.id, profile,
                     _openai_transport(_payload({template.id: "模型第二版"})))

    assert result.sections == ()
    assert result.skipped_headings == ("一句话结论",)
    assert list_sections(db, work_id=work.id)[0].body == "我自己改的"
    # 但模型这次写的那段仍然进了 provenance——以后想看"它当时怎么写的"只能从那儿找
    assert list_provenance(db, work.id)[0].payload["sections"][0]["body"] == "模型第二版"


def test_overwrite_edited_really_overwrites(db, library_id):
    work = create_work(db, library_id=library_id, title="T")
    template = _template(db, "一句话结论")
    profile = _profile(db)
    _review(db, library_id, work.id, profile, _openai_transport(_payload({template.id: "一版"})))
    save_section_body(db, list_sections(db, work_id=work.id)[0].id, body="我改的")

    result = _review(db, library_id, work.id, profile,
                     _openai_transport(_payload({template.id: "二版"})), overwrite_edited=True)

    assert result.skipped_headings == ()
    stored = list_sections(db, work_id=work.id)[0]
    assert stored.body == "二版"
    assert stored.edited is False      # 又回到"模型写的"


def test_review_rejects_work_from_another_library(db, library_id):
    from domain.libraries import create_library

    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    other_work = create_work(db, library_id=other_library_id, title="别的库里的文献")
    _template(db, "甲")
    profile = _profile(db)

    with pytest.raises(ValueError):
        review_work(
            db, account_id=ACCOUNT, library_id=library_id, work_id=other_work.id,
            connection_id=profile.id,
        )


def test_review_raises_ai_enrichment_error_on_llm_failure(db, library_id):
    work = create_work(db, library_id=library_id, title="A paper")
    _template(db, "甲")
    profile = _profile(db)

    with pytest.raises(AiEnrichmentError):
        _review(db, library_id, work.id, profile, _error_transport(401))


# ── 批量：排队 → 抢 → 跑 ───────────────────────────────────────────────────
#
# 2026-10-24 起批量点评由 `app/worker/` 跑（§10.2 那条"一切同步"的出路）。
# 这里**不 import `app.worker`**（feature 的测试不该依赖装配层），而是照 worker
# 的那三步自己走一遍：`enqueue_bulk_review` → `claim_next_job` →
# `run_bulk_review_job`。这样验到的就是真实顺序，而"worker 真的登记了这个 kind"
# 由 app/worker 自己的测试钉。


def _claim(db):
    """照 worker 那样把排好队的那条抢下来（queued → running）。"""
    claimed = claim_next_job(
        db, kinds=[JOB_KIND_BULK_ASSESS], worker_id="test-worker", lease_seconds=600
    )
    assert claimed is not None, "排了队却抢不到——是不是 kind 写错了"
    return claimed


def test_enqueueing_only_queues_and_runs_nothing(db, library_id):
    """★★ 「只排队，立刻返回」。

    排完队一篇都还没跑：状态是 `queued`、没有任何子 job、也没有任何点评小节。
    这正是路由那边能立刻把页面还给用户的理由。
    """
    work_id = create_work(db, library_id=library_id, title="A").id
    _template(db, "甲")
    profile = _profile(db)

    job = enqueue_bulk_review(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id],
        connection_id=profile.id,
    )

    assert job.status == "queued"
    assert job.counts == {"total": 1, "done": 0, "failed": 0}
    assert list_child_jobs(db, job.id) == []
    assert list_sections(db, work_id=work_id) == []


def test_the_payload_carries_everything_the_worker_needs(db, library_id):
    """★★ worker 只拿得到一条 job 行，所以重建那次调用要的东西必须都在 payload 里。

    刻意从**库里重新读出来**的那条 job 出发跑（不是 enqueue 的返回值），不然
    "参数其实是从调用方的局部变量里来的"这种漏会被测试自己盖住。
    """
    work_id = create_work(db, library_id=library_id, title="A").id
    template = _template(db, "甲")
    profile = _profile(db)

    queued = enqueue_bulk_review(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id],
        connection_id=profile.id, overwrite_edited=True, period="2026-10",
    )
    assert queued.payload == {
        "work_ids": [work_id],
        "connection_id": profile.id,
        "overwrite_edited": True,
        "period": "2026-10",
    }

    _claim(db)
    fresh = get_job(db, queued.id)          # ← worker 手上就是这个
    result = run_bulk_review_job(
        db, fresh, transport=_openai_transport(_payload({template.id: "x"})),
        resolve=_FAKE_RESOLVE,
    )
    assert result.job.status == "succeeded"
    assert [s.body for s in list_sections(db, work_id=work_id)] == ["x"]


def test_the_payload_never_holds_the_api_key(db, library_id):
    """★★ payload 存在 jobs 表里、明文。密钥在 `domain/connections` 里是加密的，
    抄进 payload 等于把它明文摊开——worker 自己去解就行。"""
    work_id = create_work(db, library_id=library_id, title="A").id
    _template(db, "甲")
    profile = _profile(db)

    job = enqueue_bulk_review(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id],
        connection_id=profile.id,
    )
    blob = repr(job.payload)
    assert API_KEY not in blob
    assert "api_key" not in blob and "key" not in blob


def test_bulk_review_isolates_per_item_failure(db, library_id):
    from domain.libraries import create_library

    good = create_work(db, library_id=library_id, title="good").id
    other_library_id = create_library(db, owner_account_id=ACCOUNT, name="另一个库").id
    bad = create_work(db, library_id=other_library_id, title="bad - 不属于这个库").id
    template = _template(db, "甲")
    profile = _profile(db)

    enqueue_bulk_review(
        db, account_id=ACCOUNT, library_id=library_id, work_ids=[good, bad],
        connection_id=profile.id, period="2026-10",
    )
    result = run_bulk_review_job(
        db, _claim(db), transport=_openai_transport(_payload({template.id: "x"})),
        resolve=_FAKE_RESOLVE,
    )

    assert result.job.status == "failed"
    assert result.job.counts == {"total": 2, "done": 1, "failed": 1}
    assert {o.work_id: o.status for o in result.outcomes} == {good: "done", bad: "failed"}
    failed_children = [c for c in list_child_jobs(db, result.job.id) if c.status == "failed"]
    assert len(failed_children) == 1
    assert "不属于这个库" in failed_children[0].reason


def test_enqueue_rejects_an_empty_selection_of_templates_before_any_job(db, library_id):
    """★ 模板一个都没勾中时整批直接拒，**不建 job**——建了就是 N 条内容一样的
    失败子 job，和"一个连接配置错误不该制造一整批失败"是同一条理由。

    ★ 而且这些校验**刻意留在排队这一步**（同步做）：排进队列再在十分钟后失败的
    话，用户看到的是一个莫名其妙失败的任务，而原因是他点之前就能改掉的那种。
    """
    from domain.jobs import list_jobs

    work_id = create_work(db, library_id=library_id, title="A").id
    _template(db, "有但没选", enabled=False)
    profile = _profile(db)

    with pytest.raises(AiEnrichmentError):
        enqueue_bulk_review(
            db, account_id=ACCOUNT, library_id=library_id, work_ids=[work_id],
            connection_id=profile.id,
        )

    assert list_jobs(db, account_id=ACCOUNT) == []


# ── AI 标签的语言（用户 2026-10-20 反馈的"一会儿中文一会儿英文"）──────────


def test_a_tag_that_only_differs_in_plural_form_reuses_the_existing_one(db, library_id):
    """用户 2026-12-03 反馈的那个：库里已经有 `biomarker`，批量打标签时模型
    吐 `biomarkers`，不该新建一个只差单复数的重复标签——这条批量任务本身是
    单线程顺序处理的（不是并发竞态，见 `run_bulk_tag_job` 的 docstring），
    真正原因是对齐逻辑只认大小写/连字符，不认单复数，`canonical_tag_key_aliases`
    补上了这一半。"""
    from domain.tags import create_tag
    from domain.tags import list_tags as list_all_tags

    create_tag(db, library_id=library_id, name="biomarker")
    work = create_work(db, library_id=library_id, title="T")
    template = _template(db, "甲")
    profile = _profile(db)

    result = _review(db, library_id, work.id, profile, _openai_transport(
        _payload({template.id: "x"}, tags=["biomarkers", "brand-new"])))

    assert result.tags == ("biomarker", "brand-new")
    assert sorted(t.name for t in list_all_tags(db, library_id=library_id)) == [
        "biomarker", "brand-new"
    ]


# ── 用自然语言描述编译出一份要求 ──────────────────────────────────────────


def test_compiling_writes_nothing_to_the_database(db):
    """★ 编译结果是**提案**：页面填进输入框，用户确认才存。

    这一条钉的就是"不落库"——和标签那两个 AI 提案按钮同一个产品选择。哪天有人
    顺手在这里加一句 `create_template`，这条测试会红。
    """
    profile = _profile(db)

    compile_review_template(
        db,
        connection_id=profile.id,
        name="随便",
        description="随便写点什么",
        transport=_openai_transport({"instruction": "要求"}),
        resolve=_FAKE_RESOLVE,
    )

    assert list_templates(db, account_id=ACCOUNT) == []


def test_review_marks_its_own_tags_as_coming_from_the_ai(db, library_id):
    """★ 全仓**只有这一处**传 `origin="ai"`。标签行本身和手动建的完全一样，
    区别只在这条关联上记着是谁贴的——于是卡片能标出来、"撤掉 AI 加的"能找到
    它们。"""
    work = create_work(db, library_id=library_id, title="A paper").id
    profile = _profile(db)
    template = _template(db, "速读")
    transport = _openai_transport(_payload({template.id: "一段话"}, tags=["crispr"]))

    _review(db, library_id, work, profile, transport)

    assert [t.name for t in list_tags_for_work(db, work)] == ["crispr"]
    assert {link.origin for link in list_work_tags(db, work)} == {"ai"}


# ── 停用的标签 AI 也不许打（2026-10-22，§46.9②）──────────────────────────


def test_the_ai_skips_a_tag_the_user_disabled(db, library_id):
    """★ 停用就是用户说过"别用它"，AI 命中了也要**跳过**。

    不是报错（那会让整次点评失败——其余几节写得好好的）；也不是启用回来
    （那等于让 AI 改掉一条用户的设置）。跳过，而且**不新建一个同名标签**
    ——`_align_tags` 在比对时刻意 `include_disabled=True`，看得见那一行才知道
    该跳过；看不见的话 `create_tag` 的同名幂等会把它接到那一行上，然后撞
    `TagDisabled`。
    """
    profile = _profile(db)
    template = _template(db, "一句话")
    work = create_work(db, library_id=library_id, title="T", authors=[Person(family="A")])
    disabled = create_tag(db, library_id=library_id, name="single-cell")
    set_tag_enabled(db, disabled.id, enabled=False)

    _review(
        db, library_id, work.id, profile,
        _openai_transport(_payload({template.id: "正文"}, tags=["single-cell", "genomics"])),
    )

    on_work = [t.name for t in list_tags_for_work(db, work.id, include_disabled=True)]
    assert "single-cell" not in on_work
    # 别的标签照旧打上——跳过的只有那一个
    assert "genomics" in on_work
