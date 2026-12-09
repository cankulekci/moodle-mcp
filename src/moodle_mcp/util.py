from __future__ import annotations

import re
import time
import unicodedata
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

_WEEKDAYS = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]


def fmt_ts(ts: int | float | None) -> str | None:
    """Unix timestamp -> 'YYYY-MM-DD HH:MM (Wd)' in local time; None/0 -> None."""
    if not ts:
        return None
    dt = datetime.fromtimestamp(int(ts)).astimezone()
    return f"{dt:%Y-%m-%d %H:%M} ({_WEEKDAYS[dt.weekday()]})"


def rel_ts(ts: int | float | None, now: float | None = None) -> str | None:
    if not ts:
        return None
    now = now or time.time()
    delta = int(ts) - int(now)
    past = delta < 0
    s = abs(delta)
    if s < 3600:
        txt = f"{s // 60} min"
    elif s < 86400 * 2:
        txt = f"{s // 3600} h"
    else:
        txt = f"{s // 86400} days"
    return f"{txt} ago" if past else f"in {txt}"


class _TextExtractor(HTMLParser):
    BLOCK = {"p", "div", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "pre", "blockquote", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._href: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a":
            self._href = dict(attrs).get("href")
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.parts.append(f"[Bild: {alt}]")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a" and self._href:
            href = self._href
            self._href = None
            if href.startswith("http") and href not in "".join(self.parts[-3:]):
                self.parts.append(f" <{href}>")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str | None, limit: int | None = None) -> str:
    if not html:
        return ""
    p = _TextExtractor()
    try:
        p.feed(html)
        p.close()
        text = "".join(p.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", unescape(html))
    text = text.replace("\xa0", " ").replace("\r", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"\n\s*\n(?=- )", "\n", text)        # no blank line between list items
    text = re.sub(r"(?m)^- ", "• ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


_BAD = re.compile(r'[\x00-\x1f/\\:*?"<>|]+')


def safe_name(name: str, fallback: str = "unbenannt", max_len: int = 150) -> str:
    """Make a single path component safe for macOS/Windows filesystems."""
    name = unicodedata.normalize("NFC", unescape(name or ""))
    name = _BAD.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    return name[:max_len].rstrip(" .")


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def fold(s: str) -> str:
    """Lowercase + NFC + umlaut folding for keyword matching."""
    s = nfc(s).lower()
    return s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
