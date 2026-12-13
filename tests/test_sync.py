"""moodle-sync: the write gate, previews, the file cache, notifications and announcements."""

import hashlib
import json
import time
from pathlib import Path

import pytest

from moodle_mcp import desk, sync
from moodle_mcp.client import MoodleError

NOW = int(time.time())
CONFIGS = [
    {"subtype": "assignsubmission", "plugin": "file", "name": "enabled", "value": "1"},
    {"subtype": "assignsubmission", "plugin": "file", "name": "maxfilesubmissions", "value": "2"},
    {"subtype": "assignsubmission", "plugin": "onlinetext", "name": "enabled", "value": "0"},
]


class DeskMoodle:
    base_url = "https://moodle.example.org"
    userid = 7

    def __init__(self, configs=CONFIGS, drafts=0, statement=0, can_edit=True, can_reply=True):
        self.configs, self.drafts, self.statement = configs, drafts, statement
        self.can_edit, self.can_reply = can_edit, can_reply
        self.calls, self.uploads = [], []

    def call(self, fn, **kw):
        self.calls.append(fn)
        if fn == "mod_assign_get_assignments":
            return {"courses": [{"id": 1, "assignments": [{
                "id": 5, "cmid": 50, "name": "Blatt 5", "duedate": NOW + 86400, "configs": self.configs,
                "submissiondrafts": self.drafts, "requiresubmissionstatement": self.statement,
                "submissionstatement": "Ich versichere ..."}]}]}
        if fn == "mod_assign_get_submission_status":
            return {"lastattempt": {"submission": {"status": "new", "plugins": []}, "canedit": self.can_edit,
                                    "cansubmit": True, "submissionsenabled": True}}
        if fn in ("mod_assign_save_submission", "mod_assign_submit_for_grading"):
            return []
        if fn == "mod_forum_get_discussion_post":
            return {"post": {"subject": "Frage zu Blatt 5", "capabilities": {"reply": self.can_reply}}}
        if fn == "mod_forum_add_discussion_post":
            return {"postid": 99}
        raise AssertionError(fn)

    def upload_draft(self, paths):
        self.uploads.append(paths)
        return 777

    @property
    def wrote(self):
        return [c for c in self.calls if c in ("mod_assign_save_submission", "mod_assign_submit_for_grading",
                                               "mod_forum_add_discussion_post")] + (["upload"] if self.uploads else [])


@pytest.fixture
def moodle(monkeypatch):
    fake = DeskMoodle()
    monkeypatch.setattr(sync, "_client", lambda: (fake, None))
    monkeypatch.setattr(sync, "courses", lambda: {"ok": True, "courses": [{"id": 1}]})
    return fake


def run_main(capsys, *argv):
    with pytest.raises(SystemExit) as e:
        sync.main(list(argv))
    return e.value.code, json.loads(capsys.readouterr().out)


def allow_writes(value="true"):
    sync.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    sync.CONFIG_PATH.write_text(f"allow_writes = {value}\n")


@pytest.fixture
def upload(tmp_path):
    f = tmp_path / "loesung.pdf"
    f.write_bytes(b"%PDF data")
    return str(f)


def test_dry_run_previews_and_sends_nothing(moodle, capsys, upload):
    allow_writes()
    code, res = run_main(capsys, "--submit", "5", "--file", upload, "--dry-run", "--yes")
    assert code == 0 and res["dry_run"] and res["preview"]["files"] == [{"name": "loesung.pdf", "size": 9}]
    assert res["preview"]["assignment"] == "Blatt 5" and moodle.wrote == []


def test_writes_are_off_by_default(moodle, capsys, upload):
    code, res = run_main(capsys, "--submit", "5", "--file", upload, "--yes")
    assert code == 2 and "allow_writes" in res["errors"][0] and res["preview"]
    assert moodle.wrote == []
    allow_writes("false")
    code, res = run_main(capsys, "--reply", "3", "--message", "Danke!", "--yes")
    assert code == 2 and moodle.wrote == []


def test_writes_need_a_confirmation(moodle, capsys, upload):
    allow_writes()
    code, res = run_main(capsys, "--submit", "5", "--file", upload)  # no --yes, no terminal
    assert code == 2 and "confirmation" in res["errors"][0] and moodle.wrote == []
    code, res = run_main(capsys, "--submit", "5", "--file", upload, "--yes")
    assert code == 0 and res["ok"] and "mod_assign_save_submission" in moodle.wrote


def test_terminal_prompt(monkeypatch, capsys):
    monkeypatch.setattr(sync.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sync.sys.stderr, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sync.sys.stdin, "readline", lambda: "yes\n", raising=False)
    assert sync.write_gate({"allow_writes": True}, False, {"action": "reply"}) is None
    monkeypatch.setattr(sync.sys.stdin, "readline", lambda: "\n", raising=False)
    assert "not confirmed" in sync.write_gate({"allow_writes": True}, False, {"action": "reply"})
    assert sync.write_gate({"allow_writes": "yes"}, True, {}) is not None  # only a real true counts
    assert "Send this to Moodle?" in capsys.readouterr().err


def test_submission_is_checked_before_any_upload(moodle, upload, tmp_path):
    def check(**kw):
        args = dict(files=[upload], text=None, final=True, accept_statement=False, course_ids=[1]) | kw
        return desk.prepare_submission(moodle, 5, args["files"], args["text"], args["final"],
                                       args["accept_statement"], args["course_ids"])

    assert check()["ok"]
    assert "online text" in check(text="Antwort")["errors"][0]
    assert "file not found" in check(files=[str(tmp_path / "missing.pdf")])["errors"][0]
    assert "at most 2" in " ".join(check(files=[upload] * 3)["errors"])
    assert "nothing to submit" in check(files=[])["errors"][0]
    res = desk.submit(moodle, 5, [upload], "Antwort", True, False, [1])
    assert not res["ok"] and moodle.wrote == []

    locked = DeskMoodle(can_edit=False)
    assert "does not allow" in desk.prepare_submission(locked, 5, [upload], None, True, False, [1])["errors"][0]
    stated = DeskMoodle(drafts=1, statement=1)
    assert "statement" in desk.prepare_submission(stated, 5, [upload], None, True, False, [1])["errors"][0]
    assert desk.prepare_submission(stated, 5, [upload], None, True, True, [1])["ok"]
    typed = DeskMoodle(configs=CONFIGS + [{"subtype": "assignsubmission", "plugin": "file",
                                           "name": "filetypeslist", "value": ".zip"}])
    assert "allowed types" in desk.prepare_submission(typed, 5, [upload], None, True, False, [1])["errors"][0]


def test_assignment_list_without_current_courses_is_empty(moodle):
    assert desk.assignments(moodle, []) == {"ok": True, "errors": [], "assignments": []} and moodle.calls == []
    assert [a["id"] for a in desk.assignments(moodle, [1])["assignments"]] == [5]


def test_reply_checks(moodle, capsys):
    allow_writes()
    code, res = run_main(capsys, "--reply", "3", "--message", "   ", "--yes")
    assert code == 2 and "empty" in res["errors"][0]
    code, res = run_main(capsys, "--reply", "3", "--message", "Danke!", "--dry-run")
    assert code == 0 and res["preview"]["in_reply_to"] == "Frage zu Blatt 5" and moodle.wrote == []
    code, res = run_main(capsys, "--reply", "3", "--subject", "Re: Frage", "--message", "Danke!", "--yes")
    assert code == 0 and res["post_id"] == 99 and moodle.wrote == ["mod_forum_add_discussion_post"]
    closed = DeskMoodle(can_reply=False)
    assert not desk.prepare_reply(closed, 3, "Re:", "Hallo")["ok"]


class Files:
    def __init__(self):
        self.data = b"version 1"
        self.downloads = 0

    def download_to_temp(self, url, tmp_dir, max_bytes=None):
        self.downloads += 1
        p = tmp_dir / "dl.part"
        p.write_bytes(self.data)
        return p, len(self.data), hashlib.sha256(self.data).hexdigest()


def test_open_file_cache_keeps_every_version(monkeypatch):
    fake = Files()
    monkeypatch.setattr(sync, "_client", lambda: (fake, None))
    url = "https://moodle.example.org/webservice/pluginfile.php/9/mod_resource/content/3/Folien.pdf"
    first = sync.open_file(url, 1, "Folien.pdf")
    assert first["source"] == "download" and fake.downloads == 1
    again = sync.open_file(url, 1, "Folien.pdf", size=9)
    assert again == {"ok": True, "path": first["path"], "source": "cache"} and fake.downloads == 1
    fake.data = b"version 2, longer"
    newer = sync.open_file(url, 1, "Folien.pdf", size=len(fake.data))
    assert newer["source"] == "download" and newer["path"] != first["path"]
    assert Path(first["path"]).read_bytes() == b"version 1"  # the old copy is never replaced or deleted
    # same content again under another size hint: found by content, no third copy
    fake.data = b"version 1"
    assert sync.open_file(url, 1, "Folien.pdf", size=12345)["path"] == first["path"]
    # another Moodle revision of the file has its own cache folder
    other = sync.open_file(url.replace("/content/3/", "/content/4/"), 1, "Folien.pdf")
    assert other["source"] == "download"
    assert sync._cache_folder(1, url) == sync._cache_folder(1, url.replace("/webservice/pluginfile", "/pluginfile"))


def test_configured_courses_skip_template_entries():
    errors = []
    got = sync.configured_courses({"course": [{"id": 0, "folder": "course"}, {"id": "12", "folder": "GdI"},
                                              {"id": 13}]}, errors)
    assert got == [{"id": 12, "folder": "GdI"}] and len(errors) == 2


def test_broken_config_is_reported_as_json(capsys):
    sync.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    sync.CONFIG_PATH.write_text("[[course]\nid = ")
    res = sync.status()
    assert not res["ok"] or res["errors"]
    assert any("not valid TOML" in e for e in res["errors"])
    for key in ("generated_at", "last_filed", "ders_dir", "courses", "deadlines", "pending", "announcements"):
        assert key in res


def test_notification_text_goes_in_as_arguments(monkeypatch):
    ran = []
    monkeypatch.setattr(sync.sys, "platform", "darwin")
    monkeypatch.setattr(sync.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    sync.notify('Moodle "x"', 'end tell\ndo shell script "rm -rf ~"')
    cmd = ran[0]
    script = " ".join(cmd[1:-2])
    assert cmd[-1].startswith("end tell") and "rm -rf" not in script and "on run argv" in script


def test_writes_are_off_unless_turned_on():
    assert "\nallow_writes = false\n" in sync.DEFAULT_CONFIG
    assert sync.write_gate({}, True, {}).startswith("writes to Moodle are off")
    assert sync.write_gate({"allow_writes": False}, True, {}).startswith("writes to Moodle are off")


def test_language_is_english_unless_chosen(monkeypatch):
    monkeypatch.setenv("LANG", "tr_TR.UTF-8")  # the system language does not matter
    assert sync.language({}) == "en"
    assert sync.language({"language": "de"}) == "de"
    assert sync.language({"language": " TR "}) == "tr"
    assert sync.language({"language": "auto"}) == "en"
    assert sync.language({"language": "xx"}) == "en"
    assert 'language = "en"' in sync.DEFAULT_CONFIG
    assert sync.msg("due", "de", when="15.12. 23:59", name="Blatt 5") == "Fällig 15.12. 23:59: Blatt 5"


class News:
    base_url = "https://moodle.example.org"

    def __init__(self, posts, broken_forum=None):
        self.posts = posts
        self.broken = broken_forum
        self.pages = []

    def call(self, fn, **kw):
        if fn == "mod_forum_get_forums_by_courses":
            return [{"id": 1, "course": 1, "type": "news", "name": "Ankündigungen", "numdiscussions": len(self.posts)},
                    {"id": 2, "course": 2, "type": "news", "name": "News", "numdiscussions": 3},
                    {"id": 3, "course": 1, "type": "general", "name": "Fragen"}]
        if fn == "mod_forum_get_forum_discussions":
            if kw["forumid"] == 2:
                raise MoodleError("no access", "requireloginerror")
            self.pages.append(kw["page"])
            start = kw["page"] * kw["perpage"]
            return {"discussions": self.posts[start: start + kw["perpage"]]}
        raise AssertionError(fn)


def test_announcements_page_back_and_report_failures():
    posts = [{"discussion": i, "subject": f"Post {i}", "created": NOW - i * 60, "userfullname": "Prof"}
             for i in range(45)] + [{"discussion": 99, "subject": "old", "created": NOW - 10**6}]
    fake = News(posts)
    errors = []
    got = sync._announcements(fake, [1, 2], NOW - 3600, {1: "GdI"}, errors)
    assert len(got) == 45 and fake.pages == [0, 1, 2]
    assert got[0]["subject"] == "Post 0" and got[0]["course"] == "GdI"
    assert len(errors) == 1 and "no access" in errors[0]


def test_log_rotates(monkeypatch):
    monkeypatch.setattr(sync, "_LOG_MAX", 10)
    sync._append_log("x" * 20)
    sync._append_log("y")
    log = sync.config.state_dir() / "sync.log"
    assert log.read_text() == "y" and log.with_name("sync.log.1").read_text() == "x" * 20


def test_run_without_token_notifies_in_the_chosen_language(monkeypatch):
    allow_writes()
    sync.CONFIG_PATH.write_text('language = "de"\n')
    sent = []
    monkeypatch.setattr(sync, "_client", lambda: (None, "no_token: run `moodle-mcp-token` in a terminal"))
    monkeypatch.setattr(sync, "notify", lambda title, message: sent.append(message))
    code, res = sync.run(dry_run=False, baseline=False, quiet_notify=False)
    assert code == 2 and sent == ["Kein Token – moodle-mcp-token ausführen"]


def test_abbreviations_from_config():
    sync.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    sync.CONFIG_PATH.write_text('[abbreviations]\n"Lineare Algebra" = "LA"\n"([" = "broken"\n')
    assert sync.short_course("Lineare Algebra für Informatiker [26ws-1]") == "LA Informatiker"
    assert sync.short_course("Grundgebiete der Informatik 3") == "GdI 3"
