"""Offline tests for the status tools and the server wiring. No network, no token."""

import time

import pytest

from moodle_mcp import activities
from moodle_mcp.client import MoodleError

NOW = int(time.time())


class FakeMoodle:
    """Answers the web service calls the status tools make. Records every call."""

    base_url = "https://moodle.example.org"
    userid = 7

    def __init__(self, functions, answers):
        self.functions = set(functions)
        self.answers = answers
        self.calls = []

    def has_function(self, name):
        return name in self.functions

    def call(self, fn, **kw):
        self.calls.append((fn, kw))
        answer = self.answers.get(fn)
        if answer is None:
            raise AssertionError(f"unexpected call {fn}")
        if isinstance(answer, Exception):
            raise answer
        return answer(**kw) if callable(answer) else answer


COURSES = [{"id": 1, "shortname": "GIN", "fullname": "Grundgebiete", "enddate": NOW + 86400 * 90}]


def test_quiz_status_states_and_pending_filter():
    attempts = {
        11: {"attempts": [{"state": "finished"}]},
        12: {"attempts": [{"state": "inprogress"}]},
        13: {"attempts": []},
    }
    fake = FakeMoodle(
        {"mod_quiz_get_quizzes_by_courses", "mod_quiz_get_user_attempts", "mod_quiz_get_user_best_grade"},
        {
            "core_enrol_get_users_courses": COURSES,
            "mod_quiz_get_quizzes_by_courses": {"quizzes": [
                {"id": 11, "coursemodule": 101, "course": 1, "name": "Q done", "grade": 10, "timeclose": NOW + 3600},
                {"id": 12, "coursemodule": 102, "course": 1, "name": "Q open", "grade": 10, "timeclose": NOW + 7200},
                {"id": 13, "coursemodule": 103, "course": 1, "name": "Q new", "grade": 10, "timeclose": NOW + 9000},
            ]},
            "mod_quiz_get_user_attempts": lambda quizid, status: attempts[quizid],
            "mod_quiz_get_user_best_grade": lambda quizid: {"hasgrade": quizid == 11, "grade": 8.5},
        },
    )
    res = activities.quiz_status(fake)
    by_name = {q["name"]: q for q in res["quizzes"]}
    assert by_name["Q done"]["state"] == "finished" and by_name["Q done"]["best_grade"] == 8.5
    assert by_name["Q open"]["state"] == "inprogress"
    assert by_name["Q new"]["state"] == "never"
    pending = activities.quiz_status(fake, only_pending=True)
    assert {q["name"] for q in pending["quizzes"]} == {"Q open", "Q new"}
    # it never starts or saves an attempt
    assert not any(fn.startswith(("mod_quiz_start", "mod_quiz_process", "mod_quiz_save")) for fn, _ in fake.calls)


def test_quiz_status_reports_missing_function_instead_of_empty():
    fake = FakeMoodle(set(), {"core_enrol_get_users_courses": COURSES})
    res = activities.quiz_status(fake)
    assert res["ok"] is False and "not granted" in res["error"]


def _course_with(modname, cmid=201, instance=5, dates=None):
    return [{"name": "Woche 3", "modules": [
        {"id": cmid, "modname": modname, "instance": instance, "name": f"{modname} 3", "dates": dates or []},
    ]}]


def test_vpl_status_submitted_without_source_code():
    fake = FakeMoodle(
        {"mod_vpl_info", "mod_vpl_open"},
        {
            "core_enrol_get_users_courses": COURSES,
            "core_course_get_contents": _course_with("vpl", dates=[{"label": "Due:", "timestamp": NOW + 86400}]),
            "mod_vpl_info": {"name": "VPL 3", "shortdescription": "Sort", "reqpassword": 0, "reqfiles": [{"name": "main.c"}]},
            "mod_vpl_open": {"files": [{"name": "main.c", "data": "int main(){secret}"}], "grade": "9 / 10",
                             "evaluation": "<p>All tests passed</p>"},
        },
    )
    res = activities.vpl_status(fake)
    row = res["activities"][0]
    assert row["submitted"] is True and row["submitted_files"] == ["main.c"]
    assert row["grade"] == "9 / 10" and "All tests passed" in row["evaluation"]
    assert row.get("due")
    assert "secret" not in repr(res)


def test_vpl_status_without_webservice_lists_course_entry():
    fake = FakeMoodle(set(), {
        "core_enrol_get_users_courses": COURSES,
        "core_course_get_contents": _course_with("vpl"),
    })
    res = activities.vpl_status(fake)
    assert res["webservice"] is False
    assert res["activities"][0]["name"] == "vpl 3"
    assert "not on this token" in res["activities"][0]["note"]


def test_attendance_marked_and_missing_function():
    contents = _course_with("attendance", cmid=301, instance=9)
    granted = FakeMoodle({"mod_attendance_get_sessions"}, {
        "core_enrol_get_users_courses": COURSES,
        "core_course_get_contents": contents,
        "mod_attendance_get_sessions": [
            {"id": 1, "sessdate": NOW - 86400, "attendance_log": [{"statusid": 3}]},
            {"id": 2, "sessdate": NOW + 86400},
        ],
    })
    res = activities.attendance_status(granted)
    sessions = {s["session_id"]: s for s in res["sessions"]}
    assert sessions[1]["marked"] is True and sessions[1]["past"] is True
    assert "marked" not in sessions[2]
    refused = FakeMoodle(set(), {"core_enrol_get_users_courses": COURSES, "core_course_get_contents": contents})
    res2 = activities.attendance_status(refused)
    assert res2["webservice"] is False and res2["activities"][0]["cmid"] == 301


def test_group_ids_skips_refusing_course_but_not_bugs():
    from moodle_mcp.calendar import group_ids

    def call(fn, courseid):
        if courseid == 2:
            raise MoodleError("nope", "accessexception")
        if courseid == 3:
            raise KeyError("a real bug")
        return {"groups": [{"id": 40 + courseid}]}

    assert group_ids(call, [1, 2]) == [41]
    with pytest.raises(KeyError):
        group_ids(call, [3])


def test_server_registers_every_tool_once():
    from moodle_mcp.server import mcp
    names = set(mcp._tool_manager._tools)
    assert len(names) == 20
    assert {"whoami", "calendar", "vpl_status", "attendance_status", "read_material"} <= names
    assert "mensa" not in names


def test_launchd_uses_installed_entry_point(tmp_path, monkeypatch):
    from moodle_mcp import sync
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "moodle-sync").write_text("#!/bin/sh\n")
    monkeypatch.setattr(sync.sys, "executable", str(bindir / "python"))
    assert sync._sync_command() == [str(bindir / "moodle-sync")]


def test_every_tool_sets_all_four_hints():
    from moodle_mcp.server import mcp
    for name, tool in mcp._tool_manager._tools.items():
        a = tool.annotations
        hints = (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint)
        assert None not in hints, name
        if a.read_only_hint:
            assert a.destructive_hint is False, name


def test_read_material_leaves_nothing_on_disk(tmp_path, monkeypatch):
    from moodle_mcp import tools_courses

    class FakeClient:
        def download_to_temp(self, fileurl, tmp_dir):
            p = tmp_dir / "dl.part"
            p.write_text("Blatt 3: Aufgabe 1")
            return p, p.stat().st_size, "x"

    seen = []
    real = tools_courses.extract_text

    def spy(path, max_chars, name=None):
        seen.append(path)
        return real(path, max_chars, name=name)

    contents = [{"modules": [{"id": 5, "contents": [{"type": "file", "filename": "blatt3.txt", "fileurl": "u"}]}]}]
    monkeypatch.setattr(tools_courses, "client", lambda: FakeClient())
    monkeypatch.setattr(tools_courses, "_call", lambda fn, **kw: contents)
    monkeypatch.setattr(tools_courses, "extract_text", spy)
    out = tools_courses.read_material(course_id=1, filename="blatt3.txt")
    assert out["text"] == "Blatt 3: Aufgabe 1"
    assert out["filename"] == "blatt3.txt" and "path" not in out
    assert seen and not seen[0].exists() and not seen[0].parent.exists()


def test_place_unless_identical_skips_same_content(tmp_path):
    from moodle_mcp.client import place_unless_identical, sha256_file
    dest = tmp_path / "out" / "a.pdf"
    dest.parent.mkdir()
    dest.write_bytes(b"same")
    tmp = tmp_path / "t1"
    tmp.write_bytes(b"same")
    assert place_unless_identical(tmp, dest, 4, sha256_file(tmp)) is None
    assert not tmp.exists() and dest.read_bytes() == b"same"
    tmp.write_bytes(b"diff")
    final = place_unless_identical(tmp, dest, 4, sha256_file(tmp))
    assert final.name == "a (2).pdf" and dest.read_bytes() == b"same"
