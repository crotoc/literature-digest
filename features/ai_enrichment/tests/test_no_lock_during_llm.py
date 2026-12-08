"""§12.2 回归：等模型的时候库必须能被别人写（否则 web 请求报 database is locked）。

用**文件型** SQLite：内存库全部会话共用一个连接，锁不锁根本看不出来。
"""

import json
import sqlite3

import httpx

from domain.ai_tag_templates import create_template as create_tag_template
from domain.jobs import claim_next_job, list_child_jobs
from domain.libraries import create_library
from domain.works import create_work
from features.ai_enrichment import (
    JOB_KIND_BULK_TAG,
    create_ai_profile,
    enqueue_bulk_tag,
    run_bulk_tag_job,
)
from infra.db import new_file_session_factory


def test_bulk_tag_holds_no_write_lock_while_calling_the_llm(tmp_path):
    path = str(tmp_path / "lock.sqlite3")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        other = sqlite3.connect(path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")  # 拿不到写锁就当场抛 database is locked
            other.rollback()
            calls.append("free")
        finally:
            other.close()
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"tags": ["x"]})}}]})

    with new_file_session_factory(path)() as db:
        library_id = create_library(db, owner_account_id=1, name="库").id
        work_ids = [create_work(db, library_id=library_id, title=t).id for t in ("A", "B")]
        create_tag_template(db, account_id=1, name="甲", instruction="按主题打标签")
        profile = create_ai_profile(
            db, account_id=1, provider="openai_compat", name="p", model="m", api_key="sk-test"
        )
        enqueue_bulk_tag(db, account_id=1, library_id=library_id, work_ids=work_ids, connection_id=profile.id)
        job = claim_next_job(db, kinds=[JOB_KIND_BULK_TAG], worker_id="w", lease_seconds=600)
        db.commit()

        result = run_bulk_tag_job(
            db, job, transport=httpx.MockTransport(handler), resolve=lambda host: ["93.184.216.34"]
        )
        db.commit()

        assert calls == ["free", "free"]  # 第二篇也要查：上一篇的收尾写入必须已经提交
        assert result.job.status == "succeeded"
        assert [c.status for c in list_child_jobs(db, job.id)] == ["succeeded", "succeeded"]
