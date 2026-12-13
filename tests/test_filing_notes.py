"""Filing plan, manifest, zip safety and page/link notes."""

import hashlib
import zipfile

from moodle_mcp import filing
from moodle_mcp.filing import Candidate, Manifest, _extract_zip_safely, build_plan, classify, execute_plan, extract_number
from moodle_mcp.notes import sync_notes


class Files:
    """Fake Moodle with one folder module whose files are given as {name: bytes}."""

    def __init__(self, files, name="Material"):
        self.files = files
        self.name = name
        self.downloads = 0

    def url(self, name):
        return f"https://m/pluginfile.php/1/mod_folder/content/0/{name}"

    def call(self, fn, **kw):
        if fn == "core_course_get_contents":
            return [{"section": 1, "name": "Woche 1", "modules": [{"id": 11, "name": self.name, "modname": "folder",
                     "contents": [{"type": "file", "filename": n, "filepath": "/", "filesize": len(d),
                                   "timemodified": 100, "mimetype": "application/pdf", "fileurl": self.url(n)}
                                  for n, d in self.files.items()]}]}]
        if fn == "mod_assign_get_assignments":
            return {"courses": []}
        raise AssertionError(fn)

    def download_to_temp(self, url, tmp_dir, max_bytes=None):
        self.downloads += 1
        data = self.files[url.rsplit("/", 1)[1]]
        p = tmp_dir / f"dl-{self.downloads}.part"
        p.write_bytes(data)
        return p, len(data), hashlib.sha256(data).hexdigest()


def test_dates_are_not_exercise_numbers():
    assert extract_number("Übung 12.05.2025") is None
    assert extract_number("Übung 12") == 12 and extract_number("Blatt_03") == 3
    assert extract_number("Uebung 4 (12.05.)") == 4


def test_kgue_series_from_the_folder_path():
    c = Candidate(key="k", filename="blatt.pdf", filepath="/KGÜ 3/", filesize=1, timemodified=1,
                  mimetype="application/pdf", fileurl="u", module_name="Material", module_type="folder",
                  cmid=1, section_num=1, section_name="")
    assert classify(c)[:2] == ("KGÜ", 3)


def test_dry_run_downloads_nothing(tmp_path):
    fake = Files({"a.pdf": b"A"})
    man = Manifest(tmp_path / "m.json")
    plan = build_plan(fake, 1, tmp_path / "c", manifest=man)
    assert execute_plan(fake, plan, tmp_path / "c", 1, dry_run=True, manifest=man) == {"filed": [], "errors": []}
    assert fake.downloads == 0 and not (tmp_path / "c").exists()


def test_empty_files_are_filed_too(tmp_path, monkeypatch):
    monkeypatch.setattr(filing, "cache_dir", lambda: tmp_path / "cache")
    fake = Files({"leer.txt": b"", "a.pdf": b"A"})
    man = Manifest(tmp_path / "m.json")
    course = tmp_path / "c"
    (course / "code").mkdir(parents=True)
    (course / "code" / "__init__.py").write_bytes(b"")  # an unrelated empty file is not "the same file"
    plan = build_plan(fake, 1, course, manifest=man)
    assert {p.file for p in plan if p.status == "new"} == {"leer.txt", "a.pdf"}
    out = execute_plan(fake, plan, course, 1, dry_run=False, manifest=man)
    assert len(out["filed"]) == 2 and out["errors"] == []
    assert {p.status for p in build_plan(fake, 1, course, manifest=man)} == {"present"}  # and only once
    next(course.rglob("leer.txt")).unlink()
    assert {p.file: p.status for p in build_plan(fake, 1, course, manifest=man)} == {"leer.txt": "new", "a.pdf": "present"}


def test_lost_copy_is_fetched_again_and_moved_copy_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(filing, "cache_dir", lambda: tmp_path / "cache")
    fake = Files({"a.pdf": b"AAAA"})
    man = Manifest(tmp_path / "m.json")
    course = tmp_path / "c"
    execute_plan(fake, build_plan(fake, 1, course, manifest=man), course, 1, dry_run=False, manifest=man)
    filed = next(course.rglob("a.pdf"))
    moved = course / "elsewhere" / "renamed.pdf"
    moved.parent.mkdir()
    filed.rename(moved)
    assert build_plan(fake, 1, course, manifest=man)[0].status == "present"  # found by content
    moved.unlink()
    item = build_plan(fake, 1, course, manifest=man)[0]
    assert item.status == "new" and "again" in item.reason


def test_same_name_check_uses_the_saved_name(tmp_path):
    fake = Files({"a:b.pdf": b"XY"})
    course = tmp_path / "c"
    plan = build_plan(fake, 1, course, manifest=Manifest(tmp_path / "m.json"))
    dest = plan[0].dest
    from pathlib import Path
    Path(dest).parent.mkdir(parents=True)
    Path(dest).write_bytes(b"XY")
    again = build_plan(fake, 1, course, manifest=Manifest(tmp_path / "m2.json"))
    assert again[0].status == "present"


def test_manifest_saves_merge(tmp_path):
    path = tmp_path / "filed.json"
    one, two = Manifest(path), Manifest(path)
    one.put("k1", dest="a")
    two.put("k2", dest="b")
    two.set_folder(5, "GdI")
    one.save()
    two.save()
    data = Manifest(path).data
    assert set(data["files"]) == {"k1", "k2"} and data["course_folders"] == {"5": "GdI"}
    assert not list(tmp_path.glob(".filed-*"))


def _zip(path, files):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def test_zip_limits_and_traversal(tmp_path):
    many = _zip(tmp_path / "many.zip", {f"f{i}.txt": "x" for i in range(30)})
    res = _extract_zip_safely(many, max_entries=10)
    assert "30 entries" in res["error"] and not (tmp_path / "many").exists()

    big = _zip(tmp_path / "big.zip", {"zeros.bin": b"\0" * 200_000})
    res = _extract_zip_safely(big, max_total=1000)
    assert "uncompressed" in res["error"] and not (tmp_path / "big" / "zeros.bin").exists()

    evil = _zip(tmp_path / "evil.zip", {"../escape.txt": "x", "/abs.txt": "y", "ok/in.txt": "z"})
    res = _extract_zip_safely(evil)
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path.parent / "escape.txt").exists()
    assert (tmp_path / "evil" / "ok" / "in.txt").read_text() == "z"

    (tmp_path / "evil" / "ok" / "in.txt").write_text("mine")
    again = _extract_zip_safely(evil)
    assert (tmp_path / "evil" / "ok" / "in.txt").read_text() == "mine" and again["skipped_existing"] >= 1

    broken = tmp_path / "broken.zip"
    broken.write_bytes(b"PK\x03\x04 not really")
    assert "error" in _extract_zip_safely(broken)


class Pages:
    base_url = "https://moodle.example.org"

    def __init__(self, text):
        self.text = text

    def call(self, fn, **kw):
        if fn == "core_course_get_contents":
            return [{"section": 1, "name": "Woche 2", "modules": [{"id": 5, "name": "Aufgabenstellung", "modname": "page"}]}]
        if fn == "mod_page_get_pages_by_courses":
            return {"pages": [{"coursemodule": 5, "name": "Aufgabenstellung", "content": self.text, "timemodified": 1}]}
        if fn == "mod_url_get_urls_by_courses":
            return {"urls": []}
        raise AssertionError(fn)


def test_notes_never_pile_up_copies(tmp_path):
    assert sync_notes(Pages("<p>Blatt 2</p>"), 1, tmp_path, dry_run=False)["counts"]["new"] == 1
    changed = Pages("<p>Blatt 2, korrigiert</p>")
    assert sync_notes(changed, 1, tmp_path, dry_run=False)["counts"]["updated"] == 1
    for _ in range(3):  # later runs see the saved copy and add nothing
        again = sync_notes(changed, 1, tmp_path, dry_run=False)
        assert again["counts"].get("updated", 0) == 0 and again["counts"].get("new", 0) == 0
    # a layout-only difference is not a change either
    assert sync_notes(Pages("<div>Blatt   2,<br>korrigiert</div>"), 1, tmp_path, dry_run=False)["counts"].get("updated", 0) == 0
    notes = list(tmp_path.rglob("Aufgabenstellung*.txt"))
    assert len(notes) == 2
    assert not [p for p in tmp_path.rglob(".moodle-tmp-*")]  # the temp folder is always removed
