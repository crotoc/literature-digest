"""caps/fileprobe 单测。不建库、不联网、不读外部样本。"""


import pytest

from caps.fileprobe import (
    CorruptFile,
    FileTooLarge,
    UnsupportedMediaType,
    check_upload,
    probe_pdf,
    sniff,
)

from .conftest import (
    OLE,
    PNG,
    epub_bytes,
    minimal_pdf,
    zip_with,
)

PDF = minimal_pdf("Hello world")
BLANK_PDF = minimal_pdf(None)


class TestSniffMagic:
    @pytest.mark.parametrize(
        ("data", "media_type", "kind"),
        [
            (PDF, "application/pdf", "pdf"),
            (PNG, "image/png", "image"),
            (OLE, "application/x-ole-storage", "document"),
        ],
    )
    def test_detects(self, data, media_type, kind):
        probe = sniff(data)
        assert probe.media_type == media_type
        assert probe.kind == kind


class TestSniffZipFamily:

    def test_epub(self):
        probe = sniff(epub_bytes())
        assert probe.media_type == "application/epub+zip"
        assert probe.extension == ".epub"
        assert probe.kind == "document"

    def test_docx(self):
        probe = sniff(zip_with({"word/document.xml": b"<w/>", "[Content_Types].xml": b"<t/>"}))
        assert probe.extension == ".docx"
        assert probe.kind == "document"

    def test_truncated_zip_degrades_to_generic(self):
        probe = sniff(zip_with({"word/document.xml": b"<w/>"})[:40])
        assert probe.media_type == "application/zip"


class TestSniffText:

    def test_truncated_multibyte_still_text(self):
        # 采样边界切断 UTF-8 多字节序列，不应该被判成二进制
        payload = "深" * 2000
        assert sniff(payload.encode()).media_type == "text/plain"


class TestSniffUnknown:
    def test_random_binary(self):
        probe = sniff(b"\x00\x01\x02\x03" * 20)
        assert probe.media_type == "application/octet-stream"
        assert probe.extension == ""
        assert probe.kind == "unknown"

    def test_does_not_guess_from_filename(self, tmp_path):
        """扩展名说是 .txt，内容是 PDF —— 必须按内容判。"""
        path = tmp_path / "actually_a_pdf.txt"
        path.write_bytes(PDF)
        assert sniff(path).media_type == "application/pdf"


class TestDeepPdf:

    def test_deep_fills_pdf(self):
        info = sniff(PDF, deep=True).pdf
        assert info is not None
        assert info.page_count == 1
        assert info.version == "1.4"
        assert info.encrypted is False
        assert info.damaged is False

    def test_blank_page_has_no_text_layer(self):
        assert sniff(BLANK_PDF, deep=True).pdf.has_text_layer is False


class TestProbePdf:

    def test_truncated_pdf_is_damaged(self):
        info = probe_pdf(PDF[: len(PDF) // 3])
        assert info is not None
        assert info.damaged is True
        assert info.page_count is None


class TestCheckUpload:
    def test_passes(self):
        probe = check_upload(PDF, max_bytes=10_000_000)
        assert probe.media_type == "application/pdf"

    def test_too_large(self):
        with pytest.raises(FileTooLarge) as caught:
            check_upload(PDF, max_bytes=10)
        assert caught.value.max_bytes == 10
        assert caught.value.size == len(PDF)

    def test_media_type_whitelist(self):
        with pytest.raises(UnsupportedMediaType) as caught:
            check_upload(PNG, max_bytes=10_000, allowed_media_types={"application/pdf"})
        assert caught.value.media_type == "image/png"

    def test_reject_damaged(self):
        with pytest.raises(CorruptFile):
            check_upload(PDF[: len(PDF) // 3], max_bytes=10_000, reject_damaged=True)
