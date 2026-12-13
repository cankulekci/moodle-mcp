"""Folder-name presets: "de" stays exactly as it was, "en" names new folders, switching moves nothing."""

import hashlib
from pathlib import Path

import pytest

from moodle_mcp import app, config, filing, layout, sync, tools_courses, tools_coursework
from moodle_mcp.filing import Manifest, build_plan, execute_plan, find_skript_dir, find_uebung_dir, series_root
from moodle_mcp.notes import sync_notes

DE, EN = layout.get("de"), layout.get("en")

# module name -> file name; together they cover every branch of the layout
MATERIAL = {
    "Übung 3: Graphen": "blatt03.pdf",
    "Lösung 3": "loesung03.pdf",
    "Kleingruppenübung 2: Bäume": "kgue02.pdf",
    "Vorlesung Kapitel 1": "skript.pdf",
    "Sonstiges": "info.pdf",
}


class Course:
    """Fake Moodle: one module per entry of `material`, plus one page activity."""

    base_url = "https://m"
    userid = 7

    def __init__(self, material=None):
        self.material = dict(MATERIAL if material is None else material)
        self.downloads = 0

    def _data(self, filename):
        return f"content of {filename}".encode()

    def _contents(self):
        mods = [{"id": 10 + i, "name": module, "modname": "resource", "contents": [{
            "type": "file", "filename": fn, "filepath": "/", "filesize": len(self._data(fn)), "timemodified": 100,
            "mimetype": "application/pdf", "fileurl": f"https://m/pluginfile.php/{10 + i}/mod_resource/content/1/{fn}",
        }]} for i, (module, fn) in enumerate(self.material.items())]
        mods.append({"id": 90, "name": "Hinweise", "modname": "page"})
        return [{"section": 1, "name": "Woche 1", "modules": mods}]

    def call(self, fn, **kw):
        if fn == "core_course_get_contents":
            return self._contents()
        if fn == "mod_assign_get_assignments":
            return {"courses": []}
        if fn == "mod_page_get_pages_by_courses":
            return {"pages": [{"coursemodule": 90, "name": "Hinweise", "content": "<p>Bitte lesen</p>", "timemodified": 5}]}
        if fn == "mod_url_get_urls_by_courses":
            return {"urls": []}
        raise AssertionError(fn)

    def invalidate(self, fn):
        pass

    def download_to_temp(self, url, tmp_dir, max_bytes=None):
        self.downloads += 1
        data = self._data(url.rsplit("/", 1)[1])
        p = tmp_dir / f"dl-{self.downloads}.part"
        p.write_bytes(data)
        return p, len(data), hashlib.sha256(data).hexdigest()


def dests(plan, course):
    return {Path(p.dest).relative_to(course).as_posix() for p in plan if p.dest}


def tree(course):
    return {p.relative_to(course).as_posix() for p in course.rglob("*") if p.is_file()}


GERMAN = {
    "Übung 03 - Graphen/Aufgabe/blatt03.pdf",
    "Übung 03 - Graphen/Lösung/loesung03.pdf",
    "Kleingruppenübungen/KGÜ 02 - Bäume/Aufgabe/kgue02.pdf",
    "_Skript & Folien/skript.pdf",
    "_Neu von Moodle/Woche 1/Sonstiges/info.pdf",
}
ENGLISH = {
    "Exercise 03 - Graphen/Task/blatt03.pdf",
    "Exercise 03 - Graphen/Solution/loesung03.pdf",
    "Small-group exercises/Group exercise 02 - Bäume/Task/kgue02.pdf",
    "_Lecture notes & slides/skript.pdf",
    "_New from Moodle/Woche 1/Sonstiges/info.pdf",
}


def file_all(fake, course, man, lay=None):
    plan = build_plan(fake, 1, course, manifest=man, layout=lay)
    return plan, execute_plan(fake, plan, course, 1, dry_run=False, manifest=man)


def test_default_layout_is_the_german_one(tmp_path):
    course = tmp_path / "c"
    plan = build_plan(Course(), 1, course, manifest=Manifest(tmp_path / "m.json"))
    assert dests(plan, course) == GERMAN
    assert layout.configured() is DE and layout.DEFAULT == "de"
    # the identifiers in tool output do not follow the folder names
    assert {p.category for p in plan} == {"Aufgabe", "Lösung", "Skript", "Unsortiert"}
    assert {p.series for p in plan if p.series} == {"Übung", "KGÜ"}


def test_english_preset_names_new_folders(tmp_path):
    course = tmp_path / "c"
    plan = build_plan(Course(), 1, course, manifest=Manifest(tmp_path / "m.json"), layout=EN)
    assert dests(plan, course) == ENGLISH
    assert {p.category for p in plan} == {"Aufgabe", "Lösung", "Skript", "Unsortiert"}  # unchanged identifiers


def test_setting_selects_the_preset(tmp_path, monkeypatch):
    monkeypatch.setenv("MOODLE_LAYOUT", "EN ")
    course = tmp_path / "c"
    assert dests(build_plan(Course(), 1, course, manifest=Manifest(tmp_path / "m.json")), course) == ENGLISH
    monkeypatch.setenv("MOODLE_LAYOUT", "klingon")
    with pytest.raises(config.ConfigError) as e:
        build_plan(Course(), 1, course, manifest=Manifest(tmp_path / "m.json"))
    assert "de, en" in str(e.value)


@pytest.mark.parametrize("first, second, expected", [(DE, EN, GERMAN), (EN, DE, ENGLISH)])
def test_switching_presets_moves_and_duplicates_nothing(tmp_path, monkeypatch, first, second, expected):
    monkeypatch.setattr(filing, "cache_dir", lambda: tmp_path / "cache")
    course, fake = tmp_path / "c", Course()
    file_all(fake, course, Manifest(tmp_path / "m.json"), first)
    assert tree(course) == expected
    downloads = fake.downloads

    # same manifest: everything is known
    plan, out = file_all(fake, course, Manifest(tmp_path / "m.json"), second)
    assert {p.status for p in plan} == {"present"} and out["filed"] == []
    # lost manifest: the folders on disk are still found under their old names
    plan, out = file_all(fake, course, Manifest(tmp_path / "other.json"), second)
    assert {p.status for p in plan} == {"present"} and out["filed"] == []
    assert tree(course) == expected and fake.downloads == downloads


def test_after_a_switch_old_folders_are_filled_and_new_ones_get_new_names(tmp_path, monkeypatch):
    monkeypatch.setattr(filing, "cache_dir", lambda: tmp_path / "cache")
    course, man = tmp_path / "c", tmp_path / "m.json"
    file_all(Course(), course, Manifest(man), DE)

    more = Course({**MATERIAL, "Folien 3": "folien03.pdf", "Kleingruppenübung 2 Lösung": "kgloesung02.pdf",
                   "Übung 4: Bäume": "blatt04.pdf", "Kleingruppenübung 5": "kgue05.pdf",
                   "Vorlesung Kapitel 2": "skript2.pdf", "Noch etwas": "rest.pdf"})
    file_all(more, course, Manifest(man), EN)
    assert tree(course) == GERMAN | {
        "Übung 03 - Graphen/Folien/folien03.pdf",                         # German exercise folder stays German
        "Kleingruppenübungen/KGÜ 02 - Bäume/Lösung/kgloesung02.pdf",
        "Exercise 04 - Bäume/Task/blatt04.pdf",                           # a new exercise gets the new name
        "Kleingruppenübungen/Group exercise 05/Task/kgue05.pdf",          # inside the existing parent folder
        "_Skript & Folien/skript2.pdf",
        "_Neu von Moodle/Woche 1/Noch etwas/rest.pdf",
    }
    # and back to "de": the English exercise folder is found and reused
    back = Course({**more.material, "Lösung 4": "loesung04.pdf"})
    file_all(back, course, Manifest(man), DE)
    assert (course / "Exercise 04 - Bäume" / "Solution" / "loesung04.pdf").is_file()
    assert not (course / "Übung 04 - Bäume").exists() and not (course / "Exercise 04 - Bäume" / "Lösung").exists()


def test_existing_folders_are_found_under_either_name(tmp_path):
    for name in ("Übung 03 - Graphen", "Exercise 04", "Blatt 5", "Kleingruppenübungen/KGÜ 02", "_Skript & Folien",
                 "Kleingruppenübungen/Group exercise 06"):
        (tmp_path / name).mkdir(parents=True)
    for lay in (DE, EN):
        assert find_uebung_dir(tmp_path, 3, layout=lay).name == "Übung 03 - Graphen"
        assert find_uebung_dir(tmp_path, 4, layout=lay).name == "Exercise 04"
        assert find_uebung_dir(tmp_path, 5, layout=lay).name == "Blatt 5"
        assert find_uebung_dir(tmp_path, 2, "KGÜ", lay).name == "KGÜ 02"
        assert find_uebung_dir(tmp_path, 6, "KGÜ", lay).name == "Group exercise 06"
        assert find_uebung_dir(tmp_path, 9, layout=lay) is None
        assert series_root(tmp_path, "KGÜ", lay).name == "Kleingruppenübungen"
        assert find_skript_dir(tmp_path, lay).name == "_Skript & Folien"
    empty = tmp_path / "empty"
    assert series_root(empty, "KGÜ", EN).name == "Small-group exercises"
    assert find_skript_dir(empty, EN).name == "_Lecture notes & slides" and find_skript_dir(empty).name == "_Skript & Folien"
    # with both on disk, the active preset's folder wins
    (tmp_path / "_Lecture notes & slides").mkdir()
    assert find_skript_dir(tmp_path, EN).name == "_Lecture notes & slides"
    assert find_skript_dir(tmp_path, DE).name == "_Skript & Folien"


def test_titles_take_any_prefix(tmp_path):
    course = tmp_path / "c"
    for titles in ({"Übung 3": "Wald"}, {"Exercise 3": "Wald"}, {"3": "Wald"}):
        plan = build_plan(Course(), 1, course, manifest=Manifest(tmp_path / "m.json"), layout=EN, titles=titles)
        assert "Exercise 03 - Wald/Task/blatt03.pdf" in dests(plan, course), titles
    plan = build_plan(Course(), 1, course, manifest=Manifest(tmp_path / "m.json"), titles={"Group exercise 2": "Wald"})
    assert "Kleingruppenübungen/KGÜ 02 - Wald/Aufgabe/kgue02.pdf" in dests(plan, course)


def test_notes_follow_the_layout_and_survive_a_switch(tmp_path):
    de, en = tmp_path / "de", tmp_path / "en"
    out = sync_notes(Course(), 1, de, dry_run=False)
    assert [i["path"] for i in out["items"]] == ["_Seiten & Links/Woche 1/Hinweise.txt"]
    assert out["dir"] == str(de / "_Seiten & Links")
    out = sync_notes(Course(), 1, en, dry_run=False, layout=EN)
    assert [i["path"] for i in out["items"]] == ["_Pages & links/Woche 1/Hinweise.txt"]

    for folder, other in ((de, EN), (en, DE)):
        again = sync_notes(Course(), 1, folder, dry_run=False, layout=other)
        assert again["counts"] == {"new": 0, "updated": 0, "present": 1}
        assert len(tree(folder)) == 1


def test_unnamed_section_folder_is_reused(tmp_path):
    class NoName(Course):
        def _contents(self):
            return [{"section": 0, "name": "", "modules": [{"id": 90, "name": "Hinweise", "modname": "page"}]}]

    out = sync_notes(NoName(), 1, tmp_path, dry_run=False)
    assert out["items"][0]["path"] == "_Seiten & Links/Allgemein/Hinweise.txt"
    assert sync_notes(NoName(), 1, tmp_path, dry_run=False, layout=EN)["counts"]["present"] == 1
    fresh = sync_notes(NoName(), 1, tmp_path / "x", dry_run=True, layout=EN)
    assert fresh["items"][0]["path"] == "_Pages & links/General/Hinweise.txt"


def write_sync_toml(text):
    sync.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    sync.CONFIG_PATH.write_text(text, encoding="utf-8")


def test_layout_for_precedence(monkeypatch):
    assert sync.layout_for(5) is DE
    assert not sync.CONFIG_PATH.exists()  # looking up the layout never creates sync.toml
    monkeypatch.setenv("MOODLE_LAYOUT", "en")
    assert sync.layout_for(5) is EN and sync.layout_for() is EN
    write_sync_toml('layout = "de"\n[[course]]\nid = 5\nfolder = "a"\nlayout = "en"\n[[course]]\nid = 6\nfolder = "b"\n')
    assert sync.layout_for(5) is EN and sync.layout_for("5") is EN   # the course's own setting
    assert sync.layout_for(6) is DE and sync.layout_for() is DE      # sync.toml beats MOODLE_LAYOUT
    write_sync_toml('[[course]]\nid = 5\nfolder = "a"\n')
    assert sync.layout_for(5) is EN                                  # nothing in sync.toml: MOODLE_LAYOUT
    write_sync_toml('layout = "fr"\n')
    with pytest.raises(config.ConfigError):
        sync.layout_for(5)
    write_sync_toml("layout = [broken")
    with pytest.raises(config.ConfigError) as e:
        sync.layout_for(5)
    assert "sync.toml" in str(e.value)


RUN_KEYS = {"ok", "dry_run", "baseline", "filed", "would_file", "announcements", "deadlines", "errors", "lines"}


def test_moodle_sync_uses_the_layout_from_sync_toml(monkeypatch):
    monkeypatch.setattr(sync, "_client", lambda: (Course(), None))
    write_sync_toml('[[course]]\nid = 1\nfolder = "gdi"\n[[course]]\nid = 2\nfolder = "la"\nlayout = "en"\n')
    code, res = sync.run(dry_run=True, baseline=False, quiet_notify=True)
    assert code == 0 and set(res) == RUN_KEYS
    assert {w["path"] for w in res["would_file"] if w["folder"] == "gdi"} == GERMAN | {"_Seiten & Links/Woche 1/Hinweise.txt"}
    assert {w["path"] for w in res["would_file"] if w["folder"] == "la"} == ENGLISH | {"_Pages & links/Woche 1/Hinweise.txt"}
    assert all(set(w) == {"folder", "path", "size"} for w in res["would_file"])


def test_moodle_sync_reports_an_unknown_layout_and_files_nothing(monkeypatch):
    monkeypatch.setattr(sync, "_client", lambda: (Course(), None))
    write_sync_toml('[[course]]\nid = 1\nfolder = "gdi"\nlayout = "xx"\n')
    code, res = sync.run(dry_run=True, baseline=False, quiet_notify=True)
    assert code == 1 and res["would_file"] == [] and "Unknown layout" in res["errors"][0]


def tool_env(monkeypatch, fake):
    monkeypatch.setattr(tools_courses, "client", lambda: fake)
    monkeypatch.setattr(tools_courses, "resolve_course", lambda ref: 1)
    monkeypatch.setattr(tools_courses, "_call", lambda fn, **kw: fake.call(fn, **kw))
    monkeypatch.setattr(app, "client", lambda: fake)


def test_file_new_material_tool_follows_the_setting(monkeypatch):
    fake = Course()
    tool_env(monkeypatch, fake)
    out = tools_courses.file_new_material(course_id=1, course_folder="gdi")
    assert {i["dest"] for i in out["items"]} == GERMAN and out["notes"]["dir"] == "_Seiten & Links"
    monkeypatch.setenv("MOODLE_LAYOUT", "en")
    out = tools_courses.file_new_material(course_id=1, course_folder="gdi")
    assert {i["dest"] for i in out["items"]} == ENGLISH and out["notes"]["dir"] == "_Pages & links"
    write_sync_toml('layout = "de"\n')  # the tool and moodle-sync share sync.toml
    out = tools_courses.file_new_material(course_id=1, course_folder="gdi")
    assert {i["dest"] for i in out["items"]} == GERMAN
    assert tools_courses._layout_name() == "de"
    write_sync_toml('layout = "xx"\n')
    assert tools_courses._layout_name().startswith("invalid:")


def test_download_attachments_layout(monkeypatch, isolated):
    rows = [{"filename": "blatt.pdf", "fileurl": "https://m/a/blatt.pdf", "source": "assignment"},
            {"filename": "meins.pdf", "fileurl": "https://m/a/meins.pdf", "source": "submission"},
            {"filename": "korrektur.pdf", "fileurl": "https://m/a/korrektur.pdf", "source": "feedback"}]
    fake = Course()
    monkeypatch.setattr(tools_coursework, "client", lambda: fake)
    monkeypatch.setattr(tools_coursework, "resolve_course", lambda ref: 1)
    monkeypatch.setattr(tools_courses, "_assignment_by_id", lambda aid, cid: ({"id": 1}, {"name": "Blatt 1"}))
    monkeypatch.setattr(tools_courses, "_moodle_files", lambda *a: list(rows))
    monkeypatch.setattr(tools_courses, "_courses_raw", lambda: [{"id": 1, "shortname": "GdI"}])
    course = isolated / "courses" / "GdI"

    out = tools_coursework.download_attachments(assignment_id=4)
    assert out["dest_dir"] == str((course / "_Anhänge" / "Blatt 1").resolve())
    assert {s["path"] for s in out["saved"]} == {"Aufgabe/blatt.pdf", "Abgabe/meins.pdf", "Feedback/korrektur.pdf"}

    monkeypatch.setenv("MOODLE_LAYOUT", "en")
    again = tools_coursework.download_attachments(assignment_id=4)  # the German folders are reused
    assert again["dest_dir"] == out["dest_dir"] and "saved" not in again and len(again["skipped"]) == 3

    monkeypatch.setattr(tools_courses, "_courses_raw", lambda: [{"id": 1, "shortname": "LA"}])
    fresh = tools_coursework.download_attachments(assignment_id=4)
    assert fresh["dest_dir"] == str((isolated / "courses" / "LA" / "_Attachments" / "Blatt 1").resolve())
    assert {s["path"] for s in fresh["saved"]} == {"Task/blatt.pdf", "Submission/meins.pdf", "Feedback/korrektur.pdf"}
