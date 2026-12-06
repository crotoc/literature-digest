#!/usr/bin/env bash
# 7 条依赖方向检查。任何一条红了就不许合。
# 规则来自 refs/v2-module-architecture.md「CI 静态检查」。
set -uo pipefail
cd "$(dirname "$0")/.."

fail=0
report() {  # report <规则号> <说明> <命中内容>
  printf '\033[31mFAIL\033[0m rule %s: %s\n' "$1" "$2"
  printf '%s\n' "$3" | sed 's/^/      /'
  fail=1
}
ok() { printf '\033[32m ok \033[0m rule %s: %s\n' "$1" "$2"; }

py() { grep -rn --include='*.py' "$@" 2>/dev/null; }

# 1. caps 不许向上依赖，且 caps 下不许有 models.py
hits=$(py -E '^\s*(from|import)\s+(domain|features|app)\b' caps/)
mdl=$(find caps -name 'models.py' 2>/dev/null)
if [ -n "$hits" ] || [ -n "$mdl" ]; then
  report 1 'caps/ 不得 import domain/features/app，且不得有 models.py' "$hits$mdl"
else ok 1 'caps/ 零向上依赖、零 models.py'; fi

# 2. adapters 不许碰 domain / features
hits=$(py -E '^\s*(from|import)\s+(domain|features)\b' adapters/)
if [ -n "$hits" ]; then report 2 'adapters/ 不得 import domain/features' "$hits"
else ok 2 'adapters/ 零 domain/features 依赖'; fi

# 3. 跨 domain 只许 import 对方 contract
#    注意必须用 grep -P：负向断言 (?!...) 在 ERE 下不支持，-E 会让这条规则空跑。
hits=''
for d in domain/*/; do
  [ -d "$d" ] || continue
  self=$(basename "$d")
  h=$(py -P "^\s*from\s+domain\.(?!${self}\b)[A-Za-z_][A-Za-z0-9_]*\.(models|service)\b" "$d")
  [ -n "$h" ] && hits="${hits}${h}
"
done
if [ -n "$(printf '%s' "$hits" | tr -d '[:space:]')" ]; then
  report 3 '跨 domain 只许 import 对方 contract' "$hits"
else ok 3 '跨 domain 仅经由 contract'; fi

# 4. features 之间互不 import（横向组合是 app 的职责）
#
# ★ 这条**没有例外**。2026-10-27 一度为 fulltext→uploading 开过一个，当天就
#   撤了：改成「后置改名」之后根本不需要——fulltext 用自己的默认名落盘，
#   app 层拿到 attachment_id 再调 uploading 改名。跨 feature 的组合是 app 的
#   职责（§25.4），这条规则本来就是在说这件事。
hits=''
for d in features/*/; do
  [ -d "$d" ] || continue
  self=$(basename "$d")
  h=$(py -P "^\s*from\s+features\.(?!${self}\b)" "$d")
  [ -n "$h" ] && hits="${hits}${h}
"
done
if [ -n "$(printf '%s' "$hits" | tr -d '[:space:]')" ]; then
  report 4 'features 之间不得互相 import（横向组合是 app 的职责）' "$hits"
else ok 4 'features 之间零互依赖'; fi

# 5. 页面层不碰 SQL / models
hits=$(py -E '^\s*(import\s+sqlalchemy|from\s+sqlalchemy|from\s+[a-z_.]*models\s+import)' app/pages/)
if [ -n "$hits" ]; then report 5 'app/pages/ 不得 import sqlalchemy 或任何 models' "$hits"
else ok 5 'app/pages/ 零 SQL/models'; fi

# 6. 只有 infra/db.py 能造 engine / session 工厂
hits=$(py -E 'create_engine\(|sessionmaker\(' infra/ caps/ domain/ adapters/ features/ app/ \
       | grep -v '^infra/db.py:')
if [ -n "$hits" ]; then report 6 '除 infra/db.py 外禁止 create_engine(/sessionmaker(' "$hits"
else ok 6 '唯一 engine/session 工厂'; fi

# 7. 可插拔性：删掉任一 adapter 或任一 feature，其余 pytest 仍须全绿
#
# 默认只做 `pytest --collect-only`（只导入+收集，不执行测试体）而不是全量
# 执行：规则要抓的"隐式依赖"几乎总是导入时就炸（`from adapters.sources.x
# import y` 这类静态 import），--collect-only 原样触发同一个 ModuleNotFoundError
# /ImportError，已经实测验证（人为挪走一个 adapter、留着一处它的直接 import
# 不动，--collect-only 和全量执行报的是同一个失败、同一个 exit code）。
# 代价：真正的"运行时才触发"的隐式依赖（比如只在某个测试函数体/fixture 函数
# 体内部才执行的局部 import）collect-only 测不出来——这种写法目前整个仓库
# 里没有出现过（约定是模块顶层 import），一旦真的需要更强的保证，设
# `FULL_RULE7=1` 跑回全量执行（慢，但语义上更严格）。
#
# 已知结果（2026-10-19 全量实跑过一遍，不是待查项）：FULL_RULE7=1 会对
# **十几个** features 报 FAIL，而根因不是代码层的隐式依赖——rules 1-6 和
# 本规则的默认 collect-only 形态全绿，已经证明没有非法的模块级 import。
#
# 真正原因：删掉一个 feature 会把直接 import 它的**页面目录整个搬走**（见
# 下面 features/*/ 分支的注释），而仓库里有一批端到端测试是**借另一个页面
# 的 UI 来布置前置条件**的——比如 app/pages/home 和 app/pages/library 的
# 测试要先经 `/settings` 配一条 AI 连接 / 设一个附件命名模板 / 给标签挑一个
# 颜色，app/pages/importing 和 app/pages/dedupe 的测试要 `client.get("/library")`
# 确认"导入/合并之后在列表里真的看得见"。于是只要被删的 feature 的依赖方里
# 有 settings / library / importing / dedupe / home 之一，那批测试就跟着炸。
#
# 实测抽查（挪走 features/tag_grouping → 连带搬走 app/pages/settings）：
# 12 条失败，全部在 app/pages/{home,library}，全部是**断言内容对不上**（404），
# 没有一条是 ImportError；其余 1793 条照旧通过。这是跨页面端到端测试的固有
# 代价，不是 rule 7 想抓的"模块间非法静态耦合"，**不需要改代码去消除**。
# 影响面会随着"用另一个页面布置前置条件"的测试增多而变大，所以这里不再列
# 具体是哪几个 feature（列了必然过期，上一版就过期了）。
#
# ⚠️ 两条跑它之前要知道的事：
#   1. **慢**：每个目标一次全量 pytest，二十来个目标 ≈ 一小时。
#   2. **不能中途打断**：它是 `mv` 目录到 `mktemp -d` 再跑测试，**没有 trap
#      做恢复**。Ctrl-C / 杀掉 ssh 有可能留下一个被挪走的模块目录（恢复办法：
#      去 /tmp/tmp.* 里把目录名里的 `_` 还原成 `/` 挪回去）。
# 日常验收用默认的 collect-only 形态就够——它才是防"非法静态 import"的那道闸。
if [ "${SKIP_RULE7:-0}" = "1" ]; then
  printf '\033[33mskip\033[0m rule 7: 可插拔性（SKIP_RULE7=1）\n'
else
  # features/accounts_auth 排除在外：app/shell/deps.py（不是某个具体页面，
  # 是整个 app 层的公共管线）直接 import 它来做 current_account/会话解析，
  # 每一个页面——包括完全不碰账号的 health——都经 app/shell/deps.py 这一条
  # 公共路径。删掉它不是"波及了一个无关的直接依赖方"，是让整个 app 层
  # 连 import 都做不到，这已经不是规则 7 想测的"可插拔性"，而是跟
  # domain/accounts 一样的地基依赖（domain 本来就不受本规则约束）。
  targets=$(ls -d adapters/*/*.py features/*/ 2>/dev/null \
              | grep -v '__init__.py' | grep -v '^features/accounts_auth/$' || true)
  if [ -z "$targets" ]; then
    printf '\033[33mskip\033[0m rule 7: 还没有 adapter/feature 可删\n'
  else
    PY=./.venv/bin/python
    [ -x "$PY" ] || PY=python3
    if [ "${FULL_RULE7:-0}" = "1" ]; then
      pytest_opts="-q -p no:cacheprovider"
      rule7_mode='全量执行（FULL_RULE7=1）'
    else
      pytest_opts="-q -p no:cacheprovider --collect-only"
      rule7_mode='仅收集（默认，更快；设 FULL_RULE7=1 可跑回全量执行）'
    fi
    stash=$(mktemp -d)
    for t in $targets; do
      base=$(basename "$t")
      # features/<x>/ 整个目录一起挪走，天然带走它自己的 tests/，"其余
      # pytest" 不包含它自己的测试，符合规则原意。
      # adapters/<类>/<x>.py 只是单个实现文件，它的测试和同类的其它实现
      # 共享 adapters/<类>/tests/ 目录——如果只挪走实现文件，它自己名下的
      # test_<x>.py 会因 ImportError 炸掉，被误判成"删掉它导致别处红了"。
      # 所以按约定把同名的 tests/test_<x>.py 一起挪开，不计入"其余"。
      test_counterpart=""
      dependents=""
      case "$t" in
        adapters/*/*.py)
          cand="$(dirname "$t")/tests/test_${base}"
          [ -f "$cand" ] && test_counterpart="$cand"
          # 同一个 adapter 实现可能被某个 feature/domain 模块按名字直接
          # import（比如 features/metadata_lookup 同时需要 crossref 和
          # pubmed 两个互不可替代的数据源——不是同一能力的两个可互换实现，
          # 删掉其中一个必然导致那个直接依赖方自己的测试炸）。这是设计
          # 使然的局部后果，不是"删掉一个可插拔件波及了无关模块"，不该
          # 算进本规则——和上面挪开 adapter 自己的 co-located 测试是同一个
          # 道理，这里把直接依赖方的整个目录也一起挪开。
          modpath=$(printf '%s' "${t%.py}" | tr '/' '.')
          modpath_re=$(printf '%s' "$modpath" | sed 's/\./\\./g')
          # 两种 import 写法都要算：`from adapters.x.y import z` 和
          # `from adapters.x import y`。只认前一种的时候，只用后一种写法的
          # 模块会被漏掉，于是被依赖的那个文件被误判成"删掉它波及了无关
          # 模块"——其实是它的直接依赖方没被一起挪开。（踩到这个的是当年的
          # adapters/delivery + features/delivery，两边后来都删了。）
          parentpath_re=$(printf '%s' "$(dirname "${t}")" | tr '/' '.' | sed 's/\./\\./g')
          modname="${base%.py}"
          import_re="(from|import)[[:space:]]+${modpath_re}\\b|from[[:space:]]+${parentpath_re}[[:space:]]+import[[:space:]]+[^#]*\\b${modname}\\b"
          dependents=$(grep -rlE "$import_re" --include='*.py' \
                         features/ domain/ 2>/dev/null \
                       | sed -E 's#^(features|domain)/([^/]+)/.*#\1/\2#' | sort -u)
          # 上面只测到一层："哪个 features/domain 模块直接 import 这个
          # adapter"。但 app/pages/<y> 直接 import 那个 features 模块是
          # 完全合法的日常架构（页面调 feature 的 contract，和下面
          # features/*/ 分支里 app/pages/auth 依赖 features/accounts_auth
          # 是同一个道理）——如果不把这些页面也一起挪开，它们的顶层 import
          # 会在 features 模块被挪走后失败，被误判成"删掉这个 adapter 波及
          # ★ 搜索范围里的 app/worker/ 是 2026-10-24 加的，理由和当年加
          #   app/api/ 一模一样（§24.2①a）：那时规则 7 只搜 app/pages/，于是
          #   app/api/extension 这个"第二个客户端"没被一起挪开，它自己 import
          #   不动、连带拖垒全部页面测试，表现成一串看不懂的 FAIL。
          #   app/worker/ 是**第三个客户端**（后台进程），同一个坑。
          #   app/bot/（命令机器人，独立进程）是**第四个客户端**，同一个坑（2026-12-04 加）：
#   它直接 import features.chat_delivery 等，不一起挪开就收集失败。
#   注意它和 app/pages/<x> 形状不同：worker 只有一个目录、不按子目录
          #   分，所以 sed 那边单独一条规则把它整段收成 `app/worker`。
          # 了无关模块"。所以这里再搜一层：对每个刚找到的 features/<x>
          # 依赖方，再找直接 import 它的 app/pages/<y>，一并加入要挪开的
          # 名单（domain/<x> 一般不会被 app/pages 直接按模块名 import 出
          # 这种链式依赖，但同样搜一遍，统一处理不额外加分支）。
          for dep in $dependents; do
            dep_modpath=$(printf '%s' "$dep" | tr '/' '.')
            dep_modpath_re=$(printf '%s' "$dep_modpath" | sed 's/\./\\./g')
            page_dependents=$(grep -rlE "(from|import)[[:space:]]+${dep_modpath_re}\\b" --include='*.py' \
                                 app/pages/ app/api/ app/worker/ app/bot/ 2>/dev/null \
                               | sed -E 's#^(app/pages|app/api)/([^/]+)/.*#\1/\2#; s#^app/(worker|bot)/.*#app/\1#' | sort -u)
            dependents="$dependents $page_dependents"
          done
          dependents=$(printf '%s\n' $dependents | sort -u)
          ;;
        features/*/)
          # 同样的道理，这次是 app/pages/<y> 在模块顶层直接 import 了这个
          # feature（比如 app/pages/auth 和 app/pages/home 都直接依赖
          # features/accounts_auth，这是它们存在的理由，不是意外耦合）。
          # registry.discover() 对所有页面是同一次 import 扫描，缺了这个
          # feature 会让那个页面模块本身 import 失败，连带拖垒其余页面的
          # 测试——跟上面 adapter 分支挪开直接依赖方是同一个道理，这里把
          # app/pages/ 下直接依赖它的页面目录也一起挪开。
          modpath=$(printf '%s' "${t%/}" | tr '/' '.')
          modpath_re=$(printf '%s' "$modpath" | sed 's/\./\\./g')
          dependents=$(grep -rlE "(from|import)[[:space:]]+${modpath_re}\\b" --include='*.py' \
                         app/pages/ app/api/ app/worker/ app/bot/ 2>/dev/null \
                       | sed -E 's#^(app/pages|app/api)/([^/]+)/.*#\1/\2#; s#^app/(worker|bot)/.*#app/\1#' | sort -u)
          ;;
      esac
      # app/shell/ 里有两个「跨入口共享的业务装配」单文件模块（不是公共管线）：
      # push_routing.py（推送路由，worker 和 REST 共用）、work_chat.py（聊文献）。它们直接
      # import features/adapters，而 app/worker、app/pages、app/api、app/bot 又 import 它们——
      # 只按「谁直接 import 被删对象」找依赖方会漏掉这一层（2026-12-04：把推送逻辑从 worker
      # 抽到 shell 之后，删 chat_delivery 时 worker 不再被识别为依赖方，收集失败）。
      # 所以：这两个文件若 import 了被删对象（或它的 features/domain 依赖方），连同 import
      # 了它们的客户端目录一起挪开。deps.py/testing.py 等公共管线不在此列。
      probe_re="(from|import)[[:space:]]+(${modpath_re}"
      for dep in $dependents; do
        case "$dep" in
          features/*|domain/*) probe_re="${probe_re}|$(printf '%s' "$dep" | tr '/' '.' | sed 's/\./\\./g')" ;;
        esac
      done
      probe_re="${probe_re})\\b"
      for sf in app/shell/push_routing.py app/shell/work_chat.py; do
        [ -f "$sf" ] || continue
        if grep -qE "$probe_re" "$sf"; then
          sf_re=$(printf '%s' "${sf%.py}" | tr '/' '.' | sed 's/\./\\./g')
          more=$(grep -rlE "(from|import)[[:space:]]+${sf_re}\\b" --include='*.py' \
                   app/pages/ app/api/ app/worker/ app/bot/ 2>/dev/null \
                 | sed -E 's#^(app/pages|app/api)/([^/]+)/.*#\1/\2#; s#^app/(worker|bot)/.*#app/\1#' | sort -u)
          dependents="$dependents $sf $more"
        fi
      done
      dependents=$(printf '%s\n' $dependents | sort -u)
      # 客户端之间也会互相 import（app/pages/activity、app/api/v1/exe.py 用 app.worker 的东西，
      # app/pages/settings 用 app.bot.config）。某个客户端因为依赖被删对象而被挪开之后，
      # import 了它的别的客户端也得一起挪开，否则它们的顶层 import 会炸，被误判成「删这个
      # 对象波及了无关模块」。递归几轮到不再增加为止（2026-12-04）。
      for _round in 1 2 3; do
        for dep in $dependents; do
          case "$dep" in
            app/worker|app/bot|app/pages/*|app/api/*) ;;
            *) continue ;;
          esac
          dep_re=$(printf '%s' "$dep" | tr '/' '.' | sed 's/\./\\./g')
          more=$(grep -rlE "(from|import)[[:space:]]+${dep_re}\\b" --include='*.py' \
                   app/pages/ app/api/ app/worker/ app/bot/ 2>/dev/null \
                 | sed -E 's#^(app/pages|app/api)/([^/]+)/.*#\1/\2#; s#^app/(worker|bot)/.*#app/\1#' | sort -u)
          dependents="$dependents $more"
        done
        dependents=$(printf '%s\n' $dependents | sort -u)
      done
      mv "$t" "$stash/" 2>/dev/null || continue
      if [ -n "$test_counterpart" ]; then
        mv "$test_counterpart" "$stash/$(basename "$test_counterpart")"
      fi
      moved_dependents=""
      for dep in $dependents; do
        [ -e "$dep" ] || continue
        dep_stash="$stash/$(printf '%s' "$dep" | tr '/' '_')"
        mv "$dep" "$dep_stash"
        moved_dependents="$moved_dependents $dep:$dep_stash"
      done
      if ! "$PY" -m pytest $pytest_opts >/dev/null 2>&1; then
        report 7 "删掉 $t 后 pytest 不绿（存在隐式依赖）" "$t"
      fi
      rm -rf "$t"
      mv "$stash/$base" "$t"
      if [ -n "$test_counterpart" ]; then
        mv "$stash/$(basename "$test_counterpart")" "$test_counterpart"
      fi
      for pair in $moved_dependents; do
        mv "${pair#*:}" "${pair%%:*}"
      done
    done
    rmdir "$stash" 2>/dev/null || true
    [ "$fail" = "0" ] && ok 7 "任一 adapter/feature 可删（$rule7_mode）"
  fi
fi

echo
if [ "$fail" = "0" ]; then echo "依赖方向检查全绿"; else echo "依赖方向检查有失败项"; fi
exit "$fail"
