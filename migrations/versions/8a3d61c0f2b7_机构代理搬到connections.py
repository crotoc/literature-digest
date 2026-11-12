"""机构代理从 settings 单值搬到 connections：多条、一条生效

Revision ID: 8a3d61c0f2b7
Revises: 4c1e8d2b9f30
Create Date: 2026-10-23

★ **这一条必须搬数据**，是三种回填里「算得出正确答案」的那一种（判据见
`4c1e8d2b9f30` 的说明）：`settings_account` 里每一条非空的
`fulltext/proxy_url_template` 就是用户配好的那条机构代理。不搬的话他的代理
**静悄悄地不生效了**——页面上看着一切正常，只是每篇文章都取不到，而且失败
理由写的是别的。这是最坏的那种丢数据。

空字符串（`""`）不搬：那本来就是「没配代理」，在新模型里的正确表示是
**一行都没有**，不是一行空的。

`proxy_test_result` 一起搬到那条连接的 `last_check_*` 上——它也算得出来，
不搬的话卡片会说「还没测过」，而用户明明测过。搬完两个 settings key 都删掉：
留着就是同一个答案的第二个住处，而且已经没有任何代码会读它们了。

**名字用模板里的主机名**（`proxy.library.vanderbilt.edu` 这种），不去查
`caps/proxylist` 要一个好看的校名——migration 该自包含，而名字是纯展示、
用户两下就能改。

降级是**有损的**：一个账号有多条代理时只能写回生效的那一条，其余丢掉。
"""

import json
from datetime import UTC, datetime
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision = "8a3d61c0f2b7"
down_revision = "4c1e8d2b9f30"
branch_labels = None
depends_on = None

_STAMP = "%Y-%m-%d %H:%M:%S.%f"
_MODULE = "fulltext"
_TEMPLATE_KEY = "proxy_url_template"
_RESULT_KEY = "proxy_test_result"
_KIND = "download_proxy"


def _json_value(raw):
    """settings_account.value_json 存的是 JSON 文本；有的驱动已经解好了。"""
    if isinstance(raw, (dict, list)) or raw is None:
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def upgrade() -> None:
    bind = op.get_bind()
    now = datetime.now(UTC).replace(tzinfo=None).strftime(_STAMP)

    templates = {
        row[0]: _json_value(row[1])
        for row in bind.execute(
            sa.text(
                "SELECT account_id, value_json FROM settings_account "
                "WHERE module = :m AND key = :k"
            ),
            {"m": _MODULE, "k": _TEMPLATE_KEY},
        )
    }
    results = {
        row[0]: _json_value(row[1])
        for row in bind.execute(
            sa.text(
                "SELECT account_id, value_json FROM settings_account "
                "WHERE module = :m AND key = :k"
            ),
            {"m": _MODULE, "k": _RESULT_KEY},
        )
    }
    already = {
        row[0]
        for row in bind.execute(
            sa.text("SELECT DISTINCT account_id FROM connections WHERE kind = :k"), {"k": _KIND}
        )
    }

    moved = 0
    for account_id, template in templates.items():
        if not isinstance(template, str) or not template.strip():
            continue  # 空 = 本来就没配代理
        if account_id in already:
            continue  # 重跑安全
        value = template.strip()
        name = urlsplit(value).hostname or "机构代理"

        checked_at = None
        check_ok = None
        check_message = None
        result = results.get(account_id)
        if isinstance(result, dict) and result.get("at"):
            try:
                when = datetime.fromisoformat(str(result["at"]))
                when = (
                    when.astimezone(UTC).replace(tzinfo=None) if when.tzinfo else when
                )
                checked_at = when.strftime(_STAMP)
                check_ok = 1 if result.get("ok") else 0
                # 这一栏对 download_proxy 存的是落地主机名，不是一句话（见
                # features/fulltext._finish_proxy_test 的注释）。
                check_message = str(result.get("landed") or "")
            except (TypeError, ValueError):
                checked_at = None

        bind.execute(
            sa.text(
                "INSERT INTO connections "
                "(account_id, kind, name, enabled, is_default, config_json, "
                " last_checked_at, last_check_ok, last_check_message, created_at, updated_at) "
                "VALUES (:a, :k, :n, 1, 1, :c, :at, :ok, :msg, :now, :now)"
            ),
            {
                "a": account_id,
                "k": _KIND,
                "n": name,
                "c": json.dumps({"template": value}),
                "at": checked_at,
                "ok": check_ok,
                "msg": check_message,
                "now": now,
            },
        )
        moved += 1

    bind.execute(
        sa.text("DELETE FROM settings_account WHERE module = :m AND key IN (:k1, :k2)"),
        {"m": _MODULE, "k1": _TEMPLATE_KEY, "k2": _RESULT_KEY},
    )
    print(f"机构代理搬家：{moved} 条")


def downgrade() -> None:
    """把每个账号生效的那条写回 settings，再删掉所有 download_proxy 连接。

    **有损**：一个账号有多条时只有生效的那条活下来。
    """
    bind = op.get_bind()
    now = datetime.now(UTC).replace(tzinfo=None).strftime(_STAMP)
    rows = bind.execute(
        sa.text(
            "SELECT account_id, config_json, is_default, enabled FROM connections "
            "WHERE kind = :k ORDER BY is_default DESC, id ASC"
        ),
        {"k": _KIND},
    ).fetchall()

    picked: dict[int, str] = {}
    for account_id, config, _is_default, enabled in rows:
        if not enabled or account_id in picked:
            continue
        data = _json_value(config) or {}
        template = data.get("template") if isinstance(data, dict) else None
        if isinstance(template, str) and template.strip():
            picked[account_id] = template.strip()

    for account_id, template in picked.items():
        bind.execute(
            sa.text(
                "INSERT INTO settings_account "
                "(account_id, module, key, value_json, created_at, updated_at) "
                "VALUES (:a, :m, :k, :v, :now, :now)"
            ),
            {
                "a": account_id,
                "m": _MODULE,
                "k": _TEMPLATE_KEY,
                "v": json.dumps(template),
                "now": now,
            },
        )
    bind.execute(sa.text("DELETE FROM connections WHERE kind = :k"), {"k": _KIND})
