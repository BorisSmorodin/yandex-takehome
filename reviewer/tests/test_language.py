from __future__ import annotations

import pytest
from app.config import Settings, load_settings
from app.language import detect_review_language

# 20% exact boundary: one Cyrillic letter out of five letters. "абвгд" is
# 5 Cyrillic letters; adding 20 Latin letters keeps the share at 20%.
_CYRILLIC_EXACT_20 = "абвгд" + "a" * 20
_JUST_BELOW_20 = "абвгд" + "a" * 21


def _settings(**overrides: str) -> Settings:
    return load_settings(overrides)


def _pr(title: str = "", body: str = "") -> dict[str, object]:
    return {"title": title, "body": body}


def test_explicit_ru_ignores_the_text() -> None:
    assert detect_review_language(_settings(REVIEW_LANGUAGE="ru"), _pr("English only")) == "ru"


def test_explicit_en_ignores_russian_text() -> None:
    payload = _pr("Правка обработки ошибок", "Подробное описание на русском языке.")
    assert detect_review_language(_settings(REVIEW_LANGUAGE="en"), payload) == "en"


def test_auto_russian_title_and_body_selects_ru() -> None:
    payload = _pr("Исправление обработки ошибок", "Провайдер возвращает ошибку без проверки.")
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "ru"


def test_auto_english_text_selects_the_default() -> None:
    payload = _pr("Fix provider error handling", "The provider call is not wrapped.")
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "en"


def test_auto_english_text_respects_a_russian_default() -> None:
    payload = _pr("Fix provider error handling", "The provider call is not wrapped.")
    settings = _settings(REVIEW_LANGUAGE="auto", DEFAULT_REVIEW_LANGUAGE="ru")
    assert detect_review_language(settings, payload) == "ru"


def test_auto_exactly_twenty_percent_cyrillic_is_ru() -> None:
    assert (
        detect_review_language(_settings(REVIEW_LANGUAGE="auto"), _pr(_CYRILLIC_EXACT_20)) == "ru"
    )


def test_auto_below_twenty_percent_cyrillic_is_the_default() -> None:
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), _pr(_JUST_BELOW_20)) == "en"


def test_auto_empty_text_falls_back_to_the_default() -> None:
    settings = _settings(REVIEW_LANGUAGE="auto", DEFAULT_REVIEW_LANGUAGE="ru")
    assert detect_review_language(settings, _pr()) == "ru"
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), _pr()) == "en"


def test_auto_text_without_letters_falls_back_to_the_default() -> None:
    payload = _pr("1234", "!!! --- 42.5 %%%")
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "en"


def test_auto_mixed_text_counts_both_title_and_body() -> None:
    # 6 Cyrillic letters against 26 Latin ones is below 20%; moving the
    # Cyrillic word into the body must not change the result.
    payload = _pr("Fix error", "Проверка " + "a" * 30)
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "en"


def test_auto_mixed_text_above_threshold_is_ru() -> None:
    payload = _pr("Обработка", "The provider error is not handled.")
    # 9 Cyrillic vs 28 Latin letters -> 24.3%, above the threshold.
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "ru"


def test_auto_ignores_non_string_payload_values() -> None:
    payload: dict[str, object] = {"title": None, "body": 42}
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "en"


@pytest.mark.parametrize("character", ["ё", "Ё", "Ђ", "ѐ"])
def test_auto_counts_extended_cyrillic_letters(character: str) -> None:
    payload = _pr(character * 50)
    assert detect_review_language(_settings(REVIEW_LANGUAGE="auto"), payload) == "ru"
