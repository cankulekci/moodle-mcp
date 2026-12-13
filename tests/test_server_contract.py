"""The MCP surface: tool list, annotations, error mapping, JSON output, privacy of names."""

import asyncio
import hashlib
import json
import time
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from moodle_mcp import activities, app, tools_calendar, tools_courses, tools_coursework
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
        # saving a file again adds nothing (test_repeating_a_local_write_adds_nothing); only
        # grade_changes answers differently the second time, because it moves its snapshot on
        assert a.idempotent_hint is (name != "grade_changes"), name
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


def test_a_reply_to_an_announcement_is_not_named(monkeypatch):
    thread = {"courseid": 1, "forumid": 20, "posts": [
        {"id": 1, "subject": "Klausurtermin", "message": "<p>Am 12.2.</p>", "timecreated": NOW - 60, "parentid": None,
         "author": {"id": 11, "fullname": "Tutor Tom"}},
        {"id": 2, "subject": "Re: Klausurtermin", "message": "<p>Danke!</p>", "timecreated": NOW, "parentid": 1,
         "author": {"id": 12, "fullname": "Anna Student"}},
    ]}
    fake = FakeClient({"mod_forum_get_discussion_posts": thread,
                       "mod_forum_get_forums_by_courses": [{"id": 20, "type": "news"}]})
    monkeypatch.setattr(app, "client", lambda: fake)
    monkeypatch.setattr(app, "staff_ids", lambda ids: set())
    monkeypatch.setattr(tools_coursework, "_call", lambda fn, **kw: fake.call(fn, **kw))
    posts = tools_coursework.forum_discussion(discussion_id=3)["posts"]
    assert [p["author"] for p in posts] == ["Tutor Tom", "Participant 1"] and "Anna" not in json.dumps(posts)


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


def test_deadlines_carry_the_submission_state(monkeypatch):
    def due(event_id, name, t, instance):
        return {"id": event_id, "name": name, "timesort": t, "timestart": t, "courseid": 1, "modulename": "assign",
                "instance": instance, "eventtype": "due"}

    # Moodle's action events name the activity by its cmid, the older calendar events by the assignment id
    action = [due(1, "Blatt 3", NOW - 7200, 104), due(2, "Blatt 4", NOW - 3600, 105), due(3, "Blatt 5", NOW + 3600, 106),
              due(6, "Altes Blatt", NOW + 9000, 999),  # not among the assignments Moodle lists for these courses
              {"id": 4, "name": "Quiz 1", "timesort": NOW + 7200, "courseid": 1, "modulename": "quiz", "instance": 104,
               "eventtype": "close"}]
    legacy = [due(5, "Blatt 6", NOW + 4000, 8), due(1, "Blatt 3", NOW - 7200, 4)]
    sheets = [{"id": 4, "cmid": 104, "name": "Blatt 3", "duedate": NOW - 9000},  # the event carries my own, later date
              {"id": 5, "cmid": 105}, {"id": 6, "cmid": 106}, {"id": 8, "cmid": 108},
              {"id": 7, "cmid": 107, "name": "Testat", "duedate": NOW + 5400, "nosubmissions": 1}]  # no event at all
    states = {
        4: {"lastattempt": {"submission": {"status": "submitted", "timemodified": NOW - 86400}, "gradingstatus": "graded"}},
        5: {"lastattempt": {"extensionduedate": NOW + 86400}},  # nothing handed in, but a later date of my own
        6: MoodleError("no access", "accessexception"),
        8: {"lastattempt": {"submission": {"status": "draft"}}},
    }
    asked = []

    def status(assign_id):
        asked.append(assign_id)
        if isinstance(states[assign_id], Exception):
            raise states[assign_id]
        return states[assign_id]

    monkeypatch.setattr(tools_calendar, "_course_names", lambda: {1: "GdI"})
    monkeypatch.setattr(tools_calendar, "course_ids_for", lambda ref: [1])
    monkeypatch.setattr(tools_calendar, "action_events", lambda call, s, e, cid=None: action)
    monkeypatch.setattr(tools_calendar, "calendar_events", lambda call, s, e, cids: legacy)
    monkeypatch.setattr(tools_calendar, "_all_assignments", lambda cids: [({"id": 1}, a) for a in sheets])
    monkeypatch.setattr(tools_calendar, "client", lambda: FakeClient({}))
    monkeypatch.setattr(tools_calendar, "submission_status", status)
    res = tools_calendar.upcoming_deadlines(include_overdue_days=1)
    # one row per assignment: the event's, or the assignment's own due date when there is no event
    assert [e["name"] for e in res["events"]] == ["Blatt 3", "Blatt 4", "Blatt 5", "Blatt 6", "Testat", "Quiz 1", "Altes Blatt"]
    by_name = {e["name"]: e for e in res["events"]}
    done, extended, unknown = by_name["Blatt 3"], by_name["Blatt 4"], by_name["Blatt 5"]
    assert done["submission_status"] == "submitted" and done["grading_status"] == "graded" and "overdue" not in done
    assert done["assignment_id"] == 4 and done["submitted_at"]
    assert extended["submission_status"] == "new" and extended["extension_due"] and "overdue" not in extended
    assert "submission_status" not in unknown and "no access" in res["warnings"][0] and len(res["warnings"]) == 1
    assert not {"assignment_id", "submission_status"} & by_name["Altes Blatt"].keys()
    assert by_name["Blatt 6"]["submission_status"] == "draft" and by_name["Blatt 6"]["assignment_id"] == 8
    assert by_name["Testat"]["no_online_submission"] is True and "submission_status" not in by_name["Testat"]
    # asked once per assignment that takes submissions on Moodle: not the quiz, not the one handed in on paper
    assert "submission_status" not in by_name["Quiz 1"] and sorted(asked) == [4, 5, 6, 8]

    asked.clear()
    plain = tools_calendar.upcoming_deadlines(include_overdue_days=1, with_status=False)
    assert asked == [] and plain["events"][0]["overdue"] is True and "warnings" not in plain
    tools_calendar.upcoming_deadlines(include_overdue_days=1, limit=1, offset=1)
    assert asked == [5]  # one call per assignment on the returned page, not for the whole window


class OneFile:
    """Fake Moodle: one activity with one file."""

    base_url = "https://moodle.example.org"
    userid = 7
    data = b"the sheet on Moodle"

    def call(self, fn, **kw):
        assert fn == "core_course_get_contents", fn
        return [{"section": 1, "name": "Woche 1", "modules": [{"id": 11, "name": "Blatt 1", "modname": "resource", "contents": [
            {"type": "file", "filename": "blatt.pdf", "filepath": "/", "filesize": len(self.data), "timemodified": 100,
             "mimetype": "application/pdf", "fileurl": f"{self.base_url}/pluginfile.php/1/mod_resource/content/1/blatt.pdf"},
        ]}]}]

    def download_to_temp(self, url, tmp_dir, max_bytes=None):
        part = tmp_dir / "download.part"
        part.write_bytes(self.data)
        return part, len(self.data), hashlib.sha256(self.data).hexdigest()


def test_repeating_a_local_write_adds_nothing(monkeypatch, isolated):
    """What idempotent_hint=True promises for the tools that save files: a second call leaves the
    folder as it is, also when a different local file had the name and the first call saved 'name (2)'."""
    fake = OneFile()
    for module in (tools_courses, tools_coursework, tools_calendar):
        monkeypatch.setattr(module, "client", lambda: fake)
        monkeypatch.setattr(module, "resolve_course", lambda ref: 1 if ref else None)
    monkeypatch.setattr(tools_courses, "_call", lambda fn, **kw: fake.call(fn, **kw))
    course = isolated / "courses" / "gdi"

    def names(folder):
        return sorted(f.name for f in folder.iterdir())

    sheet = course / "01 - Woche 1" / "Blatt 1" / "blatt.pdf"
    sheet.parent.mkdir(parents=True)
    sheet.write_bytes(b"my own file with that name")
    first = tools_courses.download_files(course_id=1, dest_dir="gdi")
    assert first["saved"][0]["path"].endswith("blatt (2).pdf")
    again = tools_courses.download_files(course_id=1, dest_dir="gdi")
    assert again["counts"] == {"saved": 0, "skipped": 1, "errors": 0}
    assert names(sheet.parent) == ["blatt (2).pdf", "blatt.pdf"] and sheet.read_bytes() == b"my own file with that name"

    rows = [{"filename": "blatt.pdf", "fileurl": fake.base_url + "/a/blatt.pdf", "source": "assignment"}]
    monkeypatch.setattr(tools_courses, "_assignment_by_id", lambda aid, cid: ({"id": 1}, {"name": "Blatt 1"}))
    monkeypatch.setattr(tools_courses, "_moodle_files", lambda *a: list(rows))
    (course / "att" / "Aufgabe").mkdir(parents=True)
    (course / "att" / "Aufgabe" / "blatt.pdf").write_bytes(b"an older sheet")
    first = tools_coursework.download_attachments(assignment_id=4, dest_dir="gdi/att")
    assert first["saved"][0]["path"] == "Aufgabe/blatt (2).pdf"
    assert "saved" not in tools_coursework.download_attachments(assignment_id=4, dest_dir="gdi/att")
    assert names(course / "att" / "Aufgabe") == ["blatt (2).pdf", "blatt.pdf"]

    event = {"_t": NOW + 3600, "_id": 5, "_dur": 0, "_mod": 1, "course": "GdI", "name": "Abgabe", "type": "assign"}
    monkeypatch.setattr(tools_calendar, "_collect", lambda *a, **kw: ([event], []))
    saved = tools_calendar.export_calendar(dest_dir="gdi/cal")
    assert saved["status"] == "saved"
    name = Path(saved["path"]).name
    Path(saved["path"]).write_text("edited by hand")  # the dated name is now taken by other content
    second = tools_calendar.export_calendar(dest_dir="gdi/cal")
    third = tools_calendar.export_calendar(dest_dir="gdi/cal")
    assert second["status"] == "saved" and Path(second["path"]).name == name.replace(".ics", " (2).ics")
    assert third == second | {"status": "unchanged, already saved"} and len(names(course / "cal")) == 2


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
