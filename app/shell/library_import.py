"""文献库导入（Zotero 整库、一个 .bib、一段粘贴的文本都走这里）的编排：暂存 → 分析 → 分段入库 → 报告。

为什么在 shell：要同时用 `features/importing`（解析落库）和 `features/uploading`（附件入库），features
之间不许互相 import；而网页和 worker 都要用它。

**不建表**：一次导入 = 暂存目录里的一个文件夹（`<data>/imports/<账号>/<token>/`）。
  meta.json      来源、选项、状态。网页只在排任务之前写，其余时候归 worker，所以不会互相覆盖
  plan.json      分析结果：每条记录 + 它的附件各配到了哪个文件
  progress.json  还有哪些没做、做到第几条
  report.jsonl   每条的结果，同一条后写的算数
  cancel / seen  两个空文件当开关：网页随时能放，不碰 worker 正在写的 meta
  bib-N / archive / file-N   上传的东西

**配对只看路径**，规则在 `caps/filematch`：挂错比不挂糟。Zotero 的 WebDAV 例外，按 8 位编号取。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from sqlalchemy.orm import Session

from app.shell import storage_targets
from app.shell.backups import default_paths, free_bytes
from caps.archive import ArchiveError, open_zip
from caps.bibformats import BibFormatsError, Person, Record, file_refs_of, format_for_filename, parse
from caps.filematch import AUTOMATIC, MISSING, NAME, FileIndex, Match, basename, is_absolute, zotero_key
from caps.remotestore import RemoteAuthError, RemoteNotFound, RemoteStoreError, RemoteUnavailable, validate_path
from caps.secrets import decrypt, encrypt
from domain.folders import add_work_to_folder, ensure_folder_path
from infra.errors import AppError

log = logging.getLogger(__name__)

MAX_BIB_BYTES = 100 * 1024 * 1024
MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_ZIP_ENTRIES = 100_000
MAX_ZIP_TOTAL = 60 * 1024**3
MAX_MANIFEST = 100_000
#: 磁盘至少留这么多，不能让一次导入把数据库挤得写不进去
DISK_RESERVE = 2 * 1024**3
PAYLOAD_DAYS, REPORT_DAYS = 7, 30
ZOTERO_FOLDER = "zotero"
#: 网盘连着失败几次就停下来等用户，而不是把剩下两千个附件一个个试到超时
MAX_STORE_ERRORS = 3

DRAFT, ANALYSING, READY, RUNNING = "draft", "analysing", "ready", "running"
PAUSED, DONE, CANCELLED, ERROR = "paused", "done", "cancelled", "error"
FINISHED = frozenset({DONE, CANCELLED, ERROR})

#: 附件从哪来
NO_FILES, ARCHIVE, LOCAL, ZOTERO_DAV = "none", "archive", "local", "zotero_webdav"
SOURCES = frozenset({NO_FILES, ARCHIVE, LOCAL, ZOTERO_DAV})

_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
_SLOT_RE = re.compile(r"bib-\d{1,3}|archive|file-\d{1,6}")


class LibraryImportError(Exception):
    """消息给用户看。"""


class ChunkOutOfOrder(LibraryImportError):
    def __init__(self, received: int) -> None:
        super().__init__("上传的分块接不上，从已收到的位置续传")
        self.received = received


# ── 暂存目录 ────────────────────────────────────────────────────────────

def _account_dir(account_id: int) -> Path:
    return default_paths().backups_dir.parent / "imports" / str(account_id)


def _write(path: Path, value) -> None:
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


@dataclass
class Draft:
    """一次导入的暂存目录。"""

    account_id: int
    token: str
    path: Path

    @property
    def meta(self) -> dict:
        return _read(self.path / "meta.json", {})

    def update(self, **changes) -> dict:
        meta = {**self.meta, **changes}
        _write(self.path / "meta.json", meta)
        return meta

    def flag(self, name: str) -> bool:
        return (self.path / name).exists()

    def size_of(self, slot: str) -> int:
        target = self.path / slot
        return target.stat().st_size if target.is_file() else 0


def get_draft(account_id: int, token: str) -> Draft:
    path = _account_dir(account_id) / token
    if not _TOKEN_RE.fullmatch(token or "") or not (path / "meta.json").is_file():
        raise LibraryImportError("这次导入已经过期或不存在，请重新开始")
    return Draft(account_id, token, path)


def create_draft(account_id: int, library_id: int) -> Draft:
    root = _account_dir(account_id)
    root.mkdir(parents=True, exist_ok=True)
    _clean(root)
    token = uuid.uuid4().hex
    path = root / token
    path.mkdir(mode=0o700)
    draft = Draft(account_id, token, path)
    draft.update(library_id=library_id, state=DRAFT, created_at=datetime.now(UTC).isoformat(timespec="seconds"))
    return draft


def list_drafts(account_id: int) -> list[Draft]:
    """新的在前。"""
    root = _account_dir(account_id)
    found = [Draft(account_id, p.name, p) for p in root.glob("*") if (p / "meta.json").is_file()]
    return sorted(found, key=lambda d: d.meta.get("created_at", ""), reverse=True)


def remove(draft: Draft) -> None:
    """连上传的文件带报告一起删。在跑的由调用方先拦住（它知道队列里还有没有任务）。"""
    shutil.rmtree(draft.path, ignore_errors=True)


def _clean(root: Path) -> None:
    for path in root.iterdir():
        meta_path = path / "meta.json"
        if not path.is_dir():
            continue
        age = (time.time() - (meta_path if meta_path.exists() else path).stat().st_mtime) / 86400
        state = (_read(meta_path, {}) or {}).get("state")
        if state in (ANALYSING, RUNNING) and age < REPORT_DAYS:
            continue
        if age > REPORT_DAYS or (age > PAYLOAD_DAYS and state not in FINISHED):
            shutil.rmtree(path, ignore_errors=True)
        elif age > PAYLOAD_DAYS:
            _drop_payload(Draft(0, path.name, path))


def _drop_payload(draft: Draft) -> None:
    """上传的原件和网盘密码：导完就没用了，报告留着。"""
    for item in draft.path.iterdir():
        if _SLOT_RE.fullmatch(item.name) or item.name == "plan.json":
            item.unlink(missing_ok=True)


def append_chunk(account_id: int, token: str, slot: str, offset: int, source: BinaryIO) -> int:
    """分块上传，返回已收到的字节数。"""
    draft = get_draft(account_id, token)
    if not _SLOT_RE.fullmatch(slot):
        raise LibraryImportError("不认识的上传位置")
    if draft.meta.get("state") not in ((DRAFT, READY) if slot.startswith("file-") else (DRAFT,)):
        raise LibraryImportError("这次导入已经开始，不能再传文件")
    target = draft.path / slot
    limit = MAX_BIB_BYTES if slot.startswith("bib-") else MAX_FILE_BYTES if slot.startswith("file-") else None
    if free_bytes() < DISK_RESERVE:
        raise LibraryImportError("服务器磁盘空间不够了，先清理再导入")
    with target.open("ab") as out:
        # 代理超时后浏览器会重发同一段，而前一次可能还在写：锁住再核对位置，不会接两遍
        fcntl.flock(out, fcntl.LOCK_EX)
        received = os.fstat(out.fileno()).st_size
        if offset != received:
            raise ChunkOutOfOrder(received)
        while chunk := source.read(1 << 20):
            received += len(chunk)
            if limit and received > limit:
                out.close()
                target.unlink(missing_ok=True)
                raise LibraryImportError(f"文件太大了（上限 {limit // 1024 // 1024} MB）")
            out.write(chunk)
    return received


# ── 配置（网页，排分析任务之前） ─────────────────────────────────────────

def configure(
    db: Session, account_id: int, token: str, *, name: str, source: str, bibs: list[dict], text: str = "",
    text_format: str = "bibtex", manifest: list[dict] | None = None, webdav: dict | None = None,
    apply_keywords: bool = True, folder: str = "",
) -> Draft:
    """`bibs` = `[{slot, path}]`；`manifest` = 电脑上那个文件夹的 `[{path, size}]`。"""
    draft = get_draft(account_id, token)
    if draft.meta.get("state") != DRAFT:
        raise LibraryImportError("这次导入已经开始了")
    if source not in SOURCES:
        raise LibraryImportError("不认识的附件来源")
    clean_bibs = []
    for bib in bibs:
        slot, path = str(bib.get("slot", "")), str(bib.get("path", ""))[:1000]
        if not re.fullmatch(r"bib-\d{1,3}", slot) or not draft.size_of(slot):
            raise LibraryImportError("书目文件没有传完，请重新选择")
        if format_for_filename(path) is None:
            raise LibraryImportError(f"认不出「{basename(path)}」是什么格式，支持 .bib、.ris、.json")
        clean_bibs.append({"slot": slot, "path": path})
    if not clean_bibs and not text.strip() and source != ARCHIVE:
        raise LibraryImportError("选一个书目文件，或者粘一段文本")
    if source == ARCHIVE and not draft.size_of("archive"):
        raise LibraryImportError("压缩包没有传完，请重新选择")
    files = []
    if source == LOCAL:
        for item in (manifest or [])[:MAX_MANIFEST + 1]:
            files.append({"path": str(item.get("path", ""))[:2000], "size": max(0, int(item.get("size", 0)))})
        if len(files) > MAX_MANIFEST:
            raise LibraryImportError(f"这个文件夹里的文件太多了（上限 {MAX_MANIFEST} 个），选小一点的范围")
    _write(draft.path / "manifest.json", files)
    if text.strip():
        (draft.path / "bib-999").write_text(text, encoding="utf-8")
        clean_bibs.append({"slot": "bib-999", "path": "", "format": text_format, "label": "粘贴的文本"})
    draft.update(
        name=name.strip()[:200] or "导入", source=source, bibs=clean_bibs, apply_keywords=apply_keywords,
        folder=folder.strip()[:200],
        webdav=_clean_webdav(db, account_id, webdav or {}) if source == ZOTERO_DAV else None,
        state=ANALYSING)
    return draft


def _clean_webdav(db: Session, account_id: int, given: dict) -> dict:
    folder = str(given.get("folder", "")).strip().strip("/")
    try:
        if folder:
            validate_path(folder)
    except RemoteStoreError as exc:
        raise LibraryImportError(f"文件夹写得不对：{exc}") from exc
    if given.get("target_id"):
        try:
            target = storage_targets.get_target(db, account_id, int(given["target_id"]))
        except (storage_targets.StorageError, ValueError) as exc:
            raise LibraryImportError(str(exc)) from exc
        if target.backend != storage_targets.BACKEND_WEBDAV:
            raise LibraryImportError("Zotero 的附件同步只有 WebDAV 这一种，请选 WebDAV 连接")
        return {"target_id": target.id, "folder": folder}
    url = str(given.get("url", "")).strip()
    if not url.startswith(("http://", "https://")):
        raise LibraryImportError("填 Zotero 设置里「文件同步」用的 WebDAV 地址，以 https:// 开头")
    return {"url": url[:1000], "username": str(given.get("username", ""))[:300], "folder": folder,
            "password": encrypt(str(given.get("password", "")), key=default_paths().secret_key)}


def _open_store(db: Session, account_id: int, config: dict):
    if config.get("target_id"):
        return storage_targets.store_for(db, account_id, config["target_id"], secret_key=default_paths().secret_key)
    return storage_targets.open_store(
        config["url"], config["username"], decrypt(config["password"], key=default_paths().secret_key))


# ── 分析（worker） ───────────────────────────────────────────────────────

def analyse(db: Session, account_id: int, token: str) -> None:
    """解析、配对、预览。一行文献都不写。出错把原因写进 meta，不抛。"""
    draft = get_draft(account_id, token)
    try:
        items, notes = _build_plan(db, draft)
    except (LibraryImportError, storage_targets.StorageError, ArchiveError) as exc:
        draft.update(state=ERROR, error=str(exc))
        return
    except RemoteStoreError as exc:
        draft.update(state=ERROR, error=f"连不上 Zotero 的 WebDAV：{exc}")
        return
    if draft.flag("cancel"):
        draft.update(state=CANCELLED)
        return
    _write(draft.path / "plan.json", items)
    draft.update(state=READY, summary=_summarise(items), notes=notes)


def _decode(raw: bytes, label: str) -> str:
    """不做编码兜底：悄悄当成 latin-1 会得到一库乱码，而且没有任何一步报错。"""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise LibraryImportError(f"「{label}」不是 UTF-8 编码，导出时字符编码选 UTF-8") from exc


def _build_plan(db: Session, draft: Draft) -> tuple[list[dict], list[str]]:
    from features.importing import preview_records  # 延迟 import：见 lint rule 7

    meta, notes = draft.meta, []
    sources = [(b["path"], b.get("format") or format_for_filename(b["path"]), b.get("label") or basename(b["path"]),
                (draft.path / b["slot"]).read_bytes()) for b in meta["bibs"]]
    if meta["source"] == ARCHIVE:
        with _archive(draft) as zipped:
            names = {e.name: e.size for e in zipped.entries}
            bibs = [n for n in names if format_for_filename(n) and names[n] <= MAX_BIB_BYTES]
            sources += [(n, format_for_filename(n), basename(n), zipped.read(n)) for n in bibs]
            if zipped.skipped:
                notes.append(f"压缩包里有 {len(zipped.skipped)} 个文件名不安全，已跳过")
        if not bibs:
            raise LibraryImportError("压缩包里没有书目文件（.bib、.ris）。在 Zotero 里导出时格式选 BibTeX")
        find = _path_matcher(names)
    elif meta["source"] == LOCAL:
        files = _read(draft.path / "manifest.json", [])
        slots = {f["path"]: i for i, f in enumerate(files)}
        find = _path_matcher({f["path"]: f["size"] for f in files}, lambda path: f"file-{slots[path]}")
    elif meta["source"] == ZOTERO_DAV:
        find = _zotero_matcher(db, draft)
    else:
        def find(ref_path: str, bib_dir: str) -> dict:
            return {"level": "unused"}

    records: list[tuple[Record, str]] = []
    for path, fmt, label, raw in sources:
        try:
            parsed = parse(fmt, _decode(raw, label))
        except BibFormatsError as exc:
            raise LibraryImportError(f"「{label}」解析失败：{exc}") from exc
        records += [(record, path.replace("\\", "/").rpartition("/")[0]) for record in parsed]
    if not records:
        raise LibraryImportError("没有读到任何文献")

    statuses = preview_records(db, library_id=meta["library_id"], records=[r for r, _ in records])
    items = []
    for (record, bib_dir), status in zip(records, statuses, strict=True):
        files = [{"path": ref.path, "name": basename(ref.path), **find(ref.path, bib_dir)}
                 for ref in file_refs_of(record)]
        items.append({"record": asdict(record), "status": status, "files": files})
    return items, notes


@contextmanager
def _archive(draft: Draft):
    with (draft.path / "archive").open("rb") as raw:
        with open_zip(raw, max_entries=MAX_ZIP_ENTRIES, max_total_bytes=MAX_ZIP_TOTAL) as zipped:
            yield zipped


def _path_matcher(sizes: dict[str, int], location: Callable[[str], str] = lambda path: path):
    index = FileIndex(sizes)

    def find(ref_path: str, bib_dir: str) -> dict:
        match = Match(MISSING)
        if bib_dir and not is_absolute(ref_path):
            # 一个包里有两份导出时，各自的 files/42/x.pdf 重名：先认书目文件自己旁边的
            match = index.match(f"{bib_dir}/{ref_path}")
        if match.level not in AUTOMATIC:
            match = index.match(ref_path)
        if match.path is None:
            return {"level": match.level}
        return {"level": match.level, "at": location(match.path), "found": match.path, "size": sizes[match.path]}

    return find


def _zotero_matcher(db: Session, draft: Draft):
    config = draft.meta["webdav"]
    store = _open_store(db, draft.account_id, config)
    db.commit()                                     # 下面是网络请求，别攥着事务
    store.check()
    sizes, folder = {}, config["folder"]
    # Zotero 自己在填的地址下面建 zotero/；用户填到上一级还是这一级都认
    for candidate in dict.fromkeys([folder, f"{folder}/{ZOTERO_FOLDER}".strip("/")]):
        if not candidate:
            continue
        for item in store.list(candidate):
            parent, _, name = item.path.rpartition("/")
            if parent == candidate and name.endswith(".zip"):
                sizes[name[:-4]] = (item.path, item.size)
        if sizes:
            break
    if not sizes:
        raise LibraryImportError(
            "这个 WebDAV 上没有 Zotero 的附件（应该有一个 zotero 文件夹，里面是一堆 8 位编号的 .zip）")

    def find(ref_path: str, bib_dir: str) -> dict:
        key = zotero_key(ref_path)
        if key is None:
            return {"level": "not_stored"}
        if key not in sizes:
            return {"level": MISSING}
        path, size = sizes[key]
        return {"level": "key", "at": path, "found": path, "size": size}

    return find


REASONS = {
    MISSING: "没找到这个文件",
    NAME: "只有文件名对得上，没有自动挂",
    "ambiguous": "有好几个一样的候选，没有挂",
    "not_stored": "这个附件不在 Zotero 存储里（是链接的文件），WebDAV 上没有",
    "unused": "没有选附件来源",
}


def _usable(file: dict, accept_names: bool) -> bool:
    return file["level"] in AUTOMATIC or file["level"] == "key" or (accept_names and file["level"] == NAME)


def _summarise(items: list[dict]) -> dict:
    files = [(item, f) for item in items for f in item["files"]]
    count = lambda status: sum(item["status"] == status for item in items)          # noqa: E731
    matched = {f["at"]: f["size"] for _, f in files if _usable(f, False)}
    by_name = [(item, f) for item, f in files if f["level"] == NAME]
    lost = [(item, f) for item, f in files if not _usable(f, False) and f["level"] not in (NAME, "unused")]
    title = lambda item: item["record"].get("title") or "（无标题）"                  # noqa: E731
    return {
        "total": len(items), "created": count("created"), "merged": count("merged"),
        "flagged": count("flagged_duplicate"), "trashed": count("trashed"),
        "files": len(files), "matched": sum(_usable(f, False) for _, f in files), "bytes": sum(matched.values()),
        "too_big": sum(size > MAX_FILE_BYTES for size in matched.values()),
        "by_name": len(by_name), "by_name_list": [[title(i), f["path"], f["found"]] for i, f in by_name[:200]],
        "lost": len(lost), "lost_list": [[title(i), f["path"], REASONS[f["level"]]] for i, f in lost[:200]],
        "titles": [title(i) for i in items[:5]],
    }


# ── 开始、上传清单 ───────────────────────────────────────────────────────

def needed_uploads(account_id: int, token: str, *, accept_names: bool = False) -> list[dict]:
    """浏览器还要传哪些文件：`[{slot, path, size, received}]`。超过单文件上限的不要。"""
    draft = get_draft(account_id, token)
    if draft.meta.get("source") != LOCAL:
        return []
    wanted = {}
    for item in _read(draft.path / "plan.json", []):
        for file in item["files"]:
            if _usable(file, accept_names) and file["size"] <= MAX_FILE_BYTES:
                wanted[file["at"]] = file
    return [{"slot": slot, "path": f["found"], "size": f["size"], "received": draft.size_of(slot)}
            for slot, f in wanted.items()]


def start(account_id: int, token: str, *, accept_names: bool = False) -> Draft:
    """预览之后确认导入。调用方接着排 worker 任务。"""
    draft = get_draft(account_id, token)
    if draft.meta.get("state") != READY:
        raise LibraryImportError("还没分析完，或者已经开始了")
    summary = draft.meta["summary"]
    if summary["bytes"] + DISK_RESERVE > free_bytes():
        raise LibraryImportError("服务器磁盘空间不够放下这些附件，先清理再导入")
    _write(draft.path / "progress.json", {"todo": list(range(summary["total"])), "pos": 0})
    draft.update(state=RUNNING, accept_names=accept_names, started_at=datetime.now(UTC).isoformat(timespec="seconds"))
    return draft


def resume(account_id: int, token: str) -> Draft:
    """接着做剩下的，并把失败过的再试一次。已经导进去的不会重复。"""
    draft = get_draft(account_id, token)
    if not (draft.path / "plan.json").is_file() or not (draft.path / "progress.json").is_file():
        raise LibraryImportError("上传的文件已经清掉了，请重新导入一次（已有的文献和附件不会重复）")
    progress = _read(draft.path / "progress.json")
    left = progress["todo"][progress["pos"]:]
    retry = [i for i, entry in _report(draft).items() if _has_trouble(entry) and i not in set(left)]
    (draft.path / "cancel").unlink(missing_ok=True)
    (draft.path / "seen").unlink(missing_ok=True)
    _write(draft.path / "progress.json", {"todo": left + retry, "pos": 0})
    draft.update(state=RUNNING, error=None)
    return draft


def request_cancel(account_id: int, token: str) -> None:
    (get_draft(account_id, token).path / "cancel").touch()


def pause(account_id: int, token: str, reason: str) -> None:
    get_draft(account_id, token).update(state=PAUSED, error=reason)


def mark_seen(account_id: int, token: str) -> None:
    (get_draft(account_id, token).path / "seen").touch()


# ── 入库（worker，一段一段跑） ───────────────────────────────────────────

def _record_of(data: dict) -> Record:
    return Record(**{**data, "authors": tuple(Person(**p) for p in data["authors"])})


def _report(draft: Draft) -> dict[int, dict]:
    found: dict[int, dict] = {}
    path = draft.path / "report.jsonl"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue                                   # 写到一半被杀掉的那行
            found[entry["i"]] = entry
    return found


def _has_trouble(entry: dict) -> bool:
    return entry["status"] == "failed" or any(not f["ok"] and f.get("retry") for f in entry["files"])


def _totals(report: dict[int, dict]) -> dict:
    files = [f for e in report.values() for f in e["files"]]
    count = lambda status: sum(e["status"] == status for e in report.values())      # noqa: E731
    return {"done": len(report), "created": count("created"), "merged": count("merged"),
            "flagged": count("flagged_duplicate"), "trashed": count("trashed"), "failed": count("failed"),
            "files_ok": sum(f["ok"] for f in files), "files_failed": sum(not f["ok"] for f in files),
            "bytes": sum(f.get("size", 0) for f in files if f["ok"])}


def run_slice(
    db: Session, account_id: int, token: str, *, blob_store, seconds: float,
    on_progress: Callable[[dict], None] = lambda totals: None,
) -> bool:
    """做一段，最多大约 `seconds` 秒。返回 True = 还没完，调用方再排一次。

    一篇一提交：不长时间占着写锁，中断后从下一篇接着来。断在「提交了但没记进度」那一下，
    重做的那一篇会并进刚建的那篇，附件按内容认出来，不会多一份。
    """
    from features.importing import RecordImporter  # 延迟 import：见 lint rule 7
    from features.uploading import resolve_naming_template

    draft = get_draft(account_id, token)
    meta = draft.meta
    if meta.get("state") != RUNNING:
        return False
    library_id = meta["library_id"]
    plan, progress, report = _read(draft.path / "plan.json"), _read(draft.path / "progress.json"), _report(draft)
    deadline = time.monotonic() + seconds
    naming = resolve_naming_template(db, account_id=account_id)
    folder_id = None
    if meta.get("folder"):
        # 用户起的是一个名字，不是路径
        folder_id = ensure_folder_path(db, library_id=library_id, path=meta["folder"].replace("/", "-"))[0].id
    importer = RecordImporter(db, library_id=library_id, apply_keywords=meta["apply_keywords"])
    store_errors, first = 0, progress["pos"]

    with _opened(db, draft) as fetch, (draft.path / "report.jsonl").open("a", encoding="utf-8") as out:
        db.commit()
        while progress["pos"] < len(progress["todo"]):
            if draft.flag("cancel"):
                draft.update(state=CANCELLED)
                return False
            if time.monotonic() > deadline and progress["pos"] > first:      # 每段至少一篇，不会原地打转
                return True
            index = progress["todo"][progress["pos"]]
            item = plan[index]
            entry = {"i": index, "title": item["record"].get("title") or "（无标题）", "files": []}
            try:
                outcome = importer.run(_record_of(item["record"]))
                if folder_id is not None and outcome.work_id is not None:
                    add_work_to_folder(db, library_id=library_id, work_id=outcome.work_id, folder_id=folder_id)
                db.commit()
            except Exception as exc:  # noqa: BLE001 — 一条坏了不能拖垮整批
                db.rollback()
                importer.reset_tags()
                log.warning("导入第 %d 条失败", index, exc_info=True)
                reason = exc.message if isinstance(exc, AppError) else f"内部错误（{type(exc).__name__}）"
                entry.update(status="failed", work_id=None, reason=reason)
            else:
                entry.update(status=outcome.status, work_id=outcome.work_id, reason=outcome.reason)
            if entry["work_id"] is not None:
                for file in item["files"]:
                    if file["level"] == "unused":
                        continue
                    result = _attach(db, file, fetch, accept_names=meta.get("accept_names", False),
                                     library_id=library_id, work_id=entry["work_id"], blob_store=blob_store,
                                     naming=naming)
                    entry["files"].append(result)
                    store_errors = store_errors + 1 if result.pop("down", False) else 0
            out.write(json.dumps(entry, ensure_ascii=False) + "\n")
            out.flush()
            report[index] = entry
            progress["pos"] += 1
            _write(draft.path / "progress.json", progress)
            on_progress(_totals(report))
            if store_errors >= MAX_STORE_ERRORS:
                draft.update(state=PAUSED, error=f"附件来源连续出错，先停下来了：{entry['files'][-1]['reason']}")
                return False
    draft.update(state=DONE, finished_at=datetime.now(UTC).isoformat(timespec="seconds"), error=None)
    if not any(_has_trouble(e) for e in report.values()):
        _drop_payload(draft)
        draft.update(webdav=None)
    return False


def _attach(db: Session, file: dict, fetch, *, accept_names: bool, library_id: int, work_id: int, blob_store,
            naming) -> dict:
    from features.uploading import upload_file

    result = {"path": file["path"], "ok": False}
    if not _usable(file, accept_names):
        return {**result, "reason": REASONS[file["level"]]}
    if file["size"] > MAX_FILE_BYTES:
        return {**result, "reason": f"文件太大（上限 {MAX_FILE_BYTES // 1024 // 1024} MB）"}
    try:
        with fetch(file) as content:
            attachment = upload_file(
                db, library_id=library_id, work_id=work_id, filename=file["name"], content=content,
                blob_store=blob_store, naming_template=naming, max_bytes=MAX_FILE_BYTES, skip_same_content=True)
        db.commit()
    except (RemoteAuthError, RemoteUnavailable) as exc:
        db.rollback()
        return {**result, "reason": f"取文件失败：{exc}", "retry": True, "down": True}
    except (LibraryImportError, RemoteStoreError, ArchiveError) as exc:
        db.rollback()
        return {**result, "reason": str(exc), "retry": True}
    except AppError as exc:
        db.rollback()
        return {**result, "reason": exc.message}
    except Exception as exc:  # noqa: BLE001 — 同上
        db.rollback()
        log.warning("导入附件失败：%s", file["path"], exc_info=True)
        return {**result, "reason": f"内部错误（{type(exc).__name__}）", "retry": True}
    return {**result, "ok": True, "name": attachment.filename, "size": attachment.size}


@contextmanager
def _opened(db: Session, draft: Draft):
    """给出 `fetch(file)`：一个上下文管理器，交出可 seek 的文件流。"""
    source = draft.meta["source"]
    if source == ARCHIVE:
        with _archive(draft) as zipped:
            @contextmanager
            def from_zip(file: dict):
                if not zipped.has(file["at"]):
                    raise LibraryImportError("压缩包里没有这个文件")
                with zipped.open(file["at"]) as raw, _seekable(raw) as content:
                    yield content
            yield from_zip
    elif source == ZOTERO_DAV:
        store = _open_store(db, draft.account_id, draft.meta["webdav"])

        @contextmanager
        def from_webdav(file: dict):
            with tempfile.TemporaryFile(dir=draft.path) as packed:
                try:
                    for chunk in store.get(file["at"]):
                        packed.write(chunk)
                except RemoteNotFound as exc:
                    raise LibraryImportError("WebDAV 上的文件不见了") from exc
                packed.seek(0)
                with open_zip(packed, max_total_bytes=4 * MAX_FILE_BYTES) as zipped:
                    with zipped.open(_zotero_entry(zipped, file["name"])) as raw, _seekable(raw) as content:
                        yield content
        yield from_webdav
    else:
        @contextmanager
        def from_upload(file: dict):
            if draft.size_of(file["at"]) != file["size"]:
                raise LibraryImportError("这个文件没有传上来")
            with (draft.path / file["at"]).open("rb") as content:
                yield content
        yield from_upload


def _zotero_entry(zipped, wanted: str) -> str:
    """一个编号一个 zip。PDF 里面只有一个文件；网页快照会有一堆配套文件，取同名的那个。"""
    match = FileIndex(zipped.names).match(wanted)
    if match.path is not None:
        return match.path
    if len(zipped.entries) == 1:
        return zipped.entries[0].name               # 编号是唯一的，文件名不同只是后来在 Zotero 里改过名
    raise LibraryImportError("这个附件的 zip 里找不到对应的文件")


@contextmanager
def _seekable(raw: BinaryIO):
    with tempfile.SpooledTemporaryFile(max_size=8 << 20) as content:
        size = 0
        while chunk := raw.read(1 << 20):
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise LibraryImportError(f"文件太大（上限 {MAX_FILE_BYTES // 1024 // 1024} MB）")
            content.write(chunk)
        content.seek(0)
        yield content


# ── 给界面看的 ───────────────────────────────────────────────────────────

def status(draft: Draft, *, active: bool, detail: bool = True) -> dict:
    """`active` = 队列里还有没有这次导入的任务。没有、状态却是在跑，就是 worker 中途没了。"""
    meta = draft.meta
    state = meta.get("state", DRAFT)
    if state in (ANALYSING, RUNNING) and not active:
        state = PAUSED
    summary = meta.get("summary") or {}
    report = _report(draft)
    totals = _totals(report)
    out = {
        "token": draft.token, "library_id": meta.get("library_id"), "name": meta.get("name") or "导入",
        "state": state, "source": meta.get("source"), "created_at": meta.get("created_at"),
        "error": meta.get("error") or ("中途停了，点「继续」接着导" if state == PAUSED else None),
        "total": summary.get("total", 0), "files_total": summary.get("files", 0),
        "bytes_total": summary.get("bytes", 0),
        "progress": totals, "seen": draft.flag("seen"), "cancelling": draft.flag("cancel") and state not in FINISHED,
        "can_resume": (draft.path / "progress.json").is_file() and (draft.path / "plan.json").is_file()
        and (state in (PAUSED, CANCELLED) or (state == DONE and any(_has_trouble(e) for e in report.values()))),
    }
    if detail:
        out["summary"], out["notes"], out["folder"] = summary, meta.get("notes") or [], meta.get("folder")
        out["problems"] = [
            [entry["title"], reason] for entry in report.values()
            for reason in ([entry["reason"]] if entry.get("reason") else [])
            + [f"{f['path']}：{f['reason']}" for f in entry["files"] if not f["ok"]]][:2000]
    return out


_NOTICES = {
    READY: "导入分析好了，等你确认", PAUSED: "导入停下来了", DONE: "导入完成，查看报告", ERROR: "导入文件有问题",
}


def notices(account_id: int, *, active: set[str]) -> list[dict]:
    """导航栏上要提醒的：分析好了等确认、停下来了、完成了还没看报告的。每次轮询都会问，所以只读 meta。"""
    out = []
    for draft in list_drafts(account_id):
        meta = draft.meta
        state = meta.get("state")
        if state in (ANALYSING, RUNNING) and draft.token not in active:
            state = PAUSED
        if state in _NOTICES and not draft.flag("seen"):
            out.append({"token": draft.token, "library_id": meta["library_id"], "text": _NOTICES[state]})
    return out
