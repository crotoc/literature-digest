import io
import json
import re
import zipfile

import pytest

from caps.bibformats import FORMAT_FOR_EXTENSION, file_refs_of, parse
from caps.blobstore import BlobStore
from caps.blobstore.testing import MemoryBackend
from domain.attachments import create_attachment
from domain.works import add_identifier, create_work
from features.exporting.service import (
    DEFAULT_CITATION_STYLE,
    FORMAT_EXTENSIONS,
    cite_formatted,
    cite_formatted_many,
    cite_keys,
    cite_latex,
    cite_record_text,
    export_attachments_zip,
    export_bibliography,
    export_with_attachments_zip,
    resolve_citation_style,
    set_default_citation_style,
)

LIBRARY = 1
OTHER_LIBRARY = 2
ACCOUNT = 1
OTHER_ACCOUNT = 2


def _work(db, *, title, library_id=LIBRARY, year=2020, doi=None):
    work = create_work(db, library_id=library_id, title=title, year=year)
    if doi:
        add_identifier(db, library_id=library_id, work_id=work.id, scheme="doi", value=doi)
    return work


# ── export_bibliography ──────────────────────────────────────────────────────


def test_export_bibliography_produces_requested_format(db):
    a = _work(db, title="Attention Is All You Need", doi="10.1000/aiayn")
    b = _work(db, title="Deep Residual Learning", doi="10.1000/resnet")

    text = export_bibliography(db, library_id=LIBRARY, work_ids=[a.id, b.id], format="csljson")
    items = json.loads(text)

    assert {item["title"] for item in items} == {"Attention Is All You Need", "Deep Residual Learning"}
    assert {item["DOI"] for item in items} == {"10.1000/aiayn", "10.1000/resnet"}


def test_exported_bibtex_entries_get_distinct_citekeys(db):
    """★ 2026-10-29 修的真缺陷：`_work_to_record` 不设 citekey，而 BibTeX 序列化
    器对空 citekey 的兜底是字面量 `"unknown"`——于是导两条就是两个
    `@article{unknown,`，BibTeX/biber 遇到重复 key 直接报错，而导一份能喂给 LaTeX
    的 .bib 正是这个功能的主要用途。

    **两条记录是承重的**：只导一条的话 `unknown` 和一个真 key 都"能用"，断言
    分辨不出来（§63.3 那条形状）。"""
    a = _work(db, title="Attention Is All You Need", doi="10.1000/aiayn")
    b = _work(db, title="Deep Residual Learning", doi="10.1000/resnet")

    text = export_bibliography(db, library_id=LIBRARY, work_ids=[a.id, b.id], format="bibtex")

    keys = re.findall(r"@\w+\{([^,]+),", text)
    assert len(keys) == 2, text
    assert "unknown" not in keys, text
    assert len(set(keys)) == 2, keys


def test_exported_citekeys_are_the_same_ones_cite_keys_reports(db):
    r"""★「这条记录的 citekey 是什么」只有一个住处。两边不一致的症状很具体：
    界面/`cmd=cite output=key` 告诉你 `\cite{smith2020x}`，而导出的 .bib 里那条
    叫别的名字，于是引用编译不出来。"""
    a = _work(db, title="Attention Is All You Need")
    b = _work(db, title="Attention Is All You Need")   # 同姓同年同首词 → 要去重

    text = export_bibliography(db, library_id=LIBRARY, work_ids=[a.id, b.id], format="bibtex")
    exported = re.findall(r"@\w+\{([^,]+),", text)
    reported = list(cite_keys(db, work_ids=[a.id, b.id]).values())

    assert exported == reported, (exported, reported)
    assert len(set(exported)) == 2, "撞名没去重"


def test_export_bibliography_scopes_to_library_and_given_ids(db):
    mine = _work(db, title="Mine", library_id=LIBRARY)
    foreign = _work(db, title="Foreign", library_id=OTHER_LIBRARY)

    text = export_bibliography(db, library_id=LIBRARY, work_ids=[mine.id, foreign.id], format="csljson")
    items = json.loads(text)

    assert [item["title"] for item in items] == ["Mine"]


# ── export_with_attachments_zip ──────────────────────────────────────────────


def test_export_with_attachments_zip_includes_bibliography_and_file(db):
    store = BlobStore(MemoryBackend())
    work = _work(db, title="Gene Expression Study", doi="10.1000/gxp")
    put_result = store.put(b"%PDF-1.4 fake pdf bytes")
    create_attachment(
        db,
        library_id=LIBRARY,
        work_id=work.id,
        filename="original.pdf",
        digest=put_result.blob.digest,
        size=put_result.blob.size,
    )

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work.id], format="csljson", blob_store=store
    )

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        assert "bibliography.json" in names
        pdf_entries = [n for n in names if n.startswith("attachments/") and n.endswith(".pdf")]
        assert len(pdf_entries) == 1
        assert zf.read(pdf_entries[0]) == b"%PDF-1.4 fake pdf bytes"
        bib_items = json.loads(zf.read("bibliography.json"))
        assert bib_items[0]["title"] == "Gene Expression Study"


def test_export_with_attachments_zip_dedupes_filename_collisions(db):
    store = BlobStore(MemoryBackend())
    work_a = _work(db, title="Same Title", year=2020)
    work_b = _work(db, title="Same Title", year=2020)
    for work in (work_a, work_b):
        put_result = store.put(f"content for {work.id}".encode())
        create_attachment(
            db,
            library_id=LIBRARY,
            work_id=work.id,
            filename="paper.pdf",
            digest=put_result.blob.digest,
            size=put_result.blob.size,
        )

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work_a.id, work_b.id], format="csljson", blob_store=store
    )

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        pdf_entries = sorted(n for n in zf.namelist() if n.endswith(".pdf"))
        assert len(pdf_entries) == 2
        assert pdf_entries[0] != pdf_entries[1]
        contents = {zf.read(n) for n in pdf_entries}
        assert contents == {f"content for {work_a.id}".encode(), f"content for {work_b.id}".encode()}


# ── export_attachments_zip ───────────────────────────────────────────────────


def test_export_attachments_zip_has_no_bibliography_just_the_files(db):
    store = BlobStore(MemoryBackend())
    work = _work(db, title="Gene Expression Study")
    for filename, payload in (("main.pdf", b"main file"), ("supp.pdf", b"supplementary")):
        put_result = store.put(payload)
        create_attachment(
            db, library_id=LIBRARY, work_id=work.id, filename=filename,
            digest=put_result.blob.digest, size=put_result.blob.size,
        )

    data = export_attachments_zip(db, work_id=work.id, blob_store=store)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = set(zf.namelist())
        assert names == {"main.pdf", "supp.pdf"}
        assert zf.read("main.pdf") == b"main file"
        assert zf.read("supp.pdf") == b"supplementary"


def test_export_attachments_zip_dedupes_filename_collisions(db):
    store = BlobStore(MemoryBackend())
    work = _work(db, title="Same Names")
    for payload in (b"first", b"second"):
        put_result = store.put(payload)
        create_attachment(
            db, library_id=LIBRARY, work_id=work.id, filename="paper.pdf",
            digest=put_result.blob.digest, size=put_result.blob.size,
        )

    data = export_attachments_zip(db, work_id=work.id, blob_store=store)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        assert len(names) == 2 and len(set(names)) == 2
        contents = {zf.read(n) for n in names}
        assert contents == {b"first", b"second"}


# ── cite_* ────────────────────────────────────────────────────────────────────


def test_cite_record_text_is_a_single_record(db):
    work = _work(db, title="Solo Record", doi="10.1000/solo")

    text = cite_record_text(db, work_id=work.id, format="csljson")
    items = json.loads(text)

    assert len(items) == 1
    assert items[0]["title"] == "Solo Record"


def test_cite_formatted_includes_title_and_year(db):
    work = _work(db, title="Formatted Citation Example", year=2022)

    apa = cite_formatted(db, work_id=work.id, style="apa")
    vancouver = cite_formatted(db, work_id=work.id, style="vancouver")

    assert "Formatted Citation Example" in apa
    assert "2022" in apa
    assert "Formatted Citation Example" in vancouver
    assert apa != vancouver


def test_cite_formatted_many_renders_every_selected_work(db):
    """批量版：一组 work_id 各自一条，键是 work_id（形状照 `cite_keys`）。"""
    a = _work(db, title="First Batch Citation", year=2020)
    b = _work(db, title="Second Batch Citation", year=2021)

    out = cite_formatted_many(db, work_ids=[a.id, b.id], style="apa")

    assert set(out) == {a.id, b.id}
    assert "First Batch Citation" in out[a.id]
    assert "Second Batch Citation" in out[b.id]


def test_cite_formatted_many_follows_the_style(db):
    """换样式输出要真的变——不然那个设置又是个摆设。"""
    work = _work(db, title="Style Sensitive", year=2022)

    apa = cite_formatted_many(db, work_ids=[work.id], style="apa")[work.id]
    vancouver = cite_formatted_many(db, work_ids=[work.id], style="vancouver")[work.id]

    assert apa != vancouver


def test_cite_formatted_many_agrees_with_the_single_version(db):
    """★ 批量版**复用**单篇版，不是第二份实现。

    两份实现必然漂（换 CSL 引擎那一轮只会改到一处），而漂的后果是"单篇复制
    出来的那条和批量复制出来的那条不一样"——用户看不出是哪边错了。
    """
    work = _work(db, title="One And Many Agree", year=2019)

    assert (
        cite_formatted_many(db, work_ids=[work.id], style="vancouver")[work.id]
        == cite_formatted(db, work_id=work.id, style="vancouver")
    )


def test_cite_formatted_many_on_an_empty_selection_is_an_empty_dict(db):
    assert cite_formatted_many(db, work_ids=[], style="apa") == {}


def test_cite_keys_dedupes_within_the_same_batch(db):
    work_a = _work(db, title="Attention Mechanisms", year=2019)
    work_b = _work(db, title="Attention Mechanisms", year=2019)

    keys = cite_keys(db, work_ids=[work_a.id, work_b.id])

    assert len(set(keys.values())) == 2
    assert keys[work_b.id].startswith(keys[work_a.id])


def test_cite_latex_wraps_generated_keys_with_given_command(db):
    work_a = _work(db, title="Paper A", year=2020)
    work_b = _work(db, title="Paper B", year=2021)

    latex = cite_latex(db, work_ids=[work_a.id, work_b.id], command="citep")
    expected_keys = cite_keys(db, work_ids=[work_a.id, work_b.id])

    assert latex == r"\citep{" + ",".join(expected_keys.values()) + "}"


# ── 引用样式设置 ────────────────────────────────────────────────────────────


def test_resolve_citation_style_defaults_then_honors_account_override(db):
    assert resolve_citation_style(db, account_id=ACCOUNT) == DEFAULT_CITATION_STYLE

    set_default_citation_style(db, account_id=ACCOUNT, style="vancouver")

    assert resolve_citation_style(db, account_id=ACCOUNT) == "vancouver"
    assert resolve_citation_style(db, account_id=OTHER_ACCOUNT) == DEFAULT_CITATION_STYLE


def test_set_default_citation_style_rejects_unknown_style(db):
    with pytest.raises(ValueError, match="引用样式"):
        set_default_citation_style(db, account_id=ACCOUNT, style="mla")


# ── 导出带附件 → 导回来 ───────────────────────────────────────────────────
#
# 2026-10-26。书目文件里写上每个附件在包里的相对路径（BibTeX 的 `file=`、
# RIS 的 `L1`），这样 `app/pages/importing` 那条 zip 路径能把附件挂回去。
# 原来那条裁剪「caps/bibformats 目前没有对应的字段约定」作废了。


def _attach(db, store, work, *, filename, payload=b"%PDF-1.4 fake pdf bytes"):
    put_result = store.put(payload)
    return create_attachment(
        db,
        library_id=LIBRARY,
        work_id=work.id,
        filename=filename,
        digest=put_result.blob.digest,
        size=put_result.blob.size,
        content_type="application/pdf",
    )


def _zip_names(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.namelist()


def _bib_text(data: bytes, name: str) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(name).decode("utf-8")


def test_bibtex_export_writes_the_attachment_path_into_the_file_field(db):
    """★ 写进去的路径必须**就是包里那个条目名**。只断言"有 file= 这个字段"
    是不够的：路径差一个字，导回来附件就配不上，而没有任何一步会报错。
    """
    store = BlobStore(MemoryBackend())
    work = _work(db, title="Gene Expression Study", doi="10.1000/gxp")
    _attach(db, store, work, filename="original.pdf")

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work.id], format="bibtex", blob_store=store
    )

    names = _zip_names(data)
    record = parse("bibtex", _bib_text(data, "bibliography.bib"))[0]
    refs = file_refs_of(record)
    assert len(refs) == 1, record.extra
    assert refs[0].path in names, (refs[0].path, names)
    assert refs[0].title == "original.pdf"
    assert refs[0].media_type == "application/pdf"


def test_ris_export_uses_l1_and_the_import_side_reads_it(db):
    """RIS 没有 `file=`，用 `L1`（一个附件一行，只有路径）。读的那一侧
    (`file_refs_of`) 两种键都认，所以这条同时钉住了两边对得上。
    """
    store = BlobStore(MemoryBackend())
    work = _work(db, title="A RIS Paper", doi="10.1000/ris1")
    _attach(db, store, work, filename="paper.pdf")

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work.id], format="ris", blob_store=store
    )

    text = _bib_text(data, "bibliography.ris")
    assert "L1  - attachments/" in text, text
    refs = file_refs_of(parse("ris", text)[0])
    assert len(refs) == 1
    assert refs[0].path in _zip_names(data)


def test_the_path_written_is_the_renamed_one_when_two_attachments_collide(db):
    """★ 这是这一组里最要紧的一条。两个附件按命名模板渲染出同一个名字时，
    `next_entry_name` 会把第二个改成 `… (2).pdf`——写进 `file=` 的必须是
    **改名之后**那个。

    为什么这条能抓到 bug 而上面那条不能：上面那条只有一个附件，撞不上名，
    所以"先序列化后定名字"那个旧顺序照样能过。
    """
    store = BlobStore(MemoryBackend())
    work = _work(db, title="Two Files", doi="10.1000/two")
    _attach(db, store, work, filename="a.pdf", payload=b"%PDF-1.4 first")
    _attach(db, store, work, filename="b.pdf", payload=b"%PDF-1.4 second")

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work.id], format="bibtex",
        blob_store=store, filename_template="[year]",
    )

    names = _zip_names(data)
    refs = file_refs_of(parse("bibtex", _bib_text(data, "bibliography.bib"))[0])
    assert len(refs) == 2, refs
    # 两个条目真的撞了名并被改了名（不然这条测试测的是另一回事）
    assert sorted(n for n in names if n.startswith("attachments/")) == [
        "attachments/2020 (2).pdf",
        "attachments/2020.pdf",
    ], names
    assert sorted(ref.path for ref in refs) == [
        "attachments/2020 (2).pdf",
        "attachments/2020.pdf",
    ], refs


def test_csljson_export_does_not_invent_a_file_field(db):
    """CSL-JSON 没有附件约定。编一个只有本项目认得的键，别的软件读到的是
    噪音，而我们自己也不会因此多认出一个附件——所以宁可不带。
    """
    store = BlobStore(MemoryBackend())
    work = _work(db, title="CSL Paper", doi="10.1000/csl1")
    _attach(db, store, work, filename="paper.pdf")

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work.id], format="csljson", blob_store=store
    )

    text = _bib_text(data, "bibliography.json")
    assert '"file"' not in text
    assert '"L1"' not in text
    # 附件本身照样在包里（只是书目文件没写路径）
    assert any(n.startswith("attachments/") for n in _zip_names(data))


def test_a_work_with_no_attachments_gets_no_file_field(db):
    store = BlobStore(MemoryBackend())
    work = _work(db, title="Bare Paper", doi="10.1000/bare")

    data = export_with_attachments_zip(
        db, library_id=LIBRARY, work_ids=[work.id], format="bibtex", blob_store=store
    )

    text = _bib_text(data, "bibliography.bib")
    assert "file = " not in text, text
    assert file_refs_of(parse("bibtex", text)[0]) == ()


# ── 两张后缀表必须对得上 ──────────────────────────────────────────────────


def test_every_exported_extension_is_one_the_importer_recognises():
    """★ 钉死 `features/exporting.FORMAT_EXTENSIONS`（格式 → 下载文件叫什么
    后缀）和 `caps/bibformats.FORMAT_FOR_EXTENSION`（后缀 → 按哪种格式解析）
    这两张表对得上：**我们自己导出的文件，必须能被自己导回来**。

    为什么这条测试在 features/exporting 而不在 caps/bibformats：caps 不许
    向上依赖 features，钉不到那边去（`FORMAT_FOR_EXTENSION` 的注释里写了
    这件事）。

    两张表**故意不合并**：这边一种格式只给一个后缀（下载时得挑一个），
    那边要认别名（`.bib` 和 `.bibtex` 都是 bibtex）。问的不是同一个问题。
    """
    for fmt, ext in FORMAT_EXTENSIONS.items():
        assert ext in FORMAT_FOR_EXTENSION, f"导出 {fmt} 用的后缀 .{ext} 导入侧不认"
        assert FORMAT_FOR_EXTENSION[ext] == fmt, (
            f".{ext} 导入侧解成 {FORMAT_FOR_EXTENSION[ext]!r}，但导出侧是 {fmt!r}"
        )


def test_the_two_tables_cover_the_same_formats():
    """别名可以多，格式不能少：`FORMAT_FOR_EXTENSION` 里出现的每种格式都该
    是导出侧也会写的那几种，不然"能导进来但导不出去"。
    """
    assert set(FORMAT_FOR_EXTENSION.values()) == set(FORMAT_EXTENSIONS)
