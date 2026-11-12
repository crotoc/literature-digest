"""caps/pdftext 单测。不建库、不联网、不读外部样本。

坐标自洽这条：不自己猜 pypdf 抽出什么，而是在测里也用 pypdf 把每页抽一遍当"真值"，
断言 `page_text[char_start:char_end] == chunk.text`——无论 pypdf 版本怎么变都成立。
"""

import hashlib
import io

import pytest
from pypdf import PdfReader

from caps.pdftext import DEFAULT_CHUNK_SIZE, NotPdf, extract_chunks

from .conftest import encrypted_pdf, make_pdf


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
