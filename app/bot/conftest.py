"""`app/bot/tests` 的 `client`：和 `app/api/conftest.py` 同一个做法（app 只建一次，每个测试
一个全新的内存库）。conftest 按目录祖先链找，`app/bot` 够不着 `app/api`，所以这里单写一份。
"""

import pytest

from app.main import create_app
from app.shell.testing import test_client as _test_client

_app = create_app(create_tables=False)


@pytest.fixture()
def client():
    with _test_client(_app) as c:
        yield c
