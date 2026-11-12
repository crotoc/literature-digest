import pytest

from domain.connections import models as _connections_models  # noqa: F401 — 注册进 Base.metadata
from infra.db import new_memory_session


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()
