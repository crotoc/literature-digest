r"""Zotero 真实会写出的形状（照它官方 translator 的转义规则写的样例）。"""

import pytest

from caps.bibformats import (
    Person,
    Record,
    file_refs_of,
    keywords_of,
    parse_bibtex,
    parse_file_field,
    parse_ris,
    serialize_bibtex,
    with_keywords,
)
from caps.bibformats.latex import from_text, to_text


@pytest.mark.parametrize(("latex", "text"), [
    (r"Cells \& 50\% of x\_y", "Cells & 50% of x_y"),
    (r"p {\textless} 0.05", "p < 0.05"),
    (r"M{\"u}ller Garc{\'i}a \v{S}koda \c{C}a {\o} {\ss}", "Müller García Škoda Ça ø ß"),
    (r"{\'{\i}}", "í"),
    (r"\textit{In vivo} {CRISPR}", "In vivo CRISPR"),
    (r"one \{\vphantom{\}} brace", "one { brace"),
    (r"\cite{x} \unknown{y}", r"\citex \unknowny"),
])
def test_latex_becomes_plain_text(latex, text):
    assert to_text(latex) == text


@pytest.mark.parametrize("text", ["a & b_c 50% $5 #1", "p < 0.05 > x ~ y ^ z | \\ w", "{ only open", "} {", "{ok}", "中文 ü"])
def test_any_text_survives_a_round_trip_and_never_breaks_the_file(text):
    records = [Record(title=text, citekey="a", extra={"bibtex_type": "article"}), Record(title="next", citekey="b")]
    back = parse_bibtex(serialize_bibtex(records))
    assert [r.title for r in back] == [text, "next"]
    assert from_text(text).count("{") == from_text(text).count("}")


def test_written_text_uses_only_what_zotero_can_read_back():
    """Zotero 10 导入时不认 `{\\\\textless}`，标题里会留下命令名（实测）。"""
    assert from_text("p < 0.05 | a ~ b ^ c & d") == r"p < 0.05 | a \~{} b \^{} c \& d"


def test_biblatex_date_and_journaltitle():
    r = parse_bibtex("@article{a, title={T}, date={2021-03-04}, journaltitle={Cell}, number={7}}")[0]
    assert (r.year, r.month, r.day, r.container_title, r.issue) == (2021, 3, 4, "Cell", "7")


def test_authors_accents_and_institutions():
    r = parse_bibtex(r"@article{a, author={M{\"u}ller, Hans and {Barnes and Noble} and {\"O}z, {\c{C}}an}}")[0]
    assert r.authors == (Person("Müller", "Hans"), Person(literal="Barnes and Noble"), Person("Öz", "Çan"))


def test_institutions_are_still_institutions_after_a_round_trip():
    people = (Person(literal="World Health Organization"), Person(literal="Barnes and Noble"), Person("Wang", "An"))
    assert parse_bibtex(serialize_bibtex([Record(authors=people)]))[0].authors == people


def test_every_note_is_kept_and_pmid_is_found_in_extra():
    r = parse_bibtex("@article{a, note={PMID: 34069890 PMCID: PMC1}, annote={first}, annote={second}}")[0]
    assert r.pmid == "34069890"
    assert "first" in r.note and "second" in r.note


def test_keywords_are_decoded_and_written_back():
    r = parse_bibtex(r"@article{a, keywords={R\&D, Aging}}")[0]
    assert keywords_of(r) == ("R&D", "Aging")
    for fmt in ("bibtex", "ris", "csljson"):
        assert keywords_of(with_keywords(Record(), ["R&D", "Aging"], fmt)) == ("R&D", "Aging")


def test_ris_attachments_in_every_tag_but_not_links():
    text = ("TY  - JOUR\nTI  - T\nL1  - files/42/x.pdf\nL2  - files/43/i.html\nL4  - files/44/y.xlsx\n"
            "L1  - https://example.org/x.pdf\nL1  - internal-pdf://1/x.pdf\nL1  - doi:10.1/x\nER  - \n")
    assert [f.path for f in file_refs_of(parse_ris(text)[0])] == ["files/42/x.pdf", "files/43/i.html", "files/44/y.xlsx"]


def test_windows_paths_escaped_and_not():
    assert parse_file_field(r"PDF:D\:\\Papers\\x.pdf:application/pdf")[0].path == r"D:\Papers\x.pdf"
    assert parse_file_field(r"PDF:E:\some\x.pdf:application/pdf")[0].path == r"E:\some\x.pdf"
