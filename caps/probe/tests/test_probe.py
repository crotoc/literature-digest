"""caps/probe 单测。不建库、不联网——这个 cap 本身没有任何 IO。"""


from caps.probe import ok, run_check


class TestRunCheckHappyPath:
    def test_passes_through_ok_result(self):
        def check(config):
            return ok("一切正常", host=config["host"])

        result = run_check(check, {"host": "example.com"})
        assert result.ok is True
        assert result.detail == {"host": "example.com"}


class TestRunCheckProtocolEnforcement:
    def test_exception_wrapped_as_failure_not_raised(self):
        def check(config):
            raise ConnectionError("无法连接到主机")

        result = run_check(check, {})
        assert result.ok is False
        assert "无法连接到主机" in result.message
        assert result.detail["exception_type"] == "ConnectionError"

    def test_non_proberesult_return_value_wrapped_as_failure(self):
        def check(config):
            return True  # 手滑返回了 bool，不是 ProbeResult

        result = run_check(check, {})
        assert result.ok is False
        assert "bool" in result.message
        assert result.detail["actual_type"] == "bool"
