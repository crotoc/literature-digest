#!/bin/bash
# 把扩展推到 VPS 的 extension/ 和容器的 /tmp/ld-extension，并重启那个 Chrome。
#
# 三件事一件都不能少，否则是**假部署**（§18.4）：
#   1. docker cp 之后 chown 回 seluser —— cp 写出的是 root:root 640，Chrome 读不到
#   2. pkill 之后确认真的没了 —— 老 service worker 还活着的话跑的还是老代码
#   3. 重启前清掉 Default/Sessions/* —— 否则 session.restore_on_startup=1 会把上次
#      调试留下的文章标签页连窗口一起恢复出来（用户看到的"每次都弹新窗口"就是这个）
set -euo pipefail
VPS=root@38.102.124.229
# ★ 2026-11-03：扩展源码**只有一个住处** `v2src/server/extension`（它是线上
#   `literature-digest-v2/extension/` 的开发镜像，位置和 app/ 并排）。
#   在这之前 `v2src/extension` 是另一份独立拷贝，而且已经分叉：①.d 改在
#   server/extension 并部署了，这里的 SRC 却指着旧那份——**再跑一次 deploy.sh
#   就会把 extract.js 和 manifest 静默还原回 0.1.27**。现在旧路径是个软链。
# ★ 2026-11-06：原来这里硬编码的是一个**会话临时目录**
#   （`/home/chenr6/.claude/jobs/924f08c1/tmp/v2src/server/extension`），
#   那个目录会随 session 清掉——清掉之后 deploy.sh 连 `cd` 都过不去。
#   现在可以用 `LD_EXT_SRC=<目录>` 覆盖；默认就是 VPS 上那一份，
#   于是在 VPS 上原地 `bash deploy.sh` 就能用（下面会跳过「scp 给自己」）。
VPS_EXT=/root/myscript/config/vpsconfig/literature-digest-v2/extension
SRC=${LD_EXT_SRC:-$VPS_EXT}
# 推到 VPS 的 extension/ 的全部文件（含开发期的生成器/单测/部署脚本——用户下载的
# ZIP 里不会有它们，features/extension_dist 自己会按同样的前缀规则排掉）。
FILES="background.js cs-panel.js cs-wakeup.js extract.js publisher_rules.js gen_publisher_rules.py test_extract.mjs test_publisher_rules.mjs manifest.json options.html options.js popup.html popup.js icon.png README.md deploy.sh deploy_permissions.py deploy_reload_logged_in_chrome.py"

# 装进容器 /tmp/ld-extension 的只是运行时那几个。
# ★ 从 FILES **减**出来，不再手抄第二份清单：以前这里是一份独立的硬编码列表，
#   新增一个扩展文件只加到 FILES 里 → 容器里没有那个模块 → background.js 的
#   import 直接失败 → service worker 起不来而且一点动静都没有（§21.3）。
#   排除规则（gen_* / test_* / deploy*）和 extension_dist 打包时那份一致。
RUNTIME_FILES=$(for f in $FILES; do
  case "$f" in gen_*|test_*|deploy*) ;; *) printf '%s ' "$f" ;; esac
done)

cd "$SRC"

# ★ 自增 manifest.json 的版本号 + background.js 的 EXT_BUILD。
#
# **这一步不能省。** unpacked 扩展"改了文件 + 重启 Chrome"并不保证 service worker
# 被重新注册——Chrome 会继续跑它已经装好的那份脚本，于是改动静默不生效，而服务端
# 日志里 /pending 照旧在来，看起来像"代码逻辑不对"。只有 manifest 的 `version` 变了
# 才算一次"更新"，才会强制重注册。计划 §13.6-4 早就记下了这个缺口，一直没做。
#
# 版本号附在 /pending?build=<version> 上，服务端日志里能直接读出"现在跑的是哪一版"。
# ★ 2026-11-03：~~同时改 background.js 的 EXT_BUILD~~ → **只改 manifest**。
#   `EXT_BUILD` 现在是 `chrome.runtime.getManifest().version`，一个住处，不可能再分叉
#   （分叉过一次：①.d 手改了 manifest 到 0.1.28，心跳却一直自报 build=27）。
python3 - <<'PYEOF'
import json, pathlib
m = pathlib.Path("manifest.json")
data = json.loads(m.read_text(encoding="utf-8"))
parts = [int(x) for x in data["version"].split(".")]
parts[-1] += 1
data["version"] = ".".join(str(x) for x in parts)
m.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print("   版本 -> %s" % data["version"])
PYEOF

# ★ 源就是目标那份时跳过 scp——scp 给自己会报 "are the same file" 并因 set -e 中止。
#   同理，下面那些「连到 VPS 去做事」在这种情形下就是「在本机做事」：
#   `vps_sh` 把这个差别收在一处，省掉"让 VPS ssh 给自己"那个多余又会坏的环节
#   （实测会 `Host key verification failed`）。
if [ "$(readlink -f "$SRC")" != "$(readlink -f "$VPS_EXT")" ]; then
  scp -q $FILES $VPS:"$VPS_EXT"/
  vps_sh() { ssh $VPS "$1"; }
else
  echo "   源就在目标机上，跳过 scp"
  vps_sh() { bash -c "$1"; }
fi

# ★★ 删掉 VPS 上**不在 FILES 里**的文件。
#
# scp 只覆盖、不删除，于是改名/删掉一个扩展文件之后，服务器上会留着改名前那份。
# 后果不是"多个没用的文件"——`features/extension_dist` 是**扫目录**打包的，那份
# 残留会被打进**用户下载的 ZIP**。2026-11-03 实测：把 `reload_logged_in_chrome.py`
# 改名成 `deploy_*` 之后，旧名那份仍然躺在 ZIP 里（它不匹配 test_/deploy/gen_ 任何
# 前缀，所以排除规则也拦不住它）。
# 和 push.sh 里 `--delete-excluded` 那条是同一个教训。
vps_sh "cd $VPS_EXT && \
  for f in *; do case \" $FILES \" in *\" \$f \"*) ;; *) echo \"   删掉残留 \$f\"; rm -f -- \"\$f\" ;; esac; done"
vps_sh 'set -e
cd /root/myscript/config/vpsconfig/literature-digest-v2/extension
for f in '"$RUNTIME_FILES"'; do
  docker cp -q $f paperpile-check:/tmp/ld-extension/$f 2>/dev/null || docker cp $f paperpile-check:/tmp/ld-extension/$f
done
docker exec -u root paperpile-check bash -c "chown -R seluser:seluser /tmp/ld-extension && chmod -R u=rwX,go=rX /tmp/ld-extension"
docker exec -u root paperpile-check pkill -f "ext-prof[i]le" || true
sleep 3
left=$(docker exec paperpile-check pgrep -cf "ext-prof[i]le" || true)
if [ "${left:-0}" != "0" ]; then echo "!! 老 Chrome 还有 $left 个进程，强杀"; docker exec -u root paperpile-check pkill -9 -f "ext-prof[i]le" || true; sleep 2; fi
# ★★ 删掉 service worker 的注册库 —— **这一步最关键，缺了整个部署就是假的**。
# Chrome 把 SW 的**脚本正文**存在 Default/Service Worker/Database（LevelDB）里，
# 之后不再重读 background.js：scp、docker cp、chown、重启 Chrome、甚至自增
# manifest 版本号，全都不触发重注册。症状是"/pending 照旧在来但行为和改动不符"，
# 于是人会去怀疑代码逻辑——我为此连判了五轮"这个修法没用"，那五版代码一行都没跑过。
# 详见计划 §18.6。必须在 Chrome 已停止时删。
docker exec -u seluser paperpile-check bash -c "rm -rf \"/home/seluser/ext-profile/Default/Service Worker/Database\" \"/home/seluser/ext-profile/Default/Service Worker/ScriptCache\""
# ★ 按 manifest 重写 profile 里记着的"已授予权限"。
# 注入式安装的扩展，Chrome 用的是**注入那一刻的权限快照**，manifest 改了也不会重新
# 授予——新加的权限在 service worker 里就是 undefined，代码静默跳过，看起来像"这个
# API 对扩展自己不生效"。详见 deploy_permissions.py 的开头。必须在 Chrome 停止时做。
docker cp -q deploy_permissions.py paperpile-check:/tmp/deploy_permissions.py 2>/dev/null || docker cp deploy_permissions.py paperpile-check:/tmp/deploy_permissions.py
docker exec -u root paperpile-check chmod 644 /tmp/deploy_permissions.py
docker exec -u seluser paperpile-check python3 /tmp/deploy_permissions.py /home/seluser/ext-profile /tmp/ld-extension
# session.restore_on_startup=1（§17.6 为保住代理会话 cookie 加的）会把上次调试留下的
# 文章标签页连窗口一起恢复出来，用户看到的"每次都弹新窗口"就是这个。标签页列表在
# Sessions/，会话 cookie 在另一处，只删前者。
docker exec -u seluser paperpile-check bash -c "rm -f /home/seluser/ext-profile/Default/Sessions/*"
docker exec -d -u seluser paperpile-check bash -c "export DISPLAY=:99; google-chrome --user-data-dir=/home/seluser/ext-profile --no-first-run --no-default-browser-check about:blank > /tmp/ext-chrome.log 2>&1"
sleep 10
# ★ 回读的是**容器里那份 manifest 的 version**——EXT_BUILD 现在从它取值，
# 再去 grep background.js 里的数字就是量一个已经不存在的东西（量不到任何东西的
# 断言比没有断言更坏）。心跳日志里该出现的是 `?build=<这个版本号>`。
echo "-- seluser 读得到的版本：$(docker exec -u seluser paperpile-check grep -w version /tmp/ld-extension/manifest.json)"
echo "-- Chrome: $(docker exec paperpile-check pgrep -cf "ext-prof[i]le") 个进程"

# ★★ 最后一步：**带着用户登录态那个 Chrome**（/tmp/chrome-manual）也得换代码。
# 上面那一整套只伺候 ext-profile。chrome-manual 不能重启（代理会话和 Okta 会话都在
# 它里面），所以用 CDP 调一次 chrome.runtime.reload()。缺了这一步，真正取件的那个
# 实例会一直跑旧 service worker，而文件已经是新的——**之后每一次实跑验证都在量旧代码**。
# 2026-11-03 就是这样：它自报 build=27，SW 的 manifest 是 0.1.28，文件是 0.1.30。
# ★ 名字必须以 `deploy` 开头：`features/extension_dist` 按 `test_*`/`deploy*`/`gen_*`
#   三个前缀把开发期文件排出用户下载的 ZIP。叫 `reload_*` 就会被打包发给用户
#   （里头写着容器名和 CDP 口）。**挂在已有规则上，不为它新加一条排除规则。**
docker cp -q deploy_reload_logged_in_chrome.py paperpile-check:/tmp/deploy_reload_logged_in_chrome.py 2>/dev/null || docker cp deploy_reload_logged_in_chrome.py paperpile-check:/tmp/deploy_reload_logged_in_chrome.py
docker exec -u root paperpile-check chmod 644 /tmp/deploy_reload_logged_in_chrome.py
docker exec -u seluser paperpile-check python3 /tmp/deploy_reload_logged_in_chrome.py
' 2>&1 | grep -v stty
