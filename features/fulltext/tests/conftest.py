import pytest

from caps.blobstore import BlobStore
from caps.blobstore.testing import MemoryBackend
from domain.attachments import models as _attachments_models  # noqa: F401 — 注册进 Base.metadata
from domain.jobs import models as _jobs_models  # noqa: F401
from domain.libraries import create_library  # noqa: F401
from domain.libraries import models as _libraries_models  # noqa: F401
from domain.traces import models as _traces_models  # noqa: F401
from domain.works import add_identifier, create_work  # noqa: F401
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
def blob_store():
    """内存 blobstore——下载成功那条路径要真的落盘+挂附件，不能 mock 掉。"""
    return BlobStore(MemoryBackend())


@pytest.fixture()
def library_id(db):
    return create_library(db, owner_account_id=ACCOUNT, name="测试库").id


@pytest.fixture()
def work_with_doi(db, library_id):
    work = create_work(db, library_id=library_id, title="有 DOI 的文献")
    add_identifier(db, library_id=library_id, work_id=work.id, scheme="doi", value="10.1/abc")
    return work.id


@pytest.fixture()
def work_with_pmid(db, library_id):
    work = create_work(db, library_id=library_id, title="只有 PMID 的文献")
    add_identifier(db, library_id=library_id, work_id=work.id, scheme="pmid", value="12345")
    return work.id


@pytest.fixture()
def work_without_identifiers(db, library_id):
    return create_work(db, library_id=library_id, title="没有标识符的文献").id
