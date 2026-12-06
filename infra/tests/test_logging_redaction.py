import json
import logging

from infra.logging import JsonFormatter, redact

URL = "https://api.telegram.org/bot8690591006:AAHn-abc_DEF123/sendMessage"


def test_bot_token_in_a_url_is_hidden():
    assert redact(f"POST {URL} 200") == "POST https://api.telegram.org/bot<已隐藏>/sendMessage 200"


def test_other_urls_are_left_alone():
    assert redact("GET https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi") == \
        "GET https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"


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
