"""Quiz, VPL and attendance status, plus Moodle notifications.

VPL and attendance web services are not always granted to the mobile token.
When they are missing, the tool still lists the activities from the course page.
Nothing here opens, starts or submits an attempt.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .client import MoodleClient, MoodleError
from .hubs import is_hub
from .util import fmt_ts, html_to_text, redact, rel_ts

_DUE_WORDS = ("due", "fällig", "faellig", "abgabe", "close", "ende", "schluss")
_PAST_GRACE = 14 * 86400
NameFn = Callable[[int | None, str | None], str | None]


def _compact(d: dict) -> dict:
    """Drop None, '' and [] but keep False and 0 ('not submitted', 'grade 0')."""
    return {k: v for k, v in d.items() if v is not None and v != "" and v != []}


def _try(client: MoodleClient, fn: str, **params) -> tuple[Any, str | None]:
    if not client.has_function(fn):
        return None, f"{fn} is not granted to this token"
    try:
        return client.call(fn, **params), None
    except MoodleError as e:
        return None, str(e)


def _courses(client: MoodleClient) -> list[dict]:
    return client.call("core_enrol_get_users_courses", userid=client.userid)


def current_course_ids(client: MoodleClient, course_id: int | None) -> list[int]:
    """The given course, or every course that has not ended (two weeks grace), help desks excluded."""
    if course_id:
        return [course_id]
    now = time.time()
    return [c["id"] for c in _courses(client)
            if not (c.get("enddate") and c["enddate"] + _PAST_GRACE < now)
            and not is_hub(c.get("fullname"), c.get("shortname"))]


def _names(client: MoodleClient) -> dict[int, str]:
    return {c["id"]: html_to_text(c.get("shortname") or c.get("fullname")) for c in _courses(client)}


def _pmap(fn, items: list, workers: int = 6) -> list:
    if len(items) <= 1:
        return [fn(i) for i in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))


def _modules(client: MoodleClient, course_ids: list[int], modnames: set[str],
             warnings: list[str] | None = None) -> list[dict]:
    def one(cid: int) -> list[dict]:
        try:
            contents = client.call("core_course_get_contents", courseid=cid)
        except MoodleError as e:
            if warnings is not None:
                warnings.append(f"course {cid}: {e}")
            return []
        return [{"course_id": cid, "section": html_to_text(sec.get("name")), "module": m}
                for sec in contents for m in sec.get("modules") or [] if m.get("modname") in modnames]

    return [item for chunk in _pmap(one, course_ids) for item in chunk]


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
    if not cids:
        return {"ok": True, "quizzes": []}
    data, err = _try(client, "mod_quiz_get_quizzes_by_courses", courseids=cids)
    if data is None:
        return {"ok": False, "error": err, "quizzes": []}
    now = time.time()

    def one(q: dict) -> dict | None:
        attempts, aerr = _try(client, "mod_quiz_get_user_attempts", quizid=q["id"], status="all")
        best, _berr = _try(client, "mod_quiz_get_user_best_grade", quizid=q["id"])
        atts = (attempts or {}).get("attempts") or []
        if attempts is None:
            state = "unknown"  # the lookup failed: do not claim "never"
        elif any(a.get("state") in ("inprogress", "overdue") for a in atts):
            state = "inprogress"
        elif any(a.get("state") == "finished" for a in atts):
            state = "finished"
        else:
            state = "never"
        opens, closes = q.get("timeopen") or 0, q.get("timeclose") or 0
        window_closed = bool(closes) and closes < now
        window_open = (not opens or opens <= now) and not window_closed
        if only_pending and (state == "finished" or window_closed):
            return None
        grade = None
        if best and best.get("hasgrade") and best.get("grade") is not None:
            grade = round(float(best["grade"]), 2)
        return {
            "_close": closes or 10**12,
            "quiz_id": q.get("id"), "cmid": q.get("coursemodule"),
            "course_id": q.get("course"), "course": names.get(q.get("course")),
            "name": html_to_text(q.get("name")),
            "state": state,
            "attempts": len(atts) if attempts is not None else None,
            "attempts_allowed": q.get("attempts") or None,  # 0 = unlimited
            "best_grade": grade,
            "max_grade": q.get("grade"),
            "opens": fmt_ts(opens),
            "closes": fmt_ts(closes),
            "closes_in": rel_ts(closes, now),
            "time_limit_min": (q.get("timelimit") or 0) // 60 or None,
            "window_open": window_open,
            "window_closed": window_closed,
            "url": f"{client.base_url}/mod/quiz/view.php?id={q.get('coursemodule')}",
            "status_error": aerr,
        }

    rows = [r for r in _pmap(one, list(data.get("quizzes") or [])) if r]
    rows.sort(key=lambda r: (r["state"] == "finished", r["_close"]))
    return {"ok": True, "quizzes": [_compact({k: v for k, v in r.items() if k != "_close"}) for r in rows]}


def vpl_status(client: MoodleClient, course_id: int | None = None) -> dict:
    """Submission status for Virtual Programming Lab activities. Does not return source code."""
    cids = current_course_ids(client, course_id)
    names = _names(client)
    granted = client.has_function("mod_vpl_open") or client.has_function("mod_vpl_info")
    warnings: list[str] = []

    def one(item: dict) -> dict:
        m = item["module"]
        cmid = m["id"]
        due = _due(m)
        row: dict[str, Any] = {
            "cmid": cmid, "course_id": item["course_id"], "course": names.get(item["course_id"]),
            "name": html_to_text(m.get("name")), "section": item["section"],
            "due": fmt_ts(due), "due_in": rel_ts(due),
            "url": m.get("url") or f"{client.base_url}/mod/vpl/view.php?id={cmid}",
        }
        if not granted:
            row["note"] = "mod_vpl_info/open is not on this token; only the course-page entry is shown"
            return _compact(row)
        info, ierr = _try(client, "mod_vpl_info", id=cmid, password="")
        if info:
            row["summary"] = html_to_text(info.get("shortdescription"), 400) or None
            row["password_required"] = bool(info.get("reqpassword"))
            row["starter_files"] = [f.get("name") for f in info.get("reqfiles") or [] if f.get("name")] or None
            row["example"] = bool(info.get("example")) or None
        elif ierr:
            row["info_error"] = ierr
        if info and not info.get("reqpassword"):
            opened, oerr = _try(client, "mod_vpl_open", id=cmid, password="")
            if opened:
                files = [f.get("name") for f in opened.get("files") or [] if f.get("name")]
                row["submitted"] = bool(files)
                row["submitted_files"] = files or None
                row["grade"] = (opened.get("grade") or "").strip() or None
                row["evaluation"] = html_to_text(redact(opened.get("evaluation")), 800) or None
            elif oerr:
                row["open_error"] = oerr
        elif info and info.get("reqpassword"):
            row["note"] = "password-protected; submission status was not fetched"
        return _compact(row)

    rows = _pmap(one, _modules(client, cids, {"vpl"}, warnings))
    out: dict[str, Any] = {"ok": True, "webservice": granted, "activities": rows}
    if warnings:
        out["warnings"] = warnings
    return out


def _own_log(logs: Any, userid: int) -> dict:
    """This user's attendance record. Other students' records are never returned."""
    if isinstance(logs, dict):
        logs = [logs]
    logs = [entry for entry in logs or [] if isinstance(entry, dict)]
    mine = [entry for entry in logs if entry.get("studentid") == userid]
    if mine:
        return mine[0]
    if len(logs) == 1 and "studentid" not in logs[0]:
        return logs[0]  # the service already filtered it to this user
    return {}


def attendance_status(client: MoodleClient, course_id: int | None = None) -> dict:
    cids = current_course_ids(client, course_id)
    names = _names(client)
    warnings: list[str] = []
    modules = []
    for item in _modules(client, cids, {"attendance"}, warnings):
        m = item["module"]
        modules.append(_compact({
            "cmid": m["id"], "instance": m.get("instance"),
            "course_id": item["course_id"], "course": names.get(item["course_id"]),
            "name": html_to_text(m.get("name")), "section": item["section"],
            "url": m.get("url"),
        }))
    if not client.has_function("mod_attendance_get_sessions"):
        return {
            "ok": True, "webservice": False,
            "note": "mod_attendance_get_sessions is not granted to this token",
            "activities": modules, "sessions": [],
        }
    me = client.userid
    now = time.time()
    errors = []

    def one(mod: dict) -> list[dict]:
        att_id = mod.get("instance")
        if not att_id:
            return []
        data, err = _try(client, "mod_attendance_get_sessions", attendanceid=att_id)
        if data is None:
            errors.append({"cmid": mod["cmid"], "error": err})
            return []
        raw_sessions = data.get("sessions") if isinstance(data, dict) else data
        rows = []
        for s in raw_sessions or []:
            if not isinstance(s, dict):
                continue
            when = s.get("sessdate") or s.get("sessdate_ts") or 0
            log = _own_log(s.get("attendance_log") or s.get("log"), me)
            status = log.get("statusid") or (s.get("statusid") if not s.get("attendance_log") else None)
            rows.append({
                "_t": when,
                "attendance": mod["name"], "course": mod.get("course"), "course_id": mod["course_id"],
                "session_id": s.get("id"),
                "when": fmt_ts(when), "in": rel_ts(when, now),
                "description": html_to_text(s.get("description"), 200) or None,
                "students_can_mark": bool(s.get("studentscanmark")),
                "marked": bool(status),
                "status_id": status or None,
                "past": bool(when) and when < now,
            })
        return rows

    sessions = [row for chunk in _pmap(one, modules) for row in chunk]
    sessions.sort(key=lambda s: s["_t"])
    out: dict[str, Any] = {
        "ok": True, "webservice": True, "activities": modules,
        "sessions": [_compact({k: v for k, v in s.items() if k != "_t"}) for s in sessions],
    }
    if errors:
        out["errors"] = errors
    if warnings:
        out["warnings"] = warnings
    return out


_NOTIFY_PAGE = 50
_NOTIFY_MAX_PAGES = 10


def notifications(client: MoodleClient, days: float = 14, limit: int = 20, unread_only: bool = False,
                  offset: int = 0, author: NameFn | None = None) -> dict:
    """Popup notifications newest first. Pages through Moodle until `limit` matches are found,
    so unread_only does not come back short. author(userid, fullname) renames senders."""
    since = time.time() - days * 86400
    userid = client.userid
    rows: list[dict] = []
    err = None
    skipped = 0
    done = False
    for page in range(_NOTIFY_MAX_PAGES):
        data, err = _try(client, "message_popup_get_popup_notifications",
                         useridto=userid, newestfirst=True, limit=_NOTIFY_PAGE, offset=page * _NOTIFY_PAGE)
        if data is None:
            break
        batch = data.get("notifications") or data.get("notification") or []
        for n in batch:
            t = n.get("timecreated") or 0
            if t and t < since:
                done = True
                break
            if unread_only and n.get("timeread"):
                continue
            if skipped < offset:
                skipped += 1
                continue
            subject = html_to_text(n.get("subject"))
            text = html_to_text(n.get("text") or n.get("fullmessage") or n.get("smallmessage"), 500)
            sender = n.get("userfromfullname")
            uid = n.get("useridfrom")
            if author and sender and uid and int(uid) > 0:
                alias = author(int(uid), sender)
                if alias and alias != sender:
                    subject, text = subject.replace(sender, alias), text.replace(sender, alias)
            rows.append(_compact({
                "id": n.get("id"),
                "when": fmt_ts(t),
                "unread": not n.get("timeread"),
                "subject": subject,
                "text": text or None,
                "component": n.get("component") or n.get("eventtype"),
                "url": redact(n.get("contexturl")) or None,
            }))
            if len(rows) > limit:
                done = True
                break
        if done or len(batch) < _NOTIFY_PAGE:
            break
    more = len(rows) > limit
    rows = rows[:limit]
    unread = None
    count, _cerr = _try(client, "message_popup_get_unread_popup_notification_count", useridto=userid)
    if isinstance(count, int):
        unread = count
    elif count is None:
        counts, _ = _try(client, "core_message_get_unread_conversation_counts", userid=userid)
        if isinstance(counts, dict) and isinstance(counts.get("types"), dict):
            unread = sum(int(v) for v in counts["types"].values() if str(v).isdigit()) or None
    # the list key stays even when empty, like every other tool's result
    out: dict[str, Any] = {"ok": err is None or bool(rows), "notifications": rows}
    if unread is not None:
        out["unread_count"] = unread
    if err and not rows:
        out["error"] = err
    if more:
        out["next_offset"] = offset + len(rows)
    return out
