#!/usr/bin/env bash
# 转发给 scripts/lint.sh —— **这里不要再放一份实现**。
#
# 原来这是 scripts/lint.sh 的一份旧拷贝，而两份都写着
# `cd "$(dirname "$0")/.."`：放在 scripts/ 下是对的（回到仓库根），放在仓库根
# 就变成 cd 到仓库的**父目录**，于是每条规则的 grep 都扫在一个没有
# caps/domain/features 的目录上，一条都命中不了，然后打印"依赖方向检查全绿"。
# 也就是说：它在**假装**检查。而且它比 scripts/ 那份少了规则 7 的 collect-only
# 形态和 accounts_auth 的豁免，即使路径对了也是过时的。
exec "$(dirname "$0")/scripts/lint.sh" "$@"
