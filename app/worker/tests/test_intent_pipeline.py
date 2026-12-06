"""`app/worker/intent_pipeline` 的测试。

不开真连接：discovery（crossref/pubmed）、relevance 判断（openai 兼容端点）、
Telegram 推送全部走同一个 `httpx.MockTransport`，按 URL 分发——这条流水线
本来就要在一次调用里跨三类外部服务，分开成三个 transport 反而测不出"同一个
`transport` 参数真的喂给了每一处"这件事。
"""

import json

import httpx
import pytest

from app.worker.intent_pipeline import (
    _format_message,
    enqueue_due_intents,
    enqueue_run_intent,
    run_intent_pipeline_job,
)
from domain.ai_reviews import create_template as create_review_template
from domain.ai_reviews import list_sections
from domain.ai_reviews import models as _ai_reviews_models  # noqa: F401
from domain.ai_tag_templates import create_template as create_tag_template
from domain.ai_tag_templates import models as _ai_tag_templates_models  # noqa: F401
from domain.connections import ConnectionNotFound
from domain.connections import models as _connections_models  # noqa: F401 — 注册进 Base.metadata
from domain.folders import list_folder_paths
from domain.folders import models as _folders_models  # noqa: F401
from domain.intents import (
    create_intent,
    create_intent_version,
    list_candidates,
    update_intent,
)
from domain.jobs import get_job
from domain.jobs import models as _jobs_models  # noqa: F401
from domain.libraries import create_library
from domain.libraries import models as _libraries_models  # noqa: F401
from domain.rooms import KIND_INTENT, set_room
from domain.rooms import models as _rooms_models  # noqa: F401
from domain.schedules import get_schedule, upsert_schedule
from domain.schedules import models as _schedules_models  # noqa: F401
from domain.tags import list_tags, list_tags_for_work
from domain.tags import models as _tags_models  # noqa: F401
from domain.works import get_work
from domain.works import models as _works_models  # noqa: F401
from features.ai_enrichment import create_ai_profile
from features.chat_delivery import add_telegram_destination
from features.discovery import IntentDisabled, NoReadyQuery
from infra.db import new_memory_session

ACCOUNT = 1
OTHER_ACCOUNT = 2
_FAKE_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def library_id(db):
    return create_library(db, owner_account_id=ACCOUNT, name="测试库").id


@pytest.fixture()
def connection_id(db, library_id):
    return create_ai_profile(
        db, account_id=ACCOUNT, provider="openai_compat", name="测试连接",
        model="gpt-4o-mini", api_key="sk-test",
    ).id


def _ready_intent(
    db, *, account_id=ACCOUNT, name="测试意图", question="CRISPR 体内递送的最新进展",
    search_kinds=("literature",),
):
    intent = create_intent(
        db, account_id=account_id, name=name, question_text=question, search_kinds=search_kinds,
    )
    create_intent_version(
        db, intent_id=intent.id, query_json={"query": "CRISPR in vivo delivery"}, source="ai",
    )
    return intent.id


def _crossref_message(doi: str, title: str) -> dict:
    return {
        "DOI": doi,
        "type": "journal-article",
        "title": [title],
        "author": [{"family": "Doe", "given": "Jane"}],
        "container-title": ["Nature"],
        "published-print": {"date-parts": [[2026, 1, 1]]},
        "URL": f"https://doi.org/{doi}",
    }


def _combined_transport(
    *, crossref_items=None, crossref_status=200, relevant_markers=(), telegram_ok=None,
    topic_tags=(), review_sections=(), reporter_projects=None,
):
    """`relevant_markers` 是一组字符串——候选标题里含有任意一个就判
    `relevant=true`，不含就 `relevant=false`。按内容分支而不是按调用顺序分支，
    这样测试不用依赖 `list_candidates` 的排序细节。

    `judge_relevance`（`relevant`/`reason`）、`tag_work`（`tags`）、
    `review_work`（`sections`）打的是同一个 `chat/completions` 端点，
    响应形状不一样——这里把三边都要的字段一起塞进同一份 JSON：Pydantic
    的 `BaseModel` 默认忽略多出来的字段，所以 `_RelevanceModel`/
    `_TagOnlyModel`/`_ReviewModel` 各自只认自己要的那部分，不用按请求
    内容分支伪装三种响应。`review_sections` 是一组 `{"key":..,"body":..}`，
    `key` 必须是 `f"t{template.id}"`（`review_work` 按这个对齐回模板）。"""
    crossref_items = crossref_items or []
    reporter_projects = reporter_projects or []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.crossref.org" in url:
            if crossref_status >= 400:
                return httpx.Response(crossref_status, json={"error": "nope"})
            message = {"items": crossref_items, "total-results": len(crossref_items)}
            return httpx.Response(200, json={"status": "ok", "message": message})
        if "esearch.fcgi" in url:
            return httpx.Response(200, json={"esearchresult": {"idlist": []}})
        if "esummary.fcgi" in url:
            return httpx.Response(200, json={"result": {"uids": []}})
        if "api.reporter.nih.gov" in url:
            return httpx.Response(200, json={"results": reporter_projects})
        if "chat/completions" in url:
            body = json.loads(request.content)
            prompt = body["messages"][-1]["content"]
            relevant = any(marker in prompt for marker in relevant_markers)
            payload = {
                "relevant": relevant, "reason": f"mock: relevant={relevant}",
                "tags": list(topic_tags), "sections": list(review_sections),
            }
            content = json.dumps(payload)
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
        if "api.telegram.org" in url:
            if telegram_ok is False:
                return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        raise AssertionError(f"unexpected url: {url}")

    return httpx.MockTransport(handler)


# ── 推送消息格式（hashtag / 文献库链接） ──────────────────────────────────


def test_as_hashtag_strips_spaces_and_punctuation():
    """用户反馈：标签带空格/连字符时，Telegram 不认得是 hashtag。"""
    import app.worker.intent_pipeline as module

    assert module._as_hashtag("lipid nanoparticle") == "#lipid_nanoparticle"
    assert module._as_hashtag("clinical-translation") == "#clinical_translation"
    assert module._as_hashtag("CRISPR") == "#CRISPR"
    assert module._as_hashtag("   ") == ""


def test_library_work_url_uses_public_base_url(monkeypatch):
    import app.worker.intent_pipeline as module
    from domain.libraries import LibraryDTO

    class _FakeSettings:
        public_base_url = "http://example.com:18002"

    monkeypatch.setattr(module, "settings", lambda: _FakeSettings())
    library = LibraryDTO(id=3, name="我的文库", created_at=None)

    url = module._library_work_url(library, 1425)

    assert url == "http://example.com:18002/l/我的文库-3/?work_id=1425"


def test_library_work_url_is_none_without_public_base_url(monkeypatch):
    import app.worker.intent_pipeline as module
    from domain.libraries import LibraryDTO

    class _FakeSettings:
        public_base_url = None

    monkeypatch.setattr(module, "settings", lambda: _FakeSettings())
    library = LibraryDTO(id=3, name="我的文库", created_at=None)

    assert module._library_work_url(library, 1425) is None


def test_format_message_includes_hashtags_and_library_link():
    import app.worker.intent_pipeline as module

    item = module.ImportedWork(
        work_id=1, title="A paper", url="https://doi.org/10.1/x", reason="很相关",
        tags=("lipid nanoparticle", "CRISPR"), library_url="http://example.com/l/x-3/?work_id=1",
    )

    text = module._format_message("我的意图", [item])

    assert "http://example.com/l/x-3/?work_id=1" in text
    assert "https://doi.org/10.1/x" in text
    assert "#lipid_nanoparticle" in text
    assert "#CRISPR" in text


def test_format_message_truncates_a_long_summary_section():
    """真实验证撞到过：`review_work` 写的正文是给卡片看的完整版，好几篇一起
    推送很容易把整条 Telegram 消息顶爆（400 Bad Request）。单节先截一刀。"""
    import app.worker.intent_pipeline as module

    long_body = "这篇论文的核心发现是" + "x" * 1000
    item = module.ImportedWork(
        work_id=1, title="A paper", url=None, reason="很相关",
        summary_sections=(module.SummarySection(heading="文章总结", body=long_body),),
    )

    text = module._format_message("我的意图", [item])

    assert len(text) < len(long_body)
    assert "…" in text


def test_format_message_truncates_a_long_citation():
    """真实账号里见过几百个作者的 GWAS consortium 论文——APA 把全部作者
    列出来，一条引用串就能有几千字，单篇就能把整条消息顶爆。"""
    import app.worker.intent_pipeline as module

    long_citation = "Smith J, " * 300 + "(2026). A paper. Nature."
    item = module.ImportedWork(
        work_id=1, title="A paper", url=None, reason="很相关", citation=long_citation,
    )

    text = module._format_message("我的意图", [item])

    assert len(text) < len(long_citation)
    assert "📚" in text and "…" in text


def test_format_message_truncates_the_whole_message_when_many_items_overflow():
    """单节截过了，篇数一多整条消息仍然可能超限——宁可整篇不放进这条消息，
    不能像以前那样对拼好的字符串硬切一刀（标题带 `<b>` 之后，硬切会把标签
    切断，导致 Telegram 连能解析的那部分都发不出来）。"""
    import app.worker.intent_pipeline as module

    items = [
        module.ImportedWork(
            work_id=i, title=f"Paper {i}" * 5, url=f"https://doi.org/10.1/{i}", reason="很相关" * 20,
            summary_sections=(module.SummarySection(heading="文章总结", body="内容" * 200),),
        )
        for i in range(20)
    ]

    text = module._format_message("我的意图", items)

    assert len(text) <= module._TELEGRAM_MAX_CHARS
    assert "因消息过长未显示" in text
    assert text.count("<b>") == text.count("</b>")


def test_format_message_escapes_html_in_external_metadata():
    """标题/理由/点评正文都是外部元数据——真实数据里见过标题原样带
    `<i>DPYD</i>` 这种 JATS 残留标签。消息要配 `parse_mode="HTML"` 发，
    不转义就会被当成（残缺的）HTML 解析，所以这几个字段必须转义；
    链接/hashtag 是程序自己拼的，不转义。"""
    import app.worker.intent_pipeline as module

    item = module.ImportedWork(
        work_id=1, title="A gene <i>DPYD</i> & friends", url=None, reason="涉及 <script> 标签",
        summary_sections=(module.SummarySection(heading="总结", body="A & B < C"),),
    )

    text = module._format_message("我的意图", [item])

    assert "<i>DPYD</i>" not in text
    assert "&lt;i&gt;DPYD&lt;/i&gt;" in text
    assert "<script>" not in text
    assert text.count("<b>") == text.count("</b>") == 1


# ── enqueue_run_intent ───────────────────────────────────────────────────


def test_enqueue_run_intent_creates_queued_job(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    assert job.status == "queued"
    assert job.payload == {"intent_id": intent_id, "connection_id": connection_id}


def test_enqueue_run_intent_rejects_foreign_intent(db, library_id, connection_id):
    intent_id = _ready_intent(db, account_id=OTHER_ACCOUNT)
    with pytest.raises(ValueError):
        enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)


def test_enqueue_run_intent_rejects_disabled_intent(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    update_intent(db, intent_id, enabled=False)
    with pytest.raises(IntentDisabled):
        enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)


def test_enqueue_run_intent_rejects_intent_without_ready_query(db, library_id, connection_id):
    intent = create_intent(db, account_id=ACCOUNT, name="没编译过", question_text="随便问")
    with pytest.raises(NoReadyQuery):
        enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent.id, connection_id=connection_id)


def test_enqueue_run_intent_rejects_bad_connection(db, library_id):
    intent_id = _ready_intent(db)
    with pytest.raises(ConnectionNotFound):
        enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=999999)


# ── run_intent_pipeline_job ──────────────────────────────────────────────


def test_pipeline_imports_relevant_and_dismisses_irrelevant(db, library_id, connection_id):
    intent_id = _ready_intent(db, name="我的意图")
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        crossref_items=[
            _crossref_message("10.1/keep", "Paper about KEEPME topic"),
            _crossref_message("10.1/drop", "Paper about DROPME topic"),
        ],
        relevant_markers=["KEEPME"],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.discovery_status == "succeeded"
    assert result.candidate_count == 2
    assert len(result.imported) == 1
    assert "KEEPME" in result.imported[0].title
    assert result.dismissed_count == 1
    assert result.failed_count == 0
    # 进度计数（cmd=job 轮询看的）也要反映判掉的那一条，不是只在导入成功
    # 那条路径上才更新
    assert get_job(db, job.id).counts == {"total": 2, "imported": 1, "dismissed": 1, "failed": 0}
    # 候选处理完就删，不留痕迹
    assert list_candidates(db, intent_id=intent_id) == []
    # 文件夹 + 标签都按 intent 名字建好了
    paths = [path for _folder, path in list_folder_paths(db, library_id=library_id)]
    assert "intent/我的意图" in paths
    tags = [tag.name for tag in list_tags(db, library_id=library_id)]
    assert "intent:我的意图" in tags
    # 没配标签模板/点评模板时，AI 主题打标签和 AI 点评都该跳过，不是报错——
    # 只有 intent 标签，没有别的 AI 标签混进来，摘要小节也是空的
    assert result.imported[0].tags == ()
    assert result.imported[0].summary_sections == ()
    assert tags == ["intent:我的意图"]


def test_pipeline_includes_a_real_formatted_citation(db, library_id, connection_id):
    """★ 用户要求：推送里加一行真实的引用格式——和 `cmd=cite`/文献卡片
    "复制引用"同一条 `cite_formatted`，不是另起一套假引用。"""
    intent_id = _ready_intent(db, name="我的意图")
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/keep", "Paper about KEEPME topic")],
        relevant_markers=["KEEPME"],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert len(result.imported) == 1
    citation = result.imported[0].citation
    assert citation and "Doe" in citation

    text = _format_message("我的意图", list(result.imported))
    assert "📚" in text
    assert "Doe" in text


def test_pipeline_imports_grant_candidates_as_grant_item_type(db, library_id, connection_id):
    """★ 用户要求"课题也能追"——`search_kinds=("grant",)` 的意图走的是
    NIH RePORTER 这条数据源，判相关之后落的 work 的 `item_type` 应该是
    `"grant"`，不是默认的 `journal_article`。整条链路（判相关→导入→
    归档打标签）和论文候选共用同一套代码，这里只钉"item_type 真的传过
    去了"。"""
    intent_id = _ready_intent(db, name="课题意图", search_kinds=("grant",))
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        reporter_projects=[{
            "appl_id": "555",
            "project_title": "A grant about KEEPME topic",
            "abstract_text": "An abstract.",
            "principal_investigators": [{"full_name": "Jane Doe"}],
            "project_detail_url": "https://reporter.nih.gov/project-details/555",
            "organization": {"org_name": "Some University"},
            "fiscal_year": 2026,
        }],
        relevant_markers=["KEEPME"],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.discovery_status == "succeeded"
    assert len(result.imported) == 1
    work = get_work(db, result.imported[0].work_id)
    assert work.item_type == "grant"
    assert work.title == "A grant about KEEPME topic"


def test_pipeline_applies_ai_topic_tags_when_template_configured(db, library_id, connection_id):
    """用户反馈补的：导入的文献除了固定的 `intent:<名字>` 标签，也该顺手
    打一轮账号配好的 AI 主题标签——和手动导入文献点"AI 打标签"是同一条
    现成路径（`features.ai_enrichment.tag_work`），不是另起一套。"""
    create_tag_template(db, account_id=ACCOUNT, name="主题", description="抽取论文的核心技术主题词")
    intent_id = _ready_intent(db, name="我的意图")
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/keep", "Paper about KEEPME topic")],
        relevant_markers=["KEEPME"],
        topic_tags=["CRISPR", "lipid nanoparticle"],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert len(result.imported) == 1
    work_id = result.imported[0].work_id
    assert set(result.imported[0].tags) == {"CRISPR", "lipid nanoparticle"}
    applied = {t.name for t in list_tags_for_work(db, work_id)}
    assert applied == {"intent:我的意图", "CRISPR", "lipid nanoparticle"}


def test_pipeline_populates_ai_summary_when_review_template_configured(db, library_id, connection_id):
    """用户反馈补的：卡片上那个按模板名字叫的 AI 点评小节（比如"文章总结"）
    也该被导入顺手填上——这正是用户说的"要用 aisummary 的模板那样子"，
    不是另起一个推送专用的摘要 schema。"""
    template = create_review_template(db, account_id=ACCOUNT, name="文章总结", description="写一段中文总结")
    intent_id = _ready_intent(db, name="我的意图")
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/keep", "Paper about KEEPME topic")],
        relevant_markers=["KEEPME"],
        review_sections=[{"key": f"t{template.id}", "body": "这篇论文做了XYZ，很值得一看。"}],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert len(result.imported) == 1
    work_id = result.imported[0].work_id
    sections = result.imported[0].summary_sections
    assert len(sections) == 1
    assert sections[0].heading == "文章总结"
    assert sections[0].body == "这篇论文做了XYZ，很值得一看。"
    # 真的写进了 domain/ai_reviews，不是只存在 ImportedWork 里
    persisted = list_sections(db, work_id=work_id)
    assert len(persisted) == 1
    assert persisted[0].body == "这篇论文做了XYZ，很值得一看。"
    # 推送消息正文里带上了这一节
    text = _format_message("我的意图", list(result.imported))
    assert "文章总结" in text
    assert "这篇论文做了XYZ，很值得一看。" in text


def test_pipeline_skips_delivery_when_nothing_imported(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/drop", "Paper about DROPME topic")],
        relevant_markers=["KEEPME"],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.imported == ()
    assert result.delivered is False


def test_pipeline_delivers_when_telegram_configured(db, library_id, connection_id):
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="12345", bot_token="bot-token")
    intent_id = _ready_intent(db, name="推送测试")
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/keep", "Paper about KEEPME topic")],
        relevant_markers=["KEEPME"],
    )

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.delivered is True


def test_pipeline_routes_push_to_the_intents_own_topic(db, library_id, connection_id):
    """intent 在这个目的地建过专属话题（`rooms`）的话，推送要
    发到那个具体话题，不是目的地自己配的默认话题——不同 intent 之间互不
    混在同一条消息流里。"""
    destination = add_telegram_destination(db, account_id=ACCOUNT, chat_id="12345", bot_token="bot-token")
    intent_id = _ready_intent(db, name="推送测试")
    set_room(db, ACCOUNT, KIND_INTENT, intent_id, destination.id, 555)
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    captured = {}
    base_transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/keep", "Paper about KEEPME topic")],
        relevant_markers=["KEEPME"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.telegram.org" in str(request.url):
            captured["body"] = json.loads(request.content)
        return base_transport.handle_request(request)

    transport = httpx.MockTransport(handler)

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.delivered is True
    assert captured["body"]["message_thread_id"] == 555


def test_pipeline_sends_telegram_message_with_html_parse_mode(db, library_id, connection_id):
    """标题加粗要配 `parse_mode="HTML"` 一起发——不传的话 Telegram 原样显示
    `<b>` 标签，不会真的变粗。"""
    add_telegram_destination(db, account_id=ACCOUNT, chat_id="12345", bot_token="bot-token")
    intent_id = _ready_intent(db, name="推送测试")
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    captured = {}
    base_transport = _combined_transport(
        crossref_items=[_crossref_message("10.1/keep", "Paper about KEEPME topic")],
        relevant_markers=["KEEPME"],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.telegram.org" in str(request.url):
            captured["body"] = json.loads(request.content)
        return base_transport.handle_request(request)

    transport = httpx.MockTransport(handler)

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.delivered is True
    assert captured["body"]["parse_mode"] == "HTML"
    assert "<b>" in captured["body"]["text"]


def test_pipeline_records_failed_discovery_without_raising(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)
    transport = _combined_transport(crossref_status=500)

    result = run_intent_pipeline_job(db, job, transport=transport, resolve=_FAKE_RESOLVE)

    assert result.discovery_status == "failed"
    assert result.candidate_count == 0
    assert result.imported == ()


def test_pipeline_does_not_pass_a_literal_none_resolve_to_run_discovery(
    db, library_id, connection_id, monkeypatch
):
    """回归测试：worker 生产路径就是 `handler.run(db, job)`——只给两个位置
    参数，`transport`/`resolve` 都落在这个函数自己的默认值 `None` 上。
    `run_discovery` 自己的 `resolve` 默认值是 `caps.httpfetch.default_resolve`
    （真实 DNS），不是 `None`——字面传一个 `resolve=None` 下去会把那个默认值
    顶掉，变成拿 `None` 当函数调用。2026-11-27 真实环境里撞到过一次
    （`TypeError: 'NoneType' object is not callable`），这里钉死"没给就不传"，
    不是"给了 None 也转发"。"""
    import app.worker.intent_pipeline as module

    captured = {}

    class _FakeRun:
        status = "succeeded"
        error = None
        id = 1

    def fake_run_discovery(db, *, account_id, intent_id, **kwargs):
        captured["kwargs"] = kwargs
        return _FakeRun()

    monkeypatch.setattr(module, "run_discovery", fake_run_discovery)
    monkeypatch.setattr(module, "list_candidates", lambda *a, **kw: [])

    intent_id = _ready_intent(db)
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)

    module.run_intent_pipeline_job(db, job)  # 不传 transport/resolve，和生产路径一样

    assert "resolve" not in captured["kwargs"], captured["kwargs"]


def test_pipeline_leaves_candidate_for_retry_when_relevance_judge_fails(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    job = enqueue_run_intent(db, account_id=ACCOUNT, intent_id=intent_id, connection_id=connection_id)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.crossref.org" in url:
            message = {"items": [_crossref_message("10.1/x", "Some paper")], "total-results": 1}
            return httpx.Response(200, json={"status": "ok", "message": message})
        if "esearch.fcgi" in url:
            return httpx.Response(200, json={"esearchresult": {"idlist": []}})
        if "chat/completions" in url:
            return httpx.Response(500, json={"error": "rate limited"})
        raise AssertionError(f"unexpected url: {url}")

    result = run_intent_pipeline_job(db, job, transport=httpx.MockTransport(handler), resolve=_FAKE_RESOLVE)

    assert result.failed_count == 1
    assert result.imported == ()
    # 没判完的候选留着，下一轮/重试还能再处理
    assert len(list_candidates(db, intent_id=intent_id)) == 1


# ── enqueue_due_intents ──────────────────────────────────────────────────


def test_enqueue_due_intents_enqueues_and_marks_run(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent", target_id=intent_id, cron="* * * * *")

    jobs = enqueue_due_intents(db)

    assert len(jobs) == 1
    assert jobs[0].status == "queued"
    schedule = get_schedule(db, target_kind="intent", target_id=intent_id)
    assert schedule.last_run_at is not None


def test_enqueue_due_intents_skips_account_without_ai_profile_but_marks_run(db, library_id):
    intent_id = _ready_intent(db)
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent", target_id=intent_id, cron="* * * * *")

    jobs = enqueue_due_intents(db)

    assert jobs == []
    schedule = get_schedule(db, target_kind="intent", target_id=intent_id)
    assert schedule.last_run_at is not None


def test_enqueue_due_intents_skips_disabled_intent_but_marks_run(db, library_id, connection_id):
    intent_id = _ready_intent(db)
    update_intent(db, intent_id, enabled=False)
    upsert_schedule(db, account_id=ACCOUNT, target_kind="intent", target_id=intent_id, cron="* * * * *")

    jobs = enqueue_due_intents(db)

    assert jobs == []
    schedule = get_schedule(db, target_kind="intent", target_id=intent_id)
    assert schedule.last_run_at is not None


def test_enqueue_due_intents_ignores_other_target_kind(db):
    upsert_schedule(db, account_id=ACCOUNT, target_kind="report", target_id=999, cron="* * * * *")
    assert enqueue_due_intents(db) == []
