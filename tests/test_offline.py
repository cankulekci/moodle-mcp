"""Offline tests: no network, no token. Run with `uv run pytest -q`."""

import base64
import hashlib
from pathlib import Path

import pytest

from moodle_mcp import filing
from moodle_mcp.client import flatten_params, place_file_no_overwrite
from moodle_mcp.extract import extract_text
from moodle_mcp.filing import Candidate, Manifest, build_plan, classify, execute_plan, find_uebung_dir, title_from
from moodle_mcp.hubs import is_hub
from moodle_mcp.notes import collect_notes, link_kind, sync_notes
from moodle_mcp.sso_browser import extract_launch_url
from moodle_mcp.token_helper import decode_launch_result


def cand(filename, module, filepath="/", section="", size=10):
    return Candidate(key=f"k/{module}/{filepath}{filename}", filename=filename, filepath=filepath, filesize=size,
                     timemodified=1, mimetype="application/pdf", fileurl="https://x/pluginfile.php/1/f",
                     module_name=module, module_type="folder", cmid=1, section_num=1, section_name=section)


def test_flatten_params():
    assert flatten_params({"courseids": [3, 4], "options": {"userevents": True}}) == {
        "courseids[0]": "3", "courseids[1]": "4", "options[userevents]": "1"}


@pytest.mark.parametrize("filename,module,filepath,expected", [
    ("uebung_assembler1.pdf", "Übung 2  Assembler 1", "/", (2, "Aufgabe")),
    ("slides.pdf", "Übung 2  Assembler 1", "/", (2, "Folien")),
    ("folien01.pdf", "Übung 1 Shell-Kommandos, C-Programme und Make", "/", (1, "Folien")),
    ("loesung_assembler1.pdf", "Lösung 2 Assembler 1", "/", (2, "Lösung")),
    ("main.c", "Lösung 5 Prozessverwaltung", "/loesung05/", (5, "Lösung")),
    ("main.c", "Übung 2  Assembler 1", "/template/", (2, "Aufgabe")),
    ("uebung06-parallelisierung.pdf", "Übungsblatt", "/", (6, "Aufgabe")),
    ("gin3.pdf", "Vorlesungsskript", "/", (None, "Skript")),
    ("KGUE03_Aufgabe.pdf", "Kleingruppenübung", "/", (3, "Aufgabe")),
    ("Organisatorisches.pdf", "Infos", "/", (None, "Unsortiert")),
])
def test_classify(filename, module, filepath, expected):
    _series, n, cat, _ = classify(cand(filename, module, filepath))
    assert (n, cat) == expected


@pytest.mark.parametrize("filename,module,expected", [
    ("kguebung02.pdf", "Kleingruppenübung 2 - Assembler", ("KGÜ", 2, "Aufgabe")),
    ("kgloesung02.pdf", "Kleingruppenübung 2 - Assembler", ("KGÜ", 2, "Lösung")),
    ("PresentationKGÜ2.pdf", "Kleingruppenübung 2 - Assembler", ("KGÜ", 2, "Folien")),
    ("matmul_lsg.tar.gz", "Kleingruppenübung 6 - Parallelisierung", ("KGÜ", 6, "Lösung")),
    ("slides.pdf", "Lösung 3: Assembler 2", ("Übung", 3, "Folien")),
    ("jacobi_solution.zip", "Lösung 6: Funktionen und Parallelisierung", ("Übung", 6, "Lösung")),
])
def test_classify_series(filename, module, expected):
    s, n, cat, _ = classify(cand(filename, module))
    assert (s, n, cat) == expected


def test_title_from():
    assert title_from("Übung 9: Dateisysteme") == "Dateisysteme"
    assert title_from("Übung 2  Assembler 1") == "Assembler 1"
    assert title_from("Lösung 4 Einführung in BS + Speicherverwaltung") == "Einführung in BS + Speicherverwaltung"
    assert title_from("Allgemeines") is None
    assert title_from("Übung 2 : Assembler 1") == "Assembler 1"
    assert title_from("Kleingruppenübung 1 - Einführung in C und Linux") == "Einführung in C und Linux"
    assert title_from("KGÜ4 Aufgabenstellung") is None
    assert title_from("KGÜ 04 - Aufgabe und Musterlösung") is None


def test_find_uebung_dir(tmp_path):
    (tmp_path / "Übung 03 - Assembler 2").mkdir()
    (tmp_path / "Übung 13 - X").mkdir()
    assert find_uebung_dir(tmp_path, 3).name == "Übung 03 - Assembler 2"
    assert find_uebung_dir(tmp_path, 1) is None


def test_decode_launch_result():
    url, passport, token = "https://moodle.example.org", "abc123", "0123456789abcdef0123456789abcdef"
    raw = f"{hashlib.md5((url + passport).encode()).hexdigest()}:::{token}:::privatexyz"
    link = "moodlemobile://token=" + base64.b64encode(raw.encode()).decode()
    assert decode_launch_result(link, url, passport) == token
    with pytest.raises(ValueError):
        decode_launch_result(link, url, "otherpassport")


def test_place_never_overwrites(tmp_path):
    dest = tmp_path / "a.pdf"
    dest.write_bytes(b"old")
    tmp = tmp_path / "t.part"
    tmp.write_bytes(b"new")
    final = place_file_no_overwrite(tmp, dest)
    assert final.name == "a (2).pdf" and dest.read_bytes() == b"old" and final.read_bytes() == b"new"


class FakeClient:
    def __init__(self, files):
        self.files = files  # fileurl -> bytes

    def call(self, fn, **kw):
        if fn == "core_course_get_contents":
            def f(url, name, path="/"):
                return {"type": "file", "filename": name, "filepath": path, "filesize": len(self.files[url]),
                        "timemodified": 100, "mimetype": "application/pdf", "fileurl": url}
            return [
                {"section": 1, "name": "Übungen", "modules": [
                    {"id": 11, "name": "Übung 2  Assembler 1", "modname": "folder", "contents": [
                        f("https://m/pluginfile.php/1/mod_folder/content/0/uebung_assembler1.pdf", "uebung_assembler1.pdf"),
                        f("https://m/pluginfile.php/1/mod_folder/content/0/slides.pdf", "slides.pdf"),
                    ]},
                    {"id": 12, "name": "Übung 9 Dateisysteme", "modname": "folder", "contents": [
                        f("https://m/pluginfile.php/2/mod_folder/content/0/uebung_dateisysteme.pdf", "uebung_dateisysteme.pdf"),
                        f("https://m/pluginfile.php/2/mod_folder/content/0/slides.pdf", "slides.pdf"),
                    ]},
                ]},
            ]
        if fn == "mod_assign_get_assignments":
            return {"courses": []}
        raise AssertionError(fn)

    def download_to_temp(self, url, tmp_dir):
        tmp_dir.mkdir(parents=True, exist_ok=True)
        data = self.files[url]
        p = tmp_dir / f"dl-{abs(hash(url))}.part"
        p.write_bytes(data)
        return p, len(data), hashlib.sha256(data).hexdigest()


def test_plan_and_file(tmp_path, monkeypatch):
    monkeypatch.setattr(filing, "cache_dir", lambda: tmp_path / "cache")
    course = tmp_path / "info3"
    ue2 = course / "Übung 02 - Assembler 1"
    (ue2 / "Aufgabe").mkdir(parents=True)
    (ue2 / "Folien").mkdir()
    (ue2 / "Aufgabe" / "uebung_assembler1.pdf").write_bytes(b"A" * 50)
    (ue2 / "Folien" / "slides.pdf").write_bytes(b"S" * 70)
    files = {
        "https://m/pluginfile.php/1/mod_folder/content/0/uebung_assembler1.pdf": b"A" * 50,
        "https://m/pluginfile.php/1/mod_folder/content/0/slides.pdf": b"S" * 70,
        "https://m/pluginfile.php/2/mod_folder/content/0/uebung_dateisysteme.pdf": b"D" * 33,
        "https://m/pluginfile.php/2/mod_folder/content/0/slides.pdf": b"T" * 70,  # same size as Ü2 slides, other content
    }
    fc = FakeClient(files)
    man = Manifest(tmp_path / "manifest.json")

    plan = build_plan(fc, 1, course, manifest=man)
    by = {(p.module, p.file): p for p in plan}
    assert by[("Übung 2 Assembler 1", "uebung_assembler1.pdf")].status == "present"
    assert by[("Übung 2 Assembler 1", "slides.pdf")].status == "present"
    new_sheet = by[("Übung 9 Dateisysteme", "uebung_dateisysteme.pdf")]
    assert new_sheet.status == "new"
    assert new_sheet.dest.endswith("Übung 09 - Dateisysteme/Aufgabe/uebung_dateisysteme.pdf")

    execute_plan(fc, plan, course, 1, dry_run=True, manifest=man)
    assert not (course / "Übung 09 - Dateisysteme").exists()  # dry run writes nothing

    execute_plan(fc, plan, course, 1, dry_run=False, manifest=man)
    assert (course / "Übung 09 - Dateisysteme" / "Aufgabe" / "uebung_dateisysteme.pdf").read_bytes() == b"D" * 33
    assert (course / "Übung 09 - Dateisysteme" / "Folien" / "slides.pdf").read_bytes() == b"T" * 70
    assert (ue2 / "Folien" / "slides.pdf").read_bytes() == b"S" * 70  # untouched

    # second run: everything present
    plan2 = build_plan(fc, 1, course, manifest=man)
    assert {p.status for p in plan2} == {"present"}


def test_archive_stem_and_kgue_dirs(tmp_path):
    from moodle_mcp.filing import archive_stem, find_uebung_dir, series_root
    assert archive_stem("loesung.src.zip") == "loesung.src"
    assert archive_stem("matmul_lsg.tar.gz") == "matmul_lsg"
    assert archive_stem("a.pdf") is None
    assert series_root(tmp_path, "KGÜ") == tmp_path / "Kleingruppenübungen"
    (tmp_path / "Kleingruppenübungen" / "KGÜ 03 - Rust & BS").mkdir(parents=True)
    (tmp_path / "Übung 03 - Assembler 2").mkdir()
    assert find_uebung_dir(tmp_path, 3, "KGÜ").name == "KGÜ 03 - Rust & BS"
    assert find_uebung_dir(tmp_path, 3, "Übung").name == "Übung 03 - Assembler 2"


def test_subsection_labels():
    from moodle_mcp.filing import _section_labels
    contents = [
        {"section": 4, "name": "KGÜ 04", "modules": [{"modname": "subsection", "instance": 23774, "id": 1}]},
        {"section": 18, "name": "Aufgabe und Musterlösung", "component": "mod_subsection", "itemid": 23774, "modules": []},
    ]
    assert _section_labels(contents)[18] == (4, "KGÜ 04 - Aufgabe und Musterlösung")


def test_classify_et1_kgue():
    s, n, cat, _ = classify(cand("KGUE04_Aufgabe.pdf", "KGÜ4 Aufgabenstellung", section="KGÜ 04 - Aufgabe und Musterlösung"))
    assert (s, n, cat) == ("KGÜ", 4, "Aufgabe")
    s, n, cat, _ = classify(cand("KGÜ03_Hilfsfolien_V02-00.pdf", "KGÜ 3 Hilfsfolien", section="KGÜ 03 - Aufgabe und Musterlösung"))
    assert (s, n, cat) == ("KGÜ", 3, "Folien")


def test_hub_and_link_kind():
    assert is_hub("RWTHmoodle Hilfe")
    assert is_hub("Informationen für Studierende der Fakultät 6")
    assert not is_hub("(VU) Grundgebiete der Informatik 3 - Betriebssysteme")
    assert not is_hub("Höhere Mathematik 1")
    assert link_kind("https://video.rwth-aachen.de/engage/player/123") == "Opencast"
    assert link_kind("https://www.dynexite.de/exam/1") == "Dynexite"
    assert link_kind("https://rwth.zoom.us/j/1") == "Zoom"
    assert link_kind("https://example.org/sheet.pdf") is None


def test_action_events_pages_until_short():
    from moodle_mcp.calendar import action_events, is_timetable
    assert is_timetable("Höhere Mathematik 1 [VO]", None, "course")
    assert not is_timetable("Blatt 3", "assign", "due")
    calls = []

    def call(fn, **kw):
        calls.append(kw.get("aftereventid"))
        if kw.get("aftereventid") == 0:
            return {"events": [{"id": i} for i in range(1, 51)]}
        if kw.get("aftereventid") == 50:
            return {"events": [{"id": 51}, {"id": 52}]}
        return {"events": []}

    got = action_events(call, 0, 100)
    assert [e["id"] for e in got] == list(range(1, 53))
    assert calls == [0, 50]


def test_user_agent_uses_package_version():
    from moodle_mcp.client import USER_AGENT, VERSION
    assert USER_AGENT.startswith(f"moodle-mcp/{VERSION}")
    assert VERSION.count(".") >= 1


def test_mensa_parse_and_alias():
    from moodle_mcp.mensa import parse_menu, resolve
    assert resolve("Academica")[0] == "academica"
    assert resolve("jülich")[0] == "juelich"
    html = '''
    <li class="msp-gericht msp-diet-rind">
      <span class="msp-gericht-name"><strong class="msp-gericht-kategorie">Tellergericht mit Fleisch:</strong>
      Eintopf <sup class="msp-code">1,B</sup></span>
      <span class="msp-preis msp-preis-student">2,60 €</span>
    </li>'''
    dish = parse_menu(html)[0]
    assert dish["name"] == "Eintopf (1,B)"
    assert dish["student"] == "2,60 €"
    assert dish["diet"] == ["beef"]
    assert dish["category"] == "Tellergericht mit Fleisch"


def test_extract_launch_url_ignores_json_escaping():
    raw = r'{"url":"moodlemobile:\/\/token=abc+def\/ghi="}'
    assert extract_launch_url(raw) == "moodlemobile://token=abc+def/ghi="
    assert extract_launch_url("moodlemcp://token=abc") == "moodlemcp://token=abc"
    assert extract_launch_url("no token here") is None


class _NotesClient:
    base_url = "https://moodle.rwth-aachen.de"

    def call(self, fn, **kw):
        if fn == "core_course_get_contents":
            return [{
                "section": 1, "name": "Woche 2",
                "modules": [
                    {"id": 5, "name": "Aufgabenstellung", "modname": "page"},
                    {"id": 6, "name": "Vorlesungsaufzeichnung", "modname": "url", "url": "https://moodle.rwth-aachen.de/mod/url/view.php?id=6",
                     "contents": [{"type": "url", "fileurl": "https://video.rwth-aachen.de/play/abc"}]},
                    {"id": 7, "name": "Dynexite", "modname": "url",
                     "contents": [{"type": "url", "fileurl": "https://moodle.rwth-aachen.de/mod/url/view.php?id=7"}]},
                ],
            }]
        if fn == "mod_page_get_pages_by_courses":
            return {"pages": [{"coursemodule": 5, "name": "Aufgabenstellung", "content": "<p>Blatt 2: Aufgabe 1</p>", "timemodified": 1}]}
        if fn == "mod_url_get_urls_by_courses":
            return {"urls": [
                {"coursemodule": 6, "externalurl": "https://video.rwth-aachen.de/play/abc"},
                {"coursemodule": 7, "externalurl": "https://exam.rwth-aachen.de/dynexite/1"},
            ]}
        raise AssertionError(fn)


def test_notes_file_without_overwrite(tmp_path):
    client = _NotesClient()
    notes = collect_notes(client, 1)
    kinds = {(n.kind, n.host_kind) for n in notes}
    assert ("page", None) in kinds
    assert ("link", "Opencast") in kinds
    assert ("link", "Dynexite") in kinds
    assert all("mod/url/view.php" not in (n.url or "") or n.kind == "page" for n in notes)

    first = sync_notes(client, 1, tmp_path, dry_run=False)
    assert first["counts"]["new"] >= 2
    page = next(p for p in tmp_path.joinpath("_Seiten & Links").rglob("*.txt") if "Aufgabenstellung" in p.name)
    assert "Blatt 2" in page.read_text()
    again = sync_notes(client, 1, tmp_path, dry_run=True)
    assert again["counts"]["new"] == 0
    assert again["counts"]["present"] == first["counts"]["new"]
    # a changed page is saved beside the old one, not over it
    client_changed = _NotesClient()
    orig = client_changed.call

    def call(fn, **kw):
        data = orig(fn, **kw)
        if fn == "mod_page_get_pages_by_courses":
            data["pages"][0]["content"] = "<p>Blatt 2: Aufgabe 1, korrigiert</p>"
        return data

    client_changed.call = call
    updated = sync_notes(client_changed, 1, tmp_path, dry_run=False)
    assert updated["counts"]["updated"] == 1
    assert "korrigiert" not in page.read_text()
    siblings = list(page.parent.glob("Aufgabenstellung*.txt"))
    assert len(siblings) == 2


def test_read_pdf_and_text(tmp_path):
    from pypdf import PdfWriter
    plain = tmp_path / "note.txt"
    plain.write_text("Übung 3, Aufgabe 1\n", encoding="utf-8")
    got = extract_text(plain, 100)
    assert got["ok"] and "Aufgabe 1" in got["text"]
    pdf = tmp_path / "blatt.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(pdf)
    empty = extract_text(pdf, 100)
    assert empty["ok"] and empty["kind"] == "pdf" and empty["pages"] == 1


def test_zip_single_top_folder_not_nested(tmp_path):
    import zipfile
    from moodle_mcp.filing import _extract_zip_safely
    z = tmp_path / "jacobi_solution.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("jacobi_solution/serial.c", "int main(){}")
        zf.writestr("jacobi_solution/Makefile", "all:")
    res = _extract_zip_safely(z)
    assert (tmp_path / "jacobi_solution" / "serial.c").exists()
    assert res["written"] == 2
