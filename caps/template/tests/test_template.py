"""caps/template 单测。纯函数，不建库、不联网。"""

import pytest

from caps.template import (
    MissingValue,
    OutputTooLarge,
    TemplateError,
    TemplateSyntaxInvalid,
    UnknownPlaceholder,
    jinja_variables,
    render_bracket,
    render_jinja,
    tidy_separators,
    validate_bracket_template,
)

# ── 方括号：基本渲染 ────────────────────────────────────────────────────────

class TestBracketBasic:

    def test_multiple_placeholders(self):
        # 两个占位都全小写，按大小写规则输出也全小写（这条规则本身在
        # TestBracketCase 里单独测）；这里只验证"多个占位都被替换了"。
        out = render_bracket("[firstauthor]_[year]", {"firstauthor": "Smith", "year": "2019"})
        assert out == "smith_2019"

    def test_escaped_brackets_mixed_with_real(self):
        out = render_bracket("[[not_a_var]] [year]", {"year": "2019"})
        assert out == "[not_a_var] 2019"


class TestBracketCase:

    def test_title_case_key_only_capitalizes_the_first_letter(self):
        """逐词大写会把 `APOE`、`McDonald`、`Alzheimer's` 改坏。"""
        assert render_bracket("[Title]", {"title": "mRNA of APOE in Alzheimer's"}) == "MRNA of APOE in Alzheimer's"
        assert render_bracket("[Authors:1]", {"authors": ("McDonald", "Li")}) == "McDonald"

    def test_mixed_case_key_untouched(self):
        """混写当作显式的"别碰大小写"。"""
        assert render_bracket("[firstAuthor]", {"firstauthor": "SmITh"}) == "SmITh"


class TestBracketLimit:

    def test_list_limit_takes_first_n_items(self):
        out = render_bracket("[AUTHORS:2]", {"authors": ["Smith", "Lee", "Chen"]})
        assert out == "SMITH_LEE"


class TestBracketMissing:
    def test_raise_by_default(self):
        with pytest.raises(MissingValue) as caught:
            render_bracket("[year]", {})
        assert caught.value.key == "year"

    def test_keep_mode_for_preview(self):
        out = render_bracket("[FIRSTAUTHOR]_[year]", {"year": "2019"}, on_missing="keep")
        assert out == "[FIRSTAUTHOR]_2019"


class TestBracketNoExecutionSemantics:
    """方括号渲染器只做字典查表，没有任何执行语义——这是它能安全接受用户填的
    模板的理由。"""

    def test_dunder_key_does_not_even_match_the_placeholder_pattern(self):
        """占位名必须以字母开头（`[A-Za-z][A-Za-z0-9_]*`），所以 `__class__`
        这种以下划线开头的名字**根本不会被当成占位**，原样留在输出里——
        不是"查到了但没有特殊处理"，而是"连查表的资格都没有"。"""
        out = render_bracket("[__class__]", {"__class__": "whatever"}, on_missing="empty")
        assert out == "[__class__]"
        assert "whatever" not in out

    def test_arbitrary_python_syntax_is_inert(self):
        out = render_bracket("[title]", {"title": "{{7*7}}"})
        assert out == "{{7*7}}"


class TestValidateBracketTemplate:

    def test_reports_all_unknowns_not_just_first(self):
        with pytest.raises(UnknownPlaceholder) as caught:
            validate_bracket_template("[aaa]_[bbb]", allowed_keys=["year"])
        assert set(caught.value.keys) == {"aaa", "bbb"}


# ── Jinja ───────────────────────────────────────────────────────────────

class TestJinjaBasic:

    def test_conditional(self):
        template = "{% if abstract %}Abstract: {{ abstract }}{% else %}No abstract{% endif %}"
        assert render_jinja(template, {"abstract": "x"}) == "Abstract: x"
        assert render_jinja(template, {"abstract": ""}) == "No abstract"


class TestJinjaMissingIsStrict:
    def test_undefined_variable_raises(self):
        """StrictUndefined：拼错变量名报错，不是静默渲染成空串。"""
        with pytest.raises(MissingValue) as caught:
            render_jinja("{{ titel }}", {"title": "x"})
        assert caught.value.key == "titel"


class TestJinjaSyntaxErrors:
    def test_unclosed_tag_raises_syntax_invalid(self):
        with pytest.raises(TemplateSyntaxInvalid):
            render_jinja("{% if x %}no endif", {"x": True})


class TestJinjaSandbox:
    """模板可能来自数据库（站点级/账号级设置），所以沙箱约束是安全边界，不是性能优化。"""

    def test_dunder_attribute_access_blocked(self):
        with pytest.raises(Exception):  # noqa: B017, PT011 — 具体类型由 Jinja 内部决定
            render_jinja("{{ ''.__class__.__mro__ }}", {})

    def test_include_fails_no_loader(self):
        with pytest.raises(Exception):  # noqa: B017, PT011
            render_jinja("{% include 'other.html' %}", {})


class TestJinjaOutputLimit:

    def test_over_limit_raises(self):
        with pytest.raises(OutputTooLarge) as caught:
            render_jinja("{{ x * 10 }}", {"x": "a" * 20}, max_output_chars=50)
        assert caught.value.limit == 50

    def test_oversized_range_rejected_by_sandbox(self):
        """沙箱的 safe_range() 保护抛的是裸 OverflowError，不是 jinja2 的
        异常类型——会直接穿透普通的 except 边界。必须在本模块里收口，
        否则调用方捕 TemplateError 捕不住它（这是单测跑出来的真 bug）。"""
        template = "{% for i in range(10**9) %}x{% endfor %}"
        with pytest.raises(TemplateError):
            render_jinja(template, {}, max_output_chars=10**7)


class TestJinjaVariables:

    def test_loop_variable_not_listed_as_undeclared(self):
        """for 循环引入的变量 a 不该被当成"需要调用方提供"的变量。"""
        assert jinja_variables("{% for a in authors %}{{ a }}{% endfor %}") == ["authors"]


class TestTidySeparators:
    """`on_missing="empty"` 留下的空段怎么收。"""

    def test_collapses_a_run_keeping_the_first_one(self):
        # 中间那个 `_` 本来属于空掉的占位；折叠后保留**第一个**，所以
        # `Chen_-_Title` 里的 `_` 赢、`-` 掉——这样模板作者写的第一个
        # 分隔符说话。
        assert tidy_separators("Chen__2026") == "Chen_2026"
        assert tidy_separators("Chen_-_Title") == "Chen_Title"
        assert tidy_separators("a   b") == "a b"

    def test_all_placeholders_empty_renders_to_an_empty_string(self):
        # 调用方据此决定退回用原始文件名——不然附件会叫 `.pdf`。
        assert tidy_separators("__-__") == ""
