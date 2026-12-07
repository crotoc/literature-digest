import hashlib

import pytest
from sqlalchemy import text

from domain.accounts import create_account
from domain.connections import create_connection
from infra.db import Base, session_for_url

REVISION = "rev_test_head"


@pytest.fixture()
def make_instance(tmp_path):
    """造一个「实例」：SQLite 文件库（建好表；with_data 时写一个账号和一条带凭据的连接）+ blobs 目录。"""

    def build(name: str, secret_key: str, *, blobs: list[bytes] = (), with_data: bool = True):
        root = tmp_path / name
        root.mkdir()
        database = root / "app.sqlite3"
        with session_for_url(f"sqlite:///{database}") as session:
            Base.metadata.create_all(session.get_bind())
            session.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            session.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": REVISION})
            if with_data:
                account = create_account(session, username="alice", email="a@example.org",
                                         password="correct-horse-battery-staple")
                create_connection(session, account_id=account.id, kind="ai_profile", name="我的 AI",
                                  config={"model": "x"}, secret_plain="sk-SUPER-SECRET", secret_key=secret_key)
            session.commit()
        blob_root = root / "blobs"
        for content in blobs:
            digest = hashlib.sha256(content).hexdigest()
            path = blob_root / "sha256" / digest[:2] / digest[2:4] / digest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return database, blob_root

    return build
