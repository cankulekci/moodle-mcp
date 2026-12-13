"""Deadlines, the full calendar, and calendar export (.ics)."""

from __future__ import annotations

import hashlib
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from . import config
from .app import (
    RO,
    WRITE_LOCAL,
    Offset,
    OptCourse,
    _all_assignments,
    _call,
    _course_names,
    _submission_summary,
    client,
    compact,
    course_ids_for,
    effective_due,
    paged,
    pmap,
    resolve_course,
    resolve_local,
    submission_status,
    tool,
)
from .calendar import action_events, calendar_events, is_timetable
from .client import MoodleError, identical_copy, place_unless_identical
from .util import fmt_ts, fold, html_to_text, local_dt, rel_ts

Types = Annotated[list[str] | None, Field(
    description="Only these kinds, e.g. ['assign', 'quiz', 'course', 'user', 'group', 'site'].")]


def _collect(start: int, end: int | None, course_id: int | None, include_timetable: bool,
             add_assignments: bool) -> tuple[list[dict], list[str]]:
    """Raw rows with '_t' (timestamp), sorted and de-duplicated, plus warnings for parts that failed."""
    now = int(time.time())
    names = _course_names()
    cids = course_ids_for(course_id)
    warnings: list[str] = []
    events: dict[int, dict] = {}
    by_cmid: set[int] = set()  # action events name their activity by cmid, the other events by instance id
    try:
        for ev in action_events(_call, start, end, course_id):
            events[ev["id"]] = ev
            by_cmid.add(ev["id"])
    except MoodleError as e:
        warnings.append(f"action events: {e}")
    try:
        for ev in calendar_events(_call, start, end, cids):
            events.setdefault(ev["id"], ev)
    except MoodleError as e:
        warnings.append(f"course/user/group events: {e}")

    rows: list[dict] = []
    for ev in events.values():
        t = ev.get("timesort") or ev.get("timestart")
        if not t or t < start or (end and t > end):
            continue
        cid = ev.get("courseid") or (ev.get("course") or {}).get("id") or 0
        if course_id and cid != course_id:  # user and site events belong to no course
            continue
        name = html_to_text(ev.get("activityname") or ev.get("name"))
        timetable = is_timetable(name, ev.get("modulename"), ev.get("eventtype"))
        if timetable and not include_timetable:
            continue
        action = ev.get("action") or {}
        assign = ev.get("modulename") == "assign" and ev.get("instance")
        ref = ("cmid" if ev["id"] in by_cmid else "id", ev["instance"]) if assign else None
        rows.append({
            "_t": t, "_id": ev.get("id"), "_dur": ev.get("timeduration") or 0, "_mod": ev.get("timemodified"), "_ref": ref,
            "when": fmt_ts(t), "in": rel_ts(t, now),
            "course": names.get(cid) or (ev.get("course") or {}).get("shortname"),
            "course_id": cid or None,
            "name": name,
            "type": ev.get("modulename") or ev.get("eventtype"),
            "event": ev.get("eventtype"),
            "timetable": True if timetable else None,
            "overdue": True if t < now and ev.get("modulename") else None,
            "duration_min": (ev.get("timeduration") or 0) // 60 or None,
            "action": action.get("name"),
            "actionable": action.get("actionable"),
            "url": ev.get("url") or action.get("url"),
            "description": html_to_text(ev.get("description"), 300) or None,
        })
    if add_assignments:
        try:
            pairs = _all_assignments(cids)
            known = {(key, a.get(key)): a for _course, a in pairs for key in ("id", "cmid")}
            due: set[int] = set()  # assignments whose due date already is a row
            for r in rows:
                a = known.get(r["_ref"])
                if a:
                    r["assignment_id"] = a["id"]
                    if r.get("event") == "due":
                        due.add(a["id"])
                        _mark_assignment(r, a)
            for course, a in pairs:
                t = a.get("duedate") or 0
                if not t or t < start or (end and t > end) or a["id"] in due:
                    continue
                row = {
                    "_t": t, "_id": f"assign-{a['id']}", "_dur": 0, "_mod": a.get("timemodified"),
                    "when": fmt_ts(t), "in": rel_ts(t, now),
                    "course": names.get(course["id"]), "course_id": course["id"],
                    "name": html_to_text(a.get("name")), "type": "assign", "event": "due",
                    "overdue": True if t < now else None,
                    "url": f"{client().base_url}/mod/assign/view.php?id={a.get('cmid')}",
                    "assignment_id": a["id"],
                }
                _mark_assignment(row, a)
                rows.append(row)
        except MoodleError as e:
            warnings.append(f"assignments: {e}")
    rows.sort(key=lambda x: x["_t"])
    seen, uniq = set(), []
    for e in rows:
        sig = (e["_t"], e.get("name"), e.get("course_id"))
        if sig not in seen:
            seen.add(sig)
            uniq.append(e)
    return uniq, warnings


def _mark_assignment(row: dict, a: dict) -> None:
    """Whose submission state this due date can show: none when the work is handed in on paper or in class."""
    if a.get("nosubmissions"):
        row["no_online_submission"] = True
    else:
        row["_assign"] = a["id"]


def _add_submission_state(rows: list[dict], now: int) -> list[str]:
    """The user's own state for assignment due dates, so handed-in work does not look pending:
    submission_status (new / draft / submitted / reopened), grading_status, and extension_due when
    the user has a later date of their own. One Moodle call per assignment in `rows`.
    Returns warnings for the states that could not be read."""
    todo = [r for r in rows if r.get("_assign")]

    def state(r: dict) -> tuple[dict | None, str | None]:
        try:
            return submission_status(r["_assign"]), None
        except MoodleError as e:
            return None, f"submission state of '{r.get('name')}': {e}"

    warnings: list[str] = []
    for r, (st, err) in zip(todo, pmap(state, todo), strict=True):
        if st is None:
            warnings.append(err or "")
            continue
        summary = _submission_summary(r["_assign"], st)
        r["submission_status"] = summary.get("submission_status") or "new"
        r["submitted_at"] = summary.get("submitted_at")
        r["grading_status"] = summary.get("grading_status")
        own_due = effective_due({"duedate": r["_t"]}, st)
        if own_due != r["_t"]:
            r["extension_due"] = fmt_ts(own_due)
        if r["submission_status"] == "submitted" or own_due > now:
            r["overdue"] = None
    return warnings


def _public(rows: list[dict]) -> list[dict]:
    return [compact({k: v for k, v in e.items() if not k.startswith("_")}) for e in rows]


def _filter(rows: list[dict], query: str | None, types: list[str] | None) -> list[dict]:
    if types:
        want = {t.strip().lower() for t in types}
        rows = [r for r in rows if (r.get("type") or "").lower() in want or (r.get("event") or "").lower() in want]
    if query:
        terms = [fold(t) for t in query.split()]
        rows = [r for r in rows if all(t in fold(f"{r.get('name')} {r.get('course')} {r.get('description') or ''}")
                                       for t in terms)]
    return rows


@tool(RO)
def upcoming_deadlines(
    days: Annotated[float, Field(gt=0, le=365)] = 21,
    course_id: OptCourse = None,
    include_overdue_days: Annotated[float, Field(ge=0, le=365)] = 0,
    include_timetable: bool = False,
    types: Types = None,
    with_status: bool = True,
    offset: Offset = 0,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict:
    """Upcoming deadlines and calendar events (assignment and VPL due dates, quizzes, course,
    personal and group events), soonest first.

    Assignment due dates carry the user's submission_status (new / draft / submitted / reopened),
    so handed-in work is not pending, and extension_due when the user was granted a later date
    (with_status=false skips that: one Moodle call per assignment less).
    include_overdue_days: also show items whose date passed within that many days.
    include_timetable: also show regular lecture/tutorial slots imported from RWTHonline
    (course events named like '<Course> [VO]'); hidden by default."""
    now = int(time.time())
    start = int(now - include_overdue_days * 86400)
    end = int(now + days * 86400)
    rows, warnings = _collect(start, end, resolve_course(course_id), include_timetable, add_assignments=True)
    rows = _filter(rows, None, types)
    if with_status:
        warnings += _add_submission_state(rows[offset: offset + limit], now)  # only the rows of this page
    return paged(_public(rows), "events", offset, limit, warnings=warnings)


@tool(RO)
def calendar(
    course_id: OptCourse = None,
    include_past_days: Annotated[float, Field(ge=0, le=365)] = 0,
    days: Annotated[float | None, Field(gt=0, le=3650, description="Only the next N days (default: no end).")] = None,
    query: Annotated[str | None, Field(description="Only events whose name, course or description has these words.")] = None,
    types: Types = None,
    include_timetable: bool = True,
    offset: Offset = 0,
    limit: Annotated[int, Field(ge=1, le=500)] = 200,
) -> dict:
    """Every future calendar event: deadlines, quizzes, lectures, personal and group events. Not
    limited to 21 days or 50 events. Lecture slots imported from RWTHonline ('... [VO]') are marked
    timetable=true. include_past_days also returns events that already started."""
    now = int(time.time())
    start = int(now - include_past_days * 86400)
    end = int(now + days * 86400) if days else None
    rows, warnings = _collect(start, end, resolve_course(course_id), include_timetable, add_assignments=False)
    return paged(_public(_filter(rows, query, types)), "events", offset, limit, warnings=warnings)


# --- iCalendar export -------------------------------------------------------------------------

def _ics_text(s: str) -> str:
    return s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold_line(line: str) -> str:
    """RFC 5545: lines longer than 75 octets continue on the next line after a space."""
    out, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > 75:
            out.append(cur)
            cur, size = " ", 1
        cur += ch
        size += n
    out.append(cur)
    return "\r\n".join(out)


def _utc(ts: int) -> str:
    return datetime.fromtimestamp(int(ts), UTC).strftime("%Y%m%dT%H%M%SZ")


def build_ics(rows: list[dict], host: str) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//rwth-moodle-mcp//Moodle calendar//EN",
             "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "X-WR-CALNAME:Moodle"]
    today = int(time.time()) // 86400 * 86400  # stable DTSTAMP within a day keeps the file identical
    for r in rows:
        start = int(r["_t"])
        title = f"{r['course']}: {r['name']}" if r.get("course") else r["name"]
        desc = "\n".join(filter(None, [r.get("description"), r.get("action"), r.get("url")]))
        lines += ["BEGIN:VEVENT", f"UID:moodle-{r['_id']}@{host}", f"DTSTAMP:{_utc(r.get('_mod') or today)}",
                  f"DTSTART:{_utc(start)}"]
        lines.append(f"DTEND:{_utc(start + int(r['_dur']))}" if r.get("_dur") else f"DTEND:{_utc(start)}")
        lines.append(f"SUMMARY:{_ics_text(title)}")
        if desc:
            lines.append(f"DESCRIPTION:{_ics_text(desc)}")
        if r.get("url"):
            lines.append(f"URL:{r['url']}")
        if r.get("type"):
            lines.append(f"CATEGORIES:{_ics_text(str(r['type']))}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_line(x) for x in lines) + "\r\n"


@tool(WRITE_LOCAL)
def export_calendar(
    days: Annotated[float, Field(gt=0, le=3650, description="Events in the next N days.")] = 120,
    course_id: OptCourse = None,
    include_timetable: bool = False,
    dest_dir: Annotated[str | None, Field(description="Folder inside the user's course folder. Default: its top.")] = None,
) -> dict:
    """Save deadlines and events as an .ics file that Apple Calendar, Google Calendar or Outlook can
    import: 'moodle-calendar YYYY-MM-DD.ics' in the course folder. Never overwrites: an identical
    file is reused, a different one gets ' (2)'."""
    now = int(time.time())
    rows, warnings = _collect(now - 86400, int(now + days * 86400), resolve_course(course_id), include_timetable,
                              add_assignments=True)
    body = build_ics(rows, config.moodle_host(client().base_url)).encode("utf-8")
    root = resolve_local(dest_dir) if dest_dir else resolve_local(None)
    dest = root / f"moodle-calendar {local_dt(now):%Y-%m-%d}.ics"
    digest = hashlib.sha256(body).hexdigest()
    with tempfile.TemporaryDirectory(prefix="ics-", dir=config.cache_dir()) as tmp_name:
        tmp = Path(tmp_name) / "calendar.ics"
        tmp.write_bytes(body)
        final = place_unless_identical(tmp, dest, len(body), digest)
    saved = final or identical_copy(dest, len(body), digest) or dest  # the file that holds this calendar
    out: dict[str, Any] = {"path": str(saved), "events": len(rows),
                           "status": "unchanged, already saved" if final is None else "saved"}
    if warnings:
        out["warnings"] = warnings
    return out
