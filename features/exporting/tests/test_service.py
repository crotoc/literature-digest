import io
import json
import re
import zipfile

from caps.bibformats import FORMAT_FOR_EXTENSION, file_refs_of, parse
from caps.blobstore import BlobStore
from caps.blobstore.testing import MemoryBackend
from domain.attachments import create_attachment
from domain.works import add_identifier, create_work
from features.exporting.service import (
    FORMAT_EXTENSIONS,
    cite_keys,
    export_bibliography,
    export_with_attachments_zip,
)

LIBRARY = 1
OTHER_LIBRARY = 2


def _work(db, *, title, library_id=LIBRARY, year=2020, doi=None):
    work = create_work(db, library_id=library_id, title=title, year=year)
    if doi:
        add_identifier(db, library_id=library_id, work_id=work.id, scheme="doi", value=doi)
    return work


# ── export_bibliography ──────────────────────────────────────────────────────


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
