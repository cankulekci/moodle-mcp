"""Studierendenwerk Aachen menus. Public HTML, not Moodle, not Dynexite."""

from __future__ import annotations

import re
from datetime import datetime
from html import unescape
from zoneinfo import ZoneInfo

import httpx

from .client import USER_AGENT

MENUS = "https://www.studierendenwerk-aachen.de/essen/"
# ids are the public <select name="msp_mensa"> values
CANTEENS: dict[str, tuple[str, str]] = {
    "academica": ("3366", "Mensa Academica"),
    "ahorn": ("3363", "Mensa Ahornstraße"),
    "bayernallee": ("3365", "Mensa Bayernallee"),
    "eupener": ("3362", "Mensa Eupener Straße"),
    "juelich": ("3364", "Mensa Jülich"),
    "kmac": ("3359", "Mensa KMAC"),
    "suedpark": ("3360", "Mensa Südpark"),
    "vita": ("3361", "Mensa Vita"),
    "templergraben": ("6138", "Bistro Templergraben"),
    "kackert": ("6140", "To-go Bistro Kackertstraße"),
    "carl": ("6139", "To-go Cafeteria ESStW im C.A.R.L."),
    "kmac-cafe": ("6161", "To-go KMAC-Cafeteria"),
}
_DIET = {
    "rind": "beef", "schwein": "pork", "gefluegel": "poultry", "fisch": "fish",
    "vegetarisch": "vegetarian", "vegan": "vegan", "wild": "game", "lamm": "lamb",
}


class MenuFormatChanged(RuntimeError):
    """The page loaded but its structure is not the one parse_menu understands."""


def page_looks_like_menu(html: str) -> bool:
    """The canteen picker or the day tabs are on every menu page, open or closed."""
    return 'name="msp_mensa"' in html or "msp-tab-list" in html or "msp-gericht" in html


def resolve(which: str) -> tuple[str, str, str]:
    key = (which or "academica").strip().lower().replace("ü", "ue").replace("ä", "ae").replace("ö", "oe")
    key = key.replace("straße", "").replace("strasse", "").replace(" ", "").replace("-", "")
    aliases = {
        "academica": "academica", "ahorn": "ahorn", "ahornstrasse": "ahorn",
        "bayernallee": "bayernallee", "bayern": "bayernallee",
        "eupener": "eupener", "eupenerstrasse": "eupener",
        "juelich": "juelich", "julich": "juelich", "jülich": "juelich",
        "kmac": "kmac", "suedpark": "suedpark", "südpark": "suedpark", "vita": "vita",
        "templergraben": "templergraben", "bistro": "templergraben",
        "kackert": "kackert", "kackertstrasse": "kackert",
        "carl": "carl", "esstw": "carl",
        "kmaccafe": "kmac-cafe", "kmacafeteria": "kmac-cafe",
    }
    slug = aliases.get(key, key)
    if slug not in CANTEENS:
        known = ", ".join(CANTEENS)
        raise ValueError(f"unknown canteen {which!r}. Use one of: {known}, or all")
    cid, name = CANTEENS[slug]
    return slug, cid, name


def today_berlin() -> str:
    return datetime.now(ZoneInfo("Europe/Berlin")).date().isoformat()


def parse_menu(html: str) -> list[dict]:
    dishes = []
    for block in re.split(r'<li class="msp-gericht', html)[1:]:
        classes = block.split('"', 1)[0]
        diets = [_DIET[d] for d in re.findall(r"msp-diet-([a-z]+)", classes) if d in _DIET]
        name_html = _field(block, "msp-gericht-name")
        if not name_html:
            continue
        name_html = re.sub(r'<sup class="msp-code">(.*?)</sup>', r" (\1)", name_html)
        text = _text(name_html)
        category = ""
        cat = re.search(r'class="msp-gericht-kategorie">(.*?)</strong>', name_html)
        if cat:
            category = _text(cat.group(1)).rstrip(":")
            text = text[len(category):].lstrip(": ").strip()
        dishes.append({
            "category": category or None,
            "name": text,
            "diet": diets or None,
            "student": _price(block, "student"),
            "staff": _price(block, "mitarbeiter"),
            "guest": _price(block, "gast"),
        })
    return dishes


def _field(block: str, cls: str) -> str:
    m = re.search(rf'class="{cls}"[^>]*>(.*?)</span>', block, re.S)
    return m.group(1) if m else ""


def _price(block: str, kind: str) -> str | None:
    m = re.search(rf'class="msp-preis msp-preis-{kind}"[^>]*>(.*?)</span>', block, re.S)
    text = _text(m.group(1)) if m else ""
    return text or None


def _text(html: str) -> str:
    text = re.sub(r"<[^>]+>", " ", html)
    return unescape(re.sub(r"\s+", " ", text)).strip()


def fetch_menu(which: str = "academica", day: str | None = None, timeout: float = 30) -> dict:
    slug, cid, name = resolve(which)
    day = day or today_berlin()
    url = f"{MENUS}?msp_mensa={cid}&msp_day={day}"
    r = httpx.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=True)
    r.raise_for_status()
    if not page_looks_like_menu(r.text):
        raise MenuFormatChanged(
            "the Studierendenwerk page no longer has the menu markup this tool reads; check the page directly: " + url
        )
    dishes = parse_menu(r.text)
    return {
        "canteen": name,
        "id": slug,
        "day": day,
        "url": url,
        "dishes": dishes,
        "note": None if dishes else "No menu for this day (closed, or not published yet).",
    }
