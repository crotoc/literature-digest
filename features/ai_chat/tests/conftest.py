import pytest

from domain.chat_threads import create_thread
from domain.chat_threads import models as _chat_threads_models  # noqa: F401
from domain.pdf_chunks import ChunkInput, index_work
from domain.pdf_chunks import models as _pdf_chunks_models  # noqa: F401
from infra.db import new_memory_session

ACCOUNT = 1
WORK_ID = 42


@pytest.fixture()
def db():
    session = new_memory_session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def indexed_work(db):
    """给 WORK_ID 塞两个能被真实检索到的块——不需要真 PDF，`features/ai_chat`
    不关心块是怎么来的（那是 ⑤ `caps/pdftext`/`features/pdf_index` 的职责）。
    """
    index_work(
        db,
        WORK_ID,
        [
            ChunkInput(page=1, char_start=0, char_end=40, hash="a", text="gene expression pathway analysis"),
            ChunkInput(
                page=3, char_start=0, char_end=30, hash="b", text="baicalin reduces apoptosis in cells"
            ),
        ],
    )
    return WORK_ID


@pytest.fixture()
def thread(db, indexed_work):
    return create_thread(db, work_id=indexed_work, account_id=ACCOUNT)


@pytest.fixture()
def sectioned_work(db):
    """带章节标签的另一篇——测"关键词零命中，退一步问模型该看哪个章节"
    那条路（`indexed_work` 故意不带 section，用来测"这篇没识别出任何章节
    时跳过这条路、不浪费一次 LLM 调用"）。三个章节的文字刻意不共享任何
    词根，保证 FTS5 对这三块以外的问题永远零命中。"""
    work_id = WORK_ID + 1
    index_work(
        db,
        work_id,
        [
            ChunkInput(
                page=1, char_start=0, char_end=40, hash="intro",
                text="background on neurodegenerative disease mechanisms",
                section="introduction",
            ),
            ChunkInput(
                page=2, char_start=0, char_end=40, hash="meth",
                text="cells were treated with baicalin for twenty four hours",
                section="methods",
            ),
            ChunkInput(
                page=3, char_start=0, char_end=40, hash="res",
                text="apoptosis rate decreased significantly after treatment",
                section="results",
            ),
        ],
    )
    return work_id


@pytest.fixture()
def sectioned_thread(db, sectioned_work):
    return create_thread(db, work_id=sectioned_work, account_id=ACCOUNT)
