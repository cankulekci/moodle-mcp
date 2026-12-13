"""JSON endpoints for moodle-sync: grades, assignments (+ submitting), forums (+ replying),
and in-app activity views (page, quiz, assignment, forum).

Writes to Moodle happen only in submit() and reply(). moodle-sync calls them only after
prepare_submission() / prepare_reply() passed, `allow_writes = true` is set in sync.toml and
the user confirmed (see sync.write_gate). The prepare_* functions write nothing.
"""

from __future__ import annotations

import html
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .client import MoodleClient, MoodleError
from .util import html_to_text

# --- helpers ---------------------------------------------------------------------

def _grade(html_text: str | None) -> tuple[str | None, str | None]:
    """'<i class="... text-success" title="Erfolgreich"></i>10,00' -> ('10,00', 'passed')."""
    if not html_text or html_text.strip() in ("-", ""):
        return None, None
    state = "passed" if "text-success" in html_text else "failed" if "text-danger" in html_text else None
    text = html_to_text(html_text) or None
    return (None if text == "-" else text), state


def _files(fileareas: list | None) -> list[dict]:
    out = []
    for fa in fileareas or []:
        for f in fa.get("files") or []:
            if f.get("fileurl"):
                out.append({"name": f.get("filename"), "size": f.get("filesize"),
                            "fileurl": f["fileurl"].split("?")[0]})
    return out


def _attachments(items: list | None) -> list[dict]:
    return [{"name": a.get("filename"), "size": a.get("filesize"), "fileurl": (a.get("fileurl") or "").split("?")[0]}
            for a in items or [] if a.get("fileurl")]


# --- grades ----------------------------------------------------------------------

def grades(client: MoodleClient, course_ids: list[int]) -> dict:
    res = client.call("gradereport_overview_get_course_grades")
    overview = {g["courseid"]: g for g in res.get("grades", [])}

    def items(cid: int) -> list[dict]:
        try:
            r = client.call("gradereport_user_get_grade_items", courseid=cid, userid=client.userid)
        except MoodleError:
            return []
        out = []
        for ug in r.get("usergrades", []):
            for gi in ug.get("gradeitems", []):
                g, state = _grade(gi.get("gradeformatted"))
                pct, _ = _grade(gi.get("percentageformatted"))
                rng, _ = _grade(gi.get("rangeformatted"))
                out.append({
                    "id": gi.get("id"),
                    "name": html_to_text(gi.get("itemname"))
                    or ("Course total" if gi.get("itemtype") == "course" else gi.get("itemtype")),
                    "type": gi.get("itemmodule") or gi.get("itemtype"), "category": gi.get("itemtype") == "category",
                    "total": gi.get("itemtype") == "course",
                    "grade": g, "result": state, "percentage": pct, "range": rng,
                    "feedback": html_to_text(gi.get("feedback"), 1500) or None,
                    "graded": gi.get("gradedategraded"), "cmid": gi.get("cmid"),
                })
        return out

    with ThreadPoolExecutor(max_workers=6) as pool:
        all_items = dict(zip(course_ids, pool.map(items, course_ids), strict=True))
    courses = []
    for cid in course_ids:
        its = all_items.get(cid, [])
        g, _ = _grade((overview.get(cid) or {}).get("grade"))
        graded = [i for i in its if i["grade"] and not i["total"] and not i["category"]]
        courses.append({"course_id": cid, "total": g, "graded_items": len(graded), "items": its})
    return {"ok": True, "errors": [], "courses": courses}


# --- assignments -------------------------------------------------------------------

def _status(client: MoodleClient, aid: int) -> dict:
    st = client.call("mod_assign_get_submission_status", assignid=aid)
    last = st.get("lastattempt") or {}
    sub = last.get("submission") or last.get("teamsubmission") or {}
    files, text = [], None
    for p in sub.get("plugins") or []:
        if p.get("type") == "file":
            files += _files(p.get("fileareas"))
        for ef in p.get("editorfields") or []:
            if ef.get("text"):
                text = html_to_text(ef["text"], 4000)
    fb = st.get("feedback") or {}
    comments, fb_files = [], []
    for p in fb.get("plugins") or []:
        for ef in p.get("editorfields") or []:
            if ef.get("text"):
                comments.append(html_to_text(ef["text"], 3000))
        fb_files += _files(p.get("fileareas"))
    grade, state = _grade(fb.get("gradefordisplay"))
    return {
        "status": sub.get("status") or "new",  # new / draft / submitted / reopened
        "submitted_at": sub.get("timemodified") if sub.get("status") == "submitted" else None,
        "grading_status": last.get("gradingstatus"), "graded": bool(last.get("graded")),
        "can_edit": bool(last.get("canedit")), "can_submit": bool(last.get("cansubmit")),
        "locked": bool(last.get("locked")), "enabled": bool(last.get("submissionsenabled", True)),
        "extension_due": last.get("extensionduedate") or None,
        "files": files, "online_text": text,
        "grade": grade, "grade_result": state, "graded_at": fb.get("gradeddate") or None,
        "feedback": comments, "feedback_files": fb_files,
    }


def _config(a: dict) -> dict:
    cfg = {(c["plugin"], c["name"]): c["value"] for c in a.get("configs", []) if c.get("subtype") == "assignsubmission"}
    return {
        "files_enabled": cfg.get(("file", "enabled")) == "1",
        "max_files": int(cfg.get(("file", "maxfilesubmissions"), "0") or 0),
        "max_bytes": int(cfg.get(("file", "maxsubmissionsizebytes"), "0") or 0),
        "file_types": [t for t in (cfg.get(("file", "filetypeslist")) or "").replace(";", ",").split(",") if t.strip()],
        "text_enabled": cfg.get(("onlinetext", "enabled")) == "1",
        "drafts": bool(a.get("submissiondrafts")),
        "statement": html_to_text(a.get("submissionstatement")) if a.get("requiresubmissionstatement") else None,
        "team": bool(a.get("teamsubmission")),
    }


def assignments(client: MoodleClient, course_ids: list[int]) -> dict:
    if not course_ids:  # Moodle reads an empty list as "all courses ever enrolled in"
        return {"ok": True, "errors": [], "assignments": []}
    res = client.call("mod_assign_get_assignments", courseids=course_ids)
    rows = [(course, a) for course in res.get("courses", []) for a in course.get("assignments", [])]

    def row(pair):
        course, a = pair
        try:
            st = _status(client, a["id"]) if not a.get("nosubmissions") else None
        except MoodleError:
            st = None
        return {
            "id": a["id"], "cmid": a.get("cmid"), "course_id": course["id"], "name": html_to_text(a.get("name")),
            "due": a.get("duedate") or None, "cutoff": a.get("cutoffdate") or None,
            "opens": a.get("allowsubmissionsfromdate") or None,
            "no_submission": bool(a.get("nosubmissions")),
            "attachments": len(a.get("introattachments") or []),
            "status": st,
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        out = list(pool.map(row, rows))
    return {"ok": True, "errors": [], "assignments": out}


def assignment(client: MoodleClient, aid: int, course_ids: list[int]) -> dict:
    res = client.call("mod_assign_get_assignments", courseids=course_ids)
    for course in res.get("courses", []):
        for a in course.get("assignments", []):
            if a["id"] == aid:
                return {
                    "ok": True, "errors": [],
                    "assignment": {
                        "id": a["id"], "cmid": a.get("cmid"), "course_id": course["id"],
                        "name": html_to_text(a.get("name")),
                        "intro": html_to_text(a.get("intro"), 12000),
                        "instructions": html_to_text(a.get("activity"), 8000) or None,
                        "attachments": _attachments(a.get("introattachments")),
                        "due": a.get("duedate") or None, "cutoff": a.get("cutoffdate") or None,
                        "opens": a.get("allowsubmissionsfromdate") or None,
                        "grading_due": a.get("gradingduedate") or None,
                        "max_grade": a.get("grade") if (a.get("grade") or 0) > 0 else None,
                        "no_submission": bool(a.get("nosubmissions")),
                        "config": _config(a),
                        "status": None if a.get("nosubmissions") else _status(client, a["id"]),
                    },
                }
    return {"ok": False, "errors": [f"assignment {aid} not found in your courses"]}


def _paragraphs(text: str) -> str:
    return "<p>" + html.escape(text).replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"


def _type_ok(path: Path, types: list[str]) -> bool:
    """Checks the extension when the assignment lists plain extensions. Moodle type groups
    ("document", "image", ...) cannot be checked here and are left to Moodle."""
    exts = [t.strip().lower() for t in types if t.strip()]
    if not exts or any(not t.startswith(".") for t in exts):
        return True
    return path.suffix.lower() in exts


def _prepare(client: MoodleClient, aid: int, files: list[str], text: str | None, final: bool,
             accept_statement: bool, course_ids: list[int]) -> tuple[dict | None, dict, list[Path], dict]:
    """Everything that can be checked before anything is uploaded.
    Returns (error result or None, assignment config, file paths, preview)."""
    paths = [Path(f).expanduser() for f in files]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        return {"ok": False, "errors": [f"file not found: {m}" for m in missing]}, {}, [], {}
    detail = assignment(client, aid, course_ids)
    if not detail.get("ok"):
        return detail, {}, [], {}
    a = detail["assignment"]
    cfg = a["config"]
    status = a.get("status") or {}
    errors = []
    if a.get("no_submission"):
        errors.append("this assignment takes no submissions on Moodle")
    if status and not status.get("can_edit", True):
        errors.append("Moodle does not allow changing this submission now (closed, locked or already submitted)")
    if paths and not cfg["files_enabled"]:
        errors.append("this assignment does not accept file submissions")
    if text is not None and not cfg["text_enabled"]:
        errors.append("this assignment does not accept online text")
    if text is not None and not text.strip():
        errors.append("the online text is empty")
    if cfg["max_files"] and len(paths) > cfg["max_files"]:
        errors.append(f"at most {cfg['max_files']} file(s) allowed")
    for p in paths:
        if cfg["max_bytes"] and p.stat().st_size > cfg["max_bytes"]:
            errors.append(f"{p.name} is larger than the limit of {cfg['max_bytes']} bytes")
        if not _type_ok(p, cfg["file_types"]):
            errors.append(f"{p.name}: allowed types are {', '.join(cfg['file_types'])}")
    if not paths and text is None:
        errors.append("nothing to submit")
    if final and cfg["drafts"] and cfg["statement"] and not accept_statement:
        errors.append("accept the submission statement first (--accept-statement)")
    preview = {
        "action": "submit", "assignment_id": aid, "assignment": a.get("name"), "course_id": a.get("course_id"),
        "due": a.get("due"), "files": [{"name": p.name, "size": p.stat().st_size} for p in paths],
        "text_chars": len(text) if text else 0,
        "replaces": [f.get("name") for f in status.get("files") or []],
        "submit_for_grading": bool(final and cfg["drafts"]),
        "statement": cfg["statement"], "statement_accepted": bool(accept_statement) if cfg["statement"] else None,
    }
    if errors:
        return {"ok": False, "errors": errors, "preview": preview}, cfg, paths, preview
    return None, cfg, paths, preview


def prepare_submission(client: MoodleClient, aid: int, files: list[str], text: str | None, final: bool,
                       accept_statement: bool, course_ids: list[int]) -> dict:
    """Checks a submission and describes it. Writes nothing."""
    err, _cfg, _paths, preview = _prepare(client, aid, files, text, final, accept_statement, course_ids)
    return err or {"ok": True, "errors": [], "preview": preview}


def submit(client: MoodleClient, aid: int, files: list[str], text: str | None, final: bool,
           accept_statement: bool, course_ids: list[int]) -> dict:
    """Upload files to a draft area and save them as the submission (replaces the current submission files)."""
    err, cfg, paths, _preview = _prepare(client, aid, files, text, final, accept_statement, course_ids)
    if err:
        return err
    plugindata: dict = {}
    if paths:
        plugindata["files_filemanager"] = client.upload_draft(paths)
    if text is not None:
        plugindata["onlinetext_editor"] = {"text": _paragraphs(text), "format": 1, "itemid": 0}
    warnings = client.call("mod_assign_save_submission", assignmentid=aid, plugindata=plugindata) or []
    if warnings:
        return {"ok": False, "errors": [html_to_text(w.get("item", "") + " " + w.get("message", "")) for w in warnings]}
    if final and cfg["drafts"]:
        w2 = client.call("mod_assign_submit_for_grading", assignmentid=aid,
                         acceptsubmissionstatement=bool(accept_statement)) or []
        if w2:
            return {"ok": False, "errors": [html_to_text(w.get("message", "")) for w in w2]}
    return {"ok": True, "errors": [], "status": _status(client, aid)}


# --- forums --------------------------------------------------------------------------

def forums(client: MoodleClient, course_id: int) -> dict:
    out = []
    for f in client.call("mod_forum_get_forums_by_courses", courseids=[course_id]):
        out.append({"id": f["id"], "cmid": f.get("cmid"), "name": html_to_text(f.get("name")), "type": f.get("type"),
                    "intro": html_to_text(f.get("intro"), 400) or None, "discussions": f.get("numdiscussions")})
    return {"ok": True, "errors": [], "forums": out}


def discussions(client: MoodleClient, forum_id: int, page: int = 0) -> dict:
    res = client.call("mod_forum_get_forum_discussions", forumid=forum_id, sortorder=-1, page=page, perpage=40)
    out = []
    for d in res.get("discussions", []):
        out.append({
            "id": d.get("discussion"), "first_post": d.get("id"), "subject": html_to_text(d.get("subject") or d.get("name")),
            "author": d.get("userfullname"), "created": d.get("created"), "modified": d.get("timemodified"),
            "replies": d.get("numreplies") or 0, "unread": d.get("numunread") or 0, "pinned": bool(d.get("pinned")),
            "locked": bool(d.get("locked")), "can_reply": bool(d.get("canreply", True)),
            "preview": html_to_text(d.get("message"), 300),
        })
    return {"ok": True, "errors": [], "discussions": out}


def prepare_reply(client: MoodleClient, post_id: int, subject: str, message: str) -> dict:
    """Checks a forum reply and describes it. Writes nothing."""
    preview: dict = {"action": "reply", "post_id": post_id, "subject": subject, "chars": len(message or ""),
                     "message": (message or "")[:500]}
    if not (message or "").strip():
        return {"ok": False, "errors": ["the message is empty"], "preview": preview}
    try:
        post = client.call("mod_forum_get_discussion_post", postid=post_id).get("post") or {}
    except MoodleError:
        post = {}
    if post:
        preview["in_reply_to"] = html_to_text(post.get("subject"))
        if (post.get("capabilities") or {}).get("reply") is False:
            return {"ok": False, "errors": ["you cannot reply to this post"], "preview": preview}
    return {"ok": True, "errors": [], "preview": preview}


def reply(client: MoodleClient, post_id: int, subject: str, message: str) -> dict:
    pre = prepare_reply(client, post_id, subject, message)
    if not pre["ok"]:
        return pre
    res = client.call("mod_forum_add_discussion_post", postid=post_id, subject=subject, message=_paragraphs(message),
                      messageformat=1)
    return {"ok": True, "errors": [], "post_id": res.get("postid")}


# --- activities ----------------------------------------------------------------------

def activity(client: MoodleClient, cmid: int, course_id: int, kind: str, course_ids: list[int]) -> dict:
    if kind == "page":
        for p in client.call("mod_page_get_pages_by_courses", courseids=[course_id]).get("pages", []):
            if p.get("coursemodule") == cmid:
                return {"ok": True, "errors": [], "kind": "page", "page": {
                    "name": html_to_text(p.get("name")), "intro": html_to_text(p.get("intro"), 2000) or None,
                    "content": html_to_text(p.get("content"), 30000), "modified": p.get("timemodified")}}
    elif kind == "quiz":
        for q in client.call("mod_quiz_get_quizzes_by_courses", courseids=[course_id]).get("quizzes", []):
            if q.get("coursemodule") == cmid:
                attempts = client.call("mod_quiz_get_user_attempts", quizid=q["id"], status="all").get("attempts", [])
                best = client.call("mod_quiz_get_user_best_grade", quizid=q["id"])
                return {"ok": True, "errors": [], "kind": "quiz", "quiz": {
                    "id": q["id"], "name": html_to_text(q.get("name")), "intro": html_to_text(q.get("intro"), 4000) or None,
                    "opens": q.get("timeopen") or None, "closes": q.get("timeclose") or None,
                    "time_limit": q.get("timelimit") or None, "attempts_allowed": q.get("attempts") or 0,
                    "max_grade": q.get("grade"),
                    "best_grade": round(best["grade"], 2) if best.get("hasgrade") and best.get("grade") is not None else None,
                    "attempts": [{"number": a.get("attempt"), "state": a.get("state"), "started": a.get("timestart"),
                                  "finished": a.get("timefinish") or None,
                                  "score": round(a["sumgrades"], 2) if a.get("sumgrades") is not None else None}
                                 for a in attempts],
                    "max_score": q.get("sumgrades")}}
    elif kind == "assign":
        for course in client.call("mod_assign_get_assignments", courseids=[course_id]).get("courses", []):
            for a in course.get("assignments", []):
                if a.get("cmid") == cmid:
                    return {"ok": True, "errors": [], "kind": "assign", "assignment_id": a["id"]}
    elif kind == "forum":
        for f in client.call("mod_forum_get_forums_by_courses", courseids=[course_id]):
            if f.get("cmid") == cmid:
                return {"ok": True, "errors": [], "kind": "forum", "forum_id": f["id"], "name": html_to_text(f.get("name"))}
    return {"ok": False, "errors": [f"{kind} {cmid} not found"]}
