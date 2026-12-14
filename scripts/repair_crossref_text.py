#!/usr/bin/env python
"""修已入库文献里 Crossref 来的脏文字：摘要以「Abstract」开头、小节标题粘在缩进里、
`&amp;`/`&lt;` 原样显示；标题/刊名带 `<i>` 标签或换行。

    .venv/bin/python scripts/repair_crossref_text.py data/tenants/libraries/3.sqlite3          # 只看
    .venv/bin/python scripts/repair_crossref_text.py data/tenants/libraries/3.sqlite3 --apply  # 先备份再改

写入前把库文件拷成 `<库>.pre-text-repair.bak`；只改**有问题**的行，干净的原样不动。
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adapters.sources.crossref import clean_text, tidy_stored_abstract  # noqa: E402
from domain.works.fingerprint import compute_title_year_key  # noqa: E402

_DIRTY = re.compile(r"</?[a-zA-Z][^>]*>|&[a-zA-Z]+;|&#\d+;|\n[ \t]|[ \t]{2,}|(?<!\n)\n(?!\n)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("db")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    db_path = Path(args.db)
    if args.apply:
        shutil.copy2(db_path, db_path.with_name(db_path.name + ".pre-text-repair.bak"))
    conn = sqlite3.connect(db_path)
    rows = conn.execute("select id, title, container_title, abstract, year from works").fetchall()
    changed = 0
    for work_id, title, journal, abstract, year in rows:
        new_title = clean_text(title) if title and _DIRTY.search(title) else title
        new_journal = clean_text(journal) if journal and _DIRTY.search(journal) else journal
        new_abstract = abstract
        if abstract and (re.match(r"\s*(abstract|summary)\b", abstract, re.I) or _DIRTY.search(abstract)):
            new_abstract = tidy_stored_abstract(abstract)
        if (new_title, new_journal, new_abstract) == (title, journal, abstract):
            continue
        changed += 1
        if changed <= 5:
            print(f"#{work_id}: {(abstract or '')[:70]!r}\n     → {(new_abstract or '')[:70]!r}")
        if args.apply:
            key = compute_title_year_key(new_title, year) if new_title and year else None
            conn.execute(
                "update works set title=?, container_title=?, abstract=?, title_year_key=? where id=?",
                (new_title, new_journal, new_abstract, key, work_id),
            )
    if args.apply:
        conn.commit()
    print(f"{'已改' if args.apply else '将改'} {changed} 篇（共 {len(rows)} 篇）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
