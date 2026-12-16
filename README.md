# ScholarMind · AI 文献助手（原 literature-digest-v2）

> **试用者看这里**：ScholarMind 的使用手册和快速上手见 <https://crotoc.github.io/literature-digest/>（源文件在 `gh-pages` 分支）。下面是开发者说明。

Paperpile 式文献管理工具（服务端 + 浏览器扩展）。第三轮重构，代码零复用。

架构真源：Obsidian `Work/Project/literature-digest/refs/v2-module-architecture.md`，
仓库内摘要见 `docs/ARCHITECTURE.md`（不建第二份设计文档）。

## 分层（机械判定，无解释空间）

| 判定 | 归属 |
|---|---|
| 有自己的表 | `domain/` |
| 可插拔、同类多实现、删一个其余全绿 | `adapters/` |
| 无表、单一技术能力、纯函数或纯 IO | `caps/` |

`features/` 是超模块（组合 caps + domain + adapters），`app/` 只做装配。

## 开发

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env     # 改 APP_SECRET_KEY
scripts/dev-server.sh    # http://127.0.0.1:18002
scripts/lint.sh          # 7 条依赖方向检查
scripts/test.sh          # 全量，4 进程并行，约 2 分钟（`pytest` 串行约 5 分钟）
pytest 路径/文件.py      # 只改了一处时跑这个，更快
```
