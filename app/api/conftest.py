"""`app/api/**/tests` 共用的 `client`。

pytest 的 conftest 按目录祖先链找，所以放在 `app/api/` 这一层就同时覆盖
`extension/tests` 和 `v1/tests`——每个客户端的测试包各写一份的话，"测试里的
app 怎么建"就有了两个住处，而两份慢慢长歪的那次没人会发现。

（`app/pages/conftest.py` 那一份只覆盖 `app/pages/*/tests`，和这一份互不相干。）

内容：`app` 只建一次（`discover()` 很贵），每个测试一个全新的内存数据库。
"""

import pytest

from app.main import create_app
from app.shell.testing import test_client as _test_client

_app = create_app(create_tables=False)


@pytest.fixture()
def client():
    with _test_client(_app) as c:
        yield c
