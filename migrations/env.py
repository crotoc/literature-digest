"""Alembic 环境。URL 和 metadata 都从 infra 取，不在 alembic.ini 里重复配置。"""

from alembic import context

from app.shell import registry  # noqa: F401 — 先把所有 models import 进来
from infra.db import Base, configured_engine

registry.discover()  # 确保每个 domain 的 models 都注册到 Base.metadata
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=str(configured_engine().url),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # 分库升级工具自己带着某个租户库的连接进来（见 app/shell/migration/upgrade.py）
    tenant = context.config.attributes.get("connection")
    if tenant is not None:
        context.configure(connection=tenant, target_metadata=target_metadata, compare_type=True,
                          tenant_kind=context.config.attributes["tenant_kind"])
        with context.begin_transaction():
            context.run_migrations()
        return
    with configured_engine().connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
