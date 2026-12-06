"""`_keyword_fts_query` 的边界输入——和旧的 `_safe_fts_query`（已删除，原来
处理的是用户整句自然语言问题）不同：这里每个输入是 AI 特意挑出来的一个
术语/说法，短语内部词序本身有意义，不能被拆散成独立 token 分别 OR。
"""

from domain.pdf_chunks import search
from features.ai_chat.service import _keyword_fts_query


def test_empty_list_returns_none():
    assert _keyword_fts_query([]) is None
    assert _keyword_fts_query(["", "   ، 。！"]) is None


def test_single_word_phrase_is_quoted():
    assert _keyword_fts_query(["ANOVA"]) == '"ANOVA"'


def test_multi_word_phrase_stays_one_adjacent_phrase_not_separate_tokens():
    """"t-test" 不该被拆成 "t" OR "test" 分别匹配——那样任何同时含有这两个
    毫不相关的词的文本都会命中。整个 phrase 分词后用空格拼起来、当一个
    双引号包住的短语，要求词序相邻才算命中。"""
    assert _keyword_fts_query(["t-test"]) == '"t test"'
    assert _keyword_fts_query(["statistical significance"]) == '"statistical significance"'


def test_multiple_phrases_are_or_joined_for_coverage():
    """AI 给几个同义词/说法，靠 OR 把覆盖面铺开——这是覆盖面要求的落地。"""
    assert _keyword_fts_query(["t-test", "p-value", "ANOVA"]) == '"t test" OR "p value" OR "ANOVA"'


def test_dedupes_identical_phrases_after_tokenization():
    assert _keyword_fts_query(["t-test", "t-test"]) == '"t test"'


def test_boolean_keywords_inside_a_phrase_are_treated_as_plain_words():
    """"AND pathways" 这种短语本身含 FTS5 操作符关键字——分词之后这几个词
    只是短语里相邻的普通词，不会被当成布尔操作符解析。"""
    assert _keyword_fts_query(["AND pathways"]) == '"AND pathways"'


def test_phrase_with_only_punctuation_is_skipped_but_others_still_count():
    assert _keyword_fts_query(["   ", "baicalin"]) == '"baicalin"'


def test_chinese_and_english_mixed_phrase_splits_at_the_ascii_boundary():
    assert _keyword_fts_query(["baicalin对apoptosis的影响"]) == '"baicalin 对 apoptosis 的影响"'


def test_survives_real_fts5_search_with_tricky_phrases(db, indexed_work):
    """★ 光测字符串拼接本身不够——必须真的跑一遍 `domain.pdf_chunks.search`，
    确认这些边界输入不会让 SQLite 报 FTS5 语法错误。"""
    tricky_phrase_lists = [
        ["single-cell sequencing"],
        ["AND pathways", "OR NOT apoptosis"],
        ["colon: test (parens) * asterisk"],
        ["baicalin"],
    ]
    for phrases in tricky_phrase_lists:
        query = _keyword_fts_query(phrases)
        # 不抛异常就是这条测试的全部意义；命中与否不是这里关心的事。
        search(db, query, work_id=indexed_work)
