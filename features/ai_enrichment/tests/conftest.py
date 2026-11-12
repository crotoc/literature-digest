import pytest

from domain.ai_reviews import models as _ai_reviews_models  # noqa: F401 — 注册进 Base.metadata
from domain.ai_tag_templates import models as _ai_tag_templates_models  # noqa: F401
from domain.connections import models as _connections_models  # noqa: F401
from domain.jobs import models as _jobs_models  # noqa: F401
from domain.libraries import create_library  # noqa: F401
from domain.libraries import models as _libraries_models  # noqa: F401
from domain.tags import models as _tags_models  # noqa: F401
from domain.usage import models as _usage_models  # noqa: F401
from domain.works import create_work  # noqa: F401
from domain.works import models as _works_models  # noqa: F401
from infra.db import new_memory_session

ACCOUNT = 1


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def library_id(db):
    return create_library(db, owner_account_id=ACCOUNT, name="测试库").id
