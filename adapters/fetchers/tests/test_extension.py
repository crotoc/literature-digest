"""adapters/fetchers/extension 单测：分发、命令、异步句柄。"""

from adapters.fetchers.extension import Candidate, dispatch


def test_dispatch_idempotent():
    """多次 dispatch 同一候选生成不同 handle。"""
    candidate = Candidate(
        url="https://example.com/paper",
        kind="article_page",
        source="generic_html",
        priority=4,
    )
    r1 = dispatch(candidate)
    r2 = dispatch(candidate)
    assert r1.handle != r2.handle
