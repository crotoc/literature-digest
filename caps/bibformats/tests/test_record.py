"""caps/bibformats 共享模型（record.py）单测。"""

from caps.bibformats.record import (
    Person,
    Record,
    first_author_sort_key,
    parse_person,
    split_pages,
)


class TestParsePerson:
    def test_family_comma_given(self):
        assert parse_person("Smith, John") == Person(family="Smith", given="John")

    def test_given_family_no_comma(self):
        assert parse_person("John Smith") == Person(given="John", family="Smith")

    def test_braced_literal_is_organization(self):
        assert parse_person("{World Health Organization}") == Person(
            literal="World Health Organization"
        )


class TestSplitPages:
    def test_range(self):
        assert split_pages("100-110") == ("100", "110")


# ── 按第一作者的姓排序 ───────────────────────────────────────────────────


def test_first_author_sort_key_uses_the_family_name_of_the_first_author():
    people = [Person(family="Hinton", given="Geoffrey"), Person(family="Aaronson", given="Z")]
    assert first_author_sort_key(people) == "hinton"


def test_first_author_sort_key_strips_accents():
    """Ångström 要排在 A 里，不是 Z 后面。

    不去变音符号的话顺序完全取决于数据库的 collation——SQLite 默认逐字节比，
    于是 Å(U+00C5) 比 z 还大。
    """
    assert first_author_sort_key([Person(family="Ångström")]) == "angstrom"
    assert first_author_sort_key([Person(family="Müller")]) == "muller"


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
