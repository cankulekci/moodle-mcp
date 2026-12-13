"""Shared MCP app, Moodle client and helpers for the moodle-mcp tools."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from . import config
from .client import MoodleClient, MoodleError
from .util import fmt_ts, html_to_text, nfc

INSTRUCTIONS = """\
Tools for the user's university Moodle (RWTHmoodle by default) via the official
Web Services API with the user's own token. These MCP tools are read-only on Moodle.
Downloads go to local disk and never overwrite or delete files.
Typical flow: list_courses -> course_contents(course_id) -> download_files or
file_new_material (dry_run first, then dry_run=false). Course ids come from
list_courses. Times are local (Europe/Berlin).
Also: course_pages / course_links (HTML pages, Dynexite, Opencast, Zoom, Jupyter),
quiz_status, vpl_status, attendance_status, notifications, calendar (all future events).
Use read_material for PDFs and text files from disk or Moodle.
Help-desk enrolments are hidden unless include_hubs."""

mcp = MCPServer("moodle", instructions=INSTRUCTIONS)

# Every tool sets all four hints explicitly. RO tools leave nothing on disk.
RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)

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
                "  moodle-mcp-token\n"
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
                "`moodle-mcp-token` in their own terminal."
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

_UPDATE_NAMES = {
    "configuration": "geändert/neu", "contentfiles": "Dateien", "introfiles": "Beschreibungsdateien",
    "discussions": "Forenbeiträge", "submissions": "Abgaben", "gradeitems": "Bewertung",
    "outcomes": "Lernziele", "comments": "Kommentare", "ratings": "Bewertungen", "entries": "Einträge",
    "attempts": "Versuche", "responses": "Antworten",
}
