import json

import httpx
import pytest

from features.command_planner import Plan, PlannerError, plan_command

COMMANDS = [
    {"name": "import", "level": "write", "help": "按 PMID 或标题建文献",
     "params": {"term": {"required": True, "help": "PMID 或标题"}}},
    {"name": "ls", "level": "read", "help": "列文献", "params": {"q": {"required": False, "help": "检索词"}}},
]
_RESOLVE = lambda host: ["93.184.216.34"]  # noqa: E731


def _transport(payload, *, captured=None):
    content = json.dumps(payload)

    def handler(request):
        if captured is not None:
            captured.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler)


def _plan(payload, messages=None, captured=None):
    return plan_command(
        messages or [{"role": "user", "content": "Some paper title"}], COMMANDS,
        provider="openai_compat", model="m", api_key="sk-secret",
        base_url="https://llm.example/v1", transport=_transport(payload, captured=captured), resolve=_RESOLVE,
    )


def test_run_plan_roundtrip_and_command_table_in_system_prompt():
    captured = []
    payload = {"action": "run", "cmd": "import", "params": {"term": "Some paper title"}, "say": "加入"}
    plan = _plan(payload, captured=captured)
    assert isinstance(plan, Plan)
    assert (plan.action, plan.cmd, plan.params) == ("run", "import", {"term": "Some paper title"})
    system = captured[0]["messages"][0]["content"]
    assert "- import [write]" in system and "term*" in system and "- ls [read]" in system


def test_reply_plan():
    plan = _plan({"action": "reply", "say": "你想加哪一篇？"})
    assert plan.action == "reply" and plan.say == "你想加哪一篇？" and plan.cmd is None


def test_run_without_cmd_is_error():
    with pytest.raises(PlannerError):
        _plan({"action": "run", "params": {}})


def test_key_is_redacted_from_say():
    plan = _plan({"action": "reply", "say": "key is sk-secret ok"})
    assert "sk-secret" not in plan.say


def test_llm_http_error_is_planner_error():
    bad = httpx.MockTransport(lambda r: httpx.Response(500, json={}))
    with pytest.raises(PlannerError):
        plan_command([{"role": "user", "content": "x"}], COMMANDS, provider="openai_compat", model="m",
                     api_key="k", base_url="https://llm.example/v1", transport=bad, resolve=_RESOLVE)


def test_unknown_provider():
    with pytest.raises(PlannerError):
        plan_command([], COMMANDS, provider="nope", model="m", api_key="k")


def test_invalid_json_is_retried_then_succeeds():
    replies = iter(["not json at all", '{"action": "run", "cmd": "ls", "params": {}} trailing junk',
                    json.dumps({"action": "reply", "say": "好"})])

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": next(replies)}}]})

    plan = plan_command([{"role": "user", "content": "x"}], COMMANDS, provider="openai_compat", model="m",
                        api_key="k", base_url="https://llm.example/v1",
                        transport=httpx.MockTransport(handler), resolve=_RESOLVE)
    assert plan.say == "好"


def test_gives_up_after_retries():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"content": "garbage"}}]})

    with pytest.raises(PlannerError):
        plan_command([{"role": "user", "content": "x"}], COMMANDS, provider="openai_compat", model="m",
                     api_key="k", base_url="https://llm.example/v1",
                     transport=httpx.MockTransport(handler), resolve=_RESOLVE)
    assert len(calls) == 3        # 1 次 + 2 次重试


def test_system_prompt_tells_model_plain_text_and_when_to_chat():
    captured = []
    _plan({"action": "reply", "say": "x"}, captured=captured)
    system = captured[0]["messages"][0]["content"]
    assert "纯文本" in system and "chat_start" in system and "hit_count" in system


def test_conversation_is_flattened_into_one_user_message():
    """DeepSeek JSON mode 对多轮「assistant JSON + 带 JSON 的命令结果」会输出一串空白——
    所以发给模型的永远是一条带标签的转写（真实环境验证过 8/8 正常）。"""
    captured = []
    _plan({"action": "reply", "say": "x"}, captured=captured, messages=[
        {"role": "user", "content": "导入这篇"},
        {"role": "assistant", "content": '{"action":"run","cmd":"import"}'},
        {"role": "user", "content": '[命令结果] import 成功：{"items": []}'},
    ])
    sent = captured[0]["messages"]
    assert [m["role"] for m in sent] == ["system", "user"]
    body = sent[1]["content"]
    order = [body.index(x) for x in ("【用户】导入这篇", "【你上一步的规划】", "【系统】[命令结果]")]
    assert order == sorted(order)
