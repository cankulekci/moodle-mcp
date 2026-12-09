"""Quiz, VPL and attendance status, plus Moodle notifications.

VPL and attendance web services are not always granted to the mobile token.
When they are missing, the tool still lists the activities from the course page.
"""

from __future__ import annotations

import time
from typing import Any

from .client import MoodleClient, MoodleError
from .notes import redact
from .util import fmt_ts, html_to_text, rel_ts

_DUE_WORDS = ("due", "fällig", "faellig", "abgabe", "close", "ende", "schluss")


def _try(client: MoodleClient, fn: str, **params) -> tuple[Any, str | None]:
    if not client.has_function(fn):
        return None, f"{fn} is not granted to this token"
    try:
        return client.call(fn, **params), None
    except MoodleError as e:
        return None, str(e)


def current_course_ids(client: MoodleClient, course_id: int | None) -> list[int]:
    if course_id:
        return [course_id]
    now = time.time()
    raw = client.call("core_enrol_get_users_courses", userid=client.userid)
    return [c["id"] for c in raw if not (c.get("enddate") and c["enddate"] < now)]


def _names(client: MoodleClient) -> dict[int, str]:
    raw = client.call("core_enrol_get_users_courses", userid=client.userid)
    return {c["id"]: html_to_text(c.get("shortname") or c.get("fullname")) for c in raw}


def _modules(client: MoodleClient, course_ids: list[int], modnames: set[str]) -> list[dict]:
    found = []
    for cid in course_ids:
        try:
            contents = client.call("core_course_get_contents", courseid=cid)
        except MoodleError:
            continue
        for sec in contents:
            for m in sec.get("modules") or []:
                if m.get("modname") in modnames:
                    found.append({"course_id": cid, "section": html_to_text(sec.get("name")), "module": m})
    return found


def _due(mod: dict) -> int | None:
    dates = mod.get("dates") or []
    for d in dates:
        label = (d.get("label") or "").lower()
        if any(w in label for w in _DUE_WORDS) and d.get("timestamp"):
            return int(d["timestamp"])
    if len(dates) == 1 and dates[0].get("timestamp"):
        return int(dates[0]["timestamp"])
    return None


def quiz_status(client: MoodleClient, course_id: int | None = None, only_pending: bool = False) -> dict:
    cids = current_course_ids(client, course_id)
    names = _names(client)
    data, err = _try(client, "mod_quiz_get_quizzes_by_courses", courseids=cids)
    if data is None:
        return {"ok": False, "error": err, "quizzes": []}
    now = time.time()
    rows = []
    for q in data.get("quizzes") or []:
        attempts, aerr = _try(client, "mod_quiz_get_user_attempts", quizid=q["id"], status="all")
        best, _berr = _try(client, "mod_quiz_get_user_best_grade", quizid=q["id"])
        atts = (attempts or {}).get("attempts") or []
        finished = [a for a in atts if a.get("state") == "finished"]
        in_progress = any(a.get("state") in ("inprogress", "overdue") for a in atts)
        if in_progress:
            state = "inprogress"
        elif finished:
            state = "finished"
        else:
            state = "never"
        closes = q.get("timeclose") or 0
        window_open = not q.get("timeopen") or q["timeopen"] <= now
        window_closed = bool(closes) and closes < now
        if only_pending and (state == "finished" or window_closed):
            continue
        grade = None
        if best and best.get("hasgrade") and best.get("grade") is not None:
            grade = round(float(best["grade"]), 2)
        rows.append({
            "quiz_id": q.get("id"), "cmid": q.get("coursemodule"),
            "course_id": q.get("course"), "course": names.get(q.get("course")),
            "name": html_to_text(q.get("name")),
            "state": state,
            "attempts": len(atts),
            "attempts_allowed": q.get("attempts") or None,
            "best_grade": grade,
            "max_grade": q.get("grade"),
            "opens": fmt_ts(q.get("timeopen")),
            "closes": fmt_ts(closes),
            "closes_in": rel_ts(closes, now),
            "time_limit_min": (q.get("timelimit") or 0) // 60 or None,
            "window_open": window_open,
            "window_closed": window_closed,
            "url": f"{client.base_url}/mod/quiz/view.php?id={q.get('coursemodule')}",
            "status_error": aerr,
        })
    rows.sort(key=lambda r: (r["state"] == "finished", r["closes"] or "9999"))
    return {"ok": True, "quizzes": [{k: v for k, v in r.items() if v not in (None, "", False)} for r in rows]}


def vpl_status(client: MoodleClient, course_id: int | None = None) -> dict:
    """Submission status for Virtual Programming Lab activities. Does not return source code."""
    cids = current_course_ids(client, course_id)
    names = _names(client)
    granted = client.has_function("mod_vpl_open") or client.has_function("mod_vpl_info")
    rows = []
    for item in _modules(client, cids, {"vpl"}):
        m = item["module"]
        cmid = m["id"]
        due = _due(m)
        row: dict[str, Any] = {
            "cmid": cmid, "course_id": item["course_id"], "course": names.get(item["course_id"]),
            "name": html_to_text(m.get("name")), "section": item["section"],
            "due": fmt_ts(due), "due_in": rel_ts(due),
            "url": m.get("url") or f"{client.base_url}/mod/vpl/view.php?id={cmid}",
            "webservice": granted,
        }
        info, ierr = _try(client, "mod_vpl_info", id=cmid, password="")
        if info:
            row["summary"] = html_to_text(redact(info.get("shortdescription")), 400) or None
            row["password_required"] = bool(info.get("reqpassword"))
            row["starter_files"] = [f.get("name") for f in info.get("reqfiles") or [] if f.get("name")] or None
            row["example"] = bool(info.get("example")) or None
        elif ierr and granted:
            row["info_error"] = ierr
        if info and not info.get("reqpassword"):
            opened, oerr = _try(client, "mod_vpl_open", id=cmid, password="")
            if opened:
                files = [f.get("name") for f in opened.get("files") or [] if f.get("name")]
                row["submitted"] = bool(files)
                row["submitted_files"] = files or None
                grade = (opened.get("grade") or "").strip()
                row["grade"] = grade or None
                ev = html_to_text(redact(opened.get("evaluation")), 800)
                row["evaluation"] = ev or None
            elif oerr:
                row["open_error"] = oerr
        elif info and info.get("reqpassword"):
            row["note"] = "password-protected; submission status was not fetched"
        if not granted:
            row["note"] = "mod_vpl_info/open is not on this token; only the course-page entry is shown"
        rows.append({k: v for k, v in row.items() if v not in (None, "", [], False)})
    return {"ok": True, "webservice": granted, "activities": rows}


def attendance_status(client: MoodleClient, course_id: int | None = None) -> dict:
    cids = current_course_ids(client, course_id)
    names = _names(client)
    modules = []
    for item in _modules(client, cids, {"attendance"}):
        m = item["module"]
        modules.append({
            "cmid": m["id"], "instance": m.get("instance"),
            "course_id": item["course_id"], "course": names.get(item["course_id"]),
            "name": html_to_text(m.get("name")), "section": item["section"],
            "url": m.get("url"),
        })
    if not client.has_function("mod_attendance_get_sessions"):
        return {
            "ok": True, "webservice": False,
            "note": "mod_attendance_get_sessions is not granted to this token",
            "activities": modules, "sessions": [],
        }
    sessions = []
    errors = []
    now = time.time()
    for mod in modules:
        att_id = mod.get("instance")
        if not att_id:
            continue
        data, err = _try(client, "mod_attendance_get_sessions", attendanceid=att_id)
        if data is None:
            errors.append({"cmid": mod["cmid"], "error": err})
            continue
        raw_sessions = data.get("sessions") if isinstance(data, dict) else data
        for s in raw_sessions or []:
            if not isinstance(s, dict):
                continue
            when = s.get("sessdate") or s.get("sessdate_ts")
            log = s.get("attendance_log") or s.get("log") or {}
            if isinstance(log, list):
                log = log[0] if log else {}
            taken = bool(log.get("statusid") or s.get("statusid") or log.get("studentid"))
            sessions.append({
                "attendance": mod["name"], "course": mod["course"], "course_id": mod["course_id"],
                "session_id": s.get("id"),
                "when": fmt_ts(when), "in": rel_ts(when, now),
                "description": html_to_text(s.get("description"), 200) or None,
                "students_can_mark": bool(s.get("studentscanmark")),
                "marked": taken,
                "status_id": log.get("statusid") or s.get("statusid") or None,
                "past": bool(when) and when < now,
            })
    sessions.sort(key=lambda s: s.get("when") or "")
    return {
        "ok": True, "webservice": True, "activities": modules,
        "sessions": [{k: v for k, v in s.items() if v not in (None, "", False)} for s in sessions],
        "errors": errors or None,
    }


def notifications(client: MoodleClient, days: int = 14, limit: int = 20, unread_only: bool = False) -> dict:
    since = time.time() - days * 86400
    userid = client.userid
    data, err = _try(
        client, "message_popup_get_popup_notifications",
        useridto=userid, newestfirst=True, limit=max(limit, 1), offset=0,
    )
    rows = []
    if data:
        for n in (data.get("notifications") or data.get("notification") or [])[: limit * 2]:
            t = n.get("timecreated") or 0
            if t and t < since:
                continue
            if unread_only and n.get("timeread"):
                continue
            text = html_to_text(redact(n.get("text") or n.get("fullmessage") or n.get("smallmessage")), 500)
            rows.append({
                "id": n.get("id"),
                "when": fmt_ts(t),
                "unread": not n.get("timeread"),
                "subject": html_to_text(redact(n.get("subject"))),
                "text": text or None,
                "component": n.get("component") or n.get("eventtype"),
                "url": redact(n.get("contexturl")) or None,
            })
            if len(rows) >= limit:
                break
    unread = None
    counts, _cerr = _try(client, "core_message_get_unread_conversation_counts", userid=userid)
    if isinstance(counts, dict):
        types = counts.get("types")
        if isinstance(types, dict) and types:
            unread = sum(int(v) for v in types.values() if isinstance(v, int) or str(v).isdigit())
        for key in ("total", "unread", "count"):
            if isinstance(counts.get(key), int):
                unread = counts[key]
    return {
        "ok": data is not None,
        "error": err,
        "unread_hint": unread,
        "notifications": [{k: v for k, v in r.items() if v not in (None, "")} for r in rows],
    }
