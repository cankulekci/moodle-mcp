"""Full Moodle calendar: no 50-event cap, no 21-day window unless asked.

Action events are paged with aftereventid. Course, user, site and group events
come from core_calendar_get_calendar_events, whose timeend 0 means "no end".
"""

from __future__ import annotations

import re
from typing import Any, Callable

from mcp.server.mcpserver.exceptions import ToolError

from .client import MoodleError

Call = Callable[..., Any]

# RWTHonline timetable imports: "Höhere Mathematik 1 [VO]", "… [UE]" …
TIMETABLE_RE = re.compile(r"\[(?:VO|VU|UE|TU|PR|SE|GU|KU|PS|IV|VL|Ü|GÜ|KGÜ)\]\s*$")
_PAGE = 50
_MAX_PAGES = 80


def is_timetable(name: str, modulename: str | None, eventtype: str | None) -> bool:
    return not modulename and eventtype == "course" and bool(TIMETABLE_RE.search(name or ""))


def action_events(call: Call, start: int, end: int | None = None, course_id: int | None = None) -> list[dict]:
    """Every action event in the window. end=None means no upper bound."""
    out: list[dict] = []
    seen: set[int] = set()
    after = 0
    fn = "core_calendar_get_action_events_by_course" if course_id else "core_calendar_get_action_events_by_timesort"
    for _ in range(_MAX_PAGES):
        params: dict[str, Any] = {"timesortfrom": start, "limitnum": _PAGE, "aftereventid": after}
        if end:
            params["timesortto"] = end
        if course_id:
            params["courseid"] = course_id
        res = call(fn, **params) or {}
        batch = res.get("events") or []
        fresh = [ev for ev in batch if ev.get("id") not in seen]
        if not fresh:
            break
        for ev in fresh:
            seen.add(ev["id"])
            out.append(ev)
        after = fresh[-1]["id"]
        if len(batch) < _PAGE:
            break
    return out


def group_ids(call: Call, course_ids: list[int]) -> list[int]:
    """Groups the user is in. A course that refuses the call just contributes no group events."""
    ids: list[int] = []
    for cid in course_ids:
        try:
            res = call("core_group_get_course_user_groups", courseid=cid) or {}
        except (MoodleError, ToolError):
            continue
        ids += [g["id"] for g in res.get("groups") or [] if g.get("id")]
    return ids


def calendar_events(call: Call, start: int, end: int | None, course_ids: list[int]) -> list[dict]:
    """Course, user, site and group events. end=None is Moodle's 'no end' (timeend 0)."""
    options: dict[str, Any] = {"userevents": True, "siteevents": True, "timestart": start, "timeend": end or 0}
    events: dict[str, Any] = {"courseids": course_ids}
    groups = group_ids(call, course_ids)
    if groups:
        events["groupids"] = groups
    res = call("core_calendar_get_calendar_events", events=events, options=options) or {}
    return list(res.get("events") or [])
