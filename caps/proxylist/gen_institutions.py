"""从反编译的 Paperpile `bg.js` 里抽出机构代理清单，生成 institutions.json。

**生成的文件不要手改**，要改就改这里再重跑：

    python3 caps/proxylist/gen_institutions.py /root/pp-bg.js caps/proxylist/institutions.json

和 `extension/gen_publisher_rules.py` 同一个套路：源文件（那份 9 MB 的
`bg.js`）不在仓库里，在 VPS 的 `/root/pp-bg.js`。
"""

from __future__ import annotations

import json
import re
import sys

# 条目形状：{url:"<带 $@ 的模板>",name:"...",alt:"..."}
# 要求含 `$@` 足够排他——整份 bg.js 里只有这张表是这个形状。
_ROW = re.compile(
    r'\{url:"(https?://[^"]*\$@[^"]*)",name:"((?:[^"\\]|\\.)*)"(?:,alt:"((?:[^"\\]|\\.)*)")?\}'
)


def _unescape(raw: str) -> str:
    """JS 字符串字面量里的转义 → 真字符。

    **`\\xNN` 必须先转成 `\\u00NN`**：JSON 只认 `\\uXXXX`，直接丢给
    `json.loads` 的话 `\\xc5land University`（Åland）会原样留着一串反斜杠。
    这是第一版踩过的，所以写在这儿。
    """
    text = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: "\\u00" + m.group(1), raw)
    try:
        return json.loads(f'"{text}"')
    except ValueError:
        return raw


def extract(js: str) -> list[list[str]]:
    rows: dict[str, list[str]] = {}
    for match in _ROW.finditer(js):
        template = _unescape(match.group(1))
        name = _unescape(match.group(2))
        alt = _unescape(match.group(3) or "")
        if not name or "$@" not in template:
            continue
        # 同名的只留第一条（表里本来就没有重复，这一行是防回归）
        rows.setdefault(name, [name, alt, template])
    return [rows[name] for name in sorted(rows, key=str.casefold)]


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    js = open(argv[1], encoding="utf-8", errors="replace").read()
    rows = extract(js)
    if len(rows) < 500:
        print(f"只抽到 {len(rows)} 条，不像是完整的表——没写文件", file=sys.stderr)
        return 1
    with open(argv[2], "w", encoding="utf-8") as out:
        out.write("[\n")
        for i, row in enumerate(rows):
            tail = "," if i < len(rows) - 1 else ""
            out.write(json.dumps(row, ensure_ascii=False) + tail + "\n")
        out.write("]\n")
    print(f"写了 {len(rows)} 条到 {argv[2]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
