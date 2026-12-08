import json
import logging

from infra.logging import JsonFormatter

URL = "https://api.telegram.org/bot8690591006:AAHn-abc_DEF123/sendMessage"


def test_formatter_hides_it_in_message_and_in_tracebacks():
    try:
        raise RuntimeError(f"连接失败 {URL}")
    except RuntimeError:
        import sys
        record = logging.LogRecord("httpx", logging.INFO, __file__, 1, f"HTTP Request: POST {URL}", None,
                                   sys.exc_info())
    out = json.loads(JsonFormatter().format(record))
    assert "AAHn" not in out["msg"] and "AAHn" not in out["exc"]
    assert "/bot<已隐藏>/sendMessage" in out["msg"]
