"""部署的最后一步：让**带着用户登录态那个** Chrome 也换成新扩展代码。

为什么需要单独一步：`deploy.sh` 对 `/home/seluser/ext-profile` 那个 Chrome 做得很
彻底（杀进程 → 删 service worker 的注册库 → 重写权限 → 重启）。但真正能取到 PDF 的
是 `/tmp/chrome-manual` 那个——机构代理会话和 Okta 会话都在它里面，**不能为了换代码
把它重启**。于是它只拿到了新文件，跑的还是旧 service worker。

2026-11-03 实测的症状：那个实例的心跳自报 `?build=27`，而 SW 自己报
`getManifest().version = 0.1.28`——文件早就是新的，SW 没换。
用 CDP 调一次 `chrome.runtime.reload()` 就换过去了（0.1.28 → 0.1.30），**登录态没丢**，
之后端到端取件 6/6 全中。

判据：SW 自己报的 `getManifest().version` 要等于磁盘上那份 manifest 的 version。
不达到就非零退出——宁可让部署响一声，也不要留一个"文件新了、代码还是旧的"的实例。
"""
import json
import re
import sys
import time
import urllib.request

CDP = "http://127.0.0.1:9222"
EXT_NAME = "literature-digest 取件助手"
# Paperpile 自己的扩展也有一个 service worker，而且在 /json/list 里排在前面。
# 2026-11-03 按"第一个 service_worker"取，reload 错了对象。所以：
#   ① url 必须是**根目录**的 background.js（Paperpile 的是 background/background.js）
#   ② 再用 getManifest().name 确认一遍
SW_URL = re.compile(r"^chrome-extension://[a-p]{32}/background\.js$")

try:
    import websocket
except ImportError:
    print("-- 跳过 chrome-manual：容器里没有 websocket 模块")
    sys.exit(0)


def targets():
    with urllib.request.urlopen(CDP + "/json/list", timeout=8) as r:
        return json.load(r)


def ask(t, expr):
    ws = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=20)
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
            "expression": expr, "returnByValue": True, "awaitPromise": True}}))
        while True:
            r = json.loads(ws.recv())
            if r.get("id") == 1:
                res = r.get("result", {}).get("result", {})
                return res.get("value", res)
    finally:
        ws.close()


def our_sw():
    for t in targets():
        if t.get("type") != "service_worker" or not SW_URL.match(t.get("url", "")):
            continue
        try:
            if ask(t, "chrome.runtime.getManifest().name") == EXT_NAME:
                return t
        except Exception:
            continue
    return None


try:
    targets()
except Exception as exc:
    print(f"-- 跳过 chrome-manual：9222 上没有 CDP（{type(exc).__name__}）")
    sys.exit(0)

want = json.load(open("/tmp/ld-extension/manifest.json", encoding="utf-8"))["version"]
sw = our_sw()
if sw is None:
    print("-- 跳过 chrome-manual：没找到我们的扩展 SW（它空闲会被回收，心跳会把它唤回来）")
    sys.exit(0)

before = ask(sw, "chrome.runtime.getManifest().version")
print(f"-- chrome-manual 的 SW：{before} → 目标 {want}")
if before == want:
    print("   已经是新的，不用 reload")
    sys.exit(0)

try:
    ask(sw, "chrome.runtime.reload()")
except Exception:
    pass  # reload 会把这条 CDP 连接掐掉，正常

for i in range(24):
    time.sleep(2)
    sw = our_sw()
    if sw is None:
        continue
    now = ask(sw, "chrome.runtime.getManifest().version")
    if now == want:
        print(f"   ✅ 换到 {now}（等了 {(i + 1) * 2}s）")
        sys.exit(0)
print(f"   ❌ reload 之后 SW 还报 {before}，没换过去")
sys.exit(1)
