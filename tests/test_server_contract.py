"""The MCP surface: tool list, annotations, error mapping, JSON output, privacy of names."""

import asyncio
import json
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from moodle_mcp import activities, app, tools_calendar, tools_courses
from moodle_mcp.client import MoodleError
from moodle_mcp.server import mcp

EXPECTED = {
    "assignment_details", "attendance_status", "calendar", "course_contents", "course_links", "course_pages",
    "course_progress", "download_attachments", "download_files", "export_calendar", "file_new_material",
    "forum_discussion", "grade_changes", "grades", "list_assignments", "list_courses", "my_groups",
    "notifications", "overview", "quiz_status", "read_material", "recent_posts", "search",
    "upcoming_deadlines", "vpl_status", "whats_new", "whoami",
}
WRITES_LOCAL = {"download_files", "download_attachments", "file_new_material", "export_calendar", "grade_changes"}


def tools():
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def test_tool_list_and_hints():
    listed = tools()
    assert set(listed) == EXPECTED
    for name, t in listed.items():
        a = t.annotations
        assert None not in (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint), name
        assert a.destructive_hint is False, name  # nothing deletes or overwrites
        assert a.read_only_hint is (name not in WRITES_LOCAL), name
        assert t.description and len(t.description) > 40, name
        # one compact JSON text block: no outputSchema in every session's tool list (see CONTRIBUTING)
        assert t.output_schema is None, name


def test_course_parameter_takes_ids_and_names():
    schema = tools()["course_contents"].input_schema["properties"]["course_id"]
    kinds = {s.get("type") for s in schema.get("anyOf", [schema])}
    assert {"integer", "string"} <= kinds


class FakeClient:
    base_url = "https://moodle.example.org"
    userid = 7

    def __init__(self, answers):
        self.answers = answers

    def call(self, fn, **kw):
        a = self.answers[fn]
        if isinstance(a, Exception):
            raise a
        return a


def test_no_token_gives_setup_hint():
    with pytest.raises(ToolError) as e:
        asyncio.run(mcp.call_tool("list_courses", {}))
    assert "moodle-mcp-token" in str(e.value) and "Never ask" in str(e.value)


def test_moodle_errors_become_readable_tool_errors(monkeypatch):
    fake = FakeClient({"core_enrol_get_users_courses": MoodleError("Invalid token", "invalidtoken")})
    monkeypatch.setattr(app, "client", lambda: fake)
    monkeypatch.setattr(tools_courses, "client", lambda: fake)
    with pytest.raises(ToolError) as e:
        asyncio.run(mcp.call_tool("list_courses", {}))
    assert "Invalid token" in str(e.value) and "moodle-mcp-token" in str(e.value)
    with pytest.raises(ToolError):
        asyncio.run(mcp.call_tool("list_courses", {"limit": 0}))


def test_results_are_compact_utf8_json(monkeypatch):
    now = time.time()
    fake = FakeClient({"core_enrol_get_users_courses": [
        {"id": 3, "shortname": "Prüfung", "fullname": "Übung & Prüfung", "startdate": now - 86400, "enddate": now + 86400}]})
    monkeypatch.setattr(app, "client", lambda: fake)
    monkeypatch.setattr(tools_courses, "client", lambda: fake)
    res = asyncio.run(mcp.call_tool("list_courses", {}))
    text = res.content[0].text
    assert '"fullname":"Übung & Prüfung"' in text and ": " not in text
    assert json.loads(text)["courses"][0]["id"] == 3
    # the payload goes out once: one text block, no structuredContent copy of it
    assert len(res.content) == 1 and res.structured_content is None and not res.is_error
    wire = res.model_dump(by_alias=True, exclude_none=True)
    assert "structuredContent" not in wire and wire["content"][0]["type"] == "text"


def test_every_tool_returns_a_json_object():
    """Tools return a dict, so the text block is always one JSON object clients can parse."""
    import inspect

    from moodle_mcp import tools_coursework, tools_overview

    seen = set()
    for module in (tools_calendar, tools_courses, tools_coursework, tools_overview):
        for name, fn in vars(module).items():
            if name in EXPECTED and inspect.isfunction(fn):
                assert inspect.signature(fn).return_annotation in (dict, "dict"), name
                seen.add(name)
    assert seen == EXPECTED
    assert app.to_result({"a": [1, 2], "p": app.Path("x")}).content[0].text == '{"a":[1,2],"p":"x"}'


def test_course_names_resolve(monkeypatch):
    now = time.time()
    courses = [
        {"id": 1, "shortname": "GdI 3", "fullname": "Grundgebiete der Informatik 3", "enddate": now + 9e5},
        {"id": 2, "shortname": "HM 1", "fullname": "Höhere Mathematik 1", "enddate": now + 9e5},
        {"id": 3, "shortname": "HM 2", "fullname": "Höhere Mathematik 2", "enddate": now + 9e5},
    ]
    monkeypatch.setattr(app, "_courses_raw", lambda: courses)
    assert app.resolve_course("informatik") == 1
    assert app.resolve_course("hoehere mathematik 1") == 2
    assert app.resolve_course("42") == 42 and app.resolve_course(None) is None
    with pytest.raises(ToolError) as e:
        app.resolve_course("mathematik")
    assert "2: HM 1" in str(e.value) and "3: HM 2" in str(e.value)
    with pytest.raises(ToolError):
        app.resolve_course("chemie")


def test_other_students_become_participants(monkeypatch):
    monkeypatch.setattr(app, "client", lambda: FakeClient({}))
    monkeypatch.setattr(app, "staff_ids", lambda ids: {3})
    authors = app.Authors([1])
    assert authors.name(7, "Me") == "Me (you)"
    assert authors.name(3, "Prof. X") == "Prof. X"
    assert authors.name(9, "Anna") == "Participant 1"
    assert authors.name(10, "Ben") == "Participant 2"
    assert authors.name(9, "Anna") == "Participant 1"
    assert authors.name(11, "Tutor", announcement=True) == "Tutor"


ROWS = [
    {"filename": "blatt1.pdf", "filepath": "/", "filesize": 10, "mimetype": "application/pdf", "fileurl": "u1",
     "cmid": 5, "source": "course"},
    {"filename": "blatt10.pdf", "filepath": "/", "filesize": 10, "mimetype": "application/pdf", "fileurl": "u2",
     "cmid": 6, "source": "course"},
    {"filename": "vorlesung.mp4", "filepath": "/", "filesize": 10, "mimetype": "video/mp4", "fileurl": "u3",
     "cmid": 7, "source": "course"},
    {"filename": "riesig.pdf", "filepath": "/", "filesize": 200 << 20, "mimetype": "application/pdf",
     "fileurl": "u4", "cmid": 8, "source": "course"},
]


def test_read_material_picks_one_file_and_checks_before_download(monkeypatch):
    monkeypatch.setattr(tools_courses, "_moodle_files", lambda *a: list(ROWS))

    def no_download():
        raise AssertionError("must not download")

    monkeypatch.setattr(tools_courses, "client", no_download)
    with pytest.raises(ToolError) as e:
        tools_courses.read_material(course_id=1, filename="blatt1")
    assert "cmid 5" in str(e.value) and "cmid 6" in str(e.value)
    with pytest.raises(ToolError) as e:
        tools_courses.read_material(course_id=1, filename="vorlesung.mp4")
    assert "download_files" in str(e.value)
    with pytest.raises(ToolError) as e:
        tools_courses.read_material(course_id=1, filename="riesig.pdf")
    assert "max_mb" in str(e.value)


def test_read_material_leaves_nothing_on_disk(monkeypatch):
    class Downloader:
        def download_to_temp(self, fileurl, tmp_dir, max_bytes=None):
            p = tmp_dir / "dl.part"
            p.write_text("Blatt 3: Aufgabe 1")
            return p, p.stat().st_size, "x"

    seen = []
    real = tools_courses.extract_text

    def spy(path, max_chars, **kw):
        seen.append(path)
        return real(path, max_chars, **kw)

    rows = [{"filename": "blatt3.txt", "filepath": "/", "filesize": 18, "mimetype": "text/plain", "fileurl": "u",
             "cmid": 5, "source": "course"}]
    monkeypatch.setattr(tools_courses, "_moodle_files", lambda *a: rows)
    monkeypatch.setattr(tools_courses, "client", lambda: Downloader())
    monkeypatch.setattr(tools_courses, "extract_text", spy)
    out = tools_courses.read_material(course_id=1, filename="blatt3.txt")
    assert out["text"] == "Blatt 3: Aufgabe 1" and out["filename"] == "blatt3.txt" and "path" not in out
    assert seen and not seen[0].exists() and not seen[0].parent.exists()


class Moodle:
    base_url = "https://moodle.example.org"
    userid = 7

    def __init__(self, answers, functions=None):
        self.answers = answers
        self.functions = set(functions if functions is not None else answers)

    def has_function(self, name):
        return name in self.functions

    def call(self, fn, **kw):
        a = self.answers[fn]
        if isinstance(a, Exception):
            raise a
        return a(**kw) if callable(a) else a


NOW = int(time.time())
COURSES = [{"id": 1, "shortname": "GdI", "fullname": "Grundgebiete", "enddate": NOW + 86400 * 90}]


def test_quiz_state_unknown_and_closed_window():
    fake = Moodle({
        "core_enrol_get_users_courses": COURSES,
        "mod_quiz_get_quizzes_by_courses": {"quizzes": [
            {"id": 1, "coursemodule": 10, "course": 1, "name": "Late", "timeclose": NOW - 60},
            {"id": 2, "coursemodule": 11, "course": 1, "name": "Broken", "timeclose": NOW + 600},
        ]},
        "mod_quiz_get_user_attempts": lambda quizid, status: (
            {"attempts": []} if quizid == 1 else (_ for _ in ()).throw(MoodleError("boom"))),
        "mod_quiz_get_user_best_grade": {"hasgrade": False},
    })
    rows = {q["name"]: q for q in activities.quiz_status(fake)["quizzes"]}
    assert rows["Broken"]["state"] == "unknown" and "attempts" not in rows["Broken"]
    assert rows["Late"]["window_open"] is False and rows["Late"]["window_closed"] is True
    assert rows["Late"]["state"] == "never"
    pending = activities.quiz_status(fake, only_pending=True)["quizzes"]
    assert [q["name"] for q in pending] == ["Broken"]


def test_attendance_shows_only_my_own_record():
    assert activities._own_log([{"studentid": 9, "statusid": 1}, {"studentid": 7, "statusid": 4}], 7) == \
        {"studentid": 7, "statusid": 4}
    assert activities._own_log([{"studentid": 9, "statusid": 1}, {"studentid": 8, "statusid": 2}], 7) == {}
    assert activities._own_log([{"statusid": 3}], 7) == {"statusid": 3}
    assert activities._own_log({"studentid": 7, "statusid": 5}, 7)["statusid"] == 5


def test_notifications_page_through_and_rename_senders():
    batch = [{"id": i, "timecreated": NOW - i * 60, "timeread": None if i % 2 else NOW,
              "subject": f"Anna posted {i}", "text": "Anna wrote", "userfromfullname": "Anna", "useridfrom": 9,
              "contexturl": "https://moodle.example.org/mod/forum/discuss.php?d=1&token=secret"}
             for i in range(130)]

    def page(useridto, newestfirst, limit, offset):
        return {"notifications": batch[offset: offset + limit]}

    fake = Moodle({"message_popup_get_popup_notifications": page,
                   "message_popup_get_unread_popup_notification_count": 65})
    res = activities.notifications(fake, days=30, limit=60, unread_only=True,
                                   author=lambda uid, name: "Participant 1")
    assert len(res["notifications"]) == 60 and res["unread_count"] == 65 and res["next_offset"] == 60
    assert all(n["unread"] for n in res["notifications"])
    assert "Anna" not in json.dumps(res) and "secret" not in json.dumps(res)
    rest = activities.notifications(fake, days=30, limit=60, unread_only=True, offset=60)
    assert len(rest["notifications"]) == 5 and "next_offset" not in rest
    empty = activities.notifications(Moodle({"message_popup_get_popup_notifications": {"notifications": []},
                                             "message_popup_get_unread_popup_notification_count": 0}))
    assert empty["notifications"] == [] and empty["unread_count"] == 0


def test_calendar_course_filter_drops_personal_events(monkeypatch):
    events = [
        {"id": 1, "name": "Abgabe Blatt 3", "timesort": NOW + 3600, "courseid": 1, "modulename": "assign", "instance": 4},
        {"id": 2, "name": "Zahnarzt", "timestart": NOW + 7200, "courseid": 0, "eventtype": "user"},
    ]
    monkeypatch.setattr(tools_calendar, "_course_names", lambda: {1: "GdI"})
    monkeypatch.setattr(tools_calendar, "course_ids_for", lambda ref: [1])
    monkeypatch.setattr(tools_calendar, "action_events", lambda call, s, e, cid=None: events[:1])
    monkeypatch.setattr(tools_calendar, "calendar_events", lambda call, s, e, cids: events[1:])
    rows, warnings = tools_calendar._collect(NOW, NOW + 86400, 1, True, add_assignments=False)
    assert [r["name"] for r in rows] == ["Abgabe Blatt 3"] and warnings == []
    rows, _ = tools_calendar._collect(NOW, NOW + 86400, None, True, add_assignments=False)
    assert [r["name"] for r in rows] == ["Abgabe Blatt 3", "Zahnarzt"]

    def broken(*a, **kw):
        raise MoodleError("down", "httperror")

    monkeypatch.setattr(tools_calendar, "calendar_events", broken)
    rows, warnings = tools_calendar._collect(NOW, NOW + 86400, None, True, add_assignments=False)
    assert len(rows) == 1 and "down" in warnings[0]


def test_ics_is_valid_and_stable():
    rows = [{"_t": 1797375540, "_id": 5, "_dur": 5400, "_mod": 1797000000, "course": "GdI",
             "name": "Klausur; Teil 1, Raum " + "Ü" * 60, "description": "Line 1\nLine 2", "type": "course",
             "url": "https://moodle.example.org/x"}]
    ics = tools_calendar.build_ics(rows, "moodle.example.org")
    assert ics == tools_calendar.build_ics(rows, "moodle.example.org")
    lines = ics.split("\r\n")
    assert lines[0] == "BEGIN:VCALENDAR" and ics.endswith("END:VCALENDAR\r\n")
    assert all(len(line.encode()) <= 75 for line in lines)
    assert "UID:moodle-5@moodle.example.org" in lines and "DTSTART:20261215T225900Z" in lines
    assert "DTEND:20261216T002900Z" in lines
    unfolded = ics.replace("\r\n ", "")
    assert "SUMMARY:GdI: Klausur\\; Teil 1\\, Raum Ü" in unfolded and "DESCRIPTION:Line 1\\nLine 2" in unfolded


def test_docs_match_the_package():
    import re
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    page = (root / "docs" / "index.html").read_text(encoding="utf-8")
    assert set(re.findall(r"\bv(\d+\.\d+\.\d+)\b", page)) == {version}
    assert f"## [{version}]" in (root / "CHANGELOG.md").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    missing = [name for name in EXPECTED if f"`{name}" not in readme]
    assert not missing, f"README does not list {missing}"


def test_server_reports_its_version():
    from moodle_mcp.client import VERSION

    assert mcp.version == VERSION and VERSION != "unknown"
