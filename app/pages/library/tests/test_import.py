import io
import re
import zipfile
from urllib.parse import unquote

PASSWORD = "correct-horse-battery-staple"

SAMPLE_RIS = """TY  - JOUR
AU  - Smith, John
AU  - Doe, Jane
TI  - A Great Paper
T2  - Nature
PY  - 2019/05/12/
VL  - 567
IS  - 7748
SP  - 100
EP  - 110
PB  - Nature Publishing Group
DO  - 10.1038/s41586-019-1234-5
SN  - 1476-4687
UR  - https://example.com/paper
AB  - This is the abstract.
LA  - en
N1  - A note.
ER  -
"""


SAMPLE_BIBTEX = """@article{braced_2021,
  title = {A Braced Title About {CRISPR}},
  author = {Zhao, Qing},
  journal = {Cell},
  year = {2021},
  doi = {10.1016/j.cell.2021.0001}
}
"""


def _register(client, *, username="pat", email="pat@example.org"):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def test_importing_while_logged_out_says_so_instead_of_serving_the_login_page(client):
    """★ 回 **401 + 一句话**，不是登录页的 HTML。这条路由的返回值会被 JS
    原样塞进 ＋Add 那个弹层里，登录页整页 HTML 塞进去就是一团乱码似的东西
    （和 `/activity`、`/settings/logs/fragment` 同一条，§33.6）。
    """
    response = client.post("/l/whatever-1/import", data={"format": "ris", "raw_text": SAMPLE_RIS})

    assert response.status_code == 401
    assert "<html" not in response.text.lower()


def test_the_popup_offers_the_three_pasteable_formats(client):
    """格式下拉现在住在文献库页工具栏的 ＋Add 弹层里（2026-10-27 起导入不再
    是一张单独的页面）。"""
    _register(client)

    response = client.get(_library_url(client))

    assert response.status_code == 200
    assert "ris" in response.text
    assert "bibtex" in response.text
    assert "csljson" in response.text


def test_import_submit_creates_work_and_shows_counts(client):
    _register(client)

    response = _post(client, format="ris", raw_text=SAMPLE_RIS)

    assert response.status_code == 200
    assert "新建" in response.text
    assert "work_id=1" in response.text
    assert "created" in response.text


def test_import_submit_then_appears_in_library(client):
    _register(client)
    _post(client, format="ris", raw_text=SAMPLE_RIS)

    response = client.get("/library")

    assert "A Great Paper" in response.text
    assert "共 1 篇" in response.text


def test_import_submit_rejects_malformed_text(client):
    _register(client)

    response = _post(client, format="ris", raw_text="this is not RIS at all")

    assert response.status_code == 422


def test_import_submit_rejects_unsupported_format(client):
    _register(client)

    response = _post(client, format="endnote-xml", raw_text=SAMPLE_RIS)

    assert response.status_code == 422


def _library_url(client) -> str:
    """当前账号那个库的地址（`/l/<slug>-<id>/`，带尾斜杠）。

    ★ 从 `/library` 的 303 目标读，不写死 1——写死的话以后谁给注册流程加
    第二个默认库，这些测试会**静默地导到另一个库里**还照样绿。
    """
    response = client.get("/library")
    return str(response.url).replace("http://testserver", "")


def _import_url(client) -> str:
    """`POST {这个库}/import`。2026-10-27 起导到哪个库由 **URL** 回答，
    不再有 `library_id` 表单字段（见 `routes_import.py` 的模块说明）。"""
    return _library_url(client) + "import"


def _post(client, **extra):
    return client.post(_import_url(client), data=dict(extra))


def test_the_popup_posts_to_this_librarys_own_url(client):
    """★ 导到哪个库由 **URL** 回答，不是表单字段。

    v1 把目标库写死成"账号的第一个库"；2026-10-26 补成了选库下拉；2026-10-27
    搬进 ＋Add 弹层之后，你本来就站在某个文库里——再摆一个下拉就是同一个问题
    有两个住处了。所以这条既断言 form 的 action 指向**这个**库，也断言那个
    字段**没有**回来。
    """
    _register(client)

    page = client.get(_library_url(client)).text

    # ★ `unquote`：模板写的是 `action="/l/{{ slug_and_id }}/import"`，而
    # `slug_and_id` 是 FastAPI **解码后**的路径参数，所以 HTML 里是
    # `/l/pat-的文库-1/import`（中文原样）；httpx 的 `response.url` 给的是
    # 百分号编码那一版。两个都是同一个地址的合法写法（浏览器提交时自己编码），
    # 比较之前得先统一到一种写法上，否则这条断言测的是编码不是地址。
    assert f'action="{unquote(_import_url(client))}"' in page
    assert 'name="library_id"' not in page


def test_the_popup_takes_files_and_zips(client):
    _register(client)

    page = client.get(_library_url(client)).text

    assert 'enctype="multipart/form-data"' in page
    assert 'name="files"' in page and "multiple" in page
    assert ".bib" in page
    assert ".zip" in page


def test_importing_a_file_picks_the_format_from_its_extension(client):
    """★ 这是文件入口的全部意义：选了个 .bib 就不该再让他在下拉里挑一次。

    下拉里**故意留着 ris**（它管的是粘贴的文本），所以这条同时钉住了
    "文件没有跟着那个下拉走"。
    """
    _register(client)

    response = client.post(
        _import_url(client),
        data={"format": "ris"},
        files={"files": ("zotero.bib", SAMPLE_BIBTEX.encode("utf-8"), "text/plain")},
    )

    assert response.status_code == 200, response.text
    assert "zotero.bib" in response.text
    assert "created" in response.text
    assert "A Braced Title" in client.get("/library").text


def test_a_zotero_title_does_not_keep_its_protection_braces(client):
    """★ Zotero 给每个缩写都套一层 `{}`（排版指令，不是标题的一部分）。
    不脱的话那些字符会一路跟到卡片标题、引用、导出的文件名上。
    """
    _register(client)

    client.post(
        _import_url(client),
        data={"format": "bibtex"},
        files={"files": ("zotero.bib", SAMPLE_BIBTEX.encode("utf-8"), "text/plain")},
    )

    page = client.get("/library").text
    assert "A Braced Title About CRISPR" in page
    assert "{CRISPR}" not in page


def test_an_unknown_extension_fails_only_that_file(client):
    """★ 失败隔离：一批文件里混进一个 .txt，该是**这一个**失败，别的照导。"""
    _register(client)

    response = client.post(
        _import_url(client),
        data={"format": "bibtex"},
        files=[
            ("files", ("notes.txt", b"whatever", "text/plain")),
            ("files", ("good.ris", SAMPLE_RIS.encode("utf-8"), "text/plain")),
        ],
    )

    assert response.status_code == 200, response.text
    assert "notes.txt" in response.text and "认不出这个后缀" in response.text
    assert "A Great Paper" in client.get("/library").text


def test_a_file_that_is_not_utf8_says_so_instead_of_importing_mojibake(client):
    """★ 悄悄退回 latin-1 得到的是乱码，而它一路进库、进引用、进文件名，
    **没有任何一步会报错**。与其让用户事后发现一库乱码，不如当场说清楚。
    """
    _register(client)

    response = client.post(
        _import_url(client),
        data={"format": "bibtex"},
        files={"files": ("gbk.bib", "@article{x, title = {中文标题}}".encode("gbk"), "text/plain")},
    )

    assert response.status_code == 422
    assert "不是 UTF-8 编码" in response.text


def test_a_file_and_a_pasted_text_both_get_imported(client):
    """★ 两边都填了就**两边都导**。"有文件就忽略文本框"那种悄悄的优先级，
    用户看不出来自己粘的那段去哪了。
    """
    _register(client)

    response = client.post(
        _import_url(client),
        data={"format": "bibtex", "raw_text": SAMPLE_BIBTEX},
        files={"files": ("paper.ris", SAMPLE_RIS.encode("utf-8"), "text/plain")},
    )

    assert response.status_code == 200, response.text
    assert "paper.ris" in response.text
    assert "粘贴的文本" in response.text
    page = client.get("/library").text
    assert "A Great Paper" in page
    assert "A Braced Title About CRISPR" in page


def test_submitting_nothing_at_all_says_what_to_do(client):
    _register(client)

    response = _post(client, format="ris", raw_text="   ")

    assert response.status_code == 400
    assert "选一个文件，或者粘一段文本" in response.text


def test_importing_into_someone_elses_library_is_not_found(client):
    """不是你的库和库不存在报同一个错（`resolve_scope` 的规矩）——不这样做的话
    能靠两种不同的报错枚举出别人有多少个库。
    """
    _register(client)
    mine = _import_url(client)
    client.post("/logout")
    _register(client, username="other", email="other@example.org")
    assert _import_url(client) != mine

    response = client.post(mine, data={"format": "ris", "raw_text": SAMPLE_RIS})

    assert response.status_code == 404
    assert "A Great Paper" not in client.get("/library").text


# ── zip：书目 + 附件 ───────────────────────────────────────────────────────

#: 一个能让 `caps/filetype` 认出是 PDF 的最小载荷。附件走的是和手动上传
#: 完全同一条路（`features/uploading.upload_batch`），所以这里不能随便塞
#: 几个字节——探测不出类型的话失败原因会是文件类型，而不是我们想测的配对。
PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"

#: Zotero「BibTeX + Export Files」导出的形状：`file=` 里是 `标题:包内路径:MIME`。
ZOTERO_BIBTEX = """@article{zotero_2022,
  title = {A Paper With {PDF} Attached},
  author = {Lee, Mei},
  journal = {Science},
  year = {2022},
  doi = {10.1126/science.2022.0001},
  file = {Full Text PDF:files/42/Lee - 2022 - A Paper.pdf:application/pdf}
}
"""


def _zip_bytes(items: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in items.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


def _post_zip(client, items: dict[str, bytes], *, name="zotero-export.zip", **extra):
    data = {}
    data.update(extra)
    return client.post(
        _import_url(client), data=data,
        files={"files": (name, _zip_bytes(items), "application/zip")},
    )


def test_a_zip_of_bib_plus_pdf_imports_the_work_and_attaches_the_file(client):
    """★ 「1 / 1」不只是"我们试过了"：`upload_batch` 只在 `blob_store.put` 和
    `create_attachment` 都成功之后才把那一项记成 created，所以这个数字本身
    就是附件真的落库了的证据。
    """
    _register(client)

    response = _post_zip(
        client,
        {
            "refs.bib": ZOTERO_BIBTEX.encode("utf-8"),
            "files/42/Lee - 2022 - A Paper.pdf": PDF_BYTES,
        },
    )

    assert response.status_code == 200, response.text
    assert "zotero-export.zip › refs.bib" in response.text
    assert "created" in response.text
    assert "附件已挂上" in response.text
    assert "1 / 1" in response.text
    assert "A Paper With PDF Attached" in client.get("/library").text


def test_the_attached_file_is_on_the_work_card_and_downloads_byte_for_byte(client):
    """★ 上一条看的是计数，这一条一路验到字节：从**压缩包里**那个条目读出来
    的内容，经 blob store 存进去，再从附件下载链接拿回来，必须一个字节不差。

    这是整条 zip 路径唯一一条端到端的证据——中间任何一步（配对对到别的条目、
    读成了空、存成了别的 blob）都会在这里现形，而结果页上的「1 / 1」看不出来。
    """
    _register(client)
    _post_zip(
        client,
        {
            "refs.bib": ZOTERO_BIBTEX.encode("utf-8"),
            "files/42/Lee - 2022 - A Paper.pdf": PDF_BYTES,
        },
    )

    page = client.get("/library").text
    assert "Lee - 2022 - A Paper.pdf" in page

    link = re.search(r'href="(/l/[^"]*?/attachments/\d+/download)"', page)
    assert link, "文献卡上没有附件下载链接"

    downloaded = client.get(link.group(1))
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == PDF_BYTES


def test_a_path_the_zip_does_not_have_is_reported_and_the_work_still_lands(client):
    """★ 元数据本身是好的——为了一个挂不上的 PDF 把一整批重来，用户得把文件
    再挑一遍。所以这条既断言"报出来了"，也断言"文献还是进去了"；只断言前
    一半的话，整批回滚也能过。
    """
    _register(client)

    response = _post_zip(client, {"refs.bib": ZOTERO_BIBTEX.encode("utf-8")})

    assert response.status_code == 200, response.text
    assert "压缩包里没有这个文件" in response.text
    assert "0 / 1" in response.text
    assert "created" in response.text
    assert "A Paper With PDF Attached" in client.get("/library").text


def test_a_path_is_also_resolved_relative_to_the_bib_inside_the_zip(client):
    """★ 用户把整个导出文件夹打成包时包里多一层 `My Collection/`，而 `file=`
    里是不带这一层的——这是最常见的那种打包方式，不认它等于附件全配不上。
    """
    _register(client)

    response = _post_zip(
        client,
        {
            "My Collection/refs.bib": ZOTERO_BIBTEX.encode("utf-8"),
            "My Collection/files/42/Lee - 2022 - A Paper.pdf": PDF_BYTES,
        },
    )

    assert response.status_code == 200, response.text
    assert "1 / 1" in response.text
    assert "压缩包里没有这个文件" not in response.text


def test_a_file_nobody_references_is_reported_not_guessed_onto_a_work(client):
    """★ 按文件名猜会挂错，而挂错比不挂糟得多：不挂用户看得见（结果页写
    着），挂错要等他哪天点开一篇文献发现是别人的 PDF 才知道。
    """
    _register(client)

    response = _post_zip(
        client,
        {
            "refs.bib": ZOTERO_BIBTEX.encode("utf-8"),
            "files/42/Lee - 2022 - A Paper.pdf": PDF_BYTES,
            "files/99/orphan.pdf": PDF_BYTES,
        },
    )

    assert response.status_code == 200, response.text
    assert "1 / 1" in response.text
    # ★ 数字写死成 1，不是"有这句话就行"：配上了的那个 PDF **不能**也被算进
    # "没人引用"里（那说明认领没记下来），而只断言包含某句话的话两种都能过。
    assert "包里有 1 个文件没有被任何一条记录引用" in response.text
    assert "files/99/orphan.pdf" in response.text


def test_a_zip_with_no_bibliography_file_in_it_says_so(client):
    _register(client)

    response = _post_zip(client, {"files/42/x.pdf": PDF_BYTES})

    assert response.status_code == 422, response.text
    assert "没找到书目文件" in response.text


def test_something_that_is_not_a_zip_says_so(client):
    """★ 这句话要由 caps/archive 自己的异常族说出来——app 层不该为了 catch
    一个 `zipfile.BadZipFile` 去 import zipfile（见 `BadArchive` 的说明）。
    """
    _register(client)

    response = client.post(
        _import_url(client),
        data={},
        files={"files": ("broken.zip", b"this is not a zip at all", "application/zip")},
    )

    assert response.status_code == 422, response.text
    assert "打不开这个压缩包" in response.text


def test_an_unsafe_entry_name_is_skipped_and_reported_not_fatal(client):
    """包里一个 `../` 条目不该让整包导不进来，但**必须报出来**——默默少几个
    附件是最难查的那种问题。
    """
    _register(client)

    response = _post_zip(
        client,
        {
            "refs.bib": ZOTERO_BIBTEX.encode("utf-8"),
            "files/42/Lee - 2022 - A Paper.pdf": PDF_BYTES,
            "../escaped.pdf": PDF_BYTES,
        },
    )

    assert response.status_code == 200, response.text
    assert "1 / 1" in response.text
    assert "名字不安全" in response.text
    assert "../escaped.pdf" in response.text


def test_a_zip_and_a_pasted_text_in_one_submit_both_get_imported(client):
    """"有文件就忽略文本框"那种悄悄的优先级，用户看不出来自己粘的那段去哪了。"""
    _register(client)

    response = _post_zip(
        client,
        {
            "refs.bib": ZOTERO_BIBTEX.encode("utf-8"),
            "files/42/Lee - 2022 - A Paper.pdf": PDF_BYTES,
        },
        format="ris",
        raw_text=SAMPLE_RIS,
    )

    assert response.status_code == 200, response.text
    assert "zotero-export.zip › refs.bib" in response.text
    assert "粘贴的文本" in response.text
    library = client.get("/library").text
    assert "A Paper With PDF Attached" in library
    assert "A Great Paper" in library


# ── 关键词 → 标签 ─────────────────────────────────────────────────────────

KEYWORD_BIBTEX = """@article{kw_2022,
  title = {A Paper With Keywords},
  author = {Lee, Mei},
  year = {2022},
  doi = {10.1126/science.kw.0001},
  keywords = {crispr, single-cell}
}
"""


def test_the_form_offers_the_keyword_checkbox_already_checked(client):
    """★ 「默认开」只有一个住处：模板里那个 `checked`（2026-10-27 起没有
    GET 路由了，所以也没有"路由传 True"这回事）。后端那个 Form 字段的默认值
    **必须**是空串——没勾上时浏览器什么都不发，默认 True 会让这个框根本
    关不掉。
    """
    _register(client)

    page = client.get(_library_url(client)).text

    # 锚到那个 input 标签本身：`"checked" in page` 太松，页面别处出现这个词
    # 也能过（§39.J17 — 永远不会失败的检查比没有检查更糟）。
    tag = re.search(r'<input[^>]*name="apply_keywords"[^>]*>', page)
    assert tag, "表单上没有这个复选框"
    assert "checked" in tag.group(0), tag.group(0)


def test_keywords_become_tags_when_the_box_is_checked(client):
    _register(client)

    response = client.post(
        _import_url(client),
        data={"apply_keywords": "1"},
        files={"files": ("kw.bib", KEYWORD_BIBTEX.encode("utf-8"), "text/plain")},
    )

    assert response.status_code == 200, response.text
    assert "关键词打成标签" in response.text
    library = client.get("/library").text
    assert "crispr" in library
    assert "single-cell" in library


def test_no_tags_when_the_box_is_not_checked(client):
    """★ 复选框没勾上时浏览器**什么都不发**，所以"字段不在"就是"关"。这一条
    钉住的正是那个——哪天有人把 Form 默认值改成 `True` 图省事，这条会红。
    """
    _register(client)

    response = client.post(
        _import_url(client),
        data={},
        files={"files": ("kw.bib", KEYWORD_BIBTEX.encode("utf-8"), "text/plain")},
    )

    assert response.status_code == 200, response.text
    assert "created" in response.text
    assert "关键词打成标签" not in response.text
    library = client.get("/library").text
    assert "A Paper With Keywords" in library
    assert "crispr" not in library


def test_keywords_in_a_zip_become_tags_too(client):
    """zip 那条路和粘文本走的是同一个 `import_records`，但 flag 是另一条
    传参链（`_zip_batches` → `_batches_in_zip`），所以要单独走一遍。
    """
    _register(client)

    response = _post_zip(
        client,
        {
            "refs.bib": KEYWORD_BIBTEX.encode("utf-8"),
            "files/42/x.pdf": PDF_BYTES,
        },
        apply_keywords="1",
    )

    assert response.status_code == 200, response.text
    assert "关键词打成标签" in response.text
    assert "crispr" in client.get("/library").text
