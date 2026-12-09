"""moodle-mcp: MCP server for a Moodle site (default: RWTHmoodle).

Read-only towards Moodle. The only writes are downloads to local disk, which
never overwrite or delete existing files.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from . import activities, config
from .calendar import TIMETABLE_RE, action_events, calendar_events, is_timetable
from .client import MoodleClient, MoodleError, place_file_no_overwrite, sha256_file
from .extract import extract_text
from .filing import Manifest, build_plan, execute_plan
from .hubs import is_hub
from .mensa import CANTEENS, fetch_menu, resolve
from .notes import link_kind, links_for_tool, pages_for_tool, sync_notes
from .util import fmt_ts, html_to_text, nfc, rel_ts, safe_name

INSTRUCTIONS = """\
Tools for the user's university Moodle (RWTHmoodle by default) via the official
Web Services API with the user's own token. These MCP tools are read-only on Moodle.
Downloads go to local disk and never overwrite or delete files.
Typical flow: list_courses -> course_contents(course_id) -> download_files or
file_new_material (dry_run first, then dry_run=false). Course ids come from
list_courses. Times are local (Europe/Berlin).
Also: course_pages / course_links (HTML pages, Dynexite, Opencast, Zoom, Jupyter),
quiz_status, vpl_status, attendance_status, notifications, calendar (all future events).
Extra, not Moodle: mensa (Studierendenwerk menu; public HTML, may change). read_material (PDF/text
of a downloaded or Moodle file). Help-desk enrolments are hidden unless include_hubs."""

mcp = MCPServer("moodle", instructions=INSTRUCTIONS)

RO = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE_LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

_client: MoodleClient | None = None




def _grade_text(html: str | None) -> tuple[str | None, str | None]:
    """'<i class="... text-success" title="Erfolgreich"></i>10,00' -> ('10,00', 'passed')."""
    if not html or html.strip() in ("-", ""):
        return None, None
    state = "passed" if "text-success" in html else "failed" if "text-danger" in html else None
    text = html_to_text(html) or None
    return (None if text == "-" else text), state


def client() -> MoodleClient:
    global _client
    if _client is None:
        token, _src = config.find_token()
        if not token:
            raise ToolError(
                "No Moodle token configured. The user has to run the token helper in their own terminal:\n"
                f"  uv run --directory {config.PROJECT_DIR} moodle-mcp-token\n"
                "(see README.md). Never ask the user for their password."
            )
        _client = MoodleClient(config.moodle_url(), token)
    return _client


def _call(fn: str, **params: Any) -> Any:
    try:
        return client().call(fn, **params)
    except MoodleError as e:
        if e.errorcode in ("invalidtoken", "accessexception"):
            raise ToolError(
                f"{e}\nThe token is invalid, expired or lacks access. Ask the user to re-run "
                f"`uv run --directory {config.PROJECT_DIR} moodle-mcp-token`."
            ) from None
        raise ToolError(str(e)) from None


def _courses_raw() -> list[dict]:
    return _call("core_enrol_get_users_courses", userid=client().userid)


def _course_names() -> dict[int, str]:
    return {c["id"]: html_to_text(c.get("shortname") or c.get("fullname")) for c in _courses_raw()}


def _resolve_dir(path: str) -> Path:
    p = Path(os.path.expanduser(path))
    if not p.is_absolute():
        p = config.ders_dir() / p
    return p


# ---------------------------------------------------------------------------
@mcp.tool(annotations=RO)
def whoami() -> dict:
    """Check the connection: Moodle site, logged-in user, and which needed web service functions are available."""
    info = client().site_info(refresh=True)
    needed = [
        "core_enrol_get_users_courses", "core_course_get_contents", "core_calendar_get_action_events_by_timesort",
        "core_calendar_get_calendar_events", "mod_assign_get_assignments", "mod_assign_get_submission_status",
        "mod_forum_get_forums_by_courses", "mod_forum_get_forum_discussions", "mod_forum_get_discussion_posts",
        "gradereport_user_get_grade_items", "gradereport_overview_get_course_grades",
    ]
    optional = [
        "mod_quiz_get_quizzes_by_courses", "mod_quiz_get_user_attempts", "mod_page_get_pages_by_courses",
        "mod_url_get_urls_by_courses", "mod_vpl_info", "mod_vpl_open", "mod_attendance_get_sessions",
        "message_popup_get_popup_notifications",
    ]
    have = {f["name"] for f in info.get("functions", [])}
    _tok, src = config.find_token()
    return {
        "site": info.get("sitename"),
        "url": info.get("siteurl"),
        "moodle_release": info.get("release"),
        "user": info.get("fullname"),
        "username": info.get("username"),
        "userid": info.get("userid"),
        "lang": info.get("lang"),
        "file_download_allowed": bool(info.get("downloadfiles")),
        "functions_available": len(have),
        "missing_functions": [f for f in needed if f not in have],
        "optional_missing": [f for f in optional if f not in have],
        "token_source": src,
    }


@mcp.tool(annotations=RO)
def list_courses(include_past: bool = False, include_future: bool = True, include_hubs: bool = False) -> list[dict]:
    """List the courses the user is enrolled in. By default only current (and upcoming) ones.

    include_hubs: also list help desks and faculty noticeboards (RWTHmoodle Hilfe, …). Hidden by default."""
    now = time.time()
    out = []
    for c in _courses_raw():
        if not include_hubs and is_hub(c.get("fullname"), c.get("shortname")):
            continue
        start, end = c.get("startdate") or 0, c.get("enddate") or 0
        if end and end < now:
            state = "past"
        elif start and start > now:
            state = "future"
        else:
            state = "current"
        if (state == "past" and not include_past) or (state == "future" and not include_future):
            continue
        out.append({
            "id": c["id"],
            "shortname": html_to_text(c.get("shortname")),
            "fullname": html_to_text(c.get("fullname")),
            "state": state,
            "start": fmt_ts(start), "end": fmt_ts(end),
            "last_access": fmt_ts(c.get("lastaccess")),
            "favourite": bool(c.get("isfavourite")),
            "hidden": bool(c.get("hidden")),
            "progress": c.get("progress"),
            "url": f"{config.moodle_url()}/course/view.php?id={c['id']}",
        })
    out.sort(key=lambda x: (x["state"] != "current", not x["favourite"], x["fullname"] or ""))
    return out


@mcp.tool(annotations=RO)
def course_contents(course_id: int, section: int | None = None, include_summaries: bool = True) -> list[dict]:
    """Sections and modules of a course, with the files each module contains.

    section: only this section number (0 = general section at the top).
    Module ids (cmid) can be passed to download_files."""
    params: dict[str, Any] = {"courseid": course_id}
    if section is not None:
        params["options"] = [{"name": "sectionnumber", "value": section}]
    data = _call("core_course_get_contents", **params)
    result = []
    for sec in data:
        mods = []
        for m in sec.get("modules", []):
            entry: dict[str, Any] = {"cmid": m["id"], "name": html_to_text(m.get("name")), "type": m.get("modname")}
            if m.get("url"):
                entry["url"] = m["url"]
            if not m.get("uservisible", True):
                entry["available"] = False
                if m.get("availabilityinfo"):
                    entry["availability"] = html_to_text(m["availabilityinfo"], 200)
            if m.get("visible") == 0:
                entry["hidden"] = True
            if include_summaries and m.get("description"):
                entry["description"] = html_to_text(m["description"], 400)
            for d in m.get("dates") or []:
                entry.setdefault("dates", {})[d.get("label", "date")] = fmt_ts(d.get("timestamp"))
            files, links = [], []
            for f in m.get("contents") or []:
                if f.get("type") == "file":
                    files.append({
                        "name": nfc(f.get("filename", "")),
                        "path": f.get("filepath") if f.get("filepath") not in (None, "/") else None,
                        "size": f.get("filesize"),
                        "modified": fmt_ts(f.get("timemodified")),
                    })
                elif f.get("type") == "url" and f.get("fileurl"):
                    links.append(f["fileurl"])
            if files:
                entry["files"] = [{k: v for k, v in f.items() if v is not None} for f in files]
            if links:
                entry["links"] = links
                kinds = [k for k in (link_kind(u) for u in links) if k]
                if kinds:
                    entry["link_kind"] = kinds[0]
            mods.append(entry)
        s: dict[str, Any] = {"section": sec.get("section"), "name": html_to_text(sec.get("name")), "modules": mods}
        if include_summaries and sec.get("summary"):
            s["summary"] = html_to_text(sec["summary"], 500)
        if not sec.get("uservisible", True):
            s["available"] = False
        result.append(s)
    return result


@mcp.tool(annotations=WRITE_LOCAL)
def download_files(
    course_id: int,
    dest_dir: str,
    module_ids: list[int] | None = None,
    sections: list[int] | None = None,
    flat: bool = False,
    include_videos: bool = False,
    max_file_mb: float = 300,
) -> dict:
    """Download files of selected modules (cmids) and/or whole sections into a local folder.

    dest_dir: absolute path, or relative to ~/Downloads/Ders.
    Without module_ids and sections the whole course is downloaded.
    Layout: <dest>/<NN - Section>/<Module>/<file> (flat=true: <dest>/<Module>/<file>).
    Existing files are never overwritten: identical files are skipped, differing
    ones are saved as 'name (2).ext'."""
    dest_root = _resolve_dir(dest_dir)
    data = _call("core_course_get_contents", courseid=course_id)
    wanted_mods = set(module_ids or [])
    wanted_secs = set(sections or [])
    everything = not wanted_mods and not wanted_secs
    c = client()
    tmp_dir = config.cache_dir() / "tmp"
    saved, skipped, errors = [], [], []
    for sec in data:
        snum = sec.get("section")
        sec_dir = f"{snum:02d} - {safe_name(html_to_text(sec.get('name')), 'Abschnitt')}"
        for m in sec.get("modules", []):
            if not (everything or m["id"] in wanted_mods or snum in wanted_secs):
                continue
            mod_dir = safe_name(html_to_text(m.get("name")), f"modul-{m['id']}")
            base = dest_root / mod_dir if flat else dest_root / sec_dir / mod_dir
            for f in m.get("contents") or []:
                if f.get("type") != "file" or not f.get("fileurl") or not f.get("filesize"):
                    continue
                name = safe_name(f.get("filename", "file"))
                ext = os.path.splitext(name)[1].lower()
                if not include_videos and ((f.get("mimetype") or "").startswith("video/") or ext in {".mp4", ".mov", ".mkv", ".webm", ".m4v"}):
                    skipped.append({"file": name, "reason": "video"})
                    continue
                if (f.get("filesize") or 0) > max_file_mb * 1024 * 1024:
                    skipped.append({"file": name, "reason": f"> {max_file_mb} MB"})
                    continue
                sub = [safe_name(p) for p in (f.get("filepath") or "/").strip("/").split("/") if p and p not in (".", "..")]
                dest = base.joinpath(*sub, name)
                try:
                    tmp, size, digest = c.download_to_temp(f["fileurl"], tmp_dir)
                except MoodleError as e:
                    errors.append({"file": name, "error": str(e)})
                    continue
                try:
                    if dest.exists() and dest.stat().st_size == size and sha256_file(dest) == digest:
                        skipped.append({"file": str(dest), "reason": "identical file exists"})
                        continue
                    final = place_file_no_overwrite(tmp, dest)
                    saved.append({"path": str(final), "size": size, **({"note": "renamed, a different file existed"} if final != dest else {})})
                finally:
                    if tmp.exists():
                        tmp.unlink()
    if not (saved or skipped or errors):
        raise ToolError("Nothing matched: check module_ids/sections with course_contents.")
    return {"dest_dir": str(dest_root), "saved": saved, "skipped": skipped, "errors": errors}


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


def _all_assignments(course_ids: list[int]) -> list[tuple[dict, dict]]:
    res = _call("mod_assign_get_assignments", courseids=course_ids)
    return [(course, a) for course in res.get("courses", []) for a in course.get("assignments", [])]


def _submission_summary(assign_id: int) -> dict:
    st = _call("mod_assign_get_submission_status", assignid=assign_id)
    last = st.get("lastattempt") or {}
    sub = last.get("submission") or last.get("teamsubmission") or {}
    fb = st.get("feedback") or {}
    summary: dict[str, Any] = {
        "submission_status": sub.get("status"),  # new / draft / submitted / reopened
        "submitted_at": fmt_ts(sub.get("timemodified")) if sub.get("status") == "submitted" else None,
        "grading_status": last.get("gradingstatus"),
        "can_edit": last.get("canedit"),
        "locked": last.get("locked"),
        "extension_due": fmt_ts(last.get("extensionduedate")),
    }
    files, text = [], None
    for plug in sub.get("plugins") or []:
        for fa in plug.get("fileareas") or []:
            files += [nfc(f.get("filename", "")) for f in fa.get("files") or []]
        for ef in plug.get("editorfields") or []:
            if ef.get("text"):
                text = html_to_text(ef["text"], 500)
    if files:
        summary["submitted_files"] = files
    if text:
        summary["online_text"] = text
    if fb:
        summary["grade"] = html_to_text(fb.get("gradefordisplay")) or None
        summary["graded_at"] = fmt_ts(fb.get("gradeddate"))
        comments = []
        for plug in fb.get("plugins") or []:
            for ef in plug.get("editorfields") or []:
                if ef.get("text"):
                    comments.append(html_to_text(ef["text"], 1000))
            for fa in plug.get("fileareas") or []:
                comments += [f"[Feedback-Datei] {nfc(f.get('filename', ''))}" for f in fa.get("files") or []]
        if comments:
            summary["feedback"] = comments
    return {k: v for k, v in summary.items() if v not in (None, [], "")}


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


_UPDATE_NAMES = {
    "configuration": "geändert/neu", "contentfiles": "Dateien", "introfiles": "Beschreibungsdateien",
    "discussions": "Forenbeiträge", "submissions": "Abgaben", "gradeitems": "Bewertung",
    "outcomes": "Lernziele", "comments": "Kommentare", "ratings": "Bewertungen", "entries": "Einträge",
    "attempts": "Versuche", "responses": "Antworten",
}


@mcp.tool(annotations=RO)
def whats_new(days: float = 7, course_id: int | None = None, include_config_only: bool = False) -> list[dict]:
    """What changed on Moodle recently, per course: activities with new/changed files, new forum posts,
    new grades, etc. (uses Moodle's own update tracking, core_course_get_updates_since).

    days: look back this many days. include_config_only: also list activities whose only change is
    their settings (visibility, dates, renames). Use file_new_material to actually fetch new files."""
    since = int(time.time() - days * 86400)
    courses = {c["id"]: c for c in list_courses()} if course_id is None else {course_id: {"shortname": _course_names().get(course_id)}}
    out = []
    for cid, c in courses.items():
        try:
            upd = _call("core_course_get_updates_since", courseid=cid, since=since)
            inst = [i for i in upd.get("instances", []) if i.get("contextlevel") == "module"]
            fallback = False
        except ToolError:
            # some RWTH courses make this function crash server-side; fall back to file dates
            inst, fallback = [], True
        if not inst and not fallback:
            continue
        try:
            contents = _call("core_course_get_contents", courseid=cid,
                             **({} if fallback else {"options": [{"name": "excludecontents", "value": True}]}))
        except ToolError as e:
            out.append({"course_id": cid, "course": html_to_text(c.get("shortname")), "error": str(e)})
            continue
        mods = {m["id"]: (m, html_to_text(s.get("name"))) for s in contents for m in s.get("modules", [])}
        if fallback:
            for m, _sn in mods.values():
                times = [f.get("timemodified") or 0 for f in m.get("contents") or [] if f.get("type") == "file"]
                if times and max(times) >= since:
                    inst.append({"id": m["id"], "updates": [{"name": "contentfiles", "timeupdated": max(times)}]})
        changes = []
        for i in inst:
            kinds = [u["name"] for u in i.get("updates", [])]
            if not include_config_only and set(kinds) <= {"configuration"}:
                continue
            m, sname = mods.get(i["id"], ({}, ""))
            if m.get("modname") in ("label", "subsection"):
                continue
            t = max((u.get("timeupdated") or 0 for u in i.get("updates", [])), default=0)
            changes.append({
                "_t": t, "when": fmt_ts(t) if t else None,
                "activity": html_to_text(m.get("name")) or f"cmid {i['id']}", "type": m.get("modname"),
                "section": sname or None, "cmid": i["id"],
                "changed": [_UPDATE_NAMES.get(k, k) for k in kinds],
            })
        if changes:
            changes.sort(key=lambda x: -x["_t"])
            entry = {"course_id": cid, "course": html_to_text(c.get("shortname")),
                     "changes": [{k: v for k, v in ch.items() if v is not None and k != "_t"} for ch in changes]}
            if fallback:
                entry["note"] = "Moodle's update tracking fails for this course; only new/changed files are shown"
            out.append(entry)
    return out


@mcp.tool(annotations=WRITE_LOCAL)
def file_new_material(
    course_id: int,
    course_folder: str | None = None,
    dry_run: bool = True,
    sections: list[int] | None = None,
    exclude_module_ids: list[int] | None = None,
    titles: dict[str, str] | None = None,
    extract_zips: bool = False,
    include_videos: bool = False,
    show_present: bool = False,
) -> dict:
    """Find course material that is not on disk yet and file it into the user's layout:
    ~/Downloads/Ders/<course_folder>/Übung NN - <Titel>/{Aufgabe,Lösung,Folien}/
    Kleingruppenübungen (numbered separately) -> 'Kleingruppenübungen/KGÜ NN - <Titel>/{Aufgabe,Lösung,Folien}/',
    lecture material -> '_Skript & Folien/', unclassifiable -> '_Neu von Moodle/<Abschnitt>/<Modul>/'.
    Only resource/folder modules and assignment attachments are filed into Übung folders.
    Page text and external links go to _Seiten & Links/ (see the notes field).

    course_folder: folder under ~/Downloads/Ders (e.g. "info3") or absolute path.
      Remembered per course after the first real run.
    dry_run (default true): only show the plan. Run again with dry_run=false to download.
    sections / exclude_module_ids: limit what is considered (section numbers, cmids).
    titles: {"9": "Titel"} or {"Übung 9": "…", "KGÜ 7": "…"} for NEW folders whose title should differ from Moodle's.
    extract_zips: unzip downloaded .zip files next to them (existing files are kept).
    Never overwrites or deletes anything; files already present (same name+size in the
    Übung folder, identical content anywhere in the course folder, or filed earlier) are skipped."""
    manifest = Manifest()
    folder = course_folder or manifest.data["course_folders"].get(str(course_id))
    if not folder:
        raise ToolError("course_folder is required the first time (e.g. 'info3').")
    course_dir = _resolve_dir(folder)
    plan = build_plan(client(), course_id, course_dir, sections=sections, titles=titles,
                      include_videos=include_videos, manifest=manifest, exclude_module_ids=exclude_module_ids)
    result = execute_plan(client(), plan, course_dir, course_id, extract_zips=extract_zips,
                          dry_run=dry_run, manifest=manifest)
    if not dry_run:
        manifest.data["course_folders"][str(course_id)] = folder
        manifest.save()

    counts: dict[str, int] = {}
    for it in plan:
        counts[it.status] = counts.get(it.status, 0) + 1
    shown = [it.public() for it in plan if show_present or it.status != "present"]
    for s in shown:
        if s.get("dest"):
            try:
                s["dest"] = str(Path(s["dest"]).relative_to(course_dir))
            except ValueError:
                pass
    out: dict[str, Any] = {
        "course_dir": str(course_dir),
        "dry_run": dry_run,
        "counts": counts,
        "items": shown,
    }
    if not dry_run:
        out["filed"] = result["filed"]
    if result["errors"]:
        out["errors"] = result["errors"]
    notes = sync_notes(client(), course_id, course_dir, dry_run=dry_run)
    out["notes"] = {
        "dir": notes.get("dir"),
        "counts": notes.get("counts"),
        "items": [i for i in notes.get("items", []) if i.get("status") != "present"],
        "error": notes.get("error"),
    }
    if dry_run and any(it.status in ("new", "conflict", "updated") for it in plan):
        out["next"] = "Review the plan, then call again with dry_run=false (optionally titles={...})."
    return out


@mcp.tool(annotations=RO)
def course_pages(course_id: int, cmid: int | None = None, max_chars: int = 8000) -> list[dict]:
    """HTML page activities of a course as plain text (Aufgabenstellung pages, not the files).

    cmid: only that page (from course_contents). Images embedded in the page are omitted."""
    try:
        return pages_for_tool(client(), course_id, cmid=cmid, limit=max_chars)
    except MoodleError as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=RO)
def course_links(course_id: int) -> list[dict]:
    """External links in a course: url/LTI/Opencast modules.

    kind is set for RWTH hosts (Opencast, Dynexite, Zoom, Jupyter, Git, Sciebo, RWTHonline)."""
    try:
        return links_for_tool(client(), course_id)
    except MoodleError as e:
        raise ToolError(str(e)) from None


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


@mcp.tool(annotations=RO)
def read_material(
    path: str | None = None,
    course_id: int | None = None,
    filename: str | None = None,
    cmid: int | None = None,
    max_chars: int = 12000,
) -> dict:
    """Read a course file as text so you can work from it without opening it.

    Pass path (a file already on disk, absolute or under ~/Downloads/Ders) or course_id plus
    filename or cmid (downloaded to the cache, not into the course folder). PDF and plain text.
    Scanned PDFs come back empty. Does not submit anything."""
    if path:
        file_path = _resolve_dir(path) if not os.path.isabs(os.path.expanduser(path)) else Path(os.path.expanduser(path))
        if not file_path.is_file():
            raise ToolError(f"No such file: {file_path}")
        result = extract_text(file_path, max_chars)
        result["path"] = str(file_path)
        return result
    if not course_id or not (filename or cmid):
        raise ToolError("Pass path, or course_id plus filename or cmid.")
    data = _call("core_course_get_contents", courseid=course_id)
    match = None
    for sec in data:
        for m in sec.get("modules") or []:
            if cmid and m.get("id") != cmid:
                continue
            for f in m.get("contents") or []:
                if f.get("type") != "file" or not f.get("fileurl"):
                    continue
                if filename and nfc(f.get("filename") or "").casefold() != nfc(filename).casefold():
                    continue
                match = f
                break
            if match:
                break
        if match:
            break
    if not match:
        raise ToolError("File not found in that course. Use course_contents to see names.")
    tmp_dir = config.cache_dir() / "tmp"
    try:
        tmp, _size, _digest = client().download_to_temp(match["fileurl"], tmp_dir)
    except MoodleError as e:
        raise ToolError(str(e)) from None
    cache = config.cache_dir() / "read" / str(course_id)
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / safe_name(match.get("filename") or "file")
    if dest.exists():
        dest.unlink()
    final = place_file_no_overwrite(tmp, dest)
    result = extract_text(final, max_chars)
    result["path"] = str(final)
    result["filename"] = nfc(match.get("filename") or "")
    result["course_id"] = course_id
    return result


@mcp.tool(annotations=RO)
def mensa(which: str = "academica", day: str | None = None) -> dict | list[dict]:
    """Today's Studierendenwerk Aachen menu. Not Moodle and not Dynexite.

    which: academica (default), ahorn, vita, bayernallee, eupener, juelich, kmac, suedpark,
    templergraben, kackert, carl, kmac-cafe, or all.
    day: YYYY-MM-DD in Europe/Berlin. Default is today. Prices are the student price first."""
    if which.strip().lower() == "all":
        out = []
        for slug in CANTEENS:
            try:
                out.append(fetch_menu(slug, day))
            except Exception as e:  # noqa: BLE001
                out.append({"id": slug, "error": str(e)})
        return out
    try:
        resolve(which)
    except ValueError as e:
        raise ToolError(str(e)) from None
    try:
        return fetch_menu(which, day)
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"mensa menu unavailable: {type(e).__name__}: {e}") from None


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
