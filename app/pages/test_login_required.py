"""全站"没登录就进不去"的唯一一条测试：从 OpenAPI 里列出所有路由逐个匿名打一遍。

列路由而不是手写清单，是为了让新加的路由自动进这张网——漏了登录检查当场红。
白名单之外的每一条都必须：303 去 /login，或者 401。
"""

import re

#: 本来就不需要登录的（最后一条是扩展源码包，里面没有任何账号数据）
PUBLIC = re.compile(
    r"^/(login|logout|register|forgot-password|reset-password|health|healthz|privacy|s/"
    r"|api/frontend/features|api/extension/dist/download)"
)


def _fill(schema, spec):
    if "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    return schema.get("properties", {})


def _request(op, spec):
    """按路由声明的参数拼一个"形状合法"的请求——否则 422 会挡在登录检查前面。"""
    params = {p["name"]: "1" for p in op.get("parameters", []) if p["in"] == "query" and p.get("required")}
    kwargs = {"params": params}
    content = op.get("requestBody", {}).get("content", {})
    for media, body in content.items():
        if "json" in media:
            kwargs["json"] = {}
            continue
        data, files = {}, []
        for name, prop in _fill(body["schema"], spec).items():
            if "contentMediaType" in str(prop) or "'binary'" in str(prop):
                files.append((name, ("a.txt", b"x", "text/plain")))
            else:
                data[name] = "1"
        kwargs["data"] = data
        if files:
            kwargs["files"] = files
    return kwargs


def test_every_non_public_route_refuses_anonymous_callers(client):
    spec = client.app.openapi()
    leaked, checked = [], 0
    for path, operations in spec["paths"].items():
        if PUBLIC.match(path):
            continue
        url = re.sub(r"\{[^}]*slug[^}]*\}", "x-1", path)
        url = re.sub(r"\{[^}]+\}", "1", url)
        for method, op in operations.items():
            checked += 1
            response = client.request(method.upper(), url, follow_redirects=False, **_request(op, spec))
            to_login = response.is_redirect and response.headers["location"].startswith("/login")
            if not (to_login or response.status_code == 401):
                leaked.append((method.upper(), path, response.status_code))
    assert checked > 150, checked  # 路由没列全的话这条测试等于没跑
    assert leaked == []
