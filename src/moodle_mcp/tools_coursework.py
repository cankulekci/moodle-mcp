"""Assignments, forums, grades, and quiz / VPL / attendance status."""

from __future__ import annotations

import time
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from . import activities, config
from .app import _all_assignments, _call, _course_names, _courses_raw, _grade_text, _submission_summary, client, mcp, RO
from .client import MoodleError
from .util import fmt_ts, html_to_text, nfc, rel_ts
from .tools_courses import list_courses


@mcp.tool(annotations=RO)
def list_assignments(course_id: int | None = None, only_open: bool = False, with_status: bool = True) -> list[dict]:
    """Assignments (Abgaben) with due dates and, optionally, the user's submission status.

    course_id: limit to one course (default: all current courses).
    only_open: only assignments whose due date is in the future (or have none)."""
    now = time.time()
    if course_id:
        cids = [course_id]
    else:
        cids = [c["id"] for c in list_courses(include_past=False, include_future=True)]
    names = _course_names()
    out = []
    for course, a in _all_assignments(cids):
        due = a.get("duedate") or 0
        if only_open and due and due < now:
            continue
        e: dict[str, Any] = {
            "assignment_id": a["id"], "cmid": a.get("cmid"),
            "course": names.get(course["id"]), "course_id": course["id"],
            "name": a.get("name"),
            "due": fmt_ts(due), "in": rel_ts(due, now),
            "cutoff": fmt_ts(a.get("cutoffdate")),
            "opens": fmt_ts(a.get("allowsubmissionsfromdate")),
            "attachments": len(a.get("introattachments") or []),
            "_due": due or 10**12,
        }
        if a.get("nosubmissions"):
            e["no_online_submission"] = True
        if with_status and not a.get("nosubmissions"):
            try:
                e.update(_submission_summary(a["id"]))
            except ToolError as err:
                e["status_error"] = str(err)
        out.append(e)
    out.sort(key=lambda x: x["_due"])
    return [{k: v for k, v in e.items() if v not in (None, "") and k != "_due"} for e in out]


@mcp.tool(annotations=RO)
def assignment_details(assignment_id: int | None = None, cmid: int | None = None, course_id: int | None = None) -> dict:
    """Full description, dates, attached files and the user's submission/grading status for one assignment.

    Pass assignment_id or cmid (from list_assignments or course_contents)."""
    if not assignment_id and not cmid:
        raise ToolError("Pass assignment_id or cmid.")
    cids = [course_id] if course_id else list(_course_names())
    match = None
    for course, a in _all_assignments(cids):
        if (assignment_id and a["id"] == assignment_id) or (cmid and a.get("cmid") == cmid):
            match = (course, a)
            break
    if not match:
        raise ToolError("Assignment not found in your courses.")
    course, a = match
    now = time.time()
    res: dict[str, Any] = {
        "assignment_id": a["id"], "cmid": a.get("cmid"), "course_id": course["id"],
        "course": html_to_text(course.get("shortname") or course.get("fullname")),
        "name": a.get("name"),
        "url": f"{config.moodle_url()}/mod/assign/view.php?id={a.get('cmid')}",
        "opens": fmt_ts(a.get("allowsubmissionsfromdate")),
        "due": fmt_ts(a.get("duedate")), "due_in": rel_ts(a.get("duedate"), now),
        "cutoff": fmt_ts(a.get("cutoffdate")),
        "grading_due": fmt_ts(a.get("gradingduedate")),
        "max_grade": a.get("grade") if (a.get("grade") or 0) > 0 else None,
        "grading": "scale" if (a.get("grade") or 0) < 0 else None,
        "team_submission": bool(a.get("teamsubmission")),
        "description": html_to_text(a.get("intro"), 6000),
        "instructions": html_to_text(a.get("activity"), 4000) or None,
        "attachments": [
            {"name": nfc(f.get("filename", "")), "size": f.get("filesize"), "modified": fmt_ts(f.get("timemodified"))}
            for f in a.get("introattachments") or []
        ],
    }
    if a.get("nosubmissions"):
        res["no_online_submission"] = True
    else:
        res["status"] = _submission_summary(a["id"])
    return {k: v for k, v in res.items() if v not in (None, "", [])}


@mcp.tool(annotations=RO)
def recent_posts(course_id: int | None = None, days: int = 14, announcements_only: bool = False, limit: int = 20) -> list[dict]:
    """Recent forum discussions / announcements (Ankündigungen), newest first.

    Use forum_discussion(discussion_id) to read a whole thread."""
    now = time.time()
    since = now - days * 86400
    names = _course_names()
    cids = [course_id] if course_id else [c["id"] for c in list_courses()]
    forums = _call("mod_forum_get_forums_by_courses", courseids=cids)
    use_new = client().has_function("mod_forum_get_forum_discussions")
    out = []
    for f in forums:
        if announcements_only and f.get("type") != "news":
            continue
        if f.get("numdiscussions") == 0:
            continue
        try:
            if use_new:
                res = _call("mod_forum_get_forum_discussions", forumid=f["id"], sortorder=-1, page=0, perpage=min(limit, 50))
            else:
                res = _call("mod_forum_get_forum_discussions_paginated", forumid=f["id"], sortby="timemodified",
                            sortdirection="DESC", page=0, perpage=min(limit, 50))
        except ToolError:
            continue
        for d in res.get("discussions", []):
            t = d.get("timemodified") or d.get("modified") or d.get("created") or 0
            if t < since:
                continue
            out.append({
                "_t": t,
                "when": fmt_ts(t),
                "course": names.get(f.get("course")), "course_id": f.get("course"),
                "forum": f.get("name"), "announcement": f.get("type") == "news",
                "discussion_id": d.get("discussion"),
                "subject": html_to_text(d.get("subject") or d.get("name")),
                "author": d.get("userfullname"),
                "created": fmt_ts(d.get("created")),
                "replies": d.get("numreplies"),
                "pinned": d.get("pinned") or None,
                "message": html_to_text(d.get("message"), 1500),
                "attachments": [nfc(a.get("filename", "")) for a in d.get("attachments") or []] or None,
                "url": f"{config.moodle_url()}/mod/forum/discuss.php?d={d.get('discussion')}",
            })
    out.sort(key=lambda x: -x["_t"])
    return [{k: v for k, v in e.items() if v not in (None, "") and k != "_t"} for e in out[:limit]]


@mcp.tool(annotations=RO)
def forum_discussion(discussion_id: int) -> list[dict]:
    """All posts of one forum discussion, oldest first."""
    res = _call("mod_forum_get_discussion_posts", discussionid=discussion_id, sortby="created", sortdirection="ASC")
    return [
        {
            "post_id": p.get("id"),
            "when": fmt_ts(p.get("timecreated")),
            "author": (p.get("author") or {}).get("fullname"),
            "subject": html_to_text(p.get("subject")),
            "message": html_to_text(p.get("message"), 6000),
            "reply_to": p.get("parentid") or None,
            "attachments": [nfc(a.get("filename", "")) for a in p.get("attachments") or []] or None,
        }
        for p in res.get("posts", [])
    ]


@mcp.tool(annotations=RO)
def grades(course_id: int | None = None) -> dict:
    """Grades. Without course_id: overall grade per course. With course_id: every grade item of that course."""
    if course_id is None:
        res = _call("gradereport_overview_get_course_grades")
        names = {c["id"]: c for c in _courses_raw()}
        rows = []
        for g in res.get("grades", []):
            c = names.get(g.get("courseid"), {})
            rows.append({
                "course_id": g.get("courseid"), "course": html_to_text(c.get("shortname")) or None,
                "fullname": html_to_text(c.get("fullname")) or None,
                "grade": _grade_text(g.get("grade"))[0],
                "rank": g.get("rank"),
            })
        return {"courses": [{k: v for k, v in r.items() if v is not None} for r in rows]}

    res = _call("gradereport_user_get_grade_items", courseid=course_id, userid=client().userid)
    items = []
    for ug in res.get("usergrades", []):
        for gi in ug.get("gradeitems", []):
            grade, state = _grade_text(gi.get("gradeformatted"))
            items.append({
                "item": html_to_text(gi.get("itemname")) or ("Kurs gesamt" if gi.get("itemtype") == "course" else gi.get("itemtype")),
                "type": gi.get("itemmodule") or gi.get("itemtype"),
                "grade": grade,
                "result": state,
                "range": gi.get("rangeformatted") or (f"{gi.get('grademin')}–{gi.get('grademax')}" if gi.get("grademax") else None),
                "percentage": _grade_text(gi.get("percentageformatted"))[0],
                "feedback": html_to_text(gi.get("feedback"), 500) or None,
                "graded_at": fmt_ts(gi.get("gradedategraded")),
                "cmid": gi.get("cmid"),
            })
    return {"course_id": course_id, "items": [{k: v for k, v in i.items() if v is not None} for i in items]}


@mcp.tool(annotations=RO)
def quiz_status(course_id: int | None = None, only_pending: bool = False) -> dict:
    """Quizzes: never started / in progress / finished, best grade, open-close window.

    only_pending: hide finished quizzes and ones whose window has closed. Does not open or submit an attempt."""
    try:
        return activities.quiz_status(client(), course_id, only_pending=only_pending)
    except MoodleError as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=RO)
def vpl_status(course_id: int | None = None) -> dict:
    """Virtual Programming Lab activities: due date, whether you submitted, grade and a short evaluation.

    Does not return your source code. If the mobile token lacks mod_vpl_*, only the course-page entry is returned."""
    try:
        return activities.vpl_status(client(), course_id)
    except MoodleError as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=RO)
def attendance_status(course_id: int | None = None) -> dict:
    """Attendance activities and, when the token allows it, whether each session was marked.

    RWTH Kleingruppen often use this. A missing webservice is reported; the activity list still comes from the course page."""
    try:
        return activities.attendance_status(client(), course_id)
    except MoodleError as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=RO)
def notifications(days: int = 14, limit: int = 20, unread_only: bool = False) -> dict:
    """Moodle popup notifications (grade posted, forum, submission), newest first. Not the same as forum announcements."""
    try:
        return activities.notifications(client(), days=days, limit=limit, unread_only=unread_only)
    except MoodleError as e:
        raise ToolError(str(e)) from None
