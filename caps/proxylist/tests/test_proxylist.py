"""caps/proxylist 的单测。不碰磁盘以外的东西，不联网。"""

from caps.proxylist import (
    PLACEHOLDER,
    institution_count,
    search_institutions,
)


def test_every_row_has_a_name_and_a_placeholder():
    """★ 模板里没有 $@ 的话，那一条选了也拼不出地址——整表的不变式。"""
    for row in search_institutions("", limit=institution_count()):
        assert row.name, f"有一条没有名字：{row}"
        assert PLACEHOLDER in row.template, f"{row.name} 的模板里没有 {PLACEHOLDER}：{row.template}"


def test_finds_a_known_school_by_name():
    hits = search_institutions("vanderbilt")
    assert [h.name for h in hits] == ["Vanderbilt University"]
    assert hits[0].template == "http://proxy.library.vanderbilt.edu/login?url=$@"


def test_search_ignores_accents():
    """★ 搜 `munchen` 要找得到 `München`——这是 _fold 那层归一化存在的理由。"""
    hits = search_institutions("munchen")
    assert any("nchen" in h.name for h in hits), [h.name for h in hits]


def test_a_query_that_matches_nothing_returns_nothing():
    assert search_institutions("zzzz-no-such-school-zzzz") == []
