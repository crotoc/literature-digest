"""`_keyword_fts_query` 的边界输入——和旧的 `_safe_fts_query`（已删除，原来
处理的是用户整句自然语言问题）不同：这里每个输入是 AI 特意挑出来的一个
术语/说法，短语内部词序本身有意义，不能被拆散成独立 token 分别 OR。
"""

from domain.pdf_chunks import search
from features.ai_chat.service import _keyword_fts_query


def test_multi_word_phrase_stays_one_adjacent_phrase_not_separate_tokens():
    """"t-test" 不该被拆成 "t" OR "test" 分别匹配——那样任何同时含有这两个
    毫不相关的词的文本都会命中。整个 phrase 分词后用空格拼起来、当一个
    双引号包住的短语，要求词序相邻才算命中。"""
    assert _keyword_fts_query(["t-test"]) == '"t test"'
    assert _keyword_fts_query(["statistical significance"]) == '"statistical significance"'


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
