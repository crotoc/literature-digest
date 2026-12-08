"""caps/citation 单测。不建库、不联网。"""

import pytest

from caps.bibformats import Person, Record
from caps.citation import (
    InvalidCitekey,
    UnknownStyle,
    generate_bibtex_key,
    latex_cite,
    render_apa,
    render_citation,
    render_vancouver,
)

SAMPLE = Record(
    title="A Great Paper",
    authors=(Person(family="Smith", given="John"), Person(family="Doe", given="Jane")),
    year=2019,
    container_title="Nature",
    volume="567",
    issue="7748",
    pages="100-110",
    doi="10.1038/s41586-019-1234-5",
)


class TestRenderApa:
    def test_full_record(self):
        out = render_apa(SAMPLE)
        assert out == (
            "Smith, J., & Doe, J. (2019). A Great Paper. Nature, 567(7748), "
            "100-110. https://doi.org/10.1038/s41586-019-1234-5"
        )

    def test_no_authors_no_year(self):
        record = Record(title="Mystery")
        assert render_apa(record) == "(n.d.). Mystery."


class TestRenderVancouver:
    def test_full_record(self):
        out = render_vancouver(SAMPLE)
        assert out == "Smith J, Doe J. A Great Paper. Nature. 2019;567(7748):100-110."

    def test_more_than_six_authors_truncated_with_et_al(self):
        authors = tuple(Person(family=f"Author{i}", given="X") for i in range(8))
        record = Record(title="T", authors=authors)
        out = render_vancouver(record)
        assert out.startswith("Author0 X, Author1 X, Author2 X, Author3 X, Author4 X, Author5 X, et al.")


class TestRenderCitationDispatch:

    def test_unknown_style_raises(self):
        with pytest.raises(UnknownStyle):
            render_citation(SAMPLE, "mla")


class TestGenerateBibtexKey:
    def test_basic(self):
        assert generate_bibtex_key(SAMPLE) == "smith2019great"

    def test_unicode_family_name_preserved(self):
        record = Record(title="Paper", authors=(Person(family="穆勒", given="J"),), year=2019)
        key = generate_bibtex_key(record)
        assert key.startswith("穆勒2019")

    def test_multiple_collisions_increment_suffix(self):
        base = generate_bibtex_key(SAMPLE)
        key = generate_bibtex_key(SAMPLE, existing_keys={base, f"{base}a", f"{base}b"})
        assert key == f"{base}c"


class TestLatexCite:

    def test_multiple_keys_as_list(self):
        assert latex_cite(["a2019", "b2020"]) == "\\cite{a2019,b2020}"

    def test_key_with_brace_raises(self):
        with pytest.raises(InvalidCitekey):
            latex_cite("smith{2019}")

    def test_key_with_backslash_raises(self):
        with pytest.raises(InvalidCitekey):
            latex_cite("smith\\2019")


# ── 期刊短名 / 全称 + 访问日期 ──────────────────────────────────────────


def test_apa_spells_the_journal_name_out_and_vancouver_abbreviates_it():
    """同一条记录，APA 要全称、Vancouver 要缩写——这就是拆两个字段的理由。"""
    record = Record(
        title="A Paper", authors=(Person(family="Smith", given="J"),), year=2020,
        container_title="Nat Neurosci", container_title_full="Nature Neuroscience",
    )

    assert "Nature Neuroscience" in render_citation(record, style="apa")
    assert "Nat Neurosci" in render_citation(record, style="vancouver")
    assert "Nature Neuroscience" not in render_citation(record, style="vancouver")


def test_apa_writes_the_retrieval_date_for_a_url_without_a_doi():
    record = Record(
        title="A Web Page", year=None, url="https://example.org/x", accessed_date="2026-10-19"
    )

    text = render_citation(record, style="apa")

    assert "Retrieved 2026-10-19, from https://example.org/x" in text
