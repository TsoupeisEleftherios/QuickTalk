"""Languages Whisper can recognise, with display names.

Whisper understands ~99 languages. These are the ones offered in the
settings window. Any other Whisper code also works in config.toml.
"""

LANGUAGES = {
    "auto": "Auto-detect",
    "en": "English", "de": "German", "el": "Greek", "fr": "French", "es": "Spanish",
    "it": "Italian", "pt": "Portuguese", "nl": "Dutch", "pl": "Polish", "ru": "Russian",
    "uk": "Ukrainian", "tr": "Turkish", "ar": "Arabic", "he": "Hebrew", "fa": "Persian",
    "hi": "Hindi", "ur": "Urdu", "bn": "Bengali", "zh": "Chinese", "ja": "Japanese",
    "ko": "Korean", "vi": "Vietnamese", "th": "Thai", "id": "Indonesian", "ms": "Malay",
    "tl": "Tagalog", "sv": "Swedish", "no": "Norwegian", "da": "Danish", "fi": "Finnish",
    "cs": "Czech", "sk": "Slovak", "hu": "Hungarian", "ro": "Romanian", "bg": "Bulgarian",
    "sr": "Serbian", "hr": "Croatian", "sl": "Slovenian", "lt": "Lithuanian", "lv": "Latvian",
    "et": "Estonian", "sq": "Albanian", "ca": "Catalan", "gl": "Galician", "eu": "Basque",
    "az": "Azerbaijani", "ka": "Georgian", "hy": "Armenian", "kk": "Kazakh",
}

# Display order for pickers: auto, the most common gaming languages, then A-Z
POPULAR = ["en", "de", "el", "fr", "es", "it", "pt", "ru", "pl", "tr", "nl", "uk"]
CHOICES = ["auto"] + POPULAR + sorted((c for c in LANGUAGES if c not in POPULAR and c != "auto"), key=lambda c: LANGUAGES[c])


def name(code: str) -> str:
    return LANGUAGES.get(code, code)


def label(code: str) -> str:
    return f"{name(code)} ({code})" if code != "auto" else name(code)


def code_from_label(text: str) -> str:
    if text.endswith(")") and "(" in text:
        return text.rsplit("(", 1)[1][:-1]
    for code, nm in LANGUAGES.items():
        if nm == text:
            return code
    return text
