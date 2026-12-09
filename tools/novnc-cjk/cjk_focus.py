#!/usr/bin/env python3
"""远程浏览器里光标一进文本框，就通知 noVNC 页面弹出中文输入框。跑在 noVNC 那个容器里。

页面看不到远程浏览器里的焦点，所以这里经 Chrome 的调试端口（9222）轮询当前页的焦点元素：
进了一个文字输入框（不含密码框）就把 `LDFOCUS:<序号>` 写进 X 的 PRIMARY 选区，x11vnc 会把它
当剪贴板送到页面，`cjk-input.js` 认到这个串就弹框。同一个输入框只通知一次。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request

import websocket

PORT = int(os.environ.get("CJK_CDP_PORT", "9222"))
INTERVAL = 0.3

# 返回当前页「正在编辑的文字输入框」的编号，没有就返回空串。密码框、复选框等不算。
PROBE = """(() => {
  if (document.visibilityState !== "visible") return "";   // 只看当前标签页（没有窗口管理器时 hasFocus 不可靠）
  let e = document.activeElement;
  for (let i = 0; e && i < 5; i++) {
    if (e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
    else if (e.tagName === "IFRAME") { try { e = e.contentDocument.activeElement; } catch (x) { break; } }
    else break;
  }
  if (!e) return "";
  const text = e.tagName === "TEXTAREA" ||
    (e.tagName === "INPUT" && ["text", "search", "email", "url", "tel", ""].includes((e.getAttribute("type") || "").toLowerCase())) ||
    e.isContentEditable;
  if (!text || e.readOnly || e.disabled) return "";
  window.__ldFocusCount = window.__ldFocusCount || 0;
  if (!e.__ldFocusId) e.__ldFocusId = ++window.__ldFocusCount;
  return String(e.__ldFocusId);
})()"""


def pages() -> dict[str, str]:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=2) as reply:
        found = json.load(reply)
    return {t["id"]: t["webSocketDebuggerUrl"] for t in found
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
            and not t.get("url", "").startswith(("devtools://", "chrome-extension://"))}


def probe(conn) -> str:
    conn.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                          "params": {"expression": PROBE, "returnByValue": True}}))
    while True:
        message = json.loads(conn.recv())
        if message.get("id") == 1:
            return str(message.get("result", {}).get("result", {}).get("value") or "")


def notify(count: int) -> None:
    subprocess.run(["xclip", "-i", "-selection", "primary"], input=f"LDFOCUS:{time.time_ns()}-{count}".encode(), timeout=2,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def main() -> None:
    conns: dict[str, websocket.WebSocket] = {}
    seen = ""                      # 上一次通知过的 页面:输入框
    count = 0
    while True:
        time.sleep(INTERVAL)
        try:
            targets = pages()
        except OSError:
            continue               # Chrome 还没起或正在重启
        for gone in set(conns) - set(targets):
            conns.pop(gone).close()
        current = ""
        for tid, url in targets.items():
            try:
                if tid not in conns:
                    conns[tid] = websocket.create_connection(url, timeout=2, suppress_origin=True)
                token = probe(conns[tid])
            except (OSError, websocket.WebSocketException, ValueError):
                conns.pop(tid, None)
                continue
            if token:
                current = f"{tid}:{token}"
                break
        if current and current != seen:
            count += 1
            notify(count)
        seen = current


if __name__ == "__main__":
    sys.exit(main())
