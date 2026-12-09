#!/usr/bin/env python3
"""远程浏览器里光标一进文本框，就通知 noVNC 页面弹出中文输入框。跑在 noVNC 那个容器里。

页面看不到远程浏览器里的焦点，所以这里经 Chrome 的调试端口（9222）轮询当前页的焦点元素：
进了一个文字输入框（不含密码框）就把 `LDFOCUS:<序号>:<框里现有内容>` 写进 X 的 PRIMARY 选区，x11vnc 会把它
当剪贴板送到页面，`cjk-input.js` 认到这个串就弹框。同一个输入框进入时通知一次（页面点了远程画面会请它再通知一次，见 `requested`）；之后它的内容变了，再发 `LDVAL:` 让页面里的框跟着变。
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

PORT = int(os.environ.get("CJK_CDP_PORT", "9222"))
INTERVAL = 0.3

# 返回当前页「正在编辑的文字输入框」的编号和当前内容（JSON），没有就返回空串。密码框、复选框等不算。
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
  const value = e.isContentEditable && e.tagName !== "TEXTAREA" && e.tagName !== "INPUT" ? e.innerText : e.value;
  return JSON.stringify({id: String(e.__ldFocusId), value: String(value || "")});
})()"""


def pages() -> dict[str, str]:
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/list", timeout=2) as reply:
        found = json.load(reply)
    return {t["id"]: t["webSocketDebuggerUrl"] for t in found
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
            and not t.get("url", "").startswith(("devtools://", "chrome-extension://"))}


MAX_CHARS = 20000          # 内容更长就不带过去（带一半再整段替换会丢字）


def probe(conn) -> tuple[str, str | None]:
    """(输入框编号, 当前内容)；没有文字输入框时编号为空。内容过长时为 None。"""
    conn.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                          "params": {"expression": PROBE, "returnByValue": True}}))
    while True:
        message = json.loads(conn.recv())
        if message.get("id") == 1:
            raw = message.get("result", {}).get("result", {}).get("value") or ""
            if not raw:
                return "", None
            found = json.loads(raw)
            value = found["value"]
            return found["id"], (value if len(value) <= MAX_CHARS else None)


def requested() -> str:
    """页面点了远程画面后发来的 `LDREQ:<时间>`（走 x11vnc 的 CUT_BUFFER0）：请再通知一次当前输入框。"""
    done = subprocess.run(["xprop", "-root", "-notype", "CUT_BUFFER0"], capture_output=True, timeout=5)
    found = re.search(rb'= "(LDREQ:[0-9]+)"', done.stdout)
    return found.group(1).decode("ascii") if found else ""


def notify(kind: str, count: int, value: str | None) -> None:
    """`LDFOCUS:`（进了新输入框）或 `LDVAL:`（同一个输入框里内容变了）`<序号>:<当前内容的 base64>`；
    内容没法带就是 `-`，空内容也是 `-`。"""
    body = "-" if not value else base64.b64encode(value.encode()).decode("ascii")
    subprocess.run(["xclip", "-i", "-selection", "primary"], input=f"{kind}:{time.time_ns()}-{count}:{body}".encode(),
                   timeout=2,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def main() -> None:
    conns: dict[str, websocket.WebSocket] = {}
    seen = ""                      # 上一次通知过的 页面:输入框
    seen_value: str | None = None  # 以及当时看到的内容
    count = 0
    last_request = requested()     # 启动前留在缓冲区里的旧请求不算
    while True:
        time.sleep(INTERVAL)
        request = requested()
        if request != last_request:
            last_request = request
            seen = ""              # 当前输入框当作「新进入」，下面会再通知一次
        try:
            targets = pages()
        except OSError:
            continue               # Chrome 还没起或正在重启
        for gone in set(conns) - set(targets):
            conns.pop(gone).close()
        current, content = "", None
        for tid, url in targets.items():
            try:
                if tid not in conns:
                    conns[tid] = websocket.create_connection(url, timeout=2, suppress_origin=True)
                token, content = probe(conns[tid])
            except (OSError, websocket.WebSocketException, ValueError, KeyError):
                conns.pop(tid, None)
                continue
            if token:
                current = f"{tid}:{token}"
                break
        if current and current != seen:
            count += 1
            notify("LDFOCUS", count, content)
        elif current and content is not None and content != seen_value:
            count += 1
            notify("LDVAL", count, content)
        seen = current
        seen_value = content


if __name__ == "__main__":
    sys.exit(main())
