# "测试 SSO 连接"操作手册——AI 自己开车，人只做人该做的那一步

2026-11-09 定。用户说"测试SSO连接"/"帮我手工测一下去登录"时，照这份手册走，不用
再重新问一遍怎么做。方法论见共同技能 `cdp-driven-manual-test`（跨项目通用的那部分
在那边）；这份文档是**这个项目里的具体参数和已经踩过的坑**。

## 环境速查

- 容器：`paperpile-check`（`selenium/standalone-chrome`），`chrome-manual`
  （`/tmp/chrome-manual`，带真实登录态）是要操作的那个 Chrome。
- CDP 端口 `9222` 只能从容器**内部**访问，驱动代码整段用
  `docker exec -u seluser paperpile-check python3 ...` 跑。
- noVNC 给用户看画面：`http://38.102.124.229:7900`（密码通常是 `secret`）。
- 容器里的 DISPLAY 是 `:99`（`docker exec paperpile-check cat /proc/<chrome主进程pid>/environ`
  能查，`chrome-manual` 主进程命令行里没写 DISPLAY，是 env 传的）。
- 我们自己的服务是本机 `http://172.17.0.1:18002`（从容器内访问宿主机的网关地址；
  用 `127.0.0.1` 不行，容器和宿主机不是同一个网络命名空间）。
- 设置页机构代理这块的测试账号：代理模板 `proxy.library.vanderbilt.edu`，真实落地
  判据是 host 含 `onlinelibrary`（`PROXY_PROBE_HOST_PATTERN`）。

## 清登录态（强制走一遍真实 SSO 用）

只清**会话类**的两处，不动文献库/出版商那些站点自己的 cookie（没必要、也犯不上碰）：

- `.proxy.library.vanderbilt.edu` 上的 `ezproxy`/`ezproxyl`/`ezproxyn`——EZproxy
  自己的会话，这三个没了代理就判"没登录"。
- `onevu.vanderbilt.edu` 上的 `DT`/`okta_user_lang`/`ln`/`proximity_*`/`luf_*`/
  `JSESSIONID`/`idx`——Vanderbilt 的 Okta（OneVU）会话，这些没了才会真的要走一遍
  用户名→MFA→密码，不然 Okta 记得你، 直接跳过认证。

用我们自己扩展的 `cookies` 权限删（扩展本来就有这个权限，不用额外开 CDP 的
`Network.clearBrowserCookies`，那个范围太大）：

```python
# docker exec -u seluser paperpile-check python3 - <<'PY'
import json, urllib.request, websocket

EXT_ID = "dlheldolfgecfihgkgiolganlcnbdbod"  # 我们自己扩展的 id，见下方「怎么找 id」
TARGET_DOMAINS = {"proxy.library.vanderbilt.edu", "onevu.vanderbilt.edu"}

def targets():
    with urllib.request.urlopen("http://127.0.0.1:9222/json/list", timeout=8) as r:
        return json.load(r)

def ask(ws_url, expr, timeout=20):
    ws = websocket.create_connection(ws_url, timeout=timeout)
    ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                         "params": {"expression": expr, "returnByValue": True, "awaitPromise": True}}))
    while True:
        r = json.loads(ws.recv())
        if r.get("id") == 1:
            ws.close()
            return r.get("result", {}).get("result", {}).get("value")

sw = next(t for t in targets() if t.get("type") == "service_worker" and EXT_ID in t.get("url", ""))
cookies = ask(sw["webSocketDebuggerUrl"], "new Promise(res => chrome.cookies.getAll({}, res))")
to_remove = [c for c in cookies if c.get("domain", "").lstrip(".") in TARGET_DOMAINS]
expr = """
new Promise(async (resolve) => {
  const targets = %s;
  const results = [];
  for (const c of targets) {
    const url = (c.secure ? "https://" : "http://") + c.domain.replace(/^\\./, "") + c.path;
    results.push(await chrome.cookies.remove({ url, name: c.name }));
  }
  resolve(results.length);
})
""" % json.dumps(to_remove)
print(ask(sw["webSocketDebuggerUrl"], expr, timeout=30), "条已删")
# PY
```

**怎么找扩展/标签页的 id**：`docker exec paperpile-check curl -s
http://127.0.0.1:9222/json/list`，按 `type` 过滤——`service_worker` 找我们自己的
扩展（`url` 里带 `dlheldolfgecfihgkgiolganlcnbdbod`），`page` 找设置页（`url` 含
`172.17.0.1:18002/settings`）。**每次 Chrome 重启/标签页重开 id 都会变**，不能
硬编码存一份长期有效的，每轮测试开头现查一遍。

## 点「去登录」+ 量开标签页延迟（可选，验证"秒开"用）

```python
# TARGET_ID = 当前设置页的 page id
expr_click = """
(() => { const b = document.querySelector('#proxy-login-form button[type=submit]');
  if (!b) return 'NO_BUTTON'; b.click(); return 'CLICKED'; })()
"""
# 点完之后轮询 /json/list，找 before_ids 里没有的新 page target——出现延迟正常
# 应该在 1 秒以内（有 cs-wakeup.js 的即时唤醒）；超过几秒说明唤醒通道没接上，
# 先去查 extension/background.js 的 syncWakeupContentScript 有没有正常注册。
```

## 走 Okta 真实登录流程

**每一步做完都重新读一遍页面当前的 `document.body.innerText`，不要凭上一轮的
DOM 结构猜**——Okta 是单页应用，同一个 URL 在不同步骤之间内容完全不一样，
而且账号配置不同（要不要密码、MFA 顺序）每次可能不一样，别死记硬背一套固定脚本，
**每轮都现查当前页面写的是什么，按它走**。

典型顺序（这次实测过的一种，不保证每次一样）：

1. **用户名页**（`Email or VUnetID`）——`identifier` 字段，**不是密码**，可以
   直接填：
   ```js
   const el = document.getElementById('input27'); // id 可能变，先查 input 列表
   el.focus(); el.value = 'chenr6';
   el.dispatchEvent(new Event('input', {bubbles:true}));
   el.dispatchEvent(new Event('change', {bubbles:true}));
   document.querySelector('input[type=submit]').click();
   ```
2. **选验证方式页**（"Verify it's you with a security method"）——列出的选项
   通常有 `Enter a code`（Okta Verify TOTP）、`Get a push notification`、
   `Password`、`Security Key or Biometric`。**选 push**（最快，不用等用户翻手机
   找验证码）：
   ```js
   const links = Array.from(document.querySelectorAll('a[data-se=button]'));
   const target = links.find(a => a.closest('li,div,section')?.textContent.includes('push notification'));
   (target || links[1]).click();
   ```
   点完页面会显示"Push notification sent"——**这一步喊用户去手机上批准**，
   不是 AI 能做的事。
3. **等批准**：批准之后 Okta 常见会**跳回"选验证方式"页**、但这次只剩
   `Password`/`Security Key` 选项（push 当一个因子消耗掉了，可能还要第二因子）——
   **不要假设批准完就直接登录成功了，继续读页面内容确认下一步是什么**。
4. **选 Password**，弹出密码输入框。**这一步起，密码内容不能碰**——但填充这个
   动作本身可以靠 Chrome 自己记住的密码走，不用喊用户手动打字，见下一节。
5. 密码填好（不管是用户自己打的还是下面这条自动填充的）之后，点 **Verify**：
   ```js
   const btn = Array.from(document.querySelectorAll('input[type=submit],button'))
     .find(b => (b.value||b.textContent||'').trim() === 'Verify');
   btn.click();
   ```
6. 提交之后应该很快（几秒内）落地到 `onlinelibrary-wiley-com.proxy.library.
   vanderbilt.edu`，扩展的事件驱动监听立刻关标签页——job 转 `succeeded/proxy_ok`。

## 密码这一步：CDP 够不到，混合用 xdotool + 截图

Chrome"记住的密码"下拉建议是**浏览器原生 UI 层**画的，不在页面 DOM 里——
`document.querySelector` 找不到它，CDP 的 `Input.dispatchMouseEvent`/
`dispatchKeyEvent`（页面级别）对准确坐标点击/按键也**叫不出来、选不中它**
（试过，按键发出去了但字段值还是空的）。

真正能用的办法：**真实 OS 级输入**，不走 CDP 的页面级 Input 域，走 `xdotool`
（容器里已经装了）对着 `DISPLAY=:99` 直接发鼠标事件，和 noVNC 里一个真人在点
是同一条路：

1. 先用 CDP 读密码框在**页面 viewport** 里的位置（`getBoundingClientRect()`），
   `Input.dispatchMouseEvent` 对它发一次真实点击——这一步**是**能用 CDP 做的，
   作用是让输入框获得焦点、触发 Chrome 判断"这是个密码框、该不该弹建议"。
2. 截一张**真实桌面**的图确认建议下拉框弹出来了没有、弹在哪：
   ```bash
   docker exec paperpile-check bash -c \
     "ffmpeg -f x11grab -video_size 1920x1080 -i :99.0 -frames:v 1 -update 1 -y /tmp/shot.png"
   docker cp paperpile-check:/tmp/shot.png <本地路径>
   ```
   然后用 Read 工具把这张图读进来**看**——下拉框会显示成"用户名 + 打码的密码 +
   站点名"几行，找到想要那个账号（这次是 `chenr6`）所在行的大致像素坐标。
3. 按**截图上的像素坐标**（不是页面 viewport 坐标——截图是整个桌面，包含浏览器
   地址栏/书签栏那部分高度）用 `xdotool` 真实点一下那一行：
   ```bash
   docker exec paperpile-check bash -c "DISPLAY=:99 xdotool mousemove <x> <y> click 1"
   ```
4. 再截一张图确认密码框里出现了圆点、`Verify`/提交按钮亮起来了——**到此为止，
   不要去读这个字段的 `value`**，我们不需要知道密码是什么，只需要知道"填上了"
   这个事实，截图上看得出来就够了。确认了就直接点 Verify，不用再多问一轮。

这条路**没有碰过密码内容本身**——全程只是"把真实点击发到真实屏幕的某个坐标"，
和用户自己在 noVNC 里点是同一个动作，密码字符串从没经过我们这边的任何变量/
日志/输出。如果这次弹不出建议下拉框（比如这台机器没存过这个账号的密码），
就老实停下来喊用户自己在 noVNC 里打字——**这条自动填充路径是"如果有就用"，
不是必须撑住的保证**，没有就回退到纯人工那一步，不是说"必须靠这招才算成功"。

## 监控：盯内容，不盯 URL；不要在外面再套一层超时

Okta 是 SPA，很多步骤之间**URL 完全不变**，只有页面内容变——只 poll `tab.url`
会看漏东西（实测踩过：push 批准之后翻到"选第二因子"那页，URL 原地不动，
只盯 URL 的监控脚本白等一整轮）。要 poll `document.body.innerText`，每秒一次：

```python
import time
# 每次都读 document.body.innerText.slice(0,200)，和上一次比，变了就打印出来
# 并判断是不是已经离开登录域（proxy.library.../onevu.../okta 都不在了）
```

**不要在这个监控脚本外面再叠一层 `timeout N`**——监控脚本自己已经有内部的
超时/检测逻辑，外面硬杀的话只会制造一段自己造成的"看不见"，后面还得手动再查
一次状态，纯浪费。让监控脚本自己跑完、自己报告。

状态变了、确认到了预期的下一步，**立刻动手做下一步**，不要每确认一次就停下来
跟用户汇报一轮——这是在"自己开车"，不是没走一步就要请示一次。真正需要停下来
找用户的，只有密码/MFA 这两类人力专属的步骤（见共同技能
`cdp-driven-manual-test` 的边界）。

## 已知坑

- **5 分钟耐心钟**（`PATIENCE_FOR_HUMAN_SECONDS`）：从「去登录」创建 job 到
  真正登录完成，服务端给了 5 分钟窗口，超时会把任务判成
  `failed/waited_too_long` 并关掉标签页——**这不是登录失败，是我们这边卡住太久**。
  调 DOM/截图/反复确认状态这些操作本身要快，别在单个步骤上磨太久。
- **标签页 id 每轮都变**：Chrome 重启、标签页重开，CDP 的 target id 全部作废，
  每轮测试开头要重新 `curl /json/list` 查一遍，不能复用上一轮脚本里硬编码的 id。
- **判定"登录完了"看 hostname，不看整条 URL**：代理登录地址本身的查询串里就带着
  `onlinelibrary` 这几个字母（`.../login?url=https://onlinelibrary.wiley.com/`），
  按整条 URL 做子串匹配会在标签页刚打开那一下就误判"到了"——这个坑已经在
  `refs/extension-event-driven-watch.md`「第二次订正」里修过，这里只是提醒
  别在写新的判定逻辑时又犯一遍。
