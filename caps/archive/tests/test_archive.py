"""caps/archive 单测。不碰磁盘，全部在内存 BytesIO 里拼。"""

import io
import zipfile

import pytest

from caps.archive import (
    ArchiveError,
    BadArchive,
    DuplicateEntryName,
    UnsafeArchive,
    UnsafeEntryName,
    decode_entry_name,
    entry,
    iter_zip_entries,
    open_zip,
    sanitize_entry_name,
    write_zip_to,
)


def _unzip(buffer: io.BytesIO) -> dict[str, bytes]:
    buffer.seek(0)
    with zipfile.ZipFile(buffer) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


# ── sanitize_entry_name ──────────────────────────────────────────────────

class TestSanitizeEntryName:

    def test_backslash_converted_to_forward_slash(self):
        assert sanitize_entry_name("2019\\smith_paper.pdf") == "2019/smith_paper.pdf"

    def test_leading_slash_stripped(self):
        assert sanitize_entry_name("/etc/passwd") == "etc/passwd"

    @pytest.mark.parametrize("bad", ["../../../etc/passwd", "a/../../b", ".."])
    def test_dotdot_rejected(self, bad):
        """这是路径穿越的防线：调用方传什么名字都不该让解压时跳出目标目录。"""
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name(bad)

    @pytest.mark.parametrize("bad", ["a?b.pdf"])
    def test_windows_reserved_chars_rejected(self, bad):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name(bad)

    def test_control_characters_rejected(self):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name("a\x00b.pdf")


# ── write_zip_to：基础 ───────────────────────────────────────────────────

class TestWriteZipBasic:

    def test_multiple_entries(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"1"), entry("b.txt", b"2")])
        assert _unzip(buf) == {"a.txt": b"1", "b.txt": b"2"}


class TestWriteZipContentForms:

    def test_iterable_chunks_content(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", [b"hel", b"lo"])])
        assert _unzip(buf)["a.txt"] == b"hello"

    def test_large_stream_spans_chunks(self):
        payload = b"x" * ((1 << 20) * 2 + 7)
        buf = io.BytesIO()
        write_zip_to(buf, [entry("big.bin", io.BytesIO(payload))])
        assert _unzip(buf)["big.bin"] == payload


class TestWriteZipDuplicates:
    def test_raise_by_default(self):
        buf = io.BytesIO()
        with pytest.raises(DuplicateEntryName):
            write_zip_to(buf, [entry("a.txt", b"1"), entry("a.txt", b"2")])

    def test_rename_mode_adds_suffix(self):
        buf = io.BytesIO()
        write_zip_to(
            buf,
            [entry("a.pdf", b"1"), entry("a.pdf", b"2"), entry("a.pdf", b"3")],
            on_duplicate="rename",
        )
        contents = _unzip(buf)
        assert set(contents) == {"a.pdf", "a (2).pdf", "a (3).pdf"}
        assert contents["a.pdf"] == b"1"
        assert contents["a (2).pdf"] == b"2"
        assert contents["a (3).pdf"] == b"3"

    def test_duplicate_detected_after_sanitization(self):
        """`a.pdf` 和 `/a.pdf` 规范化后是同一个名字，必须被当成重复。"""
        buf = io.BytesIO()
        with pytest.raises(DuplicateEntryName):
            write_zip_to(buf, [entry("a.pdf", b"1"), entry("/a.pdf", b"2")])


class TestWriteZipUnsafeNames:
    def test_traversal_attempt_rejected(self):
        """这是本模块真正的风险点：条目名来自文献标题/作者名，完全由调用方
        决定，必须在写的时候就把 .. 挡住。"""
        buf = io.BytesIO()
        with pytest.raises(UnsafeEntryName):
            write_zip_to(buf, [entry("../../../etc/passwd", b"pwned")])


class TestIterZipEntries:
    def test_lists_names_and_sizes(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"hello"), entry("b/c.txt", b"hi")])
        buf.seek(0)
        listed = dict(iter_zip_entries(buf))
        assert listed == {"a.txt": 5, "b/c.txt": 2}


# ── 读入：open_zip / SafeZip ───────────────────────────────────────────────
#
# 这一半是 2026-10-26 为「导入 bib + 附件 zip」加的。写那一半（write_zip_to）
# 和读这一半共用同一个 `sanitize_entry_name`——路径穿越的判据只能有一处，
# 不然两边慢慢长歪，而歪掉的那次没人会发现。

def _zip_of(items: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in items.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


class TestOpenZip:
    def test_entries_and_bytes_come_back(self):
        raw = _zip_of({"refs.bib": b"@article{a,}", "files/1/x.pdf": b"%PDF-1.4"})
        with open_zip(raw) as safe:
            assert safe.names == ("refs.bib", "files/1/x.pdf")
            assert safe.read("files/1/x.pdf") == b"%PDF-1.4"
            assert safe.has("refs.bib")
            assert not safe.has("nope.bib")
            assert safe.skipped == ()

    def test_a_zip_slip_entry_is_skipped_and_reported_not_fatal(self):
        """★ 一个坏条目不该让整包打不开：用户包里出现 `../` 多半是压缩软件
        干的，剩下那些附件仍然是好的。但**必须报出来**——默默少几个附件是
        最难查的那种问题（所以这里既断言它没进 `names`，也断言它进了
        `skipped`；只断言前一半的话，静默丢弃也能过）。
        """
        raw = _zip_of({"../evil.pdf": b"x", "good.pdf": b"ok"})
        with open_zip(raw) as safe:
            assert safe.names == ("good.pdf",)
            assert len(safe.skipped) == 1
            name, reason = safe.skipped[0]
            assert name == "../evil.pdf"
            assert ".." in reason

    def test_two_entries_with_the_same_safe_name_keep_the_first(self):
        """Windows 的包里 `a\\x.pdf` 和 `a/x.pdf` 规范化后是同一个名字。
        留先出现的那个并报告——两份内容选哪份都是猜，而静默覆盖会让
        「我明明打进去了」变成一个查不出来的问题。
        """
        raw = _zip_of({"a/x.pdf": b"first", "a\\x.pdf": b"second"})
        with open_zip(raw) as safe:
            assert safe.read("a/x.pdf") == b"first"
            assert len(safe.skipped) == 1
            assert "重名" in safe.skipped[0][1]

    def test_too_many_entries_is_refused(self):
        raw = _zip_of({f"f{i}.pdf": b"x" for i in range(5)})
        with pytest.raises(UnsafeArchive) as excinfo:
            with open_zip(raw, max_entries=4):
                pass
        assert "条目太多" in str(excinfo.value)

    def test_too_large_a_declared_total_is_refused_without_decompressing(self):
        """★ 按**声明的**解压后大小挡，不用真解压。zip bomb 的要害正是
        「解压到一半才发现太大，已经晚了」。
        """
        raw = _zip_of({"big.bin": b"x" * 5000})
        with pytest.raises(UnsafeArchive) as excinfo:
            with open_zip(raw, max_total_bytes=1000):
                pass
        assert "解压后太大" in str(excinfo.value)

    def test_not_a_zip_at_all(self):
        """★ 抛本 cap 自己的异常，不是 `zipfile.BadZipFile`——调用方在 app 层，
        它只该认识这个 cap 的异常族（见 `BadArchive` 的说明）。
        """
        with pytest.raises(BadArchive):
            with open_zip(b"this is not a zip"):
                pass
        assert issubclass(BadArchive, ArchiveError)


class TestDecodeEntryName:

    def test_a_gbk_name_without_the_flag_is_recovered(self):
        """★ Windows 压缩软件打的包：GBK 名字、0x800 不置位。`zipfile` 照
        ZIP 规范按 CP437 解，于是拿到一串乱码，BibTeX 里 `file=` 的路径永远
        配不上——**而且没有任何一步会报错**，附件就这么全丢了。
        """
        mojibake = "中文 文件名.pdf".encode("gbk").decode("cp437")
        info = zipfile.ZipInfo(mojibake)
        assert not info.flag_bits & 0x800
        assert info.filename != "中文 文件名.pdf"  # zipfile 自己给的就是乱码
        assert decode_entry_name(info) == "中文 文件名.pdf"

    def test_a_utf8_name_without_the_flag_is_recovered_too(self):
        """不少打包工具写的是 UTF-8 却忘了置位，所以 UTF-8 要排在 GBK 前面试。"""
        mojibake = "中文.pdf".encode().decode("cp437")
        info = zipfile.ZipInfo(mojibake)
        assert decode_entry_name(info) == "中文.pdf"


def test_compresslevel_is_actually_applied():
    """`compresslevel` 以前被接收后直接丢掉（传 ZipInfo 给 open 时 ZipFile 的等级不生效）。"""
    import io

    payload = (b"literature digest " * 4000)
    sizes = {}
    for level in (1, 9):
        buffer = io.BytesIO()
        write_zip_to(buffer, [entry("a.txt", payload)], compresslevel=level)
        sizes[level] = len(buffer.getvalue())
    assert sizes[9] < sizes[1]
