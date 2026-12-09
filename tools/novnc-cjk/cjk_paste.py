#!/usr/bin/env python3
"""远程桌面里的中文输入：配合 `cjk-input.js`。跑在 noVNC 那个容器里。

x11vnc 的剪贴板只认单字节编码、按键也只能临时添几十个新字符，所以页面把文字编码成
纯 ASCII（`LDCJK:<序号>:<base64>`）走剪贴板传过来；这里解出原文放回剪贴板，再按一次
Ctrl+V。长度和字符都不受限。
"""

from __future__ import annotations

import base64
import re
import subprocess
import sys
import time

PREFIX = "LDCJK:"


def read() -> str:
    """x11vnc 把客户端送来的剪贴板写进根窗口的 `CUT_BUFFER0`（实测它不一定接管 CLIPBOARD/PRIMARY）。"""
    done = subprocess.run(["xprop", "-root", "-notype", "CUT_BUFFER0"], capture_output=True, timeout=5)
    found = re.search(rb'= "(LDCJK:R?[0-9-]+:[A-Za-z0-9+/=]+)"', done.stdout)
    return found.group(1).decode("ascii") if found else ""


def put(selection: str, data: bytes) -> None:
    # xclip 会留在后台当剪贴板的持有者，所以不能等它的输出
    subprocess.run(["xclip", "-i", "-selection", selection], input=data, timeout=2,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def main() -> None:
    last = read()                       # 启动时缓冲区里的旧内容不要重放
    while True:
        time.sleep(0.2)
        value = read()
        if not value or value == last:
            continue
        last = value
        try:
            _prefix, seq, payload = value.split(":", 2)
            text = base64.b64decode(payload, validate=True)
            text.decode("utf-8")
        except ValueError:
            continue
        put("clipboard", text)
        put("primary", text)
        time.sleep(0.1)
        # 序号以 R 开头 = 替换输入框里原有的全部内容（先全选再粘贴）
        keys = ["ctrl+a", "ctrl+v"] if seq.startswith("R") else ["ctrl+v"]
        subprocess.run(["xdotool", "key", "--clearmodifiers", *keys], check=False)


if __name__ == "__main__":
    sys.exit(main())
