"""A "say it like this" spelling for talk-back, using only plain letters.

German "Ich heiße Lefteris" -> "Ich heisse Lefteris", Greek "Καλημέρα" -> "Kalimera",
Russian "Привет" -> "Privet", French "Ça va très bien" -> "Ca va tres bien".
For scripts without a simple letter-by-letter spelling (Chinese, Japanese, Korean,
Arabic, Hebrew, Hindi, Thai) there is none: None is returned and only the real text shows.
"""

from __future__ import annotations

import re
import unicodedata

GERMAN = {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss", "ẞ": "SS"}
NORDIC = {"æ": "ae", "Æ": "Ae", "ø": "oe", "Ø": "Oe", "å": "aa", "Å": "Aa"}
EXTRA_LATIN = {"ł": "l", "Ł": "L", "ı": "i", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th",
               "œ": "oe", "Œ": "Oe", "ŀ": "l"}

# Greek: modern pronunciation, the common pairs first
GREEK_PAIRS = {"ου": "ou", "αι": "e", "ει": "i", "οι": "i", "υι": "i", "αυ": "av", "ευ": "ev", "μπ": "b",
               "ντ": "d", "γκ": "g", "γγ": "ng", "τσ": "ts", "τζ": "tz"}
GREEK = dict(zip("αβγδεζηθικλμνξοπρσςτυφχψω", ["a", "v", "g", "d", "e", "z", "i", "th", "i", "k", "l", "m", "n",
                                                "x", "o", "p", "r", "s", "s", "t", "i", "f", "ch", "ps", "o"]))
CYRILLIC = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяієїґ",
                    ["a", "b", "v", "g", "d", "e", "yo", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s",
                     "t", "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya", "i", "ye", "yi", "g"]))
NO_SPELLING = re.compile(r"[֐-ࣿऀ-෿฀-໿ᄀ-ᇿ぀-ヿ㐀-鿿가-힯]")


def _keep_case(src: str, out: str) -> str:
    if not out:
        return out
    if src.isupper() and len(src) > 1:
        return out.upper()
    if src[:1].isupper():
        return out[:1].upper() + out[1:]
    return out


def _table(text: str, single: dict, pairs: dict | None = None) -> str:
    out, i = [], 0
    while i < len(text):
        two = text[i:i + 2]
        if pairs and two.lower() in pairs:
            out.append(_keep_case(two, pairs[two.lower()]))
            i += 2
            continue
        ch = text[i]
        base = unicodedata.normalize("NFD", ch.lower())[0]  # ά -> α
        if base in single:
            out.append(_keep_case(ch, single[base]))
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _latin(text: str) -> str:
    text = "".join(EXTRA_LATIN.get(c, c) for c in text)
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def romanize(text: str, lang: str) -> str | None:
    """The plain-letter spelling, or None when there is none (or it's the same text)."""
    if not text:
        return None
    lang = (lang or "").lower().split("-")[0]
    if NO_SPELLING.search(text):
        return None
    if lang == "de":
        out = "".join(GERMAN.get(c, c) for c in text)
    elif lang in ("da", "no", "nb", "nn", "sv"):
        out = "".join(NORDIC.get(c, c) for c in text)
    elif lang == "el":
        out = _table(text, GREEK, GREEK_PAIRS)
    elif lang in ("ru", "uk", "bg", "sr", "be", "mk", "kk"):
        out = _table(text, CYRILLIC)
    else:
        out = text
    out = _latin(out)  # anything left: accents off (é -> e)
    return out if out != text else None
