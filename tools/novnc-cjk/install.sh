#!/bin/bash
# 把中文输入装进 noVNC 容器（selenium/standalone-*）。可重复执行；不重启容器、不动浏览器。
# 用法: tools/novnc-cjk/install.sh [容器名，默认 paperpile-check]
set -euo pipefail
C="${1:-paperpile-check}"
HERE="$(cd "$(dirname "$0")" && pwd)"
docker exec -u root "$C" sh -c 'command -v xclip >/dev/null || (apt-get update >/dev/null && apt-get install -y --no-install-recommends xclip >/dev/null)'
docker cp "$HERE/cjk_paste.py" "$C:/opt/bin/ld-cjk-paste.py"
docker cp "$HERE/cjk_focus.py" "$C:/opt/bin/ld-cjk-focus.py"
docker cp "$HERE/cjk-input.js" "$C:/opt/bin/noVNC/app/ld-cjk-input.js"
docker exec -u root "$C" sh -c '
  chmod 644 /opt/bin/ld-cjk-paste.py /opt/bin/ld-cjk-focus.py /opt/bin/noVNC/app/ld-cjk-input.js
  for f in /opt/bin/noVNC/vnc.html /opt/bin/noVNC/index.html; do
    grep -q ld-cjk-input.js "$f" || sed -i "s#</body>#    <script type=\"module\" src=\"app/ld-cjk-input.js\"></script>\n </body>#" "$f"
  done
  # 容器重启后由 supervisord 拉起
  printf "[program:ld-cjk-paste]\ncommand=python3 /opt/bin/ld-cjk-paste.py\nuser=seluser\nenvironment=DISPLAY=\":99.0\",HOME=\"/home/seluser\"\nautorestart=true\n" > /etc/supervisor/conf.d/ld-cjk-paste.conf
  printf "[program:ld-cjk-focus]\ncommand=python3 /opt/bin/ld-cjk-focus.py\nuser=seluser\nenvironment=DISPLAY=\":99.0\",HOME=\"/home/seluser\"\nautorestart=true\n" > /etc/supervisor/conf.d/ld-cjk-focus.conf
'
# 单独一条命令：和上面写在一起时，匹配串会命中上面那个 shell 自己
docker exec -u root "$C" pkill -f 'ld-cjk-past[e]' || true
docker exec -u root "$C" pkill -f 'ld-cjk-focu[s]' || true
docker exec -d -u seluser -e DISPLAY=:99.0 "$C" python3 /opt/bin/ld-cjk-paste.py
docker exec -d -u seluser -e DISPLAY=:99.0 "$C" python3 /opt/bin/ld-cjk-focus.py
echo "装好了：刷新 noVNC 页面，右下角有「中文输入」按钮，光标进输入框会自动弹出。"
