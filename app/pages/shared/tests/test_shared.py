"""公开分享的端到端测试：从文献库页铸一条链接 → 用它打开公开页。

为什么整条流程的测试放在这里，而不是分到 `app/pages/library` 那边：铸造
路由虽然挂在文献库页上，但被测的东西是"分享"这一件事——链接铸出来之后
能不能打开、两个开关挡不挡得住、撤销之后还能不能用。拆成两个文件就要
在两边各维护一套"先注册、再导入、再铸链接"的前置，而断言只在一边。
"""

import re

PASSWORD = "correct-horse-battery-staple"

SAMPLE_RIS = """TY  - JOUR
TI  - Shared Sample Paper
AU  - Zhao, Qing
PY  - 2021///
AB  - 这是摘要。
ER  -
"""


def _import_url(client) -> str:
    """`POST {这个库}/import` 的地址。

    2026-10-27 导入从 `/import` 搬到了文库底下（`/l/<slug>-<id>/import`）：
    导到哪个库由 **URL** 回答，不再有 `library_id` 表单字段。`/library` 会
    303 到 `/l/<slug>-<id>/`（带尾斜杠），所以直接接上 `import`。
    """
    response = client.get("/library")
    return str(response.url).replace("http://testserver", "") + "import"


def _register(client, *, username, email):
    return client.post(
        "/register",
        data={"username": username, "email": email, "password": PASSWORD, "confirm_password": PASSWORD},
    )


def _library_url(client) -> str:
    return str(client.get("/library").url).replace("http://testserver", "")


def _import(client, raw_text=SAMPLE_RIS) -> int:
    r = client.post(_import_url(client), data={"format": "ris", "raw_text": raw_text})
    match = re.search(r"work_id=(\d+)", r.text)
    assert match is not None, r.text
    return int(match.group(1))


def _mint(client, library_url, work_ids, **fields):
    data = {"work_ids": list(work_ids), "selection_mode": "explicit"}
    # 只有 bool 才翻成 "true"/"false"（那是两个开关）；收件人、附言这类
    # 字符串字段原样送过去——以前这里一律 `"true" if v else "false"`，
    # 加邮件字段时把地址翻成了 "true"。
    data.update(
        {k: ("true" if v else "false") if isinstance(v, bool) else v for k, v in fields.items()}
    )
    response = client.post(f"{library_url}share", data=data)
    assert response.status_code == 200, response.text
    return response.json()


def _token_of(url: str) -> str:
    return url.rsplit("/s/", 1)[1]


def _upload(client, library_url, work_id, name="notes.txt", body=b"hello attachment"):
    r = client.post(
        f"{library_url}works/{work_id}/attachments/upload",
        files={"file": (name, body, "text/plain")},
    )
    assert r.status_code == 200
    match = re.search(r"attachments/(\d+)/download", r.text)
    assert match is not None, r.text
    return int(match.group(1))


# ── 公开页本身 ───────────────────────────────────────────────────────────


def test_an_unknown_token_is_a_404(client):
    assert client.get("/s/shr_完全不是令牌").status_code == 404


def test_the_public_page_needs_no_login(client):
    """★ 这是全站唯一一个不需要登录的内容页。"""
    _register(client, username="share1", email="share1@example.org")
    work_id = _import(client)
    minted = _mint(client, _library_url(client), [work_id])

    client.post("/logout")
    response = client.get(minted["url"].replace("http://testserver", ""))

    assert response.status_code == 200
    assert "Shared Sample Paper" in response.text
    assert "share1" in response.text  # 分享者的用户名


def test_the_public_page_never_shows_the_owner_email(client):
    _register(client, username="share2", email="share2@example.org")
    work_id = _import(client)
    minted = _mint(client, _library_url(client), [work_id])

    response = client.get(minted["url"].replace("http://testserver", ""))

    assert "share2@example.org" not in response.text


def test_the_public_page_asks_not_to_be_indexed(client):
    """"知道地址的人能看"的链接被搜索引擎收录了，"私密"两个字就没意义了。"""
    _register(client, username="share3", email="share3@example.org")
    work_id = _import(client)
    minted = _mint(client, _library_url(client), [work_id])

    response = client.get(minted["url"].replace("http://testserver", ""))

    assert "noindex" in response.headers.get("x-robots-tag", "")
    assert 'name="robots"' in response.text


def test_the_public_page_has_no_site_navigation(client):
    """收件人不是这个站的用户，给他一排点不动的链接只会让人以为要注册。"""
    _register(client, username="share4", email="share4@example.org")
    work_id = _import(client)
    minted = _mint(client, _library_url(client), [work_id])

    response = client.get(minted["url"].replace("http://testserver", ""))

    assert 'href="/library"' not in response.text
    assert 'href="/settings"' not in response.text


# ── 两个开关 ─────────────────────────────────────────────────────────────


def test_attachments_are_only_listed_when_the_toggle_was_on(client):
    _register(client, username="share5", email="share5@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    _upload(client, library_url, work_id)

    closed = _mint(client, library_url, [work_id], include_files=False)["url"]
    opened = _mint(client, library_url, [work_id], include_files=True)["url"]
    without = client.get(closed.replace("http://testserver", ""))
    with_files = client.get(opened.replace("http://testserver", ""))

    assert "notes.txt" not in without.text
    assert "notes.txt" in with_files.text


def test_the_attachment_url_is_closed_too_not_just_hidden(client):
    """★ 关键：页面上不画下载链接挡不住任何人，地址猜得到也转发得了。"""
    _register(client, username="share6", email="share6@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    attachment_id = _upload(client, library_url, work_id)

    open_token = _token_of(_mint(client, library_url, [work_id], include_files=True)["url"])
    closed_token = _token_of(_mint(client, library_url, [work_id], include_files=False)["url"])
    client.post("/logout")

    assert client.get(f"/s/{open_token}/a/{attachment_id}").status_code == 200
    assert client.get(f"/s/{closed_token}/a/{attachment_id}").status_code == 404


def test_a_link_cannot_reach_an_attachment_of_a_work_it_does_not_cover(client):
    """★ 关键：拿着一条合法链接去取**别的**文献的附件。"""
    _register(client, username="share7", email="share7@example.org")
    library_url = _library_url(client)
    shared_work = _import(client)
    private_work = _import(client, "TY  - JOUR\nTI  - Private Paper\nPY  - 2022///\nER  -\n")
    _upload(client, library_url, shared_work)
    private_attachment = _upload(client, library_url, private_work, name="private.txt")

    token = _token_of(_mint(client, library_url, [shared_work], include_files=True)["url"])
    client.post("/logout")

    assert client.get(f"/s/{token}/a/{private_attachment}").status_code == 404


def test_notes_are_off_unless_asked_for(client):
    _register(client, username="share8", email="share8@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    client.post(f"{library_url}works/{work_id}/note", data={"content": "我自己写的想法"})

    default_view = client.get(_mint(client, library_url, [work_id])["url"].replace("http://testserver", ""))
    opted_in = client.get(
        _mint(client, library_url, [work_id], include_notes=True)["url"].replace("http://testserver", "")
    )

    assert "我自己写的想法" not in default_view.text
    assert "我自己写的想法" in opted_in.text


# ── 铸造与撤销 ───────────────────────────────────────────────────────────


def test_sharing_nothing_is_refused(client):
    _register(client, username="share9", email="share9@example.org")
    response = client.post(f"{_library_url(client)}share", data={"selection_mode": "explicit"})
    assert response.status_code == 400


def test_every_mint_is_a_new_link(client):
    _register(client, username="share10", email="share10@example.org")
    library_url = _library_url(client)
    work_id = _import(client)

    first = _mint(client, library_url, [work_id])["url"]
    second = _mint(client, library_url, [work_id])["url"]

    assert first != second
    assert client.get(first.replace("http://testserver", "")).status_code == 200
    assert client.get(second.replace("http://testserver", "")).status_code == 200


def test_revoking_kills_the_link_immediately(client):
    _register(client, username="share11", email="share11@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    url = _mint(client, library_url, [work_id])["url"].replace("http://testserver", "")

    page = client.get(library_url)
    share_id = int(re.search(r"share-revoke-(\d+)", page.text).group(1))
    client.post(f"{library_url}shares/{share_id}/revoke", data={})

    assert client.get(url).status_code == 404


def test_the_panel_lists_live_links_without_showing_them(client):
    """列表是用来撤销的。链接本身拿不回来（入库只有哈希），所以不该出现在这里。"""
    _register(client, username="share12", email="share12@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    token = _token_of(_mint(client, library_url, [work_id])["url"])

    page = client.get(library_url)

    assert "share-revoke-" in page.text
    assert token not in page.text


def test_a_link_cannot_be_minted_for_another_persons_library(client):
    """explicit 模式下 id 是从浏览器回来的，必须过库边界校验。"""
    _register(client, username="share13", email="share13@example.org")
    outsider_library = _library_url(client)
    victim_work = _import(client)
    client.post("/logout")

    _register(client, username="share14", email="share14@example.org")
    attacker_library = _library_url(client)
    response = client.post(
        f"{attacker_library}share",
        data={"work_ids": [victim_work], "selection_mode": "explicit"},
    )

    # 别的库的 id 被静默丢弃 → 没有可分享的东西 → 400，而不是铸出一条
    # 能看到别人文献的链接。
    assert response.status_code == 400
    assert outsider_library != attacker_library


def test_a_work_without_authors_has_no_dangling_separator(client):
    """没有作者时不能渲染成「· 2026 · Genome Biology」。

    这是实跑截图里看出来的——每一项都自己带一个前导 " · " 的写法，
    第一项为空时那个点就孤零零挂在最前面。
    """
    _register(client, username="share15", email="share15@example.org")
    library_url = _library_url(client)
    raw = "TY  - JOUR\nTI  - Anonymous Paper\nPY  - 2024///\nJO  - Some Journal\nER  -\n"
    no_authors = _import(client, raw)
    url = _mint(client, library_url, [no_authors])["url"].replace("http://testserver", "")

    text = client.get(url).text

    assert "Anonymous Paper" in text
    assert "· 2024" not in text
    assert "2024" in text


# ── 导出 ─────────────────────────────────────────────────────────────────


def test_the_recipient_can_export_the_whole_link(client):
    _register(client, username="share16", email="share16@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    token = _token_of(_mint(client, library_url, [work_id])["url"])
    client.post("/logout")

    ris = client.get(f"/s/{token}/export?format=ris")

    assert ris.status_code == 200
    assert "Shared Sample Paper" in ris.text
    assert ris.headers["content-disposition"].endswith('filename="shared-bibliography.ris"')


def test_every_format_comes_back_with_its_own_extension(client):
    _register(client, username="share17", email="share17@example.org")
    library_url = _library_url(client)
    token = _token_of(_mint(client, library_url, [_import(client)])["url"])

    for fmt, ext in (("ris", "ris"), ("bibtex", "bib"), ("csljson", "json")):
        r = client.get(f"/s/{token}/export?format={fmt}")
        assert r.status_code == 200, fmt
        assert f'filename="shared-bibliography.{ext}"' in r.headers["content-disposition"]

    assert client.get(f"/s/{token}/export?format=docx").status_code == 404


def test_the_zip_carries_the_bibliography_and_the_files(client):
    import io
    import zipfile

    _register(client, username="share18", email="share18@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    _upload(client, library_url, work_id)
    token = _token_of(_mint(client, library_url, [work_id], include_files=True)["url"])
    client.post("/logout")

    response = client.get(f"/s/{token}/export?format=ris&attachments=true")

    assert response.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert "bibliography.ris" in names
    assert any(n.startswith("attachments/") for n in names)


def test_no_zip_when_the_files_toggle_is_off(client):
    """★ 页面上不画那个链接挡不住任何人——地址是猜得到的。"""
    _register(client, username="share19", email="share19@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    _upload(client, library_url, work_id)
    token = _token_of(_mint(client, library_url, [work_id], include_files=False)["url"])
    client.post("/logout")

    assert f"/s/{token}/export?format=ris&attachments=true" not in client.get(f"/s/{token}").text
    assert client.get(f"/s/{token}/export?format=ris&attachments=true").status_code == 404
    # 纯文本导出不受附件开关影响
    assert client.get(f"/s/{token}/export?format=ris").status_code == 200


def test_the_record_note_follows_the_notes_toggle(client):
    """记录自带的备注（RIS 的 N1）在编辑表单里是能打字的，不是纯书目字段。

    关掉"一起分享笔记"却让它从导出文件里漏出去，就是个意外。
    """
    _register(client, username="share20", email="share20@example.org")
    library_url = _library_url(client)
    raw = "TY  - JOUR\nTI  - Noted Paper\nPY  - 2023///\nN1  - 这是记录自带的备注\nER  -\n"
    work_id = _import(client, raw)
    closed = _token_of(_mint(client, library_url, [work_id])["url"])
    opened = _token_of(_mint(client, library_url, [work_id], include_notes=True)["url"])

    assert "这是记录自带的备注" not in client.get(f"/s/{closed}/export?format=ris").text
    assert "这是记录自带的备注" in client.get(f"/s/{opened}/export?format=ris").text


def test_a_revoked_link_cannot_be_exported(client):
    _register(client, username="share21", email="share21@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    token = _token_of(_mint(client, library_url, [work_id])["url"])

    page = client.get(library_url)
    share_id = int(re.findall(r"share-revoke-(\d+)", page.text)[0])
    client.post(f"{library_url}shares/{share_id}/revoke", data={})

    assert client.get(f"/s/{token}/export?format=ris").status_code == 404


def test_the_export_row_is_on_the_page(client):
    _register(client, username="share22", email="share22@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    _upload(client, library_url, work_id)
    url = _mint(client, library_url, [work_id], include_files=True)["url"]

    text = client.get(url.replace("http://testserver", "")).text

    assert "导出这 1 篇" in text
    assert "含附件打包 ZIP" in text


# ── 用邮件把链接发出去 ───────────────────────────────────────────────────
#
# 发信这件事本身在 `features/mail_delivery` 和 `adapters/delivery/smtp` 里
# 用桩测过了（连接、登录、header injection、超时）。这里测的是**app 层的
# 编排**：收件人从哪来、信里写了什么、发失败了链接怎么办。


def _configure_smtp(client):
    # 2026-10-23：这张卡片从「一个账号恰好一条」改成了列表 + 一条生效
    # （§54），所以入口是 `/settings/mail-profiles`。第一条自动生效，
    # 所以建完就能发信——这里要的就是那个前提。
    r = client.post(
        "/settings/mail-profiles",
        data={
            "name": "测试发信",
            "host": "smtp.example.org",
            "port": "587",
            "security": "starttls",
            "username": "me@example.org",
            "from_addr": "me@example.org",
            "password": "app-password",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303, r.text


def _capture_mail(monkeypatch):
    """把 app 层调的那个 `send_mail` 换成记账的桩。

    打的是 `app.pages.library.routes_share` 里那个名字，不是
    `features.mail_delivery` 的——路由模块在 import 时就把它绑到自己的
    全局里了，改源模块的属性对已经绑好的名字没用。
    """
    sent = {}

    def fake_send_mail(session, *, account_id, to_addrs, subject, body, transport=None):
        sent.update(account_id=account_id, to_addrs=list(to_addrs), subject=subject, body=body)

    monkeypatch.setattr("app.pages.library.routes_share.send_mail", fake_send_mail)
    return sent


def test_no_recipients_means_no_mail_is_attempted(client):
    _register(client, username="mailnone", email="mailnone@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    minted = _mint(client, library_url, [work_id])
    assert minted["mailed_to"] == []
    assert minted["mail_error"] is None


def test_the_link_still_works_when_the_mail_cannot_be_sent(client):
    """★ 发信失败不回滚铸造。把整件事判成失败会留下一条用户看不见、
    却真的能打开的分享——所以链接照样给，错误另说。"""
    _register(client, username="mailunset", email="mailunset@example.org")
    library_url = _library_url(client)
    work_id = _import(client)
    minted = _mint(client, library_url, [work_id], email_to="friend@example.org")

    assert minted["mail_error"]  # 没配 SMTP
    assert minted["mailed_to"] == []
    assert client.get(f"/s/{_token_of(minted['url'])}").status_code == 200


def test_the_mail_carries_the_link_and_the_note(client, monkeypatch):
    _register(client, username="mailsend", email="mailsend@example.org")
    _configure_smtp(client)
    sent = _capture_mail(monkeypatch)
    library_url = _library_url(client)
    work_id = _import(client)

    minted = _mint(
        client,
        library_url,
        [work_id],
        email_to="a@example.org, b@example.org",
        email_message="看看这个",
    )

    assert minted["mail_error"] is None
    assert minted["mailed_to"] == ["a@example.org", "b@example.org"]
    assert sent["to_addrs"] == ["a@example.org", "b@example.org"]
    assert "mailsend" in sent["subject"]
    assert minted["url"] in sent["body"]
    assert "看看这个" in sent["body"]


def test_the_mail_never_leaks_the_senders_email_address(client, monkeypatch):
    """和公开页同一条规矩：收件人该知道是谁分享的（用户名），但邮箱是
    账号的联系方式，不该因为对方分享了几篇文献就交出去。"""
    _register(client, username="mailpriv", email="mailpriv@example.org")
    _configure_smtp(client)
    sent = _capture_mail(monkeypatch)
    library_url = _library_url(client)
    work_id = _import(client)

    _mint(client, library_url, [work_id], email_to="a@example.org")
    assert "mailpriv@example.org" not in sent["subject"] + sent["body"]


def test_copy_to_me_adds_my_own_address(client, monkeypatch):
    _register(client, username="mailcopy", email="mailcopy@example.org")
    _configure_smtp(client)
    sent = _capture_mail(monkeypatch)
    library_url = _library_url(client)
    work_id = _import(client)

    _mint(
        client,
        library_url,
        [work_id],
        email_to="a@example.org",
        email_copy_to_me="true",
    )
    assert sent["to_addrs"] == ["a@example.org", "mailcopy@example.org"]


def test_copy_to_me_alone_is_enough_to_send(client, monkeypatch):
    """只勾"也发一份给我自己"、收件人框留空，也该真的发出去——否则那个
    勾选框在"我只想给自己留个存档"这个用法下是死的。"""
    _register(client, username="mailself", email="mailself@example.org")
    _configure_smtp(client)
    sent = _capture_mail(monkeypatch)
    library_url = _library_url(client)
    work_id = _import(client)

    minted = _mint(client, library_url, [work_id], email_copy_to_me="true")
    assert sent["to_addrs"] == ["mailself@example.org"]
    assert minted["mailed_to"] == ["mailself@example.org"]


def test_the_email_box_only_shows_up_once_smtp_is_configured(client):
    """没配就不摆输入框——摆一个发不出去的框比直接说"先去配一下"更糟。"""
    _register(client, username="mailbox", email="mailbox@example.org")
    library_url = _library_url(client)
    _import(client)

    before = client.get(library_url).text
    assert 'id="share-email-to"' not in before
    assert "/settings#mail" in before

    _configure_smtp(client)
    after = client.get(library_url).text
    assert 'id="share-email-to"' in after
