"""caps/bibformats BibTeX 解析/序列化单测。"""

from caps.bibformats.parsers.bibtex import (
    format_file_field,
    parse_bibtex,
    parse_file_field,
    serialize_bibtex,
)
from caps.bibformats.record import FileRef, Person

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

    def test_authors_split_on_and(self):
        record = parse_bibtex(SAMPLE_ARTICLE)[0]
        assert record.authors == (
            Person(family="Smith", given="John"),
            Person(family="Doe", given="Jane"),
        )

    def test_pages_double_dash_normalized(self):
        assert parse_bibtex(SAMPLE_ARTICLE)[0].pages == "100-110"


class TestParseBibtexMonthNames:
    def test_three_letter_abbreviation(self):
        text = "@article{x, month = {jan}}"
        assert parse_bibtex(text)[0].month == 1


class TestParseBibtexEntryTypes:

    def test_inproceedings(self):
        assert parse_bibtex("@inproceedings{x, title={T}}")[0].item_type == "conference_paper"


class TestParseBibtexMultipleEntries:

    def test_string_entries_skipped(self):
        text = '@string{nature = "Nature"}\n' + SAMPLE_ARTICLE
        records = parse_bibtex(text)
        assert len(records) == 1


class TestParseBibtexEdgeCases:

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

    def test_escaped_braces_become_real_ones_and_round_trip(self):
        r"""★ 标准 2026-12-15 改了：原来 `\{` 原样两个字符留着，怕写回去不配对。现在写出时
        会转义并配对（`latex.from_text`），所以读进来就还原成真花括号。
        """
        text = r"@article{x, title = {A \{literal\} brace}}"
        records = parse_bibtex(text)
        assert records[0].title == "A {literal} brace"
        assert parse_bibtex(serialize_bibtex(records)) == records


class TestSerializeBibtex:
    def test_round_trip_basic_fields(self):
        records = parse_bibtex(SAMPLE_ARTICLE)
        reparsed = parse_bibtex(serialize_bibtex(records))
        assert reparsed == records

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

    def test_an_escaped_colon_stays_inside_the_title(self):
        r"""★ 这一条是 2026-10-26 那个两层转义 bug 的回归守卫：第一层（按 `;`
        切）要是顺手把 `\:` 解成 `:`，第二层（按 `:` 切）就会拿着一个已经没有
        转义信息的字符串去切，`a\:b:路径:MIME` 裂成 `a` / `b` / `路径`——标题
        和路径全错位，**而且没有任何一步会报错**。
        """
        refs = parse_file_field(r"a\:b:files/1/x.pdf:application/pdf")
        assert refs == (FileRef(title="a:b", path="files/1/x.pdf", media_type="application/pdf"),)

    def test_spaces_and_non_ascii_survive_in_the_path(self):
        """路径要和压缩包里的条目名**逐字节**对得上，所以这里一个字符都不能动。"""
        refs = parse_file_field("全文:files/7/中文 文件名.pdf:application/pdf")
        assert refs[0].path == "files/7/中文 文件名.pdf"
        assert refs[0].title == "全文"

    def test_a_chunk_with_no_separator_is_skipped_not_fatal(self):
        """★ 这个字段的值完全由别人的软件决定，而它只是"顺带能不能把附件也
        挂上"。一条畸形的记录不该让整个 .bib 导不进来——所以是跳过，不是抛。
        同一个值里好的那条必须还在（只断言"没抛"的话，全丢也能过）。
        """
        refs = parse_file_field("garbage;A:files/1/a.pdf:application/pdf")
        assert refs == (FileRef(title="A", path="files/1/a.pdf", media_type="application/pdf"),)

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
