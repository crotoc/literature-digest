"""caps/proxylist 的单测。不碰磁盘以外的东西，不联网。"""

from caps.proxylist import (
    DEFAULT_LIMIT,
    PLACEHOLDER,
    Institution,
    institution_count,
    search_institutions,
)


def test_the_list_is_actually_loaded_and_big_enough():
    """清单掉了/抽坏了要当场看出来，不要等到搜不到东西才发现。"""
    assert institution_count() > 900


def test_every_row_has_a_name_and_a_placeholder():
    """★ 模板里没有 $@ 的话，那一条选了也拼不出地址——整表的不变式。"""
    for row in search_institutions("", limit=institution_count()):
        assert row.name, f"有一条没有名字：{row}"
        assert PLACEHOLDER in row.template, f"{row.name} 的模板里没有 {PLACEHOLDER}：{row.template}"


def test_finds_a_known_school_by_name():
    hits = search_institutions("vanderbilt")
    assert [h.name for h in hits] == ["Vanderbilt University"]
    assert hits[0].template == "http://proxy.library.vanderbilt.edu/login?url=$@"


def test_finds_a_school_by_its_abbreviation():
    """340 条带 alt 缩写，搜缩写也要命中。"""
    names = [h.name for h in search_institutions("caltech")]
    assert "California Institute of Technology" in names


def test_search_ignores_case():
    assert search_institutions("VANDERBILT")[0].name == "Vanderbilt University"


def test_search_ignores_accents():
    """★ 搜 `munchen` 要找得到 `München`——这是 _fold 那层归一化存在的理由。"""
    hits = search_institutions("munchen")
    assert any("nchen" in h.name for h in hits), [h.name for h in hits]


def test_a_name_prefix_hit_outranks_a_middle_hit():
    """★ 搜 cal 时以 California 开头的要排在「...of Catalonia」前面。"""
    hits = search_institutions("cal", limit=DEFAULT_LIMIT)
    assert hits, "一条都没搜到"
    assert hits[0].name.lower().startswith("cal"), hits[0].name


def test_an_empty_query_browses_instead_of_returning_nothing():
    """空 query 回前几条，不是空列表——一个点开就空白的选择框看不出它能搜。"""
    rows = search_institutions("", limit=5)
    assert len(rows) == 5
    assert all(isinstance(r, Institution) for r in rows)


def test_the_limit_is_respected_and_a_silly_limit_is_safe():
    assert len(search_institutions("university", limit=3)) == 3
    assert search_institutions("university", limit=0) == []
    assert search_institutions("university", limit=-5) == []


def test_a_query_that_matches_nothing_returns_nothing():
    assert search_institutions("zzzz-no-such-school-zzzz") == []
