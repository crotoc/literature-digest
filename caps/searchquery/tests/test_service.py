"""caps/searchquery 的单测。

每一条钉的都是"用户真会打出来的东西"，不是凭想象列的边界：搜索框是一边想
一边打的地方，半截引号和孤零零的减号是常态。
"""

from caps.searchquery import MAX_TERMS, parse_query


def _texts(query):
    return [t.text for t in query.terms]


def test_quoted_text_is_one_phrase_term():
    query = parse_query('"spatial omics" atlas')
    assert _texts(query) == ["spatial omics", "atlas"]
    assert [t.phrase for t in query.terms] == [True, False]


def test_leading_dash_excludes():
    query = parse_query('mouse -human -"cell line"')
    assert [t.text for t in query.positive] == ["mouse"]
    assert [t.text for t in query.negative] == ["human", "cell line"]


def test_field_qualifiers():
    query = parse_query('title:graph author:"Wang F" year:2026')
    assert [(t.field, t.text) for t in query.terms] == [
        ("title", "graph"), ("author", "Wang F"), ("year", "2026"),
    ]


def test_an_unknown_field_is_searched_as_a_plain_word():
    """`foo:bar` 里 `foo` 不认识时**整串当普通词**，不是报错也不是吃掉冒号。

    用户打的可能本来就是带冒号的字符串（DOI、`10.1038/nature:xxx`）。
    页面靠 `ignored_fields` 提一句"这个字段名我不认识"。
    """
    query = parse_query("pdf:membrane")
    assert _texts(query) == ["pdf:membrane"]
    assert query.ignored_fields == ("pdf",)
    assert query.terms[0].field is None


def test_an_unclosed_quote_does_not_blow_up():
    query = parse_query('"spatial omics')
    assert _texts(query) == ['"spatial', "omics"]


def test_too_many_terms_are_truncated_not_rejected():
    """粘进来一整段摘要时截断，不是报错——几百条 AND 会把查询拖垮。"""
    query = parse_query(" ".join(f"w{i}" for i in range(MAX_TERMS + 10)))
    assert len(query.terms) == MAX_TERMS
