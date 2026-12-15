"""caps/filematch 的对外表面。外部只许 import 这里的东西。"""

from caps.filematch.service import (
    AMBIGUOUS,
    AUTOMATIC,
    EXACT,
    MISSING,
    NAME,
    SUFFIX,
    FileIndex,
    Match,
    basename,
    is_absolute,
    zotero_key,
)

__all__ = ["AMBIGUOUS", "AUTOMATIC", "EXACT", "MISSING", "NAME", "SUFFIX", "FileIndex", "Match", "basename",
           "is_absolute", "zotero_key"]
