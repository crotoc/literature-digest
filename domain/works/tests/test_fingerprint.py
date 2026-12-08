import pytest

from domain.works.fingerprint import compute_title_year_key


def test_different_year_produces_different_key():
    a = compute_title_year_key("Deep Learning for Genomics", 2020)
    b = compute_title_year_key("Deep Learning for Genomics", 2021)
    assert a != b


def test_punctuation_and_whitespace_are_normalized_away():
    a = compute_title_year_key("Deep Learning for Genomics!", 2020)
    b = compute_title_year_key("Deep   Learning for Genomics", 2020)
    assert a == b


def test_both_missing_raises():
    with pytest.raises(ValueError):
        compute_title_year_key(None, None)
    with pytest.raises(ValueError):
        compute_title_year_key("   ", None)
