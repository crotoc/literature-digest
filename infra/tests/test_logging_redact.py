"""日志里的密钥要抹掉。"""

from infra.logging import redact


def test_api_key_in_a_query_string_is_hidden():
    line = 'HTTP Request: GET https://eutils.ncbi.nlm.nih.gov/x?db=pubmed&id=1&api_key=abc123secret "HTTP/1.1 200 OK"'
    out = redact(line)
    assert "abc123secret" not in out and "api_key=<已隐藏>" in out and "id=1" in out


def test_ordinary_queries_are_left_alone():
    assert redact("GET /ai/poll?room=0&after=231") == "GET /ai/poll?room=0&after=231"
