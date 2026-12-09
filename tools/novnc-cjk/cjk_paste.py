#!/usr/bin/env python3
"""远程桌面里的中文输入：配合 `cjk-input.js`。跑在 noVNC 那个容器里。

x11vnc 的剪贴板只认单字节编码、按键也只能临时添几十个新字符，所以页面把文字编码成
纯 ASCII（`LDCJK:<序号>:<base64>`）走剪贴板传过来；这里解出原文放回剪贴板，再按一次
Ctrl+V。长度和字符都不受限。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

import websocket

PREFIX = "LDCJK:"
PORT = int(os.environ.get("CJK_CDP_PORT", "9222"))

# 当前页「正在编辑的文字输入框」（找法和 cjk_focus.py 一致），选中它的全部内容
SELECT_ALL = """(() => {
  if (document.visibilityState !== "visible") return false;
  let e = document.activeElement;
  for (let i = 0; e && i < 5; i++) {
    if (e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
    else if (e.tagName === "IFRAME") { try { e = e.contentDocument.activeElement; } catch (x) { break; } }
    else break;
  }
  if (!e) return false;
  if (e.tagName === "TEXTAREA" || e.tagName === "INPUT") { if (e.readOnly || e.disabled) return false; e.select(); return true; }
  if (!e.isContentEditable) return false;
  const range = document.createRange();
  range.selectNodeContents(e);
  const selection = getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
  return true;
})()"""


def replace_via_browser(text: str) -> bool:
    """用 Chrome 调试端口把当前输入框的全部内容换成 text，像打字一样触发 input 事件。
    比「全选再 Ctrl+V」稳：不依赖窗口焦点，也不会误按到别处。找不到输入框返回 False。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=2) as reply:
            targets = [t for t in json.load(reply) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    except OSError:
        return False
    for target in targets:
        try:
            conn = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=3, suppress_origin=True)
        except (OSError, websocket.WebSocketException):
            continue
        try:
            def call(method: str, params: dict) -> dict:
                conn.send(json.dumps({"id": 1, "method": method, "params": params}))
                while True:
                    message = json.loads(conn.recv())
                    if message.get("id") == 1:
                        return message.get("result", {})

            if not call("Runtime.evaluate", {"expression": SELECT_ALL, "returnByValue": True}) \
                    .get("result", {}).get("value"):
                continue
            if text:
                call("Input.insertText", {"text": text})
            else:
                call("Runtime.evaluate", {"expression": 'document.execCommand("delete")'})
            return True
        except (OSError, websocket.WebSocketException, ValueError):
            continue
        finally:
            conn.close()
    return False


def read() -> str:
    """x11vnc 把客户端送来的剪贴板写进根窗口的 `CUT_BUFFER0`（实测它不一定接管 CLIPBOARD/PRIMARY）。"""
    done = subprocess.run(["xprop", "-root", "-notype", "CUT_BUFFER0"], capture_output=True, timeout=5)
    found = re.search(rb'= "(LDCJK:R?[0-9-]+:[A-Za-z0-9+/=-]+)"', done.stdout)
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
            text = b"" if payload == "-" else base64.b64decode(payload, validate=True)
            text.decode("utf-8")
        except ValueError:
            continue
        if seq.startswith("R"):         # 替换输入框内容：直接写进去；找不到输入框（光标已经挪走）就什么也不做
            replace_via_browser(text.decode("utf-8"))
            continue
        put("clipboard", text)
        put("primary", text)
        time.sleep(0.1)
        subprocess.run(["xdotool", "key", "--clearmodifiers", "ctrl+v"], check=False)


if __name__ == "__main__":
    sys.exit(main())
