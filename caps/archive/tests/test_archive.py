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
    def test_simple_name_unchanged(self):
        assert sanitize_entry_name("paper.pdf") == "paper.pdf"

    def test_nested_path_kept(self):
        assert sanitize_entry_name("2019/smith_paper.pdf") == "2019/smith_paper.pdf"

    def test_backslash_converted_to_forward_slash(self):
        assert sanitize_entry_name("2019\\smith_paper.pdf") == "2019/smith_paper.pdf"

    def test_leading_slash_stripped(self):
        assert sanitize_entry_name("/etc/passwd") == "etc/passwd"

    def test_double_slash_collapsed(self):
        assert sanitize_entry_name("a//b.pdf") == "a/b.pdf"

    @pytest.mark.parametrize(
        "bad",
        [
            "../../../etc/passwd",
            "a/../../b",
            "..",
            "a/..",
            "../a",
        ],
    )
    def test_dotdot_rejected(self, bad):
        """这是路径穿越的防线：调用方传什么名字都不该让解压时跳出目标目录。"""
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name(bad)

    @pytest.mark.parametrize("bad", ["a<b.pdf", "a>b.pdf", 'a"b.pdf', "a|b.pdf", "a?b.pdf", "a*b.pdf"])
    def test_windows_reserved_chars_rejected(self, bad):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name(bad)

    def test_control_characters_rejected(self):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name("a\x00b.pdf")

    def test_empty_name_rejected(self):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name("")

    def test_only_slashes_rejected(self):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name("///")

    def test_whitespace_padded_segment_rejected(self):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name(" paper.pdf")

    def test_unicode_name_kept(self):
        assert sanitize_entry_name("深度学习与蛋白质折叠.pdf") == "深度学习与蛋白质折叠.pdf"

    def test_non_string_rejected(self):
        with pytest.raises(UnsafeEntryName):
            sanitize_entry_name(None)


# ── write_zip_to：基础 ───────────────────────────────────────────────────

class TestWriteZipBasic:
    def test_single_entry_bytes(self):
        buf = io.BytesIO()
        count = write_zip_to(buf, [entry("a.txt", b"hello")])
        assert count == 1
        assert _unzip(buf) == {"a.txt": b"hello"}

    def test_multiple_entries(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"1"), entry("b.txt", b"2")])
        assert _unzip(buf) == {"a.txt": b"1", "b.txt": b"2"}

    def test_empty_entries_produces_valid_empty_zip(self):
        buf = io.BytesIO()
        assert write_zip_to(buf, []) == 0
        assert _unzip(buf) == {}

    def test_entries_can_be_a_generator(self):
        """调用方不需要先凑出完整列表——附件 ZIP 可能几百 MB。"""

        def gen():
            yield entry("a.txt", b"1")
            yield entry("b.txt", b"2")

        buf = io.BytesIO()
        assert write_zip_to(buf, gen()) == 2

    def test_nested_paths(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("2019/paper.pdf", b"%PDF-")])
        assert _unzip(buf) == {"2019/paper.pdf": b"%PDF-"}

    def test_unicode_content_and_name(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("标题.txt", "深度学习".encode())])
        assert _unzip(buf) == {"标题.txt": "深度学习".encode()}

    def test_does_not_close_destination(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"1")])
        assert not buf.closed


class TestWriteZipContentForms:
    def test_bytes_content(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"hello")])
        assert _unzip(buf)["a.txt"] == b"hello"

    def test_bytearray_content(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", bytearray(b"hello"))])
        assert _unzip(buf)["a.txt"] == b"hello"

    def test_stream_content(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", io.BytesIO(b"hello"))])
        assert _unzip(buf)["a.txt"] == b"hello"

    def test_iterable_chunks_content(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", [b"hel", b"lo"])])
        assert _unzip(buf)["a.txt"] == b"hello"

    def test_large_stream_spans_chunks(self):
        payload = b"x" * ((1 << 20) * 2 + 7)
        buf = io.BytesIO()
        write_zip_to(buf, [entry("big.bin", io.BytesIO(payload))])
        assert _unzip(buf)["big.bin"] == payload

    def test_unsupported_content_type_raises(self):
        buf = io.BytesIO()
        with pytest.raises(TypeError):
            write_zip_to(buf, [entry("a.txt", 12345)])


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

    def test_rename_mode_without_extension(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("README", b"1"), entry("README", b"2")], on_duplicate="rename")
        assert set(_unzip(buf)) == {"README", "README (2)"}

    def test_duplicate_detected_after_sanitization(self):
        """`a.pdf` 和 `/a.pdf` 规范化后是同一个名字，必须被当成重复。"""
        buf = io.BytesIO()
        with pytest.raises(DuplicateEntryName):
            write_zip_to(buf, [entry("a.pdf", b"1"), entry("/a.pdf", b"2")])

    def test_bad_on_duplicate_rejected(self):
        buf = io.BytesIO()
        with pytest.raises(ValueError):
            write_zip_to(buf, [entry("a.pdf", b"1")], on_duplicate="overwrite")


class TestWriteZipUnsafeNames:
    def test_traversal_attempt_rejected(self):
        """这是本模块真正的风险点：条目名来自文献标题/作者名，完全由调用方
        决定，必须在写的时候就把 .. 挡住。"""
        buf = io.BytesIO()
        with pytest.raises(UnsafeEntryName):
            write_zip_to(buf, [entry("../../../etc/passwd", b"pwned")])

    def test_rejection_happens_before_any_write(self):
        """坏条目之前已经写入的内容不该留在半成品 ZIP 里的假象——调用方应该
        整体重试，不是指望部分成功。这里验证的是异常确实抛出、调用方知道失败了。"""
        buf = io.BytesIO()
        with pytest.raises(UnsafeEntryName):
            write_zip_to(buf, [entry("good.txt", b"1"), entry("../bad", b"2")])


class TestEntryHelper:
    def test_entry_defaults_mtime_to_none(self):
        e = entry("a.txt", b"1")
        assert e.mtime is None

    def test_entry_accepts_custom_mtime(self):
        import datetime

        when = datetime.datetime(2019, 1, 1, tzinfo=datetime.UTC)
        assert entry("a.txt", b"1", mtime=when).mtime == when


class TestIterZipEntries:
    def test_lists_names_and_sizes(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"hello"), entry("b/c.txt", b"hi")])
        buf.seek(0)
        listed = dict(iter_zip_entries(buf))
        assert listed == {"a.txt": 5, "b/c.txt": 2}

    def test_accepts_bytes_directly(self):
        buf = io.BytesIO()
        write_zip_to(buf, [entry("a.txt", b"hello")])
        listed = dict(iter_zip_entries(buf.getvalue()))
        assert listed == {"a.txt": 5}

    def test_empty_archive(self):
        buf = io.BytesIO()
        write_zip_to(buf, [])
        buf.seek(0)
        assert list(iter_zip_entries(buf)) == []


class TestCompressionRoundTrip:
    def test_stored_vs_deflated_same_content(self):
        payload = b"repeat " * 1000
        stored = io.BytesIO()
        write_zip_to(stored, [entry("a.bin", payload)], compression=zipfile.ZIP_STORED)
        deflated = io.BytesIO()
        write_zip_to(deflated, [entry("a.bin", payload)], compression=zipfile.ZIP_DEFLATED)
        assert _unzip(stored)["a.bin"] == payload == _unzip(deflated)["a.bin"]
        assert len(deflated.getvalue()) < len(stored.getvalue())


class TestArchiveErrorHierarchy:
    def test_unsafe_name_is_archive_error(self):
        assert issubclass(UnsafeEntryName, ArchiveError)

    def test_duplicate_is_archive_error(self):
        assert issubclass(DuplicateEntryName, ArchiveError)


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

    def test_raw_name_is_kept_alongside_the_safe_one(self):
        """报错和结果页里要说**用户打包时那个名字**，不然他对不上自己的文件。"""
        raw = _zip_of({"a\\x.pdf": b"x"})
        with open_zip(raw) as safe:
            assert safe.entries[0].name == "a/x.pdf"
            assert safe.entries[0].raw_name == "a\\x.pdf"
            assert safe.entries[0].size == 1

    def test_directory_entries_are_not_listed(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("files/", b"")
            archive.writestr("files/x.pdf", b"ok")
        with open_zip(buffer.getvalue()) as safe:
            assert safe.names == ("files/x.pdf",)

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

    def test_unsafe_archive_is_an_archive_error(self):
        """调用方想一把捞住这个 cap 的所有错时，只 catch ArchiveError 就够。"""
        assert issubclass(UnsafeArchive, ArchiveError)

    def test_opening_a_name_that_is_not_in_the_zip_raises(self):
        raw = _zip_of({"a.pdf": b"x"})
        with open_zip(raw) as safe, pytest.raises(UnsafeEntryName):
            safe.open("b.pdf")

    def test_not_a_zip_at_all(self):
        """★ 抛本 cap 自己的异常，不是 `zipfile.BadZipFile`——调用方在 app 层，
        它只该认识这个 cap 的异常族（见 `BadArchive` 的说明）。
        """
        with pytest.raises(BadArchive):
            with open_zip(b"this is not a zip"):
                pass
        assert issubclass(BadArchive, ArchiveError)


class TestDecodeEntryName:
    def test_a_utf8_name_with_the_flag_set_is_taken_as_is(self):
        info = zipfile.ZipInfo("中文.pdf")
        info.flag_bits |= 0x800
        assert decode_entry_name(info) == "中文.pdf"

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

    def test_an_ascii_name_is_unaffected_either_way(self):
        assert decode_entry_name(zipfile.ZipInfo("files/1/x.pdf")) == "files/1/x.pdf"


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
