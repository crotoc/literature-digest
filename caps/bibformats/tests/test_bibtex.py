"""caps/bibformats BibTeX 解析/序列化单测。"""

from caps.bibformats.parsers.bibtex import (
    format_file_field,
    parse_bibtex,
    parse_file_field,
    serialize_bibtex,
)
from caps.bibformats.record import FileRef, Person, Record

SAMPLE_ARTICLE = """@article{smith2019great,
  author = {Smith, John and Doe, Jane},
  title = {A Great Paper},
  journal = {Nature},
  year = {2019},
  month = {5},
  volume = {567},
  number = {7748},
  pages = {100--110},
  publisher = {Nature Publishing Group},
  doi = {10.1038/s41586-019-1234-5},
  issn = {1476-4687},
  url = {https://example.com/paper},
  abstract = {This is the abstract.},
  language = {en},
  note = {A note.}
}
"""


class TestParseBibtexBasic:
    def test_parses_single_entry(self):
        assert len(parse_bibtex(SAMPLE_ARTICLE)) == 1

    def test_citekey(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].citekey == "smith2019great"

    def test_item_type(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].item_type == "journal_article"

    def test_authors_split_on_and(self):
        record = parse_bibtex(SAMPLE_ARTICLE)[0]
        assert record.authors == (
            Person(family="Smith", given="John"),
            Person(family="Doe", given="Jane"),
        )

    def test_title(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].title == "A Great Paper"

    def test_container_title_from_journal(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].container_title == "Nature"

    def test_year(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].year == 2019

    def test_month_numeric(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].month == 5

    def test_volume_and_issue(self):
        record = parse_bibtex(SAMPLE_ARTICLE)[0]
        assert record.volume == "567"
        assert record.issue == "7748"

    def test_pages_double_dash_normalized(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].pages == "100-110"

    def test_publisher(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].publisher == "Nature Publishing Group"

    def test_doi(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].doi == "10.1038/s41586-019-1234-5"

    def test_issn(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].issn == "1476-4687"

    def test_url(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].url == "https://example.com/paper"

    def test_abstract(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].abstract == "This is the abstract."

    def test_language(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].language == "en"

    def test_note(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].note == "A note."

    def test_bibtex_type_preserved_in_extra(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].extra["bibtex_type"] == "article"


class TestParseBibtexNameHeuristics:
    def test_organization_author_braced(self):
        text = "@misc{x, author = {{World Health Organization}}, title = {Y}}"
        record = parse_bibtex(text)[0]
        assert record.authors == (Person(literal="World Health Organization"),)

    def test_single_author_no_and(self):
        text = "@misc{x, author = {Smith, John}}"
        record = parse_bibtex(text)[0]
        assert record.authors == (Person(family="Smith", given="John"),)


class TestParseBibtexMonthNames:
    def test_three_letter_abbreviation(self):
        text = "@article{x, month = {jan}}"
        assert parse_bibtex(text)[0].month == 1

    def test_full_name(self):
        text = "@article{x, month = {december}}"
        assert parse_bibtex(text)[0].month == 12

    def test_unrecognized_month_is_none(self):
        text = "@article{x, month = {whenever}}"
        assert parse_bibtex(text)[0].month is None


class TestParseBibtexEntryTypes:
    def test_book(self):
        assert parse_bibtex("@book{x, title={T}}")[0].item_type == "book"

    def test_inproceedings(self):
        assert parse_bibtex("@inproceedings{x, title={T}}")[0].item_type == "conference_paper"

    def test_phdthesis(self):
        assert parse_bibtex("@phdthesis{x, title={T}}")[0].item_type == "thesis"

    def test_techreport(self):
        assert parse_bibtex("@techreport{x, title={T}}")[0].item_type == "report"

    def test_unpublished(self):
        assert parse_bibtex("@unpublished{x, title={T}}")[0].item_type == "preprint"

    def test_misc_falls_back_to_webpage(self):
        assert parse_bibtex("@misc{x, title={T}}")[0].item_type == "webpage"

    def test_booktitle_used_for_inproceedings(self):
        text = "@inproceedings{x, booktitle = {Proceedings of Something}}"
        assert parse_bibtex(text)[0].container_title == "Proceedings of Something"

    def test_thesis_school_becomes_publisher(self):
        text = "@phdthesis{x, school = {MIT}}"
        assert parse_bibtex(text)[0].publisher == "MIT"


class TestParseBibtexMultipleEntries:
    def test_two_entries(self):
        text = SAMPLE_ARTICLE + "\n" + SAMPLE_ARTICLE.replace("smith2019great", "smith2019other")
        records = parse_bibtex(text)
        assert len(records) == 2
        assert records[0].citekey == "smith2019great"
        assert records[1].citekey == "smith2019other"

    def test_string_entries_skipped(self):
        text = '@string{nature = "Nature"}\n' + SAMPLE_ARTICLE
        records = parse_bibtex(text)
        assert len(records) == 1

    def test_comment_entries_skipped(self):
        text = "@comment{this is a comment}\n" + SAMPLE_ARTICLE
        records = parse_bibtex(text)
        assert len(records) == 1


class TestParseBibtexEdgeCases:
    def test_empty_string_returns_empty_list(self):
        assert parse_bibtex("") == []

    def test_whitespace_only_returns_empty_list(self):
        assert parse_bibtex("   \n  ") == []

    def test_quoted_value_instead_of_braces(self):
        text = '@article{x, title = "Quoted Title"}'
        assert parse_bibtex(text)[0].title == "Quoted Title"

    def test_case_protection_braces_are_stripped_from_text_fields(self):
        """★ 这条替掉了原来的 `test_nested_braces_preserved_as_literal_text`（它断言
        `{AI}` 原样留着）——**标准是故意改的，不是测试写错了**。

        `{...}` 在 BibTeX 里是**大小写保护指令**（告诉排版器「别把 AI
        转成小写」），不是标题的一部分。而 Zotero 给**每个缩写**都套一层，
        所以不脱的话几乎每条 Zotero 标题都会带着排版语法进用户的库里
        （2026-10-26 实测），而那些字符会一路跟到卡片标题、引用、文件名。
        """
        text = "@article{x, title = {A Study of {AI} Models}, journal = {Nature {Neuroscience}}}"
        record = parse_bibtex(text)[0]
        assert record.title == "A Study of AI Models"
        assert record.container_title == "Nature Neuroscience"

    def test_stripping_protection_does_not_touch_authors_or_extra(self):
        """★ 两处豁免，每一处脱了都会真的弄坏东西：

        - `author`：`parse_person` 正是靠 `{...}` 认**机构作者**的。先脱的话
          `{World Health Organization}` 会被当成一个叫 Organization 的人。
        - `extra`：那半边的契约是「按原名原样留着」。Zotero 的
          `file = {...}` 里是**zip 内的真实路径**，动了就配不上附件了。
        """
        text = (
            "@article{x, author = {{World Health Organization}}, "
            "file = {Full Text PDF:files/42/a {b}.pdf:application/pdf}}"
        )
        record = parse_bibtex(text)[0]
        assert record.authors == (Person(literal="World Health Organization"),)
        assert record.extra["file"] == "Full Text PDF:files/42/a {b}.pdf:application/pdf"

    def test_escaped_braces_survive(self):
        r"""转义过的真花括号（`\{`）原样两个字符留着：改成裸的 `{`
        会让「解析再序列化回 BibTeX」吐出一个不配对的括号。
        """
        text = r"@article{x, title = {A \{literal\} brace}}"
        assert parse_bibtex(text)[0].title == r"A \{literal\} brace"

    def test_comma_inside_braced_field_not_split(self):
        text = "@article{x, author = {Smith, John}, title = {T}}"
        record = parse_bibtex(text)[0]
        assert record.authors == (Person(family="Smith", given="John"),)
        assert record.title == "T"

    def test_unmapped_field_preserved_in_extra(self):
        text = "@article{x, address = {Somewhere}}"
        record = parse_bibtex(text)[0]
        assert record.extra["address"] == "Somewhere"

    def test_unknown_entry_type_falls_back_to_journal_article(self):
        text = "@weirdtype{x, title = {T}}"
        record = parse_bibtex(text)[0]
        assert record.item_type == "journal_article"
        assert record.extra["bibtex_type"] == "weirdtype"


class TestSerializeBibtex:
    def test_round_trip_basic_fields(self):
        records = parse_bibtex(SAMPLE_ARTICLE)
        reparsed = parse_bibtex(serialize_bibtex(records))
        assert reparsed == records

    def test_serialize_empty_list(self):
        assert serialize_bibtex([]) == ""

    def test_output_has_entry_type_and_citekey(self):
        record = Record(item_type="journal_article", citekey="key1", title="X")
        out = serialize_bibtex([record])
        assert out.startswith("@article{key1,")

    def test_missing_citekey_falls_back_to_placeholder(self):
        record = Record(title="X")
        out = serialize_bibtex([record])
        assert out.startswith("@article{unknown,")

    def test_multiple_authors_joined_with_and(self):
        record = Record(
            authors=(Person(family="Smith", given="John"), Person(family="Doe", given="Jane"))
        )
        out = serialize_bibtex([record])
        assert "Smith, John and Doe, Jane" in out

    def test_pages_single_dash_converted_to_double(self):
        record = Record(pages="100-110")
        out = serialize_bibtex([record])
        assert "100--110" in out

    def test_book_chapter_uses_booktitle(self):
        record = Record(item_type="book_chapter", container_title="Big Book")
        out = serialize_bibtex([record])
        assert "booktitle = {Big Book}" in out

    def test_journal_article_uses_journal_key(self):
        record = Record(item_type="journal_article", container_title="Nature")
        out = serialize_bibtex([record])
        assert "journal = {Nature}" in out

    def test_preserves_original_bibtex_type_over_canonical_mapping(self):
        record = parse_bibtex("@conference{x, title={T}}")[0]
        out = serialize_bibtex([record])
        assert out.startswith("@conference{")

    def test_round_trip_multiple_entries(self):
        text = SAMPLE_ARTICLE + "\n" + SAMPLE_ARTICLE.replace("smith2019great", "smith2019other")
        records = parse_bibtex(text)
        reparsed = parse_bibtex(serialize_bibtex(records))
        assert reparsed == records

    def test_cross_format_bookkeeping_key_not_leaked_into_output(self):
        from caps.bibformats.parsers.ris import parse_ris

        record = parse_ris("TY  - JOUR\nTI  - X\nER  - \n")[0]  # extra 里有 ris_type
        out = serialize_bibtex([record])
        assert "ris_type" not in out

    def test_round_trip_with_extra_field(self):
        text = "@article{x, address = {Somewhere}, title = {T}}"
        records = parse_bibtex(text)
        reparsed = parse_bibtex(serialize_bibtex(records))
        assert reparsed == records


# ── file 字段编解码 ────────────────────────────────────────────────────────
#
# Zotero 的 "Export Files" 会在 .bib 里写一条 `file = {标题:包内路径:MIME}`，
# 多个附件用 `;` 隔开，三个分隔符（`;` `:` `\`）在值里出现时用反斜杠转义。
# 导入 zip 时靠它把记录和包里的字节配起来，导出时反过来写。

class TestFileField:
    def test_the_plain_three_segment_shape(self):
        refs = parse_file_field("Full Text PDF:files/42/x.pdf:application/pdf")
        assert refs == (
            FileRef(title="Full Text PDF", path="files/42/x.pdf", media_type="application/pdf"),
        )

    def test_several_attachments_are_split_on_semicolons(self):
        refs = parse_file_field("A:files/1/a.pdf:application/pdf;B:files/2/b.pdf:text/html")
        assert [r.path for r in refs] == ["files/1/a.pdf", "files/2/b.pdf"]
        assert [r.title for r in refs] == ["A", "B"]

    def test_the_two_segment_shape_has_no_title(self):
        """某些版本的 Zotero 省掉标题，只写 `路径:MIME`。"""
        refs = parse_file_field("files/1/a.pdf:application/pdf")
        assert refs == (FileRef(title="", path="files/1/a.pdf", media_type="application/pdf"),)

    def test_an_escaped_colon_stays_inside_the_title(self):
        r"""★ 这一条是 2026-10-26 那个两层转义 bug 的回归守卫：第一层（按 `;`
        切）要是顺手把 `\:` 解成 `:`，第二层（按 `:` 切）就会拿着一个已经没有
        转义信息的字符串去切，`a\:b:路径:MIME` 裂成 `a` / `b` / `路径`——标题
        和路径全错位，**而且没有任何一步会报错**。
        """
        refs = parse_file_field(r"a\:b:files/1/x.pdf:application/pdf")
        assert refs == (FileRef(title="a:b", path="files/1/x.pdf", media_type="application/pdf"),)

    def test_an_escaped_semicolon_does_not_start_a_new_attachment(self):
        refs = parse_file_field(r"a\;b:files/1/x.pdf:application/pdf")
        assert len(refs) == 1
        assert refs[0].title == "a;b"

    def test_an_escaped_backslash_is_one_backslash(self):
        refs = parse_file_field(r"a\\b:files/1/x.pdf:application/pdf")
        assert refs[0].title == "a\\b"

    def test_spaces_and_non_ascii_survive_in_the_path(self):
        """路径要和压缩包里的条目名**逐字节**对得上，所以这里一个字符都不能动。"""
        refs = parse_file_field("全文:files/7/中文 文件名.pdf:application/pdf")
        assert refs[0].path == "files/7/中文 文件名.pdf"
        assert refs[0].title == "全文"

    def test_an_empty_value_gives_nothing(self):
        assert parse_file_field("") == ()
        assert parse_file_field("   ") == ()

    def test_a_chunk_with_no_separator_is_skipped_not_fatal(self):
        """★ 这个字段的值完全由别人的软件决定，而它只是"顺带能不能把附件也
        挂上"。一条畸形的记录不该让整个 .bib 导不进来——所以是跳过，不是抛。
        同一个值里好的那条必须还在（只断言"没抛"的话，全丢也能过）。
        """
        refs = parse_file_field("garbage;A:files/1/a.pdf:application/pdf")
        assert refs == (FileRef(title="A", path="files/1/a.pdf", media_type="application/pdf"),)

    def test_a_chunk_with_no_path_is_skipped(self):
        """没有路径就无从去压缩包里找。"""
        assert parse_file_field("A::application/pdf") == ()

    def test_blank_chunks_between_semicolons_are_ignored(self):
        refs = parse_file_field("A:files/1/a.pdf:application/pdf;;")
        assert len(refs) == 1

    def test_format_escapes_all_three_separators(self):
        ref = FileRef(title="a:b;c\\d", path="files/1/x.pdf", media_type="application/pdf")
        out = format_file_field((ref,))
        assert out == r"a\:b\;c\\d:files/1/x.pdf:application/pdf"

    def test_round_trip(self):
        """★ 导出带附件 → 再导回来，必须回到同一组 FileRef。这是 Step 4
        （导出侧写 file=）成立的前提。
        """
        refs = (
            FileRef(title="a:b", path="files/1/x.pdf", media_type="application/pdf"),
            FileRef(title="c;d", path="files/2/中文 名.pdf", media_type="application/pdf"),
            FileRef(title="e\\f", path="files/3/z.pdf", media_type=""),
        )
        assert parse_file_field(format_file_field(refs)) == refs

    def test_formatting_nothing_gives_an_empty_string(self):
        assert format_file_field(()) == ""
