"""Text sanitization for untrusted ingredient data (leaf module)."""

from __future__ import annotations

import re
import unicodedata
from html.parser import HTMLParser
from typing import Any

_TAG_START = re.compile(r"<[A-Za-z/!?]")
_SKIP_TAGS = frozenset({"script", "style"})
_WS_TO_SPACE = str.maketrans({"\t": " ", "\r": " ", "\n": " "})


class _Stripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self._skip = 0

    def _emit(self, text: str) -> None:
        if not self._skip:
            self.parts.append(text)

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self.parts.append(" ")
        if tag in _SKIP_TAGS:
            self._skip += 1

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip:
            self._skip -= 1
        self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def handle_entityref(self, name: str) -> None:
        self._emit(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._emit(f"&#{name};")


def strip_html(s: str) -> str:
    if not _TAG_START.search(s):
        return s
    parser = _Stripper()
    parser.feed(s)
    parser.close()
    return "".join(parser.parts)


def clean_text(value: object, *, max_len: int | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    s = value.translate(_WS_TO_SPACE)
    s = "".join(ch for ch in s if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    s = unicodedata.normalize("NFC", strip_html(s))
    s = " ".join(s.split())
    if max_len is not None and len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s or None


def clean_tag(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    s = clean_text(value, max_len=64)
    if s is None:
        return None
    s = s.lower()
    if s.startswith("en:"):
        s = s[3:]
    return s or None


def clean_tags(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value:
        tag = clean_tag(item)
        if tag is not None and tag not in out:
            out.append(tag)
    return out


def clean_payload(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: clean_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [clean_payload(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(clean_payload(v) for v in obj)
    if isinstance(obj, str):
        return clean_text(obj, max_len=20000) or ""
    return obj
