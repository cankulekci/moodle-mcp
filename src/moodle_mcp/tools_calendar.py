"""Deadlines and the full future calendar."""

from __future__ import annotations

import time

from mcp.server.mcpserver.exceptions import ToolError

from . import config
from .app import _call, _course_names, mcp, RO
from .calendar import action_events, calendar_events, is_timetable, TIMETABLE_RE
from .util import fmt_ts, html_to_text, rel_ts


@mcp.tool(annotations=RO)
def upcoming_deadlines(
    days: int = 21, course_id: int | None = None, include_overdue_days: int = 0, include_timetable: bool = False
) -> list[dict]:
    """Upcoming deadlines and calendar events (assignment/VPL due dates, quizzes, course events, personal events), sorted by time.

    include_overdue_days: also show items whose date passed within that many days.
    include_timetable: also show regular lecture/tutorial slots imported from RWTHonline
    (course events named like '<Kurs> [VO]'); hidden by default."""
    now = int(time.time())
    start = now - include_overdue_days * 86400
    end = now + days * 86400
    names = _course_names()
    events: dict[int, dict] = {}

    # 1) action events, paged — the API defaults to 20 and we used to stop at 50
    for ev in action_events(_call, start, end, course_id):
        events[ev["id"]] = ev
    # 2) course, site, user and group events in the same window
    cids = [course_id] if course_id else list(names)
    try:
        for ev in calendar_events(_call, start, end, cids):
            events.setdefault(ev["id"], ev)
    except ToolError:
        pass

    out = []
    covered: set[tuple[str, int]] = set()
    for ev in events.values():
        t = ev.get("timesort") or ev.get("timestart")
        if not t or t < start or t > end:
            continue
        cid = ev.get("courseid") or (ev.get("course") or {}).get("id")
        if course_id and cid and cid != course_id:
            continue
        if (not include_timetable and not ev.get("modulename") and ev.get("eventtype") == "course"
                and TIMETABLE_RE.search(html_to_text(ev.get("name")))):
            continue
        if ev.get("modulename") and ev.get("instance"):
            covered.add((ev["modulename"], ev["instance"]))
        action = ev.get("action") or {}
        out.append({
            "when": fmt_ts(t), "in": rel_ts(t, now), "_t": t,
            "course": names.get(cid) or (ev.get("course") or {}).get("shortname"),
            "course_id": cid,
            "name": html_to_text(ev.get("activityname") or ev.get("name")),
            "type": ev.get("modulename") or ev.get("eventtype"),
            "event": ev.get("eventtype"),
            "overdue": t < now,
            "action": action.get("name"),
            "actionable": action.get("actionable"),
            "url": ev.get("url") or (action.get("url") if action else None),
            "description": html_to_text(ev.get("description"), 300) or None,
        })
    # 3) assignments with due dates that the calendar did not return
    try:
        ares = _call("mod_assign_get_assignments", courseids=cids)
        for course in ares.get("courses", []):
            for a in course.get("assignments", []):
                t = a.get("duedate") or 0
                if not t or t < start or t > end or ("assign", a["id"]) in covered:
                    continue
                out.append({
                    "when": fmt_ts(t), "in": rel_ts(t, now), "_t": t,
                    "course": names.get(course["id"]), "course_id": course["id"],
                    "name": a.get("name"), "type": "assign", "event": "due", "overdue": t < now,
                    "url": f"{config.moodle_url()}/mod/assign/view.php?id={a.get('cmid')}",
                    "assignment_id": a["id"],
                })
    except ToolError:
        pass
    out.sort(key=lambda x: x["_t"])
    seen, uniq = set(), []
    for e in out:
        sig = (e["_t"], e.get("name"), e.get("course_id"))
        if sig not in seen:
            seen.add(sig)
            uniq.append(e)
    return [{k: v for k, v in e.items() if v is not None and k != "_t"} for e in uniq]


@mcp.tool(annotations=RO)
def calendar(course_id: int | None = None, include_past_days: int = 0) -> list[dict]:
    """Every future calendar event: deadlines, quizzes, lectures, personal and group events.

    Not limited to 21 days or 50 items. Lecture slots imported from RWTHonline ("… [VO]") are
    included and marked timetable=true. include_past_days also returns events that already started."""
    now = int(time.time())
    start = now - include_past_days * 86400
    names = _course_names()
    cids = [course_id] if course_id else list(names)
    events: dict[int, dict] = {}
    for ev in action_events(_call, start, None, course_id):
        events[ev["id"]] = ev
    try:
        for ev in calendar_events(_call, start, None, cids):
            events.setdefault(ev["id"], ev)
    except ToolError:
        pass
    out = []
    for ev in events.values():
        t = ev.get("timesort") or ev.get("timestart")
        if not t or t < start:
            continue
        cid = ev.get("courseid") or (ev.get("course") or {}).get("id")
        if course_id and cid and cid != course_id:
            continue
        name = html_to_text(ev.get("activityname") or ev.get("name"))
        action = ev.get("action") or {}
        out.append({
            "when": fmt_ts(t), "in": rel_ts(t, now), "_t": t,
            "course": names.get(cid) or (ev.get("course") or {}).get("shortname"),
            "course_id": cid,
            "name": name,
            "type": ev.get("modulename") or ev.get("eventtype"),
            "event": ev.get("eventtype"),
            "timetable": is_timetable(name, ev.get("modulename"), ev.get("eventtype")),
            "overdue": t < now,
            "duration_min": (ev.get("timeduration") or 0) // 60 or None,
            "action": action.get("name"),
            "url": ev.get("url") or action.get("url"),
            "description": html_to_text(ev.get("description"), 300) or None,
        })
    out.sort(key=lambda x: x["_t"])
    seen, uniq = set(), []
    for e in out:
        sig = (e["_t"], e.get("name"), e.get("course_id"))
        if sig not in seen:
            seen.add(sig)
            uniq.append(e)
    return [{k: v for k, v in e.items() if v is not None and k != "_t"} for e in uniq]
