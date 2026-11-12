"""caps/bibformats 聚合/分发层（service.py）单测。"""

import pytest

from caps.bibformats import SUPPORTED_FORMATS, Record, UnsupportedFormat, keywords_of, parse, serialize


class TestParseDispatch:
    def test_ris(self):
        records = parse("ris", "TY  - JOUR\nTI  - X\nER  - \n")
        assert records[0].title == "X"

    def test_bibtex(self):
        records = parse("bibtex", "@article{x, title = {X}}")
        assert records[0].title == "X"

    def test_csljson(self):
        records = parse("csljson", '[{"id": "x", "title": "X"}]')
        assert records[0].title == "X"

    def test_unsupported_format_raises(self):
        with pytest.raises(UnsupportedFormat):
            parse("endnote-xml", "whatever")


class TestSerializeDispatch:
    def test_ris(self):
        out = serialize("ris", [Record(title="X")])
        assert "TI  - X" in out

    def test_bibtex(self):
        out = serialize("bibtex", [Record(title="X")])
        assert "title = {X}" in out

    def test_csljson(self):
        out = serialize("csljson", [Record(title="X")])
        assert '"title": "X"' in out

    def test_unsupported_format_raises(self):
        with pytest.raises(UnsupportedFormat):
            serialize("endnote-xml", [Record(title="X")])


class TestSupportedFormats:
    def test_exactly_three(self):
        assert SUPPORTED_FORMATS == {"ris", "bibtex", "csljson"}


# ── keywords_of ───────────────────────────────────────────────────────────
#
# 三个格式把关键词写在三个不同的 `extra` 键里，容器还不一样（RIS 是 list）。
# 这一组钉住「这条记录的关键词有哪些」只有一个答案。

class TestKeywordsOf:
    def test_bibtex_comma_separated(self):
        record = parse("bibtex", "@article{a, keywords = {crispr, gene editing}}")[0]
        assert keywords_of(record) == ("crispr", "gene editing")

    def test_ris_repeats_the_tag_so_extra_holds_a_list(self):
        text = "TY  - JOUR\nKW  - crispr\nKW  - gene editing\nER  -\n"
        record = parse("ris", text)[0]
        assert isinstance(record.extra["KW"], list)  # 容器确实不一样
        assert keywords_of(record) == ("crispr", "gene editing")

    def test_ris_with_a_single_keyword_gives_a_string_not_a_list(self):
        """★ RIS 解析器对"只出现一次的 tag"存字符串、出现多次才存 list
        （`extra[tag] = values if len(values) > 1 else values[0]`）。只测多个
        的话单个那条路就没人走过。
        """
        record = parse("ris", "TY  - JOUR\nKW  - crispr\nER  -\n")[0]
        assert isinstance(record.extra["KW"], str)
        assert keywords_of(record) == ("crispr",)

    def test_csljson_comma_separated(self):
        text = '[{"type":"article-journal","keyword":"crispr, gene editing"}]'
        record = parse("csljson", text)[0]
        assert keywords_of(record) == ("crispr", "gene editing")

    def test_semicolons_count_as_separators_too(self):
        """猜错的代价是把 `a; b` 当成一个标签，而那个标签谁也搜不到。"""
        record = parse("bibtex", "@article{a, keywords = {crispr; gene editing}}")[0]
        assert keywords_of(record) == ("crispr", "gene editing")

    def test_blanks_are_dropped_and_duplicates_collapse(self):
        record = parse("bibtex", "@article{a, keywords = {crispr, , crispr,  gene editing  }}")[0]
        assert keywords_of(record) == ("crispr", "gene editing")

    def test_no_keywords_at_all_gives_an_empty_tuple(self):
        record = parse("bibtex", "@article{a, title = {T}}")[0]
        assert keywords_of(record) == ()

    def test_case_is_left_alone(self):
        """★ 不在这里做大小写归一化：「算不算同一个标签」是另一个问题，答案
        在 `domain/tags.canonical_tag_key`。两边都归一化的话就有两个住处了。
        """
        record = parse("bibtex", "@article{a, keywords = {CRISPR, Single-Cell}}")[0]
        assert keywords_of(record) == ("CRISPR", "Single-Cell")
