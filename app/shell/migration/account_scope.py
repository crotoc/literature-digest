"""按账号导出/导入：只搬「我这个账号」的数据，分三档可勾选。这是 UI / REST / Telegram 能用的那种导出
（整实例导出含所有账号，只给命令行/服务器管理员用，见 `service.py`）。

三档（可叠加）：
  settings  设置：连接（可选是否带密钥）、点评/标签/附件命名模板、研究意图（含版本、推送去向）、定时任务、账号设置项
  library   文献库数据：文库、文件夹、标签、文献、标识符、笔记、批注式点评、重复候选、聊天记录
  files     文献文件（PDF 等附件的字节）。要 library 才有意义

**导入永不覆盖**：文库总是作为新文库加进来（重名自动加后缀）；设置类按名字合并——已有同名的保留原样并报告
「已存在」；研究意图已存在则它的版本/去向/定时任务也一起跳过。所有 ID 都重新分配（`idmap`），
所以能导入到别的实例、别的账号。导入在一个事务里，预览（dry_run）= 全做一遍再回滚。

不进包的：任务/追踪日志、登录会话、API 令牌、分享链接、AI 控制与话题绑定（属于本机）、PDF 全文索引
（导入后重建）、发现候选与已见记录。研究意图上绑的 Telegram 话题号会清掉（那是旧群里的话题）。

实现：用 SQLAlchemy Core 按 `Base.metadata` 反射的表直接读写，不 import 各 domain 的 models——
哪张表怎么选、哪些列是别的表的 id，全在下面的 `SPECS` 一处声明。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import Date, DateTime, insert, select
from sqlalchemy.orm import Session

# 下面 SPECS 里的表只有对应 domain 被 import 过才出现在 `Base.metadata` 里。网站进程什么都加载了，
# worker 和脚本不一定——在这里一次加载齐，否则导出会少表。
import domain.ai_reviews
import domain.ai_tag_templates
import domain.attachments
import domain.chat_threads
import domain.connections
import domain.folders
import domain.intents
import domain.libraries
import domain.naming
import domain.notes
import domain.schedules
import domain.settings
import domain.tags
import domain.works  # noqa: F401
from infra.db import Base, bind_library, is_routed
from infra.tenancy import LIBRARY, partition_of

TIERS = ("settings", "library", "files")
_ACCOUNT, _LIBRARY, _PARENT = "account", "library", "parent"


@dataclass(frozen=True)
class Spec:
    table: str
    tier: str                      # settings | library | files
    select: str                    # account | library | parent | libraries | members
    fks: dict[str, str] = field(default_factory=dict)       # 列 → 它指向的表（导入时重映射）
    merge: tuple[str, ...] | None = None                    # 设置类：按这些列判「已存在」
    parent: tuple[str, str] | None = None                   # select=parent：(本表列, 父表)
    null_columns: tuple[str, ...] = ()                      # 导入时清掉的列
    skip_if_parent_merged: str | None = None                # 父行因已存在被跳过时，本表这些行也跳过
    required_by: tuple[str, ...] = ()                       # 被这些档位依赖时也要带上


SPECS: tuple[Spec, ...] = (
    # ── settings ──
    Spec("connections", "settings", _ACCOUNT, merge=("kind", "name")),
    Spec("settings_account", "settings", _ACCOUNT, merge=("module", "key")),
    Spec("ai_review_templates", "settings", _ACCOUNT, merge=("name",), required_by=("library",)),
    Spec("ai_tag_templates", "settings", _ACCOUNT, merge=("name",)),
    Spec("naming_templates", "settings", _ACCOUNT, merge=("name",)),
    Spec("intents", "settings", _ACCOUNT, merge=("name",), null_columns=("telegram_thread_id",)),
    Spec("intent_versions", "settings", _PARENT, parent=("intent_id", "intents"),
         fks={"intent_id": "intents"}, skip_if_parent_merged="intents"),
    Spec("intent_destinations", "settings", _PARENT, parent=("intent_id", "intents"),
         fks={"intent_id": "intents", "destination_id": "connections"}, skip_if_parent_merged="intents"),
    Spec("schedules", "settings", _ACCOUNT, fks={"target_id": "intents"}, skip_if_parent_merged="intents"),
    # ── library ──
    Spec("libraries", "library", "libraries"),
    Spec("library_members", "library", "members", fks={"library_id": "libraries"}),
    Spec("folders", "library", _LIBRARY, fks={"library_id": "libraries", "parent_folder_id": "folders"}),
    Spec("tags", "library", _LIBRARY, fks={"library_id": "libraries"}),
    Spec("tag_groups", "library", _LIBRARY, fks={"library_id": "libraries"}),
    Spec("tag_group_members", "library", _PARENT, parent=("tag_id", "tags"),
         fks={"tag_id": "tags", "group_id": "tag_groups"}),
    Spec("works", "library", _LIBRARY, fks={"library_id": "libraries"}),
    Spec("work_identifiers", "library", _LIBRARY, fks={"library_id": "libraries", "work_id": "works"}),
    Spec("work_notes", "library", _LIBRARY, fks={"library_id": "libraries", "work_id": "works"}),
    Spec("work_tags", "library", _LIBRARY, fks={"library_id": "libraries", "work_id": "works", "tag_id": "tags"}),
    Spec("work_folders", "library", _LIBRARY,
         fks={"library_id": "libraries", "work_id": "works", "folder_id": "folders"}),
    Spec("work_provenance", "library", _PARENT, parent=("work_id", "works"), fks={"work_id": "works"}),
    Spec("work_relations", "library", _LIBRARY,
         fks={"library_id": "libraries", "from_work_id": "works", "to_work_id": "works"}),
    Spec("duplicate_candidates", "library", _LIBRARY,
         fks={"library_id": "libraries", "work_id": "works", "candidate_work_id": "works"}),
    Spec("ai_review_sections", "library", _LIBRARY,
         fks={"library_id": "libraries", "work_id": "works", "template_id": "ai_review_templates"}),
    Spec("chat_threads", "library", _ACCOUNT, fks={"work_id": "works"}),
    Spec("chat_messages", "library", _PARENT, parent=("thread_id", "chat_threads"),
         fks={"thread_id": "chat_threads"}),
    # ── files ──（行 + 字节；没勾 files 时这张表整个不进包）
    Spec("attachments", "files", _LIBRARY, fks={"library_id": "libraries", "work_id": "works"}),
)

#: 导入时可以单独勾选的几项：(代号, 名称, 依赖哪一项, 表 → 中文名)。连接表按 kind 拆成两项。
PUSH_KINDS = ("telegram_destination", "smtp")
PARTS: tuple[tuple[str, str, str | None, dict[str, str]], ...] = (
    ("connections", "AI、数据源、下载代理和网盘连接", None, {"connections": "连接"}),
    ("push", "推送去向（Telegram、邮件）——带上会和原来的实例重复推送", None,
     {"connections": "去向", "intent_destinations": "意图推送设置"}),
    ("templates", "模板（点评、标签、附件命名）", None,
     {"ai_review_templates": "点评模板", "ai_tag_templates": "标签模板", "naming_templates": "命名模板"}),
    ("preferences", "账号偏好设置", None, {"settings_account": "项"}),
    ("intents", "研究意图", None, {"intents": "意图", "intent_versions": "版本"}),
    ("schedules", "定时任务（导入后会按时自动运行）", "intents", {"schedules": "定时"}),
    ("library", "文献库（文献、标签、文件夹、笔记、点评）", None,
     {"libraries": "文库", "works": "文献", "tags": "标签", "folders": "文件夹", "work_notes": "笔记",
      "ai_review_sections": "点评段落", "library_members": "", "tag_groups": "", "tag_group_members": "",
      "work_identifiers": "", "work_tags": "", "work_folders": "", "work_provenance": "", "work_relations": "",
      "duplicate_candidates": ""}),
    ("chats", "文献聊天记录", "library", {"chat_threads": "对话", "chat_messages": "消息"}),
    ("files", "附件（PDF 等文件）", "library", {"attachments": "附件"}),
)


def _in_part(part: str, table: str, row: dict) -> bool:
    if table == "connections":
        return (row.get("kind") in PUSH_KINDS) == (part == "push")
    return True


def describe_parts(rows_by_table: dict[str, list[dict]]) -> list[dict]:
    """包里有哪几项、每项多少条（只列非空的），给页面画复选框。"""
    out = []
    for key, label, needs, tables in PARTS:
        counts = {t: sum(1 for r in rows_by_table.get(t, ()) if _in_part(key, t, r)) for t in tables}
        if any(counts.values()):
            detail = "、".join(f"{name} {counts[t]}" for t, name in tables.items() if name and counts[t])
            out.append({"key": key, "label": label, "needs": needs, "detail": detail})
    return out


def choose_parts(rows_by_table: dict[str, list[dict]], chosen: set[str]) -> dict[str, list[dict]]:
    """只留勾选的部分。依赖项没勾的，本项也不要；点评段落要用的点评模板跟着文献库走。"""
    needs = {key: need for key, _label, need, _tables in PARTS}
    unknown = chosen - set(needs)
    if unknown:
        raise AccountScopeError(f"不认识的导入内容：{sorted(unknown)}")
    active = {k for k in chosen if needs[k] is None or needs[k] in chosen}
    kept: dict[str, list[dict]] = {}
    for key, _label, _needs, tables in PARTS:
        if key not in active:
            continue
        for table in tables:
            rows = [r for r in rows_by_table.get(table, ()) if _in_part(key, table, r)]
            if rows:
                kept.setdefault(table, []).extend(rows)
    if "library" in active and "templates" not in active:
        used = {r.get("template_id") for r in kept.get("ai_review_sections", ())}
        needed = [r for r in rows_by_table.get("ai_review_templates", ()) if r.get("id") in used]
        if needed:
            kept["ai_review_templates"] = needed
    return kept


#: 账号设置里值是「连接 id」的几项：导入时要换成新 id（对不上就丢掉这一项）
_CONNECTION_SETTINGS = {("telegram_bot", "destination_id")}


class AccountScopeError(Exception):
    """按账号导出/导入出错，消息给人看。"""


@dataclass
class TableReport:
    exported_or_added: int = 0
    already_present: int = 0
    skipped: int = 0
    #: 因为同名而保留现有、没导入的那些名字
    kept_names: list[str] = field(default_factory=list)


def selected_specs(tiers: set[str]) -> list[Spec]:
    unknown = set(tiers) - set(TIERS)
    if unknown:
        raise AccountScopeError(f"不认识的导出内容：{sorted(unknown)}")
    out = []
    for spec in SPECS:
        wanted = spec.tier in tiers or any(t in tiers for t in spec.required_by)
        if spec.tier == "files" and "library" not in tiers:
            wanted = False
        if not wanted:
            continue
        if spec.table not in Base.metadata.tables:      # 宁可失败，不出缺表的备份
            raise AccountScopeError(f"导出需要的表没有加载：{spec.table}")
        out.append(spec)
    return out


# ── 导出 ───────────────────────────────────────────────────────────────

def _jsonable(value):
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def export_rows(db: Session, account_id: int, tiers: set[str], *, include_secrets: bool,
                rewrap: Callable[[str], str | None] | None = None) -> dict[str, list[dict]]:
    """读出这个账号的数据：{表名: [行(dict)]}。`rewrap(密文)` 把连接凭据换成包内的一次性密钥加密（不给则不带密钥）。"""
    tables = Base.metadata.tables
    specs = selected_specs(tiers)
    needs_libraries = any(sp.select == "libraries" or partition_of(sp.table) == LIBRARY for sp in specs)
    member_libs = _member_library_ids(db, account_id) if needs_libraries else []
    rows_by_table: dict[str, list[dict]] = {}
    ids: dict[str, set] = {}
    for spec in specs:
        table = tables[spec.table]
        stmt = select(table)
        if spec.select == _ACCOUNT:
            stmt = stmt.where(table.c.account_id == account_id)
        elif spec.select == "libraries":
            stmt = stmt.where(table.c.id.in_(member_libs))
        elif spec.select == "members":
            stmt = stmt.where(table.c.library_id.in_(member_libs), table.c.account_id == account_id)
        elif spec.select == _LIBRARY:
            stmt = stmt.where(table.c.library_id.in_(member_libs))
        elif spec.select == _PARENT:
            column, parent = spec.parent
            stmt = stmt.where(table.c[column].in_(ids.get(parent, set())))
        if spec.table == "schedules":
            # 只带研究意图的定时：target_id 按意图换号；网盘备份的定时绑着本机，不带走
            stmt = stmt.where(table.c.target_kind == "intent")
        stmt = stmt.order_by(table.c.id)
        if partition_of(spec.table) == LIBRARY:
            rows = []                                  # 分库时一个文库一个库，挨个读再拼起来
            for library_id in (member_libs if is_routed(db) else [None]):
                if library_id is not None:
                    bind_library(db, library_id)
                rows += [dict(r) for r in db.execute(stmt).mappings()]
        else:
            rows = [dict(r) for r in db.execute(stmt).mappings()]
        if spec.table == "connections":
            for row in rows:
                cipher = row.get("secret_ciphertext")
                row["secret_ciphertext"] = rewrap(cipher) if (include_secrets and cipher and rewrap) else None
        ids[spec.table] = {r["id"] for r in rows}
        rows_by_table[spec.table] = [{k: _jsonable(v) for k, v in r.items()} for r in rows]
    return rows_by_table


def _member_library_ids(db: Session, account_id: int) -> list[int]:
    members = Base.metadata.tables["library_members"]
    return [r[0] for r in db.execute(select(members.c.library_id).where(members.c.account_id == account_id))]


# ── 导入 ───────────────────────────────────────────────────────────────

def _revive(table, row: dict) -> dict:
    """JSON 里的字符串还原成列需要的 datetime/date。"""
    out = {}
    for key, value in row.items():
        column = table.c.get(key)
        if column is None:
            continue
        if isinstance(value, str) and isinstance(column.type, DateTime):
            value = datetime.fromisoformat(value)
        elif isinstance(value, str) and isinstance(column.type, Date):
            value = date.fromisoformat(value)
        out[key] = value
    return out


def import_rows(
    db: Session, account_id: int, rows_by_table: dict[str, list[dict]], *,
    unwrap: Callable[[str], str] | None = None, new_names: dict[int, str] | None = None,
) -> dict[str, TableReport]:
    """把 `export_rows` 的数据加进 `account_id`。不提交；调用方决定 commit（正式）或 rollback（预览）。"""
    tables = Base.metadata.tables
    idmap: dict[str, dict[int, int]] = {}
    merged: dict[str, set[int]] = {}               # 因「已存在」被合并掉的行（旧 id）
    reports: dict[str, TableReport] = {}
    home: dict[str, dict[int, int]] = {}           # 表 → 旧 id → 它落进了哪个新文库（分库时要先指对库）
    library_names = existing_library_names(db, account_id)

    for spec in SPECS:
        rows = rows_by_table.get(spec.table)
        if rows is None or spec.table not in tables:
            continue
        table = tables[spec.table]
        report = reports.setdefault(spec.table, TableReport())
        idmap.setdefault(spec.table, {})
        merged.setdefault(spec.table, set())
        for raw in rows:
            old_id = raw.get("id")
            row = _revive(table, {k: v for k, v in raw.items() if k != "id"})
            if "account_id" in table.c:
                row["account_id"] = account_id
            for column in spec.null_columns:
                row[column] = None

            if _remap_or_skip(spec, raw, row, idmap, merged):
                report.skipped += 1
                continue

            if spec.table == "libraries":
                wanted = ((new_names or {}).get(old_id) or "").strip()[:200]
                row["name"] = unique_name(wanted or row.get("name") or "文献库", library_names)
                library_names.add(row["name"])
            elif spec.table == "library_members":
                row["role"] = "owner"
            elif spec.table == "connections":
                row["is_default"] = False
                cipher = row.get("secret_ciphertext")
                row["secret_ciphertext"] = unwrap(cipher) if (cipher and unwrap) else None
                row["last_checked_at"] = row["last_check_ok"] = row["last_check_message"] = None
            elif spec.table == "settings_account" and (row.get("module"), row.get("key")) in _CONNECTION_SETTINGS:
                mapped = idmap.get("connections", {}).get(row.get("value_json"))
                if mapped is None:
                    report.skipped += 1
                    continue
                row["value_json"] = mapped

            if spec.merge:
                existing = _find_existing(db, table, account_id, spec.merge, row)
                if existing is not None:
                    idmap[spec.table][old_id] = existing
                    merged[spec.table].add(old_id)
                    report.already_present += 1
                    report.kept_names.append(str(row.get("name") or f"{row.get('module')}.{row.get('key')}"))
                    continue

            library_id = None
            if partition_of(spec.table) == LIBRARY:
                library_id = row.get("library_id") or next(
                    (home[parent][raw[column]] for column, parent in spec.fks.items()
                     if raw.get(column) in home.get(parent, {})), None)
                if library_id is None:
                    report.skipped += 1
                    continue
                bind_library(db, library_id)
            result = db.execute(insert(table).values(**row))
            idmap[spec.table][old_id] = result.inserted_primary_key[0]
            if library_id is not None:
                home.setdefault(spec.table, {})[old_id] = library_id
            report.exported_or_added += 1
    return reports


def _remap_or_skip(spec: Spec, raw: dict, row: dict, idmap, merged) -> bool:
    """把外键列换成新 id。True = 这一行该跳过（父行没进来，或父行已存在被合并）。"""
    if spec.table == "schedules" and raw.get("target_kind") != "intent":
        return True                                    # 只认「研究意图」的定时任务
    for column, parent in spec.fks.items():
        old = row.get(column)
        if old is None:
            continue
        if parent == spec.skip_if_parent_merged and old in merged.get(parent, set()):
            return True
        new = idmap.get(parent, {}).get(old)
        if new is None:
            return True
        row[column] = new
    return False


def _find_existing(db: Session, table, account_id: int, merge: tuple[str, ...], row: dict) -> int | None:
    stmt = select(table.c.id).where(*[table.c[c] == row[c] for c in merge])
    if "account_id" in table.c:
        stmt = stmt.where(table.c.account_id == account_id)
    return db.execute(stmt).scalar()


def existing_library_names(db: Session, account_id: int) -> set[str]:
    libraries, members = Base.metadata.tables["libraries"], Base.metadata.tables["library_members"]
    stmt = select(libraries.c.name).join(members, members.c.library_id == libraries.c.id).where(
        members.c.account_id == account_id)
    return {r[0] for r in db.execute(stmt)}


def unique_name(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    n = 1
    while True:
        candidate = f"{name}（导入{'' if n == 1 else n}）"
        if candidate not in taken:
            return candidate
        n += 1


__all__ = ["SPECS", "TIERS", "AccountScopeError", "Spec", "TableReport", "export_rows", "import_rows",
           "selected_specs", "PARTS", "choose_parts", "describe_parts",
           "existing_library_names", "unique_name"]
