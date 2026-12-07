"""多租户存储的分区表与路由规则（设计见 Obsidian `refs/v2-multitenant-storage-design.md`）。

三类库：
  control  1 个：账号、会话、令牌、站点设置、文库登记与成员、分享令牌索引
  account  每账号 1 个：连接/密钥、模板、研究意图、定时任务、任务队列、追踪、备份记录、AI 控制收发箱…
  library  每文库 1 个：文献、标签、文件夹、笔记、点评段落、聊天、附件行、PDF 全文索引…

**每张表必须在 `PARTITIONS` 里登记**（`tests/test_tenancy.py` 守着：漏登记的表直接红）。
跨库的引用一律是软引用（只存 id、不建外键）。一条 SQL 不能跨分区 join——要拆成两步。

本文件只放「哪张表属于哪类库」这种静态知识；引擎的创建/缓存在 `infra/db.py`（lint 规则 6：
全项目唯一的 engine 工厂）。
"""

from __future__ import annotations

CONTROL = "control"
ACCOUNT = "account"
LIBRARY = "library"
KINDS = (CONTROL, ACCOUNT, LIBRARY)

PARTITIONS: dict[str, str] = {
    # ── 控制库 ──
    "accounts": CONTROL,
    "account_sessions": CONTROL,
    "api_tokens": CONTROL,
    "password_resets": CONTROL,
    "settings_site": CONTROL,
    "libraries": CONTROL,            # 文库登记：文库「存在」的唯一真相
    "library_members": CONTROL,      # 成员与角色（个人文库 = 只有一个所有者）
    "shares": CONTROL,               # 公开分享链接：令牌 → 文库
    "share_works": CONTROL,
    # ── 账号库 ──
    "connections": ACCOUNT,
    "settings_account": ACCOUNT,
    "ai_review_templates": ACCOUNT,
    "ai_tag_templates": ACCOUNT,
    "naming_templates": ACCOUNT,
    "intents": ACCOUNT,
    "intent_versions": ACCOUNT,
    "intent_destinations": ACCOUNT,
    "intent_seen": ACCOUNT,
    "candidates": ACCOUNT,
    "discovery_runs": ACCOUNT,
    "schedules": ACCOUNT,
    "jobs": ACCOUNT,
    "traces": ACCOUNT,
    "trace_steps": ACCOUNT,
    "usage_counters": ACCOUNT,
    "backup_records": ACCOUNT,
    "ai_control_rooms": ACCOUNT,
    "ai_control_messages": ACCOUNT,
    "ai_control_segments": ACCOUNT,
    "rooms": ACCOUNT,
    # ── 文库库 ──
    "works": LIBRARY,
    "work_identifiers": LIBRARY,
    "work_notes": LIBRARY,
    "work_tags": LIBRARY,
    "work_folders": LIBRARY,
    "work_provenance": LIBRARY,
    "work_relations": LIBRARY,
    "tags": LIBRARY,
    "tag_groups": LIBRARY,
    "tag_group_members": LIBRARY,
    "folders": LIBRARY,
    "attachments": LIBRARY,
    "ai_review_sections": LIBRARY,
    "duplicate_candidates": LIBRARY,
    "pdf_chunks": LIBRARY,
    "chat_threads": LIBRARY,
    "chat_messages": LIBRARY,
}

#: 没进 `Base.metadata` 的表（原生 SQL 建的虚拟表等），建库脚本要照分区一并建
RAW_TABLES: dict[str, str] = {"pdf_chunks_fts": LIBRARY}


def partition_of(table_name: str) -> str:
    try:
        return PARTITIONS[table_name]
    except KeyError:
        raise KeyError(f"表 {table_name!r} 没有在 infra/tenancy.PARTITIONS 里登记分区") from None


def unclassified(table_names) -> list[str]:
    """给一批表名，返回没登记的（测试和启动自检用）。"""
    return sorted(set(table_names) - set(PARTITIONS))


def tables_in(partition: str, metadata) -> list:
    """`metadata` 里属于该分区的 Table 对象。"""
    return [t for name, t in metadata.tables.items() if PARTITIONS.get(name) == partition]
