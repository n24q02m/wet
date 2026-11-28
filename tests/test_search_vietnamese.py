"""Vietnamese query handling: NFC normalisation, diacritic and compound variants.

Every case uses real accented Vietnamese text. The bug these tests pin: a
query typed or pasted in decomposed (NFD) form carries its tone marks as
separate combining characters, and the punctuation collapse used to turn each
mark into a space, splitting "hướng" into "hu o ng".
"""

from __future__ import annotations

import unicodedata

import pytest

from wet.sources._search_polish import normalize_query
from wet.sources.vietnamese import (
    VI_LANGUAGE,
    VI_LOCALE,
    compound_variants,
    fold_diacritics,
    has_diacritics,
    is_vietnamese,
    is_vietnamese_site,
    restore_diacritics,
    vietnamese_variants,
)


def _nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def _has_combining_marks(text: str) -> bool:
    return any(unicodedata.combining(ch) for ch in text)


# ---------------------------------------------------------------------------
# normalize_query: NFC first, so decomposed marks are never split off
# ---------------------------------------------------------------------------


class TestNormalizeQueryNfc:
    @pytest.mark.parametrize("text", ["hướng dẫn cài đặt", "so sánh", "tin tức"])
    def test_decomposed_input_comes_back_composed(self, text):
        decomposed = _nfd(text)
        assert decomposed != text  # the fixture really is NFD

        assert normalize_query(decomposed) == text

    def test_decomposed_marks_never_split_a_syllable(self):
        out = normalize_query(_nfd("Hướng dẫn cài đặt Docker"))

        assert out == "hướng dẫn cài đặt docker"
        assert out.split() == ["hướng", "dẫn", "cài", "đặt", "docker"]
        assert not _has_combining_marks(out)

    def test_composed_input_keeps_its_diacritics(self):
        assert (
            normalize_query("Tin tức công nghệ hôm nay!") == "tin tức công nghệ hôm nay"
        )

    def test_uppercase_vietnamese_letters_lowercase_cleanly(self):
        assert normalize_query("SO SÁNH ĐÀ NẴNG") == "so sánh đà nẵng"


# ---------------------------------------------------------------------------
# fold_diacritics / has_diacritics
# ---------------------------------------------------------------------------


class TestFoldDiacritics:
    def test_folds_tone_marks_and_d_stroke(self):
        assert fold_diacritics("hướng dẫn cài đặt") == "huong dan cai dat"

    def test_preserves_case(self):
        assert fold_diacritics("Đà Nẵng") == "Da Nang"

    def test_decomposed_and_composed_fold_the_same(self):
        assert fold_diacritics(_nfd("tin tức")) == fold_diacritics("tin tức")
        assert fold_diacritics(_nfd("tin tức")) == "tin tuc"

    def test_plain_ascii_is_unchanged(self):
        assert fold_diacritics("python async tutorial") == "python async tutorial"

    def test_has_diacritics(self):
        assert has_diacritics("so sánh")
        assert has_diacritics("đi")
        assert has_diacritics(_nfd("tin tức"))
        assert not has_diacritics("so sanh")
        assert not has_diacritics("")


# ---------------------------------------------------------------------------
# is_vietnamese
# ---------------------------------------------------------------------------


class TestIsVietnamese:
    @pytest.mark.parametrize(
        "text",
        [
            "hướng dẫn cài đặt docker",
            "tin tức công nghệ",
            # only generic accents (á, à), detected through the phrase lexicon
            "so sánh react và vue",
            # typed without diacritics, detected through the phrase lexicon
            "huong dan cai dat docker",
            "kubernetes la gi",
            _nfd("hướng dẫn"),
        ],
    )
    def test_detects_vietnamese(self, text):
        assert is_vietnamese(text)

    @pytest.mark.parametrize(
        "text",
        ["python async tutorial", "café near the louvre", "", "react vs vue"],
    )
    def test_rejects_other_text(self, text):
        assert not is_vietnamese(text)

    def test_lexicon_match_needs_whole_words(self):
        # "cai dat" must not fire inside "cai data"
        assert not is_vietnamese("cai data pipeline")

    def test_shared_letter_counts_next_to_a_second_vietnamese_letter(self):
        # đ occurs in other languages too; here it sits next to â, ă and ì,
        # and every accented letter belongs to the Vietnamese alphabet
        assert is_vietnamese("đi đâu ăn gì")

    @pytest.mark.parametrize(
        "text",
        [
            # Romanian: ă next to î, a letter Vietnamese never writes
            "ce înseamnă să fii fericit",
            # Romanian: ă and â, both also Vietnamese letters
            "cum să mănânc sănătos",
            "când să mănânc",
            "cât costă să mănânci",
            "mănâncă",
            # Romanian: ă is the only accented letter
            "mă duc acasă",
            # Croatian and Serbian: đ alone, or next to č, ć, š or ž
            "dođi sutra u zagreb",
            "đurđevdan",
            "Đorđe Balašević",
            "Đoković",
            "đak",
        ],
    )
    def test_rejects_other_languages_sharing_a_vietnamese_letter(self, text):
        """Letters Vietnamese shares with other languages are weak evidence.

        Romanian writes ă and â, so ă counts for nothing on its own: only
        đ, ĩ or ũ next to a second, different Vietnamese letter does. The
        accepted cost: Vietnamese text whose only marks are ă and generic
        accents is detected only through a lexicon phrase, so "ăn gì",
        "nhà hàng", "cà phê" and "bánh mì" alone are not taken for
        Vietnamese.
        """
        assert not is_vietnamese(text)
        assert vietnamese_variants(text) == []


# ---------------------------------------------------------------------------
# restore_diacritics
# ---------------------------------------------------------------------------


class TestRestoreDiacritics:
    def test_restores_known_phrases(self):
        assert (
            restore_diacritics("huong dan cai dat docker") == "hướng dẫn cài đặt docker"
        )

    def test_restores_three_word_phrases_first(self):
        assert restore_diacritics("lam the nao de hoc") == "làm thế nào de hoc"

    def test_leaves_accented_tokens_alone(self):
        assert restore_diacritics("hướng dẫn cài đặt") == "hướng dẫn cài đặt"

    def test_never_spans_an_accented_token(self):
        # "dan cai" is no phrase; "cai dat" is, and "hướng" stays as typed
        assert restore_diacritics("hướng dan cai dat") == "hướng dan cài đặt"

    def test_unknown_words_are_kept(self):
        assert restore_diacritics("so sanh react va vue") == "so sánh react va vue"

    def test_keeps_the_typed_case(self):
        assert restore_diacritics("Huong Dan") == "Hướng Dẫn"
        assert restore_diacritics("TIN TUC") == "TIN TỨC"

    def test_returns_composed_text(self):
        out = restore_diacritics("tin tuc moi nhat")
        assert out == "tin tức mới nhất"
        assert out == unicodedata.normalize("NFC", out)


# ---------------------------------------------------------------------------
# compound_variants
# ---------------------------------------------------------------------------


class TestCompoundVariants:
    def test_spaced_compound_gets_a_joined_variant(self):
        assert compound_variants("du lịch việt nam") == ["du lịch vietnam"]

    def test_joined_compound_gets_a_spaced_accented_variant(self):
        assert compound_variants("vietnam travel guide") == ["việt nam travel guide"]

    def test_city_names(self):
        assert compound_variants("thời tiết hà nội") == ["thời tiết hanoi"]
        assert compound_variants("saigon street food") == ["sài gòn street food"]

    def test_unaccented_spaced_compound_is_recognised(self):
        assert compound_variants("du lich viet nam") == ["du lich vietnam"]

    def test_no_compound_no_variant(self):
        assert compound_variants("hướng dẫn cài đặt") == []

    def test_partial_matches_are_ignored(self):
        assert compound_variants("vietnamese food") == []

    def test_accented_words_that_fold_to_a_place_name_are_kept(self):
        # "đa năng" (multi-purpose) folds to "da nang" but is not Đà Nẵng
        assert compound_variants("máy xay đa năng") == []
        assert vietnamese_variants("máy xay đa năng") == ["may xay da nang"]

    def test_place_name_with_its_own_marks_is_swapped_in_any_case(self):
        assert compound_variants("Thời tiết Đà Nẵng") == ["Thời tiết danang"]


# ---------------------------------------------------------------------------
# vietnamese_variants
# ---------------------------------------------------------------------------


class TestVietnameseVariants:
    def test_accented_query_gets_a_no_diacritics_variant(self):
        assert vietnamese_variants("hướng dẫn cài đặt docker") == [
            "huong dan cai dat docker"
        ]

    def test_unaccented_query_gets_a_restored_variant(self):
        assert vietnamese_variants("huong dan cai dat docker") == [
            "hướng dẫn cài đặt docker"
        ]

    def test_compound_variant_follows_the_diacritic_variant(self):
        assert vietnamese_variants("du lịch việt nam") == [
            "du lich viet nam",
            "du lịch vietnam",
        ]

    def test_decomposed_input_is_composed_first(self):
        assert vietnamese_variants(_nfd("tin tức")) == ["tin tuc"]

    def test_non_vietnamese_query_has_no_variants(self):
        assert vietnamese_variants("python async tutorial") == []

    @pytest.mark.parametrize(
        "text",
        [
            "hướng dẫn cài đặt docker",
            "so sánh react và vue",
            "tin tức công nghệ hôm nay",
            "du lịch việt nam",
            "huong dan cai dat",
        ],
    )
    def test_variants_keep_every_syllable_whole(self, text):
        token_count = len(text.split())
        for variant in vietnamese_variants(text):
            assert variant == unicodedata.normalize("NFC", variant)
            assert not _has_combining_marks(variant)
            # a compound join removes at most one space per compound
            assert token_count - 1 <= len(variant.split()) <= token_count + 1
            assert variant != text


# ---------------------------------------------------------------------------
# locale constants and site matching
# ---------------------------------------------------------------------------


def test_locale_constants():
    assert VI_LANGUAGE == "vi"
    assert VI_LOCALE == "vi-VN"


@pytest.mark.parametrize(
    "domain",
    [
        "vnexpress.net",
        "www.vnexpress.net",
        "tuoitre.vn",
        "baochinhphu.vn",
        "viblo.asia",
        "vi.wikipedia.org",
        "dantri.com.vn",
    ],
)
def test_vietnamese_sites(domain):
    assert is_vietnamese_site(domain)


@pytest.mark.parametrize(
    "domain", ["example.com", "en.wikipedia.org", "", "notvnexpress.net", "vn.com"]
)
def test_other_sites(domain):
    assert not is_vietnamese_site(domain)
