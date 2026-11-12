"""caps/bibformats 共享模型（record.py）单测。"""

from caps.bibformats.record import (
    Person,
    Record,
    first_author_sort_key,
    format_person,
    join_pages,
    parse_person,
    split_pages,
)


class TestParsePerson:
    def test_family_comma_given(self):
        assert parse_person("Smith, John") == Person(family="Smith", given="John")

    def test_given_family_no_comma(self):
        assert parse_person("John Smith") == Person(given="John", family="Smith")

    def test_multi_word_given_name(self):
        assert parse_person("John van der Berg") == Person(given="John van der", family="Berg")

    def test_braced_literal_is_organization(self):
        assert parse_person("{World Health Organization}") == Person(
            literal="World Health Organization"
        )

    def test_single_word_no_comma_is_literal(self):
        assert parse_person("Prince") == Person(literal="Prince")

    def test_strips_whitespace(self):
        assert parse_person("  Smith ,  John  ") == Person(family="Smith", given="John")

    def test_empty_string(self):
        assert parse_person("") == Person(literal="")

    def test_comma_with_empty_given(self):
        assert parse_person("Smith,") == Person(family="Smith", given=None)


class TestFormatPerson:
    def test_family_given(self):
        assert format_person(Person(family="Smith", given="John")) == "Smith, John"

    def test_literal_preferred_over_split_fields(self):
        assert format_person(Person(literal="Org Name")) == "Org Name"

    def test_family_only(self):
        assert format_person(Person(family="Smith")) == "Smith"

    def test_given_only(self):
        assert format_person(Person(given="John")) == "John"

    def test_round_trip_family_given(self):
        person = parse_person("Smith, John")
        assert format_person(person) == "Smith, John"


class TestSplitPages:
    def test_range(self):
        assert split_pages("100-110") == ("100", "110")

    def test_single_page(self):
        assert split_pages("100") == ("100", None)

    def test_none(self):
        assert split_pages(None) == (None, None)

    def test_empty_string(self):
        assert split_pages("") == (None, None)

    def test_strips_whitespace(self):
        assert split_pages(" 100 - 110 ") == ("100", "110")


class TestJoinPages:
    def test_both(self):
        assert join_pages("100", "110") == "100-110"

    def test_start_only(self):
        assert join_pages("100", None) == "100"

    def test_end_only(self):
        assert join_pages(None, "110") == "110"

    def test_neither(self):
        assert join_pages(None, None) is None

    def test_round_trip(self):
        start, end = split_pages("100-110")
        assert join_pages(start, end) == "100-110"


class TestRecordDefaults:
    def test_default_item_type(self):
        from caps.bibformats.record import Record

        assert Record().item_type == "journal_article"

    def test_default_authors_empty_tuple(self):
        from caps.bibformats.record import Record

        assert Record().authors == ()

    def test_extra_defaults_to_empty_dict_not_shared(self):
        from caps.bibformats.record import Record

        a = Record()
        b = Record()
        assert a.extra == {} and b.extra == {}
        assert a.extra is not b.extra

    def test_is_frozen(self):
        import pytest

        from caps.bibformats.record import Record

        record = Record(title="x")
        with pytest.raises(AttributeError):
            record.title = "y"


# ── 按第一作者的姓排序 ───────────────────────────────────────────────────


def test_first_author_sort_key_uses_the_family_name_of_the_first_author():
    people = [Person(family="Hinton", given="Geoffrey"), Person(family="Aaronson", given="Z")]
    assert first_author_sort_key(people) == "hinton"


def test_first_author_sort_key_is_case_insensitive():
    assert first_author_sort_key([Person(family="VAN DIJK")]) == "van dijk"


def test_first_author_sort_key_strips_accents():
    """Ångström 要排在 A 里，不是 Z 后面。

    不去变音符号的话顺序完全取决于数据库的 collation——SQLite 默认逐字节比，
    于是 Å(U+00C5) 比 z 还大。
    """
    assert first_author_sort_key([Person(family="Ångström")]) == "angstrom"
    assert first_author_sort_key([Person(family="Müller")]) == "muller"


def test_first_author_sort_key_falls_back_to_literal_for_institutions():
    """机构作者没有姓，整串就是排序依据。"""
    assert first_author_sort_key([Person(literal="World Health Organization")]) == (
        "world health organization"
    )


def test_first_author_sort_key_falls_back_to_given_when_there_is_no_family():
    """只有名没有姓的（RIS 里真的有）。用它总比甩到列表尽头好。"""
    assert first_author_sort_key([Person(given="Prince")]) == "prince"


def test_first_author_sort_key_is_empty_without_authors():
    """空串在升序里排最前面——"不知道作者"不该假装排在某个字母里。"""
    assert first_author_sort_key([]) == ""
    assert first_author_sort_key([Person()]) == ""


# ── 期刊全称 / 访问日期在三种格式里的往返 ───────────────────────────────
#
# 统一规则：**短名可以退回用全称；全称只在明确知道时才有值。**


def test_ris_splits_the_abbreviated_and_full_journal_name():
    from caps.bibformats import parse_ris

    record = parse_ris(
        "TY  - JOUR\nTI  - T\nJO  - Nat Neurosci\nJF  - Nature Neuroscience\n"
        "Y2  - 2026-10-19\nER  -\n"
    )[0]

    assert record.container_title == "Nat Neurosci"
    assert record.container_title_full == "Nature Neuroscience"
    assert record.accessed_date == "2026-10-19"


def test_ris_with_only_a_full_name_keeps_behaving_as_before():
    """只有 JF 的文件：短名退回用它，和加这个字段之前的行为一样。"""
    from caps.bibformats import parse_ris

    record = parse_ris("TY  - JOUR\nTI  - T\nJF  - Nature Neuroscience\nER  -\n")[0]

    assert record.container_title == "Nature Neuroscience"
    assert record.container_title_full == "Nature Neuroscience"


def test_ris_round_trip_keeps_both_names_and_the_access_date():
    from caps.bibformats import parse_ris, serialize_ris

    original = Record(
        title="T", container_title="Nat Neurosci",
        container_title_full="Nature Neuroscience", accessed_date="2026-10",
    )

    again = parse_ris(serialize_ris([original]))[0]

    assert again.container_title == "Nat Neurosci"
    assert again.container_title_full == "Nature Neuroscience"
    assert again.accessed_date == "2026-10"


def test_csljson_maps_container_title_to_the_full_name():
    """CSL 的 container-title 是全称、container-title-short 是缩写。"""
    from caps.bibformats import parse_csljson

    record = parse_csljson(
        '[{"id":"x","type":"article-journal","container-title":"Nature Neuroscience",'
        '"container-title-short":"Nat Neurosci","accessed":{"raw":"2026-10-19"}}]'
    )[0]

    assert record.container_title_full == "Nature Neuroscience"
    assert record.container_title == "Nat Neurosci"
    assert record.accessed_date == "2026-10-19"


def test_csljson_reads_accessed_date_parts_too():
    from caps.bibformats import parse_csljson

    record = parse_csljson(
        '[{"id":"x","type":"webpage","accessed":{"date-parts":[[2026,10,19]]}}]'
    )[0]

    assert record.accessed_date == "2026-10-19"


def test_csljson_round_trip_keeps_both_names():
    from caps.bibformats import parse_csljson, serialize_csljson

    original = Record(
        title="T", container_title="Nat Neurosci",
        container_title_full="Nature Neuroscience", accessed_date="2026-10-19",
    )

    again = parse_csljson(serialize_csljson([original]))[0]

    assert (again.container_title, again.container_title_full) == (
        "Nat Neurosci", "Nature Neuroscience",
    )
    assert again.accessed_date == "2026-10-19"


def test_bibtex_has_no_short_long_split_so_journal_gets_the_full_name():
    """BibTeX 的 journal 会被 bst 原样排版，大多数样式期望拼全的刊名。"""
    from caps.bibformats import parse_bibtex, serialize_bibtex

    text = serialize_bibtex([
        Record(citekey="k", title="T", container_title="Nat Neurosci",
               container_title_full="Nature Neuroscience", accessed_date="2026-10-19")
    ])

    assert "journal = {Nature Neuroscience}" in text
    assert "urldate = {2026-10-19}" in text
    # 读回来只进短名——BibTeX 不区分，不假装知道它是哪一种
    again = parse_bibtex(text)[0]
    assert again.container_title == "Nature Neuroscience"
    assert again.container_title_full is None
    assert again.accessed_date == "2026-10-19"
