"""caps/slug 单测。不建库、不联网、不碰 infra。"""

import pytest

from caps.slug import normalize, slugify


class TestNormalize:

    def test_nfkc_fullwidth_to_ascii(self):
        assert normalize("ＡＢＣ１２３") == "ABC123"


class TestSlugifyBasic:
    def test_ascii(self):
        assert slugify("Hello, World!") == "hello_world"

    def test_idempotent(self):
        for raw in ["Hello, World!", "Müller, K. (2019)", "深度学习", "!!!"]:
            once = slugify(raw)
            assert slugify(once) == once, raw


class TestSlugifyUnicode:
    def test_cjk_preserved(self):
        assert slugify("深度学习与蛋白质折叠") == "深度学习与蛋白质折叠"

    def test_latin_accents_preserved_not_transliterated(self):
        assert slugify("Müller, K. (2019)") == "müller_k_2019"


class TestSlugifyFallbackHash:

    def test_never_returns_empty(self):
        for raw in ["", "   ", "---", "...", "@#$%^&*", "🎉", "​"]:
            assert slugify(raw), f"{raw!r} 产生了空串"

    def test_hash_differs_for_different_input(self):
        assert slugify("!!!") != slugify("???")


class TestSlugifySeparator:

    def test_separator_with_alnum_rejected(self):
        with pytest.raises(ValueError):
            slugify("a b", separator="x")


class TestSlugifyMaxLength:

    def test_truncation_drops_trailing_separator(self):
        # "hello_world"[:6] == "hello_" → 去掉尾随下划线
        assert slugify("hello world", max_length=6) == "hello"

    def test_counts_characters_not_bytes(self):
        # 6 个汉字，max_length=3 → 留 3 个字符（不是 3 字节切坏 UTF-8）
        assert slugify("深度学习模型", max_length=3) == "深度学"
