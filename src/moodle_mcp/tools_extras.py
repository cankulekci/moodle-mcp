"""Tools that do not talk to Moodle."""

from __future__ import annotations

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from .app import mcp, RO
from .mensa import CANTEENS, fetch_menu, MenuFormatChanged, resolve

_MENU_ERRORS = (httpx.HTTPError, MenuFormatChanged)


@mcp.tool(annotations=RO)
def mensa(which: str = "academica", day: str | None = None) -> dict | list[dict]:
    """Today's Studierendenwerk Aachen menu. Not Moodle and not Dynexite.

    which: academica (default), ahorn, vita, bayernallee, eupener, juelich, kmac, suedpark,
    templergraben, kackert, carl, kmac-cafe, or all.
    day: YYYY-MM-DD in Europe/Berlin. Default is today. Prices are the student price first.
    An empty dish list means no menu that day; a changed page raises an error instead."""
    if which.strip().lower() == "all":
        out = []
        for slug in CANTEENS:
            try:
                out.append(fetch_menu(slug, day))
            except _MENU_ERRORS as e:
                out.append({"id": slug, "error": f"{type(e).__name__}: {e}"})
        return out
    try:
        resolve(which)
    except ValueError as e:
        raise ToolError(str(e)) from None
    try:
        return fetch_menu(which, day)
    except _MENU_ERRORS as e:
        raise ToolError(f"mensa menu unavailable: {type(e).__name__}: {e}") from None
