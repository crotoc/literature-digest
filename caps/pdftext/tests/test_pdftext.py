"""caps/pdftext 单测。不建库、不联网、不读外部样本。

坐标自洽这条：不自己猜 pypdf 抽出什么，而是在测里也用 pypdf 把每页抽一遍当"真值"，
断言 `page_text[char_start:char_end] == chunk.text`——无论 pypdf 版本怎么变都成立。
"""

import hashlib
import io

import pytest
from pypdf import PdfReader

from caps.pdftext import DEFAULT_CHUNK_SIZE, NotPdf, extract_chunks
from caps.pdftext.service import _canonical_section

from .conftest import encrypted_pdf, make_multiline_pdf, make_pdf


def _raw_pages(pdf: bytes) -> list[str]:
    reader = PdfReader(io.BytesIO(pdf))
    return [(page.extract_text() or "") for page in reader.pages]


class TestMultipage:
    def test_ordered_and_paged(self):
        pdf = make_pdf(["Alpha page one", "Bravo page two", "Charlie page three"])
        result = extract_chunks(pdf)

        assert result.page_count == 3
        assert result.has_text_layer is True
        assert [c.page for c in result.chunks] == [1, 2, 3]
        assert "Alpha" in result.chunks[0].text
        assert "Charlie" in result.chunks[2].text

    def test_coordinates_self_consistent(self):
        pdf = make_pdf(["Alpha page one", "Bravo page two", "Charlie page three"])
        pages = _raw_pages(pdf)
        for chunk in extract_chunks(pdf).chunks:
            page_text = pages[chunk.page - 1]
            assert page_text[chunk.char_start : chunk.char_end] == chunk.text
            assert chunk.char_start < chunk.char_end

    def test_sorted_by_page_then_offset(self):
        pdf = make_pdf(["x" * 300, "y" * 300])
        chunks = extract_chunks(pdf, chunk_size=50, overlap=10).chunks
        keys = [(c.page, c.char_start) for c in chunks]
        assert keys == sorted(keys)


class TestChunking:
    def test_window_and_overlap(self):
        # 单页 304 字无空白：窗口起点 0,40,80,... step=chunk_size-overlap=40
        text = "W" + "abcdefghij" * 30 + "xyz"
        chunks = extract_chunks(make_pdf([text]), chunk_size=50, overlap=10).chunks
        assert len(chunks) > 1
        starts = [c.char_start for c in chunks]
        assert all(nxt - cur == 40 for cur, nxt in zip(starts, starts[1:], strict=False))

    def test_text_is_stripped(self):
        chunks = extract_chunks(make_pdf(["Hello world"])).chunks
        assert chunks[0].text == chunks[0].text.strip()

    def test_default_single_chunk_for_short_page(self):
        chunks = extract_chunks(make_pdf(["short"]), chunk_size=DEFAULT_CHUNK_SIZE).chunks
        assert len(chunks) == 1

    @pytest.mark.parametrize(("chunk_size", "overlap"), [(0, 0), (-1, 0), (100, 100), (100, 150)])
    def test_bad_params_raise(self, chunk_size, overlap):
        with pytest.raises(ValueError):
            extract_chunks(make_pdf(["x"]), chunk_size=chunk_size, overlap=overlap)


class TestNoTextLayer:
    def test_scanned_pages_dont_crash(self):
        # 空白页模拟扫描件：读得出结构、但抽不出文本
        result = extract_chunks(make_pdf([None, None]))
        assert result.page_count == 2
        assert result.has_text_layer is False
        assert result.chunks == ()

    def test_empty_pdf_zero_pages(self):
        result = extract_chunks(make_pdf([]))
        assert result.has_text_layer is False
        assert result.chunks == ()

    def test_damaged_pdf_returns_empty(self):
        # %PDF 头部在、但 body 被截断：不崩，退回空结果、page_count=None
        truncated = make_pdf(["whatever"])[:40]
        result = extract_chunks(truncated)
        assert result.chunks == ()
        assert result.has_text_layer is False
        assert result.page_count is None


class TestEncrypted:
    def test_empty_password_encryption_still_reads(self):
        # 空口令加密（只限权限）很常见：照样抽得出
        result = extract_chunks(encrypted_pdf(["Secret content here"], owner_pw="owner"))
        assert result.has_text_layer is True
        assert "Secret" in result.chunks[0].text

    def test_real_password_unreadable_returns_empty(self):
        # 真用户口令打不开：不崩，当作没有正文
        result = extract_chunks(encrypted_pdf(["locked"], owner_pw="owner", user_pw="s3cret"))
        assert result.chunks == ()
        assert result.has_text_layer is False


class TestNotPdf:
    @pytest.mark.parametrize("data", [b"GIF89a....", b"not a pdf at all", b"", b"%PD"])
    def test_non_pdf_raises(self, data):
        with pytest.raises(NotPdf):
            extract_chunks(data)


class TestHashStable:
    def test_same_pdf_same_hashes(self):
        pdf = make_pdf(["Alpha", "Bravo"])
        first = [c.hash for c in extract_chunks(pdf).chunks]
        second = [c.hash for c in extract_chunks(pdf).chunks]
        assert first == second

    def test_hash_matches_position_and_text(self):
        chunk = extract_chunks(make_pdf(["Alpha page"])).chunks[0]
        key = f"{chunk.page}|{chunk.char_start}|{chunk.char_end}|{chunk.text}".encode()
        assert chunk.hash == hashlib.sha256(key).hexdigest()

    def test_identical_text_different_page_distinct_hash(self):
        chunks = extract_chunks(make_pdf(["Repeat", "Repeat"])).chunks
        assert chunks[0].text == chunks[1].text
        assert chunks[0].hash != chunks[1].hash


class TestInputForms:
    def test_bytes_path_stream_agree(self, tmp_path):
        pdf = make_pdf(["Alpha page one", "Bravo page two"])
        path = tmp_path / "sample.pdf"
        path.write_bytes(pdf)

        from_bytes = [c.hash for c in extract_chunks(pdf).chunks]
        from_path = [c.hash for c in extract_chunks(path).chunks]
        from_stream = [c.hash for c in extract_chunks(io.BytesIO(pdf)).chunks]
        assert from_bytes == from_path == from_stream

    def test_non_seekable_stream_rejected(self):
        class NoSeek:
            def read(self, *_):
                return b""

        with pytest.raises((TypeError, ValueError)):
            extract_chunks(NoSeek())


# ── 章节标签：启发式标题识别（2026-11-17，v1 的"不做 section"被推翻）──────────


class TestCanonicalSection:
    """`_canonical_section` 是纯函数，直接拿字符串测，不用造 PDF——标题识别
    这个启发式本身的边界用例（编号、整行匹配、大小写）都该在这一层钉住，
    过 PDF 字节是另一层（`TestSectionTags` 测的是"这个纯函数真的接进了
    `extract_chunks`"，不是重新验证正则本身）。
    """

    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("Abstract", "abstract"),
            ("INTRODUCTION", "introduction"),
            ("Background", "introduction"),
            ("Materials and Methods", "methods"),
            ("Methods", "methods"),
            ("Methodology", "methods"),
            ("Results", "results"),
            ("Results and Discussion", "results_and_discussion"),
            ("Discussion", "discussion"),
            ("Conclusions", "conclusion"),
            ("References", "references"),
            ("Acknowledgements", "acknowledgements"),
            ("Supplementary Materials", "supplementary"),
        ],
    )
    def test_recognizes_common_imrad_headings(self, line, expected):
        assert _canonical_section(line) == expected

    @pytest.mark.parametrize("line", ["2. Methods", "3) Results", "III. Discussion", "4.2 Methods"])
    def test_strips_leading_numbering(self, line):
        assert _canonical_section(line) is not None

    @pytest.mark.parametrize(
        "line",
        [
            "This section discusses the Methods used.",  # 子串，不是整行
            "We used standard methods for this.",
            "",
            "   ",
            "Random body text that isn't a heading at all",
        ],
    )
    def test_does_not_misfire_on_ordinary_sentences(self, line):
        """宁可漏不可错：正文里出现"methods"这个词不该被当成标题行——误判的
        后果是把真正相关的正文块的 section 标错，比"识别不出标题、section
        是 None"更糟。"""
        assert _canonical_section(line) is None


class TestSectionTags:
    """`extract_chunks` 真的把 `_canonical_section` 接进了切块流程——每页多行
    的 PDF 用 `make_multiline_pdf`（`make_pdf` 每页只有一行，测不出"标题行+
    正文"这种结构）。
    """

    def test_chunk_after_a_heading_is_tagged(self):
        pdf = make_multiline_pdf([["Methods", "We did some experiments here."]])
        chunks = extract_chunks(pdf).chunks
        assert chunks[0].section == "methods"

    def test_section_carries_over_pages_without_a_heading(self):
        """Methods 常常跨好几页，中间那几页没有任何标题行——块仍然属于
        Methods，不能因为"这页没标题"就退回 `None`。"""
        pdf = make_multiline_pdf(
            [["Methods", "Page one of methods."], ["Still describing the method in detail."]]
        )
        chunks = extract_chunks(pdf).chunks
        assert [c.section for c in chunks] == ["methods", "methods"]

    def test_section_changes_when_a_new_heading_appears(self):
        pdf = make_multiline_pdf(
            [["Introduction", "Background."], ["Methods", "Procedure."], ["Results", "Numbers."]]
        )
        chunks = extract_chunks(pdf).chunks
        assert [c.section for c in chunks] == ["introduction", "methods", "results"]

    def test_no_recognizable_heading_is_none_not_a_guess(self):
        pdf = make_multiline_pdf([["Just some prose.", "No heading anywhere in this document."]])
        chunks = extract_chunks(pdf).chunks
        assert all(c.section is None for c in chunks)

    def test_a_single_long_section_stays_tagged_across_many_chunks(self):
        """切块逻辑和章节逻辑是两条独立的坐标系统——一节文字被切成好几个块，
        每个块都该带着同一个 section，不是只有第一个块。"""
        pdf = make_multiline_pdf([["Methods", "x" * 500]])
        chunks = extract_chunks(pdf, chunk_size=100, overlap=10).chunks
        assert len(chunks) > 1
        assert all(c.section == "methods" for c in chunks)
