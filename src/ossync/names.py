"""Name handling: exact identity, and "close enough to ask" similarity.

macOS hands back file names in decomposed Unicode (NFD: ``e`` + accent),
while Notion stores composed text (NFC: ``é``). Two names are *exactly*
equal when their NFC forms are equal. Anything looser is only a
suggestion that the app asks about; it never links on its own.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Optional, Tuple

_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
_SEP = re.compile(r"[\s_\-–—./:]+")
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def nfc(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def same_name(a: str, b: str) -> bool:
    """Exact identity, ignoring only the Unicode normal form."""
    return nfc(a) == nfc(b)


def loose_key(name: str) -> str:
    """Case-, accent-, punctuation- and separator-insensitive key."""
    s = unicodedata.normalize("NFKD", nfc(name).translate(_QUOTES))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.casefold().replace("&", " and ")
    s = _SEP.sub(" ", s)
    s = _PUNCT.sub("", s)
    return " ".join(s.split())


def _tokens(name: str) -> Tuple[str, ...]:
    return tuple(sorted(loose_key(name).split()))


def compare(folder: str, page: str, threshold: float = 0.82) -> Optional[Tuple[float, str]]:
    """How close two names are, or None when they are unrelated.

    Returns ``(score, reason)``; a higher score is a better candidate.
    Exact equality is handled by the caller and never reaches here.
    """
    if nfc(folder).strip() == nfc(page).strip():
        return 0.99, "extra spaces at the start or end"
    a, b = nfc(folder).strip(), nfc(page).strip()
    short_raw, long_raw = (a, b) if len(a) <= len(b) else (b, a)
    if long_raw.casefold().startswith(short_raw.casefold() + " - "):
        return None   # the naming convention "General - Specific": a new, distinct item, not a copy
    ka, kb = loose_key(folder), loose_key(page)
    if not ka or not kb:
        return None
    if ka == kb:
        if nfc(folder).casefold() == nfc(page).casefold():
            return 0.98, "capitalisation differs"
        return 0.97, "punctuation, accents or separators differ"
    if _tokens(folder) == _tokens(page):
        return 0.95, "same words, different order"
    ratio = SequenceMatcher(None, ka, kb).ratio()
    if ratio >= threshold:
        return round(0.6 + 0.3 * ratio, 3), f"similar spelling ({ratio:.0%})"
    # One name extends the other on a word boundary ("Tours" / "Tours & Adventure",
    # "Project" / "Project 2" from a cloud-sync conflict copy).
    short, long_ = (ka, kb) if len(ka) <= len(kb) else (kb, ka)
    if len(short) >= 4 and (long_.startswith(short + " ") or long_.endswith(" " + short)):
        return 0.6, "one name contains the other"
    return None
