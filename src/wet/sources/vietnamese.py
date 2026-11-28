"""Vietnamese query helpers: diacritics, compound spacing, locale, sites.

Pure functions from the standard library, no network. Everything works on
NFC text: each Vietnamese letter, tone mark included, has a precomposed code
point, so a composed syllable is one run of word characters that no
punctuation filter or tokenizer can split. Decomposed (NFD) input is
composed first.

Unaccented Vietnamese is ambiguous word by word ("ban" can be bạn, bán or
bàn), so diacritics are restored only for whole multi-word phrases from a
fixed lexicon, where the reading is unambiguous.
"""

from __future__ import annotations

import re
import unicodedata

from wet.sources._search_polish import host_in

VI_LANGUAGE = "vi"
VI_LOCALE = "vi-VN"


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def fold_diacritics(text: str) -> str:
    """Strip tone and vowel marks and map đ/Đ to d/D, keeping case.

    Each composed letter folds to exactly one letter, so the output has the
    same length as the composed input.
    """
    decomposed = unicodedata.normalize("NFD", text)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return _nfc(stripped.replace("đ", "d").replace("Đ", "D"))


def has_diacritics(text: str) -> bool:
    """Whether ``text`` carries any mark ``fold_diacritics`` would strip."""
    composed = _nfc(text)
    return fold_diacritics(composed) != composed


# Phrases typed every day in Vietnamese queries, in their accented form. The
# lookup key is the folded form, derived below, so the two never drift.
_PHRASES = (
    "bài báo",
    "cài đặt",
    "cập nhật",
    "cấu hình",
    "công nghệ",
    "du lịch",
    "định nghĩa",
    "hôm nay",
    "hôm qua",
    "hướng dẫn",
    "khác biệt",
    "khác nhau",
    "khắc phục",
    "là ai",
    "là gì",
    "làm sao",
    "làm thế nào",
    "lập trình",
    "luận án",
    "luận văn",
    "mới nhất",
    "năm nay",
    "nên chọn",
    "nghiên cứu",
    "như thế nào",
    "so sánh",
    "sửa lỗi",
    "tạp chí",
    "tháng này",
    "thời sự",
    "thời tiết",
    "tiếng việt",
    "tin tức",
    "tốt hơn",
    "tuần này",
)

# Place names: restored like the phrases above, but never taken as evidence
# that a query is Vietnamese ("da nang beaches" is an English query).
_PLACE_NAMES = (
    "cần thơ",
    "đà lạt",
    "đà nẵng",
    "hà nội",
    "hải phòng",
    "nha trang",
    "sài gòn",
    "việt nam",
)

_RESTORE = {fold_diacritics(p): p for p in (*_PHRASES, *_PLACE_NAMES)}
_RESTORE_MAX_WORDS = max(len(key.split()) for key in _RESTORE)
_PHRASE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(fold_diacritics(p)) for p in _PHRASES) + r")\b"
)

# Letters that, among major Latin-script languages, only Vietnamese writes:
# ơ, ư and the Vietnamese block of Latin Extended Additional (U+1EA1..U+1EF9,
# e.g. ạ ả ấ ẫ ệ ố ợ ứ ỹ).
_VI_ONLY_RE = re.compile("[ơưạ-ỹ]")
# Vietnamese letters other languages write too: đ (Croatian, Serbian,
# Bosnian), ĩ and ũ (Guarani, Kikuyu). ă is not one of them: Romanian writes
# it next to â, another Vietnamese letter, so it counts like a generic accent.
_VI_SHARED = frozenset("đĩũ")
# Every accented letter of the Vietnamese alphabet outside the block above.
_VI_ACCENTED = frozenset("àáâãèéêìíòóôõùúýă") | _VI_SHARED


def is_vietnamese(text: str) -> bool:
    """Whether ``text`` reads as Vietnamese, accented or typed without marks.

    A letter only Vietnamese writes is enough. A letter Vietnamese shares
    with other languages (đ, ĩ, ũ) counts only next to a second, different
    accented letter, and only when every non-ASCII letter in the text belongs
    to the Vietnamese alphabet: Croatian "đ" comes alone or with č, ć, š or
    ž. Anything else, ă and generic accents (á, à, â) included, needs a
    whole-word phrase from the lexicon: Romanian "să mănânc" writes only ă
    and â.
    """
    lowered = _nfc(text).lower()
    if _VI_ONLY_RE.search(lowered):
        return True
    accented = {ch for ch in lowered if ch.isalpha() and not ch.isascii()}
    if accented & _VI_SHARED and len(accented) > 1 and accented <= _VI_ACCENTED:
        return True
    return bool(_PHRASE_RE.search(fold_diacritics(lowered)))


def _match_case(typed: str, accented: str) -> str:
    # fold_diacritics keeps length, so the letters line up one to one.
    return "".join(
        a.upper() if t.isupper() else a for t, a in zip(typed, accented, strict=True)
    )


def restore_diacritics(text: str) -> str:
    """Put the marks back on known phrases typed without them.

    Longest phrase first, over runs of unaccented words only: a word the
    user already accented is never changed or merged into a phrase. Words
    outside the lexicon are kept as typed, and so is their case.
    """
    words = _nfc(text).split()
    out: list[str] = []
    i = 0
    while i < len(words):
        for size in range(min(_RESTORE_MAX_WORDS, len(words) - i), 1, -1):
            window = words[i : i + size]
            if any(has_diacritics(w) for w in window):
                continue
            accented = _RESTORE.get(" ".join(window).lower())
            if accented is not None:
                out.extend(
                    _match_case(t, a)
                    for t, a in zip(window, accented.split(), strict=True)
                )
                i += size
                break
        else:
            out.append(words[i])
            i += 1
    return " ".join(out)


# Compound names written both spaced and joined: the joined form is what
# English pages use, the spaced accented form is what Vietnamese pages use.
_COMPOUNDS = {
    fold_diacritics(p): fold_diacritics(p).replace(" ", "") for p in _PLACE_NAMES
}
_JOINED_TO_SPACED = {joined: _RESTORE[spaced] for spaced, joined in _COMPOUNDS.items()}


def compound_variants(text: str) -> list[str]:
    """The query with compound names swapped between spaced and joined.

    "du lịch việt nam" -> "du lịch vietnam", "saigon street food" ->
    "sài gòn street food". At most one variant: every compound in the
    query is swapped at once. Partial words never match ("vietnamese"), and
    a spaced pair is swapped only when typed without marks or with the place
    name's own marks: "máy xay đa năng" (a multi-purpose blender) also folds
    to "da nang" and is kept.
    """
    words = _nfc(text).split()
    lowered = [w.lower() for w in words]
    folded = [fold_diacritics(w) for w in lowered]
    out: list[str] = []
    swapped = False
    i = 0
    while i < len(words):
        pair = " ".join(folded[i : i + 2])
        typed = " ".join(lowered[i : i + 2])
        if (
            i + 1 < len(words)
            and pair in _COMPOUNDS
            and typed in (pair, _RESTORE[pair])
        ):
            out.append(_COMPOUNDS[pair])
            swapped = True
            i += 2
            continue
        if folded[i] in _JOINED_TO_SPACED:
            out.append(_JOINED_TO_SPACED[folded[i]])
            swapped = True
        else:
            out.append(words[i])
        i += 1
    return [" ".join(out)] if swapped else []


def labelled_variants(text: str) -> list[tuple[str, str]]:
    """Search variants of a Vietnamese query, each with what produced it.

    Labels: ``no_diacritics`` (marks stripped, matches pages typed without
    them), ``diacritics`` (marks restored on known phrases) and ``compound``
    (spaced/joined compound names). Non-Vietnamese text has none; the query
    itself is never repeated.
    """
    composed = " ".join(_nfc(text).split())
    if not is_vietnamese(composed):
        return []
    candidates: list[tuple[str, str]] = []
    if has_diacritics(composed):
        candidates.append((fold_diacritics(composed), "no_diacritics"))
    candidates.append((restore_diacritics(composed), "diacritics"))
    candidates.extend((v, "compound") for v in compound_variants(composed))

    seen = {composed}
    out: list[tuple[str, str]] = []
    for variant, label in candidates:
        if variant not in seen:
            seen.add(variant)
            out.append((variant, label))
    return out


def vietnamese_variants(text: str) -> list[str]:
    """Search variants of a Vietnamese query (see ``labelled_variants``)."""
    return [variant for variant, _ in labelled_variants(text)]


# Vietnamese-language sites outside the .vn country domain.
_VI_SITES = (
    "baomoi.com",
    "vi.wikipedia.org",
    "vi.wiktionary.org",
    "viblo.asia",
    "vietcetera.com",
    "vnexpress.net",
)


def is_vietnamese_site(domain: str) -> bool:
    """Whether a host serves Vietnamese content: any .vn host, or a known site."""
    return host_in(domain, ("vn", *_VI_SITES))
