import pytest

from domain.jobs import models as _jobs_models  # noqa: F401 — 注册进 Base.metadata
from infra.db import new_memory_session


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()
