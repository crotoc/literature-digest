"""流式 ZIP 写出。

两个场景共用：`exporting`（RIS/BibTeX + PDF 打成一个 ZIP）和 `extension_dist`
（动态打包扩展成 Chrome 可加载的 ZIP）——两者都要"把若干条目写进一个 ZIP，
边写边流出去，不在内存里攒出整份结果"，所以下沉成一个薄 cap。

## "流式"具体指什么

- 写入方：调用方给一个**可迭代的条目序列**，本模块边读边写，不要求调用方先把
  所有内容读进内存再传进来——附件 ZIP 可能几百 MB。
- 输出方：`write_zip_to` 写到调用方给的任意可写流（文件、`BytesIO`、HTTP 响应体），
  本模块不关心那是什么、最终去哪。

## 路径安全是这里的真实风险点

ZIP 里的条目名**完全由调用方决定**（文件名来自文献标题、作者名……），
如果不做任何约束，`../../etc/passwd` 这种名字会在调用方后续解压时造成路径穿越。
写那一半只保证**写进去的条目名干净**。读那一半（`open_zip`，2026-10-26 加的，
给导入 Zotero 的 bib+zip 用）是另一个方向的同一件事：别人给的包，名字和体积
都不可信。两边**共用同一份 `sanitize_entry_name`**——"什么样的路径算安全"
只有一个答案。
"""

import io
import re
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO

DEFAULT_COMPRESSION = zipfile.ZIP_DEFLATED
DEFAULT_COMPRESS_LEVEL = 6
CHUNK_SIZE = 1 << 20

_UNSAFE_NAME_CHARS = re.compile(r'[\x00-\x1f<>:"|?*\\]')
_CONTROL_CHARS = re.compile(r"[\x00-\x1f]")


# ── 异常 ───────────────────────────────────────────────────────────────────

class ArchiveError(Exception):
    """本模块所有异常的基类。"""


class UnsafeEntryName(ArchiveError):
    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"条目名不安全：{name!r}（{reason}）")
        self.name = name
        self.reason = reason


class DuplicateEntryName(ArchiveError):
    def __init__(self, name: str) -> None:
        super().__init__(f"条目名重复：{name!r}")
        self.name = name


# ── 条目 ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ZipEntry:
    """一个待写入的条目。

    `content` 是 bytes、可读二进制流，或产出 bytes 块的可迭代对象——
    三种形态覆盖"已经在内存里""从 blobstore 打开的流""从别处边读边转发"。
    """

    name: str
    content: bytes | BinaryIO | Iterable[bytes]
    mtime: datetime | None = None
    """条目的修改时间；None 用写入时刻。"""


def entry(
    name: str,
    content: bytes | BinaryIO | Iterable[bytes],
    *,
    mtime: datetime | None = None,
) -> ZipEntry:
    """构造一个 `ZipEntry` 的便捷写法。"""
    return ZipEntry(name=name, content=content, mtime=mtime)


# ── 条目名校验 ─────────────────────────────────────────────────────────────

def sanitize_entry_name(name: str, *, reading: bool = False) -> str:
    """把条目名规范成安全的 ZIP 内部路径。

    规则：
      - 统一用 `/` 分隔（ZIP 规范本身要求，Windows 的 `\\` 必须转）
      - 去掉开头的 `/`（ZIP 里没有绝对路径这个概念，留着只会让某些解压工具困惑）
      - 拒绝 `..` 路径段——**这是路径穿越的防线**，调用方传什么名字都不该
        让解压时跳出目标目录
      - 拒绝控制字符和 Windows 保留字符（`<>:"|?*`）

    `reading=True` 是读别人的包、而且**不解压到磁盘**时用的：`What is X?.pdf` 在 Mac 上是合法
    文件名，拒掉就是白白丢附件。这时只拦路径穿越和控制字符，首尾空白也原样留着。

    Raises:
        UnsafeEntryName
    """
    if not isinstance(name, str) or not name:
        raise UnsafeEntryName(repr(name), "空名字")

    normalized = name.replace("\\", "/")
    segments = [seg for seg in normalized.split("/") if seg != ""]
    if not segments:
        raise UnsafeEntryName(name, "规范化后为空")

    for segment in segments:
        if segment == "..":
            raise UnsafeEntryName(name, "包含 .. 路径段")
        if reading:
            if _CONTROL_CHARS.search(segment):
                raise UnsafeEntryName(name, "包含控制字符")
            continue
        if _UNSAFE_NAME_CHARS.search(segment):
            raise UnsafeEntryName(name, "包含控制字符或 Windows 保留字符")
        if segment.strip() != segment:
            raise UnsafeEntryName(name, "路径段首尾有空白")

    return "/".join(segments)


# ── 写出 ───────────────────────────────────────────────────────────────────

def _iter_bytes(content: bytes | bytearray | BinaryIO | Iterable[bytes]) -> Iterator[bytes]:
    if isinstance(content, bytes | bytearray):
        yield bytes(content)
        return
    if hasattr(content, "read"):
        while chunk := content.read(CHUNK_SIZE):
            yield chunk
        return
    if isinstance(content, Iterable):
        yield from content
        return
    raise TypeError(f"不支持的内容类型：{type(content).__name__}")


def write_zip_to(
    destination: BinaryIO,
    entries: Iterable[ZipEntry],
    *,
    compression: int = DEFAULT_COMPRESSION,
    compresslevel: int | None = DEFAULT_COMPRESS_LEVEL,
    on_duplicate: str = "raise",
) -> int:
    """把一批条目流式写进 ZIP，写到 `destination`。

    Args:
        destination: 任意可写二进制流（文件、`BytesIO`、HTTP 响应体）。
            本模块不关心它最终去哪，也不会 close 它。
        entries: 条目序列，**可以是生成器**——调用方不需要先凑出完整列表。
        on_duplicate:
            - `"raise"`（默认）：撞名抛 `DuplicateEntryName`
            - `"rename"`：自动加 `(2)` `(3)`… 后缀

    Returns:
        实际写入的条目数。

    Raises:
        UnsafeEntryName / DuplicateEntryName
    """
    if on_duplicate not in {"raise", "rename"}:
        raise ValueError('on_duplicate 只能是 "raise" 或 "rename"')

    used_names: set[str] = set()
    written = 0
    with zipfile.ZipFile(destination, mode="w", compression=compression) as archive:
        for item in entries:
            safe_name = next_entry_name(item.name, used_names, on_duplicate=on_duplicate)

            when = item.mtime or datetime.now(UTC)
            info = zipfile.ZipInfo(safe_name, date_time=when.timetuple()[:6])
            info.compress_type = compression
            # 传 ZipInfo 给 `archive.open` 时，ZipFile 构造参数里的等级不会被采用，
            # 必须落在 ZipInfo 上（3.12 里这是唯一的入口，字段名带下划线）。
            info._compresslevel = compresslevel

            with archive.open(info, mode="w") as handle:
                for chunk in _iter_bytes(item.content):
                    handle.write(chunk)
            written += 1
    return written


def next_entry_name(name: str, used: set[str], *, on_duplicate: str = "raise") -> str:
    """一个条目名在 ZIP 里**最终**叫什么。`used` 是出参：定下来的名字加进去。

    ★ 为什么要公开这一步，而不是让 `write_zip_to` 自己闷着做完：调用方有时
    必须**在写之前**就知道最终名字。`features/exporting` 要把附件在包里的
    路径写进 BibTeX 的 `file=` / RIS 的 `L1`（「导出带附件 → 再导回来」），
    而 `on_duplicate="rename"` 会改名。它自己再实现一遍净化 + 去重的话，
    两份逻辑哪天一歪，`file=` 指向的就是一个包里不存在的路径——而**没有
    任何一步会报错**，用户只看到附件没挂上。

    `write_zip_to` 走的就是这个函数，所以不存在"两份实现"。它收生成器
    （故意的，调用方不必先凑出完整列表），所以这一步必须是**逐个**的，
    不能做成"一批名字一次解析完"。

    Raises:
        UnsafeEntryName: 名字不安全。
        DuplicateEntryName: 撞名且 `on_duplicate="raise"`。
    """
    if on_duplicate not in {"raise", "rename"}:
        raise ValueError('on_duplicate 只能是 "raise" 或 "rename"')
    safe = sanitize_entry_name(name)
    if safe in used:
        if on_duplicate == "raise":
            raise DuplicateEntryName(name)
        safe = _dedupe(safe, used)
    used.add(safe)
    return safe


def _dedupe(name: str, used: set[str]) -> str:
    if "." in name.rsplit("/", 1)[-1]:
        head, _, ext = name.rpartition(".")
        template = f"{head} ({{}}).{ext}"
    else:
        template = f"{name} ({{}})"
    counter = 2
    candidate = template.format(counter)
    while candidate in used:
        counter += 1
        candidate = template.format(counter)
    return candidate


def iter_zip_entries(source: bytes | BinaryIO) -> Iterator[tuple[str, int]]:
    """列出一个 ZIP 里的条目名与大小，不解压内容。

    给 `extension_dist` 或测试核对"打出来的包里有什么"用。
    """
    stream = io.BytesIO(source) if isinstance(source, bytes | bytearray) else source
    with zipfile.ZipFile(stream) as archive:
        for info in archive.infolist():
            if not info.is_dir():
                yield info.filename, info.file_size


# ── 读：安全地拆一个别人给的 ZIP ───────────────────────────────────────────
#
# 写那一半的职责边界原来写着"不负责解压那一侧的防护（那是消费这个 ZIP 的人
# 的事，可能是另一个系统）"。导入功能上线之后**我们自己就是那个消费者**了，
# 所以读的那一半也落在这里——两边共用同一份 `sanitize_entry_name`，而不是在
# 导入那边再写一份"什么样的路径算安全"。

#: 一个压缩包里最多认多少个条目。超了整包拒掉。
DEFAULT_MAX_ENTRIES = 2000
#: 解压后总字节上限（按 ZIP 自己声明的大小算，所以不用真解压就能挡住）。
DEFAULT_MAX_TOTAL_BYTES = 500 * 1024 * 1024


class BadArchive(ArchiveError):
    """压根不是一个能打开的 ZIP。

    ★ 存在的理由是**不让 `zipfile` 漏给调用方**：`open_zip` 的调用方在 app 层，
    它只该认识本 cap 的异常族，不该为了 catch 一个 `zipfile.BadZipFile` 去
    import `zipfile`——"这堆字节能不能当 ZIP 打开"的判据只有一个住处，就是
    这里。
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class UnsafeArchive(ArchiveError):
    """整个压缩包就不该被打开（条目太多 / 声明的解压后总字节太大）。

    和 `UnsafeEntryName` 不是一回事：那个是**单个条目**有问题，跳过它、
    别的照处理；这个是整包有问题，读一个条目都不该开始。
    """

    def __init__(self, reason: str) -> None:
        super().__init__(f"这个压缩包不安全：{reason}")
        self.reason = reason


@dataclass(frozen=True)
class ReadEntry:
    """压缩包里的一个条目。

    `name` 是规范化过的安全名（调用方用它索引），`raw_name` 是 ZIP 里原样的
    名字——报错和日志里要说原样那个，不然用户对不上自己打的包。
    """

    name: str
    raw_name: str
    size: int


def decode_entry_name(info: zipfile.ZipInfo) -> str:
    """把一个条目名解成人能看的字符串。

    ★ ZIP 用一个 flag 位（0x800）表示"名字是 UTF-8"。**没置位的时候规范说
    那是 CP437**，而 `zipfile` 就照 CP437 解——于是 Windows 的压缩软件打的包
    （GBK 名字、不置位）拿到的是一串乱码，路径跟 BibTeX 里的 `file=` 对不上，
    附件就全配不上了，而且**没有任何一步会报错**。

    所以不置位时把它按 CP437 编回字节，再依次试 UTF-8 和 GBK——很多打包工具
    写的是 UTF-8 却忘了置位，所以 UTF-8 排在前面。两种都解不出来就认了
    `zipfile` 那份，至少不比原来差。
    """
    if info.flag_bits & 0x800:
        return info.filename
    raw = info.filename.encode("cp437", "replace")
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return info.filename


class SafeZip:
    """一个已经过了安全检查的压缩包。只在 `open_zip` 的 with 块里有效。"""

    def __init__(self, archive: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> None:
        self._archive = archive
        self._by_name: dict[str, zipfile.ZipInfo] = {}
        entries: list[ReadEntry] = []
        skipped: list[tuple[str, str]] = []
        for info in infos:
            raw_name = decode_entry_name(info)
            try:
                safe = sanitize_entry_name(raw_name, reading=True)
            except UnsafeEntryName as exc:
                skipped.append((raw_name, exc.reason))
                continue
            if safe in self._by_name:
                # 同一个安全名出现两次：留先出现的那个。两份内容选哪份都是猜，
                # 而静默覆盖会让"我明明打进去了"变成一个查不出来的问题。
                skipped.append((raw_name, "和前面某个条目重名"))
                continue
            self._by_name[safe] = info
            entries.append(ReadEntry(name=safe, raw_name=raw_name, size=info.file_size))
        #: 能用的条目，按压缩包里的顺序。
        self.entries: tuple[ReadEntry, ...] = tuple(entries)
        #: 被丢掉的条目和原因 `(原样的名字, 原因)`。**调用方应该把它报给用户**——
        #: 默默少几个附件是最难查的那种问题。
        self.skipped: tuple[tuple[str, str], ...] = tuple(skipped)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(e.name for e in self.entries)

    def has(self, name: str) -> bool:
        return name in self._by_name

    def open(self, name: str) -> BinaryIO:
        """打开一个条目的字节流。**不解压到磁盘**——少一整类坑。"""
        info = self._by_name.get(name)
        if info is None:
            raise UnsafeEntryName(name, "压缩包里没有这个条目")
        return self._archive.open(info)

    def read(self, name: str) -> bytes:
        with self.open(name) as handle:
            return handle.read()


@contextmanager
def open_zip(
    source: bytes | BinaryIO,
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> Iterator[SafeZip]:
    """安全地打开一个**别人给的** ZIP。

    三道闸，每一道挡的是不同的东西：
      - **整包**：条目数和声明的解压后总字节（zip bomb。按声明的大小算，
        所以不用真解压就能挡住——解压到一半才发现太大已经晚了）；
      - **单个条目名**：`sanitize_entry_name`（zip slip。和写那一半同一份实现）；
      - **名字编码**：`decode_entry_name`（见它的说明）。

    Raises:
        UnsafeArchive: 整包不该被打开。
        BadArchive: 压根不是一个能打开的 ZIP。
    """
    stream = io.BytesIO(source) if isinstance(source, bytes | bytearray) else source
    try:
        archive = zipfile.ZipFile(stream)
    except zipfile.BadZipFile as exc:
        raise BadArchive(f"打不开这个压缩包（{exc}）") from exc
    with archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > max_entries:
            raise UnsafeArchive(f"条目太多（{len(infos)} 个，上限 {max_entries}）")
        total = sum(info.file_size for info in infos)
        if total > max_total_bytes:
            raise UnsafeArchive(
                f"解压后太大（{total // 1024 // 1024} MB，上限 {max_total_bytes // 1024 // 1024} MB）"
            )
        yield SafeZip(archive, infos)
