"""features/extension_dist 单测：打包、DTO、错误处理。"""


from features.extension_dist.contract import ExtensionPackageDTO


def test_extension_package_dto():
    """扩展包 DTO 结构。"""
    dto = ExtensionPackageDTO(
        filename="literature-digest-ext.zip",
        content=b"PK\x03\x04...",  # ZIP magic number
    )
    assert dto.filename == "literature-digest-ext.zip"
    assert dto.content.startswith(b"PK")
    assert dto.content_type == "application/zip"


def test_import_service():
    """服务导入。"""
    from features.extension_dist.service import package_extension
    assert callable(package_extension)


# ★★ 这条规则原来**一个判据都没有**（2026-11-03 发现）。
#
# `package_extension` 是**扫目录**打包的，靠 `test_*`/`deploy*`/`gen_*` 三个前缀
# 把开发期文件排掉。规则本身写在 service.py 里，但没有任何测试钉它——于是：
#   · 新加一个不匹配那三个前缀的开发文件（实际发生过：`reload_logged_in_chrome.py`），
#     它就**直接进了用户下载的 ZIP**；
#   · 服务器上改名/删除留下的残留也一样会被扫进去。
# 而 ZIP 里混进 `deploy.sh` 这种文件不只是不整洁：那里面写着服务器地址。
def test_the_user_download_contains_exactly_the_runtime_files():
    """★ 判据是**白名单**，不是"再跑一遍那条前缀规则"。

    照抄前缀规则的断言永远抓不到"规则漏掉的那个文件"——那就是一条永远不会失败
    的检查。要加一个新的运行时文件，就明确改这张表。
    """
    import io
    import zipfile

    from features.extension_dist import package_extension

    runtime = {
        "manifest.json",
        "background.js",
        "cs-panel.js",
        "cs-wakeup.js",
        "extract.js",
        "publisher_rules.js",
        "options.html",
        "options.js",
        "popup.html",
        "popup.js",
        "icon.png",
        "README.md",
    }
    names = set(zipfile.ZipFile(io.BytesIO(package_extension().content)).namelist())
    assert names - runtime == set(), "开发期的东西混进了用户下载的 ZIP"
    assert runtime - names == set(), "运行时缺件，用户装上去扩展起不来"
