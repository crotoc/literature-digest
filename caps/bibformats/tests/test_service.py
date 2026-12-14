"""caps/bibformats 聚合/分发层（service.py）单测。"""

import pytest

from caps.bibformats import Record, UnsupportedFormat, keywords_of, parse, serialize


class TestParseDispatch:

    def test_unsupported_format_raises(self):
        with pytest.raises(UnsupportedFormat):
            parse("endnote-xml", "whatever")


class TestSerializeDispatch:

    def test_unsupported_format_raises(self):
        with pytest.raises(UnsupportedFormat):
            serialize("endnote-xml", [Record(title="X")])


# ── keywords_of ───────────────────────────────────────────────────────────
#
# 三个格式把关键词写在三个不同的 `extra` 键里，容器还不一样（RIS 是 list）。
# 这一组钉住「这条记录的关键词有哪些」只有一个答案。

class TestKeywordsOf:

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

    def test_blanks_are_dropped_and_duplicates_collapse(self):
        record = parse("bibtex", "@article{a, keywords = {crispr, , crispr,  gene editing  }}")[0]
        assert keywords_of(record) == ("crispr", "gene editing")


def test_naming_firstauthor_drops_trailing_initials():
    """旧数据/没拆开的作者是 `Chen K`，文件名里只要姓；多词姓和机构名不能被误伤。"""
    from caps.bibformats import Person, Record
    from caps.bibformats.service import naming_values

    def first(person):
        return naming_values(Record(item_type="journal_article", title="t", authors=(person,)))["firstauthor"]

    assert first(Person(family="Chen K")) == "Chen"
    assert first(Person(literal="Smith JA")) == "Smith"
    assert first(Person(family="Van Der Berg JK")) == "Van Der Berg"
    assert first(Person(family="Chen")) == "Chen"
    assert first(Person(literal="WHO")) == "WHO"
    assert first(Person(literal="Lancet Neurology Commission")) == "Lancet Neurology Commission"
