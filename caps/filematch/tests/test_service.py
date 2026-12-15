import unicodedata

import pytest

from caps.filematch import AMBIGUOUS, EXACT, MISSING, NAME, SUFFIX, FileIndex, zotero_key

FILES = ["Export/files/42/x.pdf", "Export/files/43/x.pdf", "Export/files/44/only.pdf",
         "storage/ABCD2345/paper.pdf", "storage/WXYZ6789/paper.pdf"]


@pytest.mark.parametrize(("wanted", "level", "path"), [
    ("files/42/x.pdf", EXACT, "Export/files/42/x.pdf"),
    ("/Users/me/Zotero/storage/ABCD2345/paper.pdf", SUFFIX, "storage/ABCD2345/paper.pdf"),
    (r"D:\Zotero\storage\WXYZ6789\paper.pdf", SUFFIX, "storage/WXYZ6789/paper.pdf"),
    ("/elsewhere/only.pdf", NAME, "Export/files/44/only.pdf"),
    ("only.pdf", NAME, "Export/files/44/only.pdf"),
    ("/elsewhere/paper.pdf", AMBIGUOUS, None),
    ("files/99/none.pdf", MISSING, None),
    ("", MISSING, None),
])
def test_levels(wanted, level, path):
    match = FileIndex(FILES).match(wanted)
    assert (match.level, match.path) == (level, path)


def test_mac_unicode_case_and_braces():
    mac = unicodedata.normalize("NFD", "Papers/2020/Müller {CRISPR} é.PDF")
    assert FileIndex([mac]).match("/Users/me/Papers/2020/Müller CRISPR é.pdf").path == mac


def test_the_shallower_exact_path_wins_over_a_nested_copy():
    index = FileIndex(["files/1/a.pdf", "backup/files/1/a.pdf"])
    assert index.match("files/1/a.pdf").path == "files/1/a.pdf"


def test_zotero_key():
    assert zotero_key("C:/Users/me/Zotero/storage/229AN86J/a b.pdf") == "229AN86J"
    assert zotero_key("files/42/x.pdf") is None
