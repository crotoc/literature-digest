import pytest

from domain.pdf_chunks import models  # noqa: F401 — import 时把表/虚表/触发器注册进 Base.metadata
from infra.db import new_memory_session


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()
