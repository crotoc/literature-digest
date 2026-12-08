import json
import logging

from features.logs_viewer import clear_log, list_entries
from infra.logging import configure as configure_logging


def _write_lines(path, *lines: dict) -> None:
    path.write_text("\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n")


# ── list_entries：基本行为 ───────────────────────────────────────────────


def test_list_entries_skips_malformed_lines(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_text(
        '{"ts": "t", "level": "INFO", "logger": "x", "msg": "good"}\n'
        "not even json\n"
        '"just a json string, not an object"\n'
        '{"ts": "t2", "level": "INFO", "logger": "x", "msg": "also good"}\n'
        "\n"  # 空行
    )

    entries = list_entries(log_file=log_file)

    assert [e.msg for e in entries] == ["also good", "good"]


# ── 脱敏 ────────────────────────────────────────────────────────────────


def test_list_entries_redacts_msg_text(tmp_path):
    log_file = tmp_path / "app.log"
    _write_lines(
        log_file,
        {
            "ts": "t1",
            "level": "ERROR",
            "logger": "x",
            "msg": "调用失败，Authorization: Bearer sk-abcdef1234567890",
        },
    )

    [entry] = list_entries(log_file=log_file)

    assert "sk-abcdef1234567890" not in entry.msg
    assert "<redacted>" in entry.msg


def test_list_entries_redacts_sensitive_extra_field(tmp_path):
    log_file = tmp_path / "app.log"
    _write_lines(
        log_file,
        {
            "ts": "t1",
            "level": "INFO",
            "logger": "x",
            "msg": "连接测试",
            "api_key": "my-real-secret-key",
        },
    )

    [entry] = list_entries(log_file=log_file)

    assert entry.extra["api_key"] == "<redacted>"


def test_list_entries_redacts_query_string_in_url_extra_field(tmp_path):
    log_file = tmp_path / "app.log"
    _write_lines(
        log_file,
        {
            "ts": "t1",
            "level": "INFO",
            "logger": "x",
            "msg": "回报观察",
            "url": "https://example.org/reset?token=abc123",
        },
    )

    [entry] = list_entries(log_file=log_file)

    assert "abc123" not in entry.extra["url"]
    assert entry.extra["url"].startswith("https://example.org/reset")


# ── clear_log ────────────────────────────────────────────────────────────


def test_clear_log_truncates_and_returns_previous_size(tmp_path):
    log_file = tmp_path / "app.log"
    log_file.write_text("some content here\n")
    previous_size = log_file.stat().st_size

    cleared = clear_log(log_file=log_file)

    assert cleared == previous_size
    assert log_file.read_text() == ""


# ── 和 infra.logging 的真实集成 ─────────────────────────────────────────


def test_list_entries_reads_back_what_infra_logging_actually_writes(tmp_path):
    """用真正的 JsonFormatter 写一行，再用 list_entries 读回来——确保两边
    对日志行的格式理解完全一致，不是靠手写 fixture 自说自话。
    """
    log_file = tmp_path / "app.log"
    configure_logging("INFO", log_file)
    try:
        logger = logging.getLogger("logs_viewer.integration_test")
        logger.warning(
            "连接测试失败", extra={"extra_fields": {"connection_id": 42, "password": "sh0uldnotleak"}}
        )
    finally:
        logging.getLogger().handlers[:] = []

    [entry] = list_entries(log_file=log_file)

    assert entry.level == "WARNING"
    assert entry.logger == "logs_viewer.integration_test"
    assert entry.msg == "连接测试失败"
    assert entry.extra["connection_id"] == 42
    assert entry.extra["password"] == "<redacted>"
