"""features/connection_setup：数据源凭据的管理 + 测试连接。

**v1 范围只有 `source_credential` 一种 kind**（Crossref/PubMed/NIH
RePORTER 的访问凭据）——`ai_profile`/`telegram_destination`/
`download_proxy` 三种 kind 留给 E2/E4/E5 阶段各自的 feature 自己开一份
同构但独立的管理模块，不在这里提前实现（`domain/connections` 本身四种
kind 共用一张表，但"怎么管理某一种 kind"是各 feature 自己的业务知识，
和 `domain/jobs` 不认识具体 kind 是同一个分层原则）。

组合 `domain/connections` + `caps/secrets`（派生解密密钥）+ `caps/probe`
（强制 adapter 的 check() 结果形状）+
`adapters/sources/{crossref,pubmed,nih_reporter}` 的 `check()`。本模块
不开表。

## 按 `SourceSpec` 表登记，不是每个来源各写一套 if/elif

2026-11-30 重构前，`create_source_credential`/`update_source_credential`/
`check_connection` 都是硬编码的 `if source == "crossref": ... elif
source == "pubmed": ...`——加 NIH RePORTER（不需要任何凭据）之前会发现
这套写法没法自然扩展成第三个分支，而且用户明确要求"以后有其他 API 也能
照这个方式登记"。现在每个来源在 `_SOURCE_SPECS` 里登记一条
`SourceSpec`：

  - `plain_field`：明文存进 `config` 的字段名（比如 crossref 的
    `"mailto"`），`None` = 这个来源没有明文配置项
  - `secret_field`：加密存的凭据字段名（比如 pubmed 的 `"api_key"`），
    `None` = 没有凭据
  - `check`：`caps.probe.CheckFn` 协议的函数

**两个字段上限**（`plain_field` 一个、`secret_field` 一个）是刻意的
简化，不是预留一堆插槽——现有三个来源（以及可预见的同类 REST API）最多
就是"一个明文配置项 + 一个加密凭据"这个形状，真遇到需要第三种字段的来源
再扩展 `SourceSpec`，不提前为假设的需求加字段。

**`SOURCES` / `_SOURCE_CONFIG_KEY` / 密钥派生 purpose 都是和
`features/metadata_lookup` 重复的常量/约定**——features 之间禁止互相
import（lint 规则 4），这是架构要求下必要的重复，不是没注意到。两边必须
手动保持同步：
  - `config["source"]` 当判别字段，取值 `SOURCES` 里的某一个
  - `derive_key(app_secret_key, salt=app_secret_salt, purpose="connections")`
    派生出解密 `connections` 表凭据用的密钥

**`features/metadata_lookup` 自己的 `SOURCES = ("crossref", "pubmed")`
不需要跟着加 `nih_reporter`**——那边是"按标识符查元数据"的数据源列表，
NIH RePORTER 没有"给一个 id 查一条记录"的函数，只有关键词搜索
（`features/discovery` 用的那个），两边的"数据源"概念本来就不是同一回事，
不是遗漏。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial

from adapters.sources.crossref import BASE_URL as _CROSSREF_URL
from adapters.sources.crossref import check as _crossref_check
from adapters.sources.nih_reporter import API_URL as _NIH_REPORTER_URL
from adapters.sources.nih_reporter import check as _nih_reporter_check
from adapters.sources.pubmed import BASE_URL as _PUBMED_URL
from adapters.sources.pubmed import check as _pubmed_check
from caps.httpfetch import default_resolve
from caps.probe import CheckFn, run_check
from caps.secrets import derive_key
from domain.connections import (
    ConnectionDTO,
    create_connection,
    delete_connection,
    get_connection,
    get_decrypted_secret,
    list_connections,
    record_check_result,
    rotate_secret,
    set_default_connection,
    update_connection,
)
from infra.config import settings

KIND = "source_credential"
_SOURCE_CONFIG_KEY = "source"
_CONNECTIONS_SECRET_PURPOSE = "connections"

_UNSET = object()


@dataclass(frozen=True)
class SourceSpec:
    """一个数据源"长什么样"：叫什么、实际打的是哪个 API 地址、有没有明文
    配置项、有没有加密凭据、拿什么函数测连接。设置页拿这个渲染下拉框和每个
    来源各自的字段标签，不自己重新判断"这个来源该填哪个框"。

    `base_url` 直接从对应 `adapters/sources/*` 模块的常量导入（不是在这里
    另抄一份字符串）——这是用户要求的："现在这样完全是内置的，不利于维护"，
    设置页得能让人看到实际在打哪个地址，而且改地址只应该有一处要改。
    """

    key: str
    label: str
    check: CheckFn
    base_url: str
    plain_field: str | None = None
    plain_label: str | None = None
    secret_field: str | None = None
    secret_label: str | None = None


_SOURCE_SPECS: dict[str, SourceSpec] = {
    "crossref": SourceSpec(
        key="crossref", label="Crossref", check=_crossref_check, base_url=_CROSSREF_URL,
        plain_field="mailto", plain_label="mailto（进 polite pool 的邮箱）",
    ),
    "pubmed": SourceSpec(
        key="pubmed", label="PubMed", check=_pubmed_check, base_url=_PUBMED_URL,
        secret_field="api_key", secret_label="API key",
    ),
    "nih_reporter": SourceSpec(
        key="nih_reporter", label="NIH RePORTER", check=_nih_reporter_check, base_url=_NIH_REPORTER_URL
    ),
}

SOURCES = frozenset(_SOURCE_SPECS)


class UnknownSource(ValueError):
    """`source` 不在 `SOURCES` 里。"""


class WrongKind(ValueError):
    """这个 `connection_id` 不是 `source_credential` 类型——本模块的 v1
    范围决定了它只认这一种 kind，拒绝误操作别的 kind（哪怕现在还没有别的
    feature 真的建出来别的 kind）。"""

    def __init__(self, connection_id: int, actual_kind: str) -> None:
        super().__init__(f"连接 #{connection_id} 是 {actual_kind!r} 类型，不是 {KIND!r}")
        self.connection_id = connection_id
        self.actual_kind = actual_kind


def _secret_key() -> str:
    cfg = settings()
    return derive_key(cfg.app_secret_key, salt=cfg.app_secret_salt, purpose=_CONNECTIONS_SECRET_PURPOSE)


def source_spec(source: str) -> SourceSpec:
    try:
        return _SOURCE_SPECS[source]
    except KeyError:
        raise UnknownSource(f"不认识的来源：{source!r}（支持：{sorted(SOURCES)}）") from None


def list_source_specs() -> list[SourceSpec]:
    """给设置页画下拉框 + 每个来源各自的字段标签——按 key 排序，是"这个
    项目目前支持哪些数据源"唯一的住处，模板不自己抄一份名字列表。"""
    return [_SOURCE_SPECS[key] for key in sorted(_SOURCE_SPECS)]


def _require_source_credential(connection: ConnectionDTO) -> None:
    if connection.kind != KIND:
        raise WrongKind(connection.id, connection.kind)


def create_source_credential(
    db,
    *,
    account_id: int,
    source: str,
    name: str,
    plain_value: str | None = None,
    secret_value: str | None = None,
    enabled: bool = True,
    is_default: bool = False,
) -> ConnectionDTO:
    """`plain_value` 填进这个来源的 `plain_field`（明文存 config，比如
    crossref 的 `mailto`——polite pool 本来就是公开约定，不需要加密）；
    `secret_value` 填进 `secret_field`（加密存，比如 pubmed 的
    `api_key`）。这个来源没有对应字段却给了值，直接拒绝，不是默默忽略
    ——用户选错来源时应该立刻看到报错，不是以为填了却没生效。
    """
    spec = source_spec(source)
    if plain_value is not None and spec.plain_field is None:
        raise ValueError(f"source={source!r}（{spec.label}）没有明文配置项，不接受这个值")
    if secret_value is not None and spec.secret_field is None:
        raise ValueError(f"source={source!r}（{spec.label}）没有凭据字段，不接受这个值")

    config = {_SOURCE_CONFIG_KEY: source}
    if spec.plain_field and plain_value:
        config[spec.plain_field] = plain_value
    secret_plain = secret_value if (spec.secret_field and secret_value) else None
    secret_key = _secret_key() if secret_plain else None

    return create_connection(
        db,
        account_id=account_id,
        kind=KIND,
        name=name,
        config=config,
        secret_plain=secret_plain,
        secret_key=secret_key,
        enabled=enabled,
        is_default=is_default,
    )


def list_source_credentials(db, *, account_id: int) -> list[ConnectionDTO]:
    return list_connections(db, account_id=account_id, kind=KIND)


def update_source_credential(
    db,
    connection_id: int,
    *,
    name=_UNSET,
    plain_value=_UNSET,
    enabled=_UNSET,
) -> ConnectionDTO:
    """改名字/开关/明文配置项（仅这个来源真的有 `plain_field` 时）。换
    `secret_field` 走 `rotate_secret_value`——改凭据和改普通字段分开，和
    `domain.connections` 本身 `update_connection`/`rotate_secret` 两个
    函数分开是同一个理由。
    """
    connection = get_connection(db, connection_id)
    _require_source_credential(connection)

    kwargs = {}
    if name is not _UNSET:
        kwargs["name"] = name
    if enabled is not _UNSET:
        kwargs["enabled"] = enabled
    if plain_value is not _UNSET:
        spec = source_spec(connection.config.get(_SOURCE_CONFIG_KEY))
        if spec.plain_field is None:
            raise ValueError(f"source={spec.key!r}（{spec.label}）没有明文配置项")
        config = dict(connection.config)
        if plain_value:
            config[spec.plain_field] = plain_value
        else:
            config.pop(spec.plain_field, None)
        kwargs["config"] = config

    if not kwargs:
        return connection
    return update_connection(db, connection_id, **kwargs)


def rotate_secret_value(db, connection_id: int, *, secret_value: str) -> ConnectionDTO:
    connection = get_connection(db, connection_id)
    _require_source_credential(connection)
    spec = source_spec(connection.config.get(_SOURCE_CONFIG_KEY))
    if spec.secret_field is None:
        raise ValueError(f"source={spec.key!r}（{spec.label}）没有凭据字段")
    return rotate_secret(db, connection_id, secret_plain=secret_value, secret_key=_secret_key())


def delete_source_credential(db, connection_id: int) -> None:
    connection = get_connection(db, connection_id)
    _require_source_credential(connection)
    delete_connection(db, connection_id)


def set_default_source_credential(db, connection_id: int) -> ConnectionDTO:
    connection = get_connection(db, connection_id)
    _require_source_credential(connection)
    return set_default_connection(db, connection_id)


def check_connection(
    db, connection_id: int, *, transport=None, resolve=default_resolve
) -> ConnectionDTO:
    """实际测一次连接：按这个来源的 `SourceSpec` 重建探测用的 `config`
    （明文字段原样读，凭据字段现场解密——两者的字段名就是 `plain_field`/
    `secret_field` 本身，adapter 的 `check()` 认的就是这个名字，比如
    crossref 的 `check()` 读 `config["mailto"]`），交给 `spec.check`，经
    `caps.probe.run_check` 强制结果形状，落库。返回更新后的
    `ConnectionDTO`（带上最新的 `last_check_*` 字段）。

    `transport`/`resolve` 是测试钩子，原样转发给 adapter 的 `check()`——
    两个都要转发，不能只给 `transport`：`caps/httpfetch` 的 SSRF 防护会先
    `resolve()` host 再决定要不要真的发请求，只 mock 掉 HTTP 层但不 mock
    `resolve` 的话，单测仍然会触发一次真实 DNS 查询。生产代码两个都不传。
    """
    connection = get_connection(db, connection_id)
    _require_source_credential(connection)
    spec = source_spec(connection.config.get(_SOURCE_CONFIG_KEY))

    probe_config: dict[str, str | None] = {}
    if spec.plain_field:
        probe_config[spec.plain_field] = connection.config.get(spec.plain_field)
    if spec.secret_field:
        probe_config[spec.secret_field] = (
            get_decrypted_secret(db, connection_id, secret_key=_secret_key())
            if connection.has_secret
            else None
        )

    check_fn = partial(spec.check, transport=transport, resolve=resolve)
    result = run_check(check_fn, probe_config)
    return record_check_result(db, connection_id, ok=result.ok, message=result.message)
