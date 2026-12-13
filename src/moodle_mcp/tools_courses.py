"""Courses, contents, downloads, filing, pages, links and reading files."""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from . import config
from .app import _call, _course_names, _courses_raw, _resolve_dir, _UPDATE_NAMES, client, mcp, RO, WRITE_LOCAL
from .client import MoodleError, place_unless_identical
from .extract import extract_text
from .filing import build_plan, execute_plan, Manifest
from .hubs import is_hub
from .notes import link_kind, links_for_tool, pages_for_tool, sync_notes
from .util import fmt_ts, html_to_text, nfc, safe_name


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
    saved, skipped, errors = [], [], []
    # Temp downloads live in a directory that is removed on exit; files at dest are never touched.
    with tempfile.TemporaryDirectory(prefix="dl-", dir=config.cache_dir()) as tmp_name:
        tmp_dir = Path(tmp_name)
        _download_modules(c, data, dest_root, tmp_dir, wanted_mods, wanted_secs, everything, flat,
                          include_videos, max_file_mb, saved, skipped, errors)
    if not (saved or skipped or errors):
        raise ToolError("Nothing matched: check module_ids/sections with course_contents.")
    return {"dest_dir": str(dest_root), "saved": saved, "skipped": skipped, "errors": errors}


def _download_modules(c, data, dest_root, tmp_dir, wanted_mods, wanted_secs, everything, flat,
                      include_videos, max_file_mb, saved, skipped, errors) -> None:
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
                final = place_unless_identical(tmp, dest, size, digest)
                if final is None:
                    skipped.append({"file": str(dest), "reason": "identical file exists"})
                    continue
                saved.append({"path": str(final), "size": size, **({"note": "renamed, a different file existed"} if final != dest else {})})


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
def read_material(
    path: str | None = None,
    course_id: int | None = None,
    filename: str | None = None,
    cmid: int | None = None,
    max_chars: int = 12000,
) -> dict:
    """Read a course file as text so you can work from it without opening it.

    Pass path (a file already on disk, absolute or under ~/Downloads/Ders) or course_id plus
    filename or cmid (read from a temporary copy that is deleted afterwards; use
    download_files to keep the file). PDF and plain text.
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
    with tempfile.TemporaryDirectory(prefix="read-") as tmp_dir:
        try:
            tmp, _size, _digest = client().download_to_temp(match["fileurl"], Path(tmp_dir))
        except MoodleError as e:
            raise ToolError(str(e)) from None
        result = extract_text(tmp, max_chars, name=match.get("filename"))
    result.pop("path", None)
    result["filename"] = nfc(match.get("filename") or "")
    result["course_id"] = course_id
    return result
