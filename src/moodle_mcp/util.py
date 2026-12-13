from __future__ import annotations

import os
import re
import time
import unicodedata
from datetime import datetime, tzinfo
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser

_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DEFAULT_TIMEZONE = "Europe/Berlin"


def timezone_name() -> str:
    """Time zone for shown times: MOODLE_TIMEZONE, else Europe/Berlin (where RWTH deadlines are set)."""
    from . import config  # late import: config must not depend on util

    return config.setting("MOODLE_TIMEZONE", DEFAULT_TIMEZONE) or DEFAULT_TIMEZONE


@lru_cache(maxsize=8)
def _zone(name: str) -> tzinfo | None:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # unknown name or no tz database: fall back to the system zone
        return None


def local_dt(ts: int | float) -> datetime:
    zone = _zone(timezone_name())
    return datetime.fromtimestamp(int(ts), zone) if zone else datetime.fromtimestamp(int(ts)).astimezone()


def fmt_ts(ts: int | float | None) -> str | None:
    """Unix timestamp -> '2026-12-15 23:59 Tue +01:00' in the configured zone; None/0 -> None."""
    if not ts:
        return None
    dt = local_dt(ts)
    off = dt.strftime("%z")
    off = f"{off[:3]}:{off[3:]}" if len(off) == 5 else off
    return f"{dt:%Y-%m-%d %H:%M} {_WEEKDAYS[dt.weekday()]} {off}".rstrip()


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


# --- Secrets in text ------------------------------------------------------------

_REDACT = [
    (re.compile(r"(?i)\b((?:ws)?token=)[^&\s\"'<>#]+"), r"\1***"),
    (re.compile(r"(?i)(tokenpluginfile\.php/)[A-Za-z0-9]+/"), r"\1***/"),
    (re.compile(r"(?i)\b(sesskey=)[A-Za-z0-9]+"), r"\1***"),
]


def redact(text: str | None) -> str:
    """Mask web service tokens and session keys that Moodle sometimes embeds in URLs."""
    if not text:
        return ""
    for pat, repl in _REDACT:
        text = pat.sub(repl, text)
    return text


# --- HTML -> text ---------------------------------------------------------------

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
# Elements whose content is never shown as text.
_SKIP = {"script", "style", "template", "noscript", "head", "title", "svg", "object", "iframe"}
# Tags that close an open sibling of the same name (browsers do this for unclosed <p>, <li>, <td>...).
_AUTOCLOSE = {"p", "li", "td", "th", "tr", "dt", "dd", "option"}
_HIDDEN_CLASSES = {"d-none", "hidden", "sr-only", "visually-hidden", "accesshide", "invisible"}
_HIDDEN_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
    r"|font-size\s*:\s*0(?:\.0*)?(?:px|pt|em|rem|%)?\s*(?:!important\s*)?(?=;|$)"
    r"|opacity\s*:\s*0(?:\.0*)?\s*(?:!important\s*)?(?=;|$))",
    re.I,
)
_CSS_HIDDEN_RULE = re.compile(r"\.([\w-]+)\s*\{[^}]*(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.I)
_SEARCH_DEPTH = 64


class _TextExtractor(HTMLParser):
    """Visible text only: hidden elements (hidden attribute, display:none, sr-only...) are dropped.

    Moodle content is written by other people. Text a browser would not show is a classic place
    for instructions aimed at an AI, so it never reaches the tool output.
    """

    BLOCK = {
        "p", "div", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "pre", "blockquote",
        "hr", "ul", "ol", "dl", "dt", "dd", "figure", "figcaption", "header", "footer", "article", "aside",
        "nav", "main", "caption", "details", "summary", "address", "fieldset", "legend",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._stack: list[tuple[str, bool]] = []  # (tag, hidden)
        self._href: str | None = None
        self._cells = 0
        self._hidden_classes = set(_HIDDEN_CLASSES)

    def _is_hidden(self, tag: str, attrs: dict[str, str | None]) -> bool:
        if tag in _SKIP or "hidden" in attrs:
            return True
        if (attrs.get("aria-hidden") or "").strip().lower() == "true":
            return True
        if tag == "input" and (attrs.get("type") or "").lower() == "hidden":
            return True
        if _HIDDEN_STYLE.search(attrs.get("style") or ""):
            return True
        classes = set((attrs.get("class") or "").split())
        return bool(classes & self._hidden_classes)

    @property
    def _in_hidden(self) -> bool:
        return bool(self._stack) and self._stack[-1][1]

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): v for k, v in attrs}
        if tag in _AUTOCLOSE and self._stack and self._stack[-1][0] == tag:
            self._close(tag)
        hidden = self._in_hidden or self._is_hidden(tag, a)
        if tag not in _VOID:
            self._stack.append((tag, hidden))
        if hidden:
            return
        if tag == "li":
            self.parts.append("\n- ")
        elif tag == "tr":
            self._cells = 0
            self.parts.append("\n")
        elif tag in ("td", "th"):
            if self._cells:
                self.parts.append(" | ")
            self._cells += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a":
            self._href = a.get("href")
        elif tag == "img":
            alt = (a.get("alt") or "").strip()
            if alt:
                self.parts.append(f"[image: {alt}]")

    def handle_startendtag(self, tag, attrs):
        # Browsers ignore the slash: <div hidden/> opens a hidden div that hides what follows.
        self.handle_starttag(tag, attrs)

    def _close(self, tag: str) -> bool | None:
        """Pop up to the nearest open `tag`. Returns whether it was hidden, None if not open."""
        low = max(-1, len(self._stack) - 1 - _SEARCH_DEPTH)
        for i in range(len(self._stack) - 1, low, -1):
            if self._stack[i][0] == tag:
                hidden = self._stack[i][1]
                del self._stack[i:]
                return hidden
        return None

    def handle_endtag(self, tag):
        hidden = self._close(tag)
        if hidden is None or hidden:
            return
        if tag in self.BLOCK and tag != "tr":  # rows already start on a new line
            self.parts.append("\n")
        elif tag == "a" and self._href:
            href = self._href
            self._href = None
            if href.startswith(("http://", "https://")) and href not in "".join(self.parts[-3:]):
                self.parts.append(f" <{href}>")

    def handle_data(self, data):
        if self._stack and self._stack[-1][0] == "style":
            self._hidden_classes.update(_CSS_HIDDEN_RULE.findall(data))
        if not self._in_hidden:
            self.parts.append(data)


def html_to_text(html: str | None, limit: int | None = None) -> str:
    """Visible text of Moodle HTML, tokens masked. Tables become 'a | b' rows."""
    if not html:
        return ""
    p = _TextExtractor()
    try:
        p.feed(html)
        p.close()
        text = "".join(p.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", unescape(html))
    text = redact(text)
    text = text.replace("\xa0", " ").replace("\r", "").replace("​", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"\n\s*\n(?=- )", "\n", text)        # no blank line between list items
    text = re.sub(r"(?m)^- ", "• ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


# --- File names -----------------------------------------------------------------

_BAD = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')
_RESERVED = re.compile(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$")
_MAX_BYTES = 240  # APFS/ext4 allow 255 bytes per name; leave room for " (2)" suffixes


def _cut(text: str, max_chars: int, max_bytes: int) -> str:
    text = text[:max_chars]
    while len(text.encode("utf-8")) > max_bytes:
        text = text[:-1]
    return text


def safe_name(name: str, fallback: str = "unbenannt", max_len: int = 150) -> str:
    """Make a single path component safe for macOS/Linux/Windows file systems.

    Long names are shortened before the extension, so 'very long ... title.pdf' stays a .pdf.
    """
    name = unicodedata.normalize("NFC", unescape(name or ""))
    name = _BAD.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    if len(name) > max_len or len(name.encode("utf-8")) > _MAX_BYTES:
        stem, dot, ext = name.rpartition(".")
        if dot and stem and 0 < len(ext) <= 10 and " " not in ext:
            room = max_len - len(ext) - 1
            name = _cut(stem, room, _MAX_BYTES - len(ext.encode("utf-8")) - 1).rstrip(" .") + "." + ext
        else:
            name = _cut(name, max_len, _MAX_BYTES).rstrip(" .")
    if _RESERVED.match(name):
        name = "_" + name
    return name or fallback


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def fold(s: str) -> str:
    """Lowercase + NFC + umlaut folding for keyword matching."""
    s = nfc(s).lower()
    return s.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")


def loose(text: str) -> str:
    """Comparison key that ignores layout: letters and digits only, image labels dropped."""
    text = re.sub(r"\[(?:image|bild): [^\]]*\]", "", text or "", flags=re.I)
    return re.sub(r"[\W_]+", "", text.casefold())


def env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")
