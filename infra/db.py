"""全项目唯一的 engine / Session 工厂。

lint 规则 6：除本文件外禁止出现 create_engine( / sessionmaker(。
前两轮出现过"两套互不相通的 DB"，根因就是多处各自建 engine。

init_db() 必须在**所有** domain 的 models 被 import 之后调用，否则
新进程首次请求会报 no such table（规避清单 #2）。调用点在 app/main.py。
"""

import logging
import os
import sys
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Integer, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.util import find_tables

from infra import schema
from infra.config import settings
from infra.tenancy import ACCOUNT, CONTROL, KINDS, LIBRARY, partition_of, tables_in

log = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """所有 domain 的 models 都挂这一个 Base。"""


def _make_engine():
    url = settings().database_url
    kwargs: dict = {"pool_pre_ping": True, "future": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite") and ":memory:" not in url:
        _enable_sqlite_wal(engine)
        _log_slow_write_transactions(engine)
    return engine


def _enable_sqlite_wal(engine) -> None:
    """文件型 SQLite 一律开 WAL + 一个像样的 busy_timeout。

    默认的 rollback journal 模式下**一个写事务会把所有读也挡住**。这个项目
    里有在请求内同步跑完的长流程（`features/fulltext` 要联网抓 PDF，几秒到
    几十秒），那期间它的 session 已经 flush 过、持着写事务，于是同一时间点
    别的请求（哪怕只是打开附件、刷列表）全部撞上
    `sqlite3.OperationalError: database is locked`——用户看到的就是"点查看
    卡住、点下载报错"。WAL 下读写互不阻塞，这类假故障直接消失。

    busy_timeout 给 15 秒：WAL 只保证"读不被写挡住"，写与写之间仍然要排队，
    两个批量下载同时点就会用上这个等待。

    **这不能替代"别在请求里长时间持着写事务"**（见 `features/fulltext` 里
    每一步做完就 commit 的写法），只是把代价从"整站不可用"降到"稍微等一下"。
    内存库（测试）不需要，也开不了 WAL。
    """

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - 建连时执行
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=15000")
            # NORMAL：WAL 下仍然是崩溃安全的（只在断电时可能丢最后几个事务），
            # 换来每次 commit 不用等 fsync。dev 机器上这个权衡没有争议。
            cursor.execute("PRAGMA synchronous=NORMAL")
        finally:
            cursor.close()


#: 写事务攥着超过这么多秒没 commit/rollback 就记一条警告。15 秒是
#: busy_timeout 真正炸出 `database is locked` 的门槛；1 秒封顶是为了在真正
#: 炸锁之前就先逮到是谁攥着——事后翻 app.log 只看得到最后撞锁的那个请求，
#: 看不到真正攥着锁、自己却什么事都没有的那一个。
_SLOW_TX_SECONDS = 1.0


def _log_slow_write_transactions(engine) -> None:
    """事务一开始就记下调用栈，commit/rollback 的时候算一下攥了多久。

    超过 `_SLOW_TX_SECONDS` 才打日志，带着**开始那一刻**的调用栈——这是
    为了回答"是谁在网络 I/O 之类的慢操作期间还没放锁"（§12.2/§18.4 反复
    撞过的那类事故），事后只看撞锁那条请求的日志看不出真正的攥锁者是谁。

    ★ 叫"事务"不叫"写事务"：ORM 的每一次 `Session` 操作（哪怕只是一句
      `SELECT`）都会经过 SQLAlchemy Core 的 `begin`/`commit`，所以这条诊断
      对纯读事务一样会触发——原来的文案断言了"写"，一条慢读会被这句话误导
      成"有人攥着写锁"，白跑一轮排查方向。

    ★ 调用栈只在 `begin` 这一刻**拍帧**，不立刻拼成字符串：`lookup_lines=False`
      把"读源码行、格式化成文本"这一步推迟到真正判定超时、要打日志的那一刻
      （`_check` 里的 `.format()`）。不这样做的话，每一次事务——包括绝大多数
      远远够不到 `_SLOW_TX_SECONDS` 门槛的那些——都要为一份大概率用不上的
      详细调用栈文本付一次 `linecache` 文件 I/O，这个开销是常驻的，不是只在
      真正慢的那几次才付。
    """

    @event.listens_for(engine, "begin")
    def _tx_begin(conn):
        conn.info["slow_tx_started_at"] = time.monotonic()
        conn.info["slow_tx_stack"] = traceback.StackSummary.extract(
            traceback.walk_stack(sys._getframe().f_back), lookup_lines=False
        )

    def _check(conn, outcome: str) -> None:
        started = conn.info.pop("slow_tx_started_at", None)
        stack = conn.info.pop("slow_tx_stack", None)
        if started is None:
            return
        duration = time.monotonic() - started
        if duration >= _SLOW_TX_SECONDS:
            log.warning(
                "事务攥了 %.2f 秒才 %s，开始那一刻的调用栈：\n%s",
                duration, outcome, "".join(stack.format()) if stack else "",
            )

    @event.listens_for(engine, "commit")
    def _tx_commit(conn):
        _check(conn, "commit")

    @event.listens_for(engine, "rollback")
    def _tx_rollback(conn):
        _check(conn, "rollback")


# ── 多库路由（`tenancy=split`）────────────────────────────────────────────────


class UnboundTenant(RuntimeError):
    """要访问账号库/文库库里的表，但还没说是哪个账号/哪个文库。宁可当场报错，也不能悄悄连错库。"""


class TenantEngines:
    """按 (哪类库, 哪个账号/文库) 懒打开并缓存引擎。`opener(kind, key)` 负责造引擎和建表。"""

    def __init__(self, opener) -> None:
        self._opener = opener
        self._engines: dict[tuple[str, int | None], object] = {}
        self._lock = threading.Lock()

    def get(self, kind: str, key: int | None = None):
        with self._lock:
            engine = self._engines.get((kind, key))
            if engine is None:
                engine = self._engines[(kind, key)] = self._opener(kind, key)
            return engine

    def forget(self, kind: str, key: int | None = None) -> None:
        with self._lock:
            engine = self._engines.pop((kind, key), None)
        if engine is not None:
            engine.dispose()

    def dispose(self) -> None:
        with self._lock:
            engines, self._engines = list(self._engines.values()), {}
        for engine in engines:
            engine.dispose()


def _statement_partition(mapper, clause) -> str | None:
    """这条语句落在哪类库。一条语句跨了两类库直接报错（分库后它本来就执行不了）。"""
    if mapper is not None:
        return partition_of(inspect(mapper).local_table.name)
    if clause is None:
        return None
    kinds = {partition_of(t.name) for t in find_tables(clause, include_crud=True) if t.name in Base.metadata.tables}
    if len(kinds) > 1:
        raise UnboundTenant(f"一条语句同时用到了 {sorted(kinds)} 几类库的表，要拆成两步查询")
    return next(iter(kinds), None)


class RoutedSession(Session):
    """一个 Session，按表自动选库：控制库固定；账号库看 `info["account_id"]`，文库库看 `info["library_id"]`
    （由 `bind_account` / `bind_library` 设置）。domain 代码不用知道这件事。"""

    def __init__(self, *args, engines: TenantEngines, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.engines = engines

    def get_bind(self, mapper=None, *, clause=None, bind=None, **_kw):
        if bind is not None:
            return bind
        kind = _statement_partition(mapper, clause)
        if kind is None:
            raise UnboundTenant("判断不出这条语句属于哪类库（原生 SQL 要用 bind_arguments 指定）")
        if kind == CONTROL:
            return self.engines.get(CONTROL)
        key = self.info.get(f"{kind}_id")
        if key is None:
            raise UnboundTenant(f"还没指定是哪个{'账号' if kind == ACCOUNT else '文库'}（要先 bind_{kind}）")
        return self.engines.get(kind, key)


def _bind_tenant(session: Session, kind: str, key: int) -> None:
    if not isinstance(session, RoutedSession):
        return                                      # 单库布局：什么都不用做
    previous = session.info.get(f"{kind}_id")
    if previous is not None and previous != key:
        # 换了一个账号/文库：两个库的主键会撞（都有 id=1），先落盘再清掉身份映射
        session.flush()
        session.expunge_all()
    session.info[f"{kind}_id"] = int(key)


def is_routed(session: Session) -> bool:
    return isinstance(session, RoutedSession)


def bind_account(session: Session, account_id: int) -> None:
    """之后访问账号库的表都落在这个账号的库上。单库布局下是空操作。"""
    _bind_tenant(session, ACCOUNT, account_id)


def bind_library(session: Session, library_id: int) -> None:
    """之后访问文库库的表都落在这个文库的库上。单库布局下是空操作。"""
    _bind_tenant(session, LIBRARY, library_id)


def bind_test_tenant(session: Session, account_id: int = 1, library_id: int = 1) -> Session:
    """测试直接读库核对结果时用：说清楚读哪个账号、哪个文库（单库布局下什么都不做）。"""
    bind_account(session, account_id)
    bind_library(session, library_id)
    return session


def tenant_db_path(root, kind: str, key: int | None):
    if kind == CONTROL:
        return root / "control.sqlite3"
    return root / ("accounts" if kind == ACCOUNT else "libraries") / f"{int(key)}.sqlite3"


#: 每个文库库的自增主键各占一段号：文库 N 从 N×ID_SPAN 开始。账号库里按 id 引用文库内容
#: （聊天窗口→chat_thread_id、任务参数里的 work_id…），各库都从 1 编号会撞号、指错东西。
ID_SPAN = 1_000_000_000


def numbered_tables(kind: str) -> list:
    """这类库里要按段编号的表（只有文库库有）。"""
    if kind != LIBRARY:
        return []
    tables = []
    for table in tables_in(kind, Base.metadata):
        pk = list(table.primary_key.columns)
        if len(pk) == 1 and isinstance(pk[0].type, Integer) and not pk[0].foreign_keys:
            tables.append(table)
    return tables


def _create_tenant_schema(engine, kind: str, key: int | None) -> None:
    """给一个**全新的**租户库建表。已有的库只能靠迁移改结构（`python -m app.migrate upgrade`）。"""
    numbered = numbered_tables(kind)
    for table in numbered:
        table.dialect_options["sqlite"]["autoincrement"] = True
    Base.metadata.create_all(engine, tables=tables_in(kind, Base.metadata))
    if numbered:
        with engine.begin() as connection:
            for table in numbered:
                connection.execute(text(
                    "INSERT INTO sqlite_sequence (name, seq) SELECT :name, :seq "
                    "WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = :name)"
                ), {"name": table.name, "seq": int(key) * ID_SPAN})


class TenantSchemaOutdated(RuntimeError):
    """租户库的结构版本和程序对不上。带着旧结构跑会写坏数据，所以直接不给开。"""


def raw_tenant_engine(path):
    """只开连接、不建表不查版本（升级工具用）。"""
    engine = create_engine(f"sqlite:///{path}", future=True, pool_pre_ping=True,
                           connect_args={"check_same_thread": False})
    _enable_sqlite_wal(engine)
    return engine


def _prepare_tenant_file(engine, path, kind: str, key: int | None) -> None:
    with engine.connect() as connection:
        fresh = not inspect(connection).get_table_names()
        revision = None if fresh else schema.read_revision(connection)
    if fresh:
        _create_tenant_schema(engine, kind, key)
    current = schema.head_revision() if fresh else (revision or schema.BASELINE)
    if revision is None:
        with engine.begin() as connection:
            schema.stamp(connection, current)
    if current != schema.head_revision():
        engine.dispose()
        raise TenantSchemaOutdated(
            f"{path} 的结构版本是 {current}，程序需要 {schema.head_revision()}。"
            "停掉服务后运行 python -m app.migrate upgrade")


def _open_tenant_file(root):
    def opener(kind: str, key: int | None):
        path = tenant_db_path(root, kind, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        engine = raw_tenant_engine(path)
        _prepare_tenant_file(engine, path, kind, key)
        _log_slow_write_transactions(engine)
        return engine

    return opener


def create_tenant_database(root, kind: str, key: int | None):
    """建好（或打开）一个租户库文件并关掉连接，返回它的路径（拆分工具用）。"""
    engine = _open_tenant_file(root)(kind, key)
    engine.dispose()
    return tenant_db_path(root, kind, key)


def _routed_sessionmaker(engines: TenantEngines) -> sessionmaker:
    return sessionmaker(class_=RoutedSession, engines=engines, autoflush=False, expire_on_commit=False)


def open_tenant_directory(root):
    """打开一个分库目录，返回 `(engines, 会话工厂)`；用完 `engines.dispose()`。给工具和测试用。"""
    engines = TenantEngines(_open_tenant_file(root))
    return engines, _routed_sessionmaker(engines)


ENGINE = _make_engine()
if settings().tenancy == "split":
    SessionFactory = _routed_sessionmaker(TenantEngines(_open_tenant_file(settings().data_root)))
else:
    SessionFactory = sessionmaker(bind=ENGINE, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    """建表。仅 dev 用；生产走 alembic。分库布局下每个库在第一次打开时自己建。"""
    if settings().tenancy == "split":
        return
    Base.metadata.create_all(ENGINE)


@contextmanager
def session_scope() -> Iterator[Session]:
    """给后台任务用。请求路径上用 app.shell.deps.db 依赖。"""
    session = SessionFactory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _new_memory_engine():
    # StaticPool：sqlite:///:memory: 默认按线程分配各自独立的连接
    # (SingletonThreadPool)，而 app 层的 HTTP 测试（TestClient）会把同步
    # endpoint 丢进另一个线程池线程去跑（FastAPI 走 anyio.to_thread），
    # 跟建表时所在的线程不是同一个——不用 StaticPool 强制全程只有一个
    # 连接的话，请求线程会连到一个空的、没有任何表的全新内存库上，报
    # "no such table"。这个坑只在 app 层通过真实 HTTP 请求触发时才会
    # 暴露，domain/features 的单测直接用同一个 Session、同一个线程，
    # 刚好把这坑盖住了。
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


def _split_memory_engines() -> dict:
    """分库测试模式：三类库各一个独立内存引擎（和生产的多文件布局同构），每个只建属于自己的表。
    跨分区的 SQL（一条语句 join 了两类库的表）在这个模式下会在执行时报「没有这张表」——
    用它把全部这类查询抓出来（设计见 refs/v2-multitenant-storage-design.md 的 P1）。"""
    engines = {}
    for kind in KINDS:
        engine = create_engine("sqlite:///:memory:", future=True,
                               connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine, tables=tables_in(kind, Base.metadata))
        engines[kind] = engine
    return engines


def _partitioned_sessionmaker(engines: dict) -> sessionmaker:
    binds = {table: engines[partition_of(name)] for name, table in Base.metadata.tables.items()}
    return sessionmaker(binds=binds, autoflush=False, expire_on_commit=False)


def split_test_mode() -> bool:
    """环境变量 `TEST_DB_SPLIT=1`：测试里的内存库改用分库布局。"""
    return os.environ.get("TEST_DB_SPLIT") == "1"


def new_memory_session() -> Session:
    """给 domain 模块单测用：每次调用一个全新的、与 `ENGINE` 完全独立的内存
    SQLite。不走 `.env` 的 `DATABASE_URL`，不会碰开发库，调用之间也互不可见。

    这是 lint 规则 6 唯一的例外口子——规则本身禁止的是**业务代码**散落着造
    engine（前两轮"两套互不相通的 DB"的根因），不是禁止测试用独立的内存库；
    把这个口子开在本文件而不是各 `domain/<x>/tests/conftest.py` 里自己建，
    是为了让这条例外仍然只有一处。

    `TEST_DB_SPLIT=1` 时返回的是**按分区绑定三个独立内存库**的 Session（见 `_split_memory_engines`）。
    """
    if split_test_mode():
        return _partitioned_sessionmaker(_split_memory_engines())()
    return sessionmaker(bind=_new_memory_engine(), autoflush=False, expire_on_commit=False)()


def _open_tenant_memory(kind: str, key: int | None):
    engine = create_engine("sqlite:///:memory:", future=True,
                           connect_args={"check_same_thread": False}, poolclass=StaticPool)
    _create_tenant_schema(engine, kind, key)
    return engine


def new_routed_memory_factory() -> sessionmaker:
    """内存版的真路由：每个账号、每个文库各自一个内存库（`TEST_TENANCY=routed` 时 app 测试用它）。"""
    return _routed_sessionmaker(TenantEngines(_open_tenant_memory))


def new_memory_session_factory() -> sessionmaker:
    """给 `app/` 层 HTTP 测试用：返回绑定在一个独立内存 SQLite 上的
    `sessionmaker` 本身，而不是 `new_memory_session()` 那样的单个 Session。

    `app.shell.deps.db` 每个请求各自开关一个 Session；一次 HTTP 测试内
    往往要发多个请求（比如先注册再登录），这些请求必须落在**同一个**内存
    数据库上，但各自仍然是独立的 Session——所以需要的是 sessionmaker，
    调用方（`app.shell.testing.test_client`）拿它去覆盖 `db` 依赖，每次
    请求现造一个 Session，整个测试期间共用同一个底层 engine。

    和 `new_memory_session()` 共用同一个 `_new_memory_engine()`，没有在
    本文件之外新开一个 create_engine 调用点。`TEST_DB_SPLIT=1` 时同样是分库布局。
    """
    if os.environ.get("TEST_TENANCY") == "routed":
        return new_routed_memory_factory()
    if split_test_mode():
        return _partitioned_sessionmaker(_split_memory_engines())
    return sessionmaker(bind=_new_memory_engine(), autoflush=False, expire_on_commit=False)


def new_file_session_factory(path: str) -> sessionmaker:
    """给**并发**测试用：文件型 SQLite（WAL），每个 Session 拿自己的连接，和生产一样。

    内存库那两个口子用 `StaticPool`，全部线程共用一个连接：一个线程收会话时的 rollback 会把
    另一个线程还没提交的写入一起丢掉——并发测试在它上面时过时不过，测的不是被测代码。
    """
    engine = create_engine(f"sqlite:///{path}", future=True, connect_args={"check_same_thread": False})
    _enable_sqlite_wal(engine)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_for_url(url: str) -> Iterator[Session]:
    """临时打开**另一个**数据库文件的 Session（迁移包里的快照、待导入的库），用完连引擎一起释放。
    不是第二套应用数据库——只给迁移/备份这类要摆弄「别的库文件」的离线流程用（规则 6 的唯一出口）。"""
    engine = create_engine(url, future=True)
    try:
        with Session(engine, autoflush=False, expire_on_commit=False) as session:
            yield session
    finally:
        engine.dispose()
