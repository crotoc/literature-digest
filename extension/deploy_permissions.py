"""把 Chrome profile 里记着的"已授予权限"同步成 manifest.json 的现状。

**为什么需要这个（2026-10-13 踩的坑）**

Chrome 153 装不上 unpacked 扩展（`--load-extension` 没了、UI 也点不动），所以我们是
往 profile 的 `Default/Preferences` 里注入 `extensions.settings.<id>` 把它"装"上的
（见计划 §13.2）。注入时那条记录里写了一份 `granted_permissions`，而**之后 Chrome
一直用这份快照，不会因为 manifest 改了就重新授予**。

后果：往 manifest 里新加一个权限，`chrome.<那个 api>` 在 service worker 里就是
`undefined`，代码走到那儿**静默跳过**——没有报错、没有提示。实测用这个方式加
`declarativeNetRequestWithHostAccess` 时，规则一条都没下发过，而日志里一切正常，
看起来完全像"DNR 对扩展自己的请求不生效"。又是一次假前提（§18.4 / §18.6 同族）。

同时它还会留着**早就删掉**的权限（我们那份快照里还有 `downloads`、`scripting`，
而 §18.9 已经把它们从 manifest 删了），等于权限面比声明的还大。

所以每次部署都按 manifest 重写一遍。**必须在 Chrome 已停止时跑**，否则 Chrome 退出
时会用内存里的旧版把 Preferences 覆盖回去。
"""

import json
import sys
from pathlib import Path

PROFILE = Path(sys.argv[1] if len(sys.argv) > 1 else "/home/seluser/ext-profile")
EXT_DIR = sys.argv[2] if len(sys.argv) > 2 else "/tmp/ld-extension"

manifest = json.loads((Path(EXT_DIR) / "manifest.json").read_text(encoding="utf-8"))
api_permissions = sorted(manifest.get("permissions", []))
hosts = sorted(manifest.get("host_permissions", []))

prefs_path = PROFILE / "Default" / "Preferences"
prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
settings = prefs.get("extensions", {}).get("settings", {})

changed = []
for ext_id, entry in settings.items():
    if entry.get("path") != EXT_DIR:
        continue
    before = json.dumps(entry.get("granted_permissions"), sort_keys=True)
    entry["granted_permissions"] = {
        "api": api_permissions,
        "explicit_host": hosts,
        "manifest_permissions": [],
        "scriptable_host": hosts,
    }
    after = json.dumps(entry["granted_permissions"], sort_keys=True)
    changed.append((ext_id, before != after))

if not changed:
    print("   !! Preferences 里没有找到 %s 的扩展记录——扩展根本没装上？" % EXT_DIR)
    sys.exit(1)

prefs_path.write_text(json.dumps(prefs, ensure_ascii=False), encoding="utf-8")
for ext_id, did_change in changed:
    print("   权限 %s：api=%s" % ("已更新" if did_change else "无变化", ",".join(api_permissions)))
