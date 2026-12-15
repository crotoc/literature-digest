"""caps/filematch 。详见 contract.py。"""

from caps.filematch.contract import (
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
