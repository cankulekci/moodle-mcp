"""Sort Moodle course material into the local layout

    <Ders>/<course>/Übung NN - <Titel>/{Aufgabe,Lösung,Folien}/
    <Ders>/<course>/_Skript & Folien/          (lecture material without an Übung number)
    <Ders>/<course>/_Neu von Moodle/<Abschnitt>/<Modul>/   (anything we cannot classify)

These are the names of the default preset "de"; layout.py holds the presets. A preset only
names new folders: existing ones are found by the multilingual patterns below.

Rules: never overwrite, never delete. Files that already exist locally (same
name and size inside the Übung folder, or identical content anywhere in the
course folder, or filed earlier according to the manifest) are skipped.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .client import MoodleClient, MoodleError, place_file_no_overwrite, sha256_file, strip_query
from .config import cache_dir, state_dir
from .layout import Layout, category_dir, others, pick
from .layout import configured as configured_layout
from .util import fold, html_to_text, local_dt, nfc, safe_name

try:  # POSIX only: serialises manifest updates between the MCP server and moodle-sync
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

CATEGORIES = ("Aufgabe", "Lösung", "Folien")
FILE_MODULES = {"resource", "folder"}  # plus files attached to assignments
ARCHIVE_EXT = (".zip", ".tar.gz", ".tgz", ".tar")

# All patterns run on fold()-ed text: lowercase, ä->ae, ö->oe, ü->ue, ß->ss.
_NUM_WORDS = (
    r"uebungsblatt|aufgabenblatt|hausaufgabe|uebung|ubung|exercises?|sheet|blatt|tutorium|tutorial|"
    r"loesung|losung|solutions?|folien|slides|kgue|(?<![a-z])gue|(?<![a-z])ue|(?<![a-z])ha"
)
# "(?![./]\d{1,2}[./])": "Übung 12.05.2025" is a date, not Übung 12; "Übung 3.2" stays 3.
NUM_RE = re.compile(rf"(?:{_NUM_WORDS})\s*(?:nr\.?|no\.?|nummer)?\s*[-_#.:]?\s*0*(\d{{1,2}})(?!\d)(?![./]\d{{1,2}}[./])")
UEBUNG_DIR_RE = re.compile(r"^(?:uebung|ubung|blatt|exercise|sheet|tutorium)\s*0*(\d{1,2})(?!\d)")
KGUE_DIR_RE = re.compile(
    r"^(?:kgue|kg|kleingruppenuebung|kleingruppe|(?:small[- ])?group exercise)\s*0*(\d{1,2})(?!\d)")
# Kleingruppenübungen (small-group tutorials) are numbered separately from the Globalübung
KGUE_RE = re.compile(r"kleingruppen|kgue|(?<![a-z])kg(?=uebung|loesung)")

LOESUNG_RE = re.compile(r"loesung|losung|solution|musterloe|(?<![a-z])lsg(?![a-z])|(?<![a-z])sol(?![a-z])")
FOLIEN_RE = re.compile(r"folien|(?<![a-z])slides?(?![a-z])|praesentation|presentation|handout")
AUFGABE_RE = re.compile(
    r"uebung|ubung|aufgabe|blatt|sheet|exercise|template|vorlage|angabe|kgue|(?<![a-z])ue(?![a-z])|(?<![a-z])code(?![a-z])"
)
SKRIPT_RE = re.compile(r"skript|script|vorlesung|lecture|kapitel|chapter|(?<![a-z])vl(?![a-z])|formel")

_TITLE_PREFIX = re.compile(
    r"^\s*(?:Kleingruppenübung|KGÜ|KGUE|Übungsblatt|Aufgabenblatt|Übung|Uebung|Ubung|Lösung|Loesung|Musterlösung|Blatt|Exercise|Sheet|"
    r"Tutorium|Tutorial|Folien|Slides|Hausaufgabe)\s*(?:Nr\.?\s*)?0*\d{1,2}(?!\d)\s*[-–—:.)]*\s*",
    re.IGNORECASE,
)

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


@dataclass
class Candidate:
    key: str
    filename: str
    filepath: str
    filesize: int
    timemodified: int
    mimetype: str
    fileurl: str
    module_name: str
    module_type: str
    cmid: int | None
    section_num: int | None
    section_name: str


@dataclass
class PlanItem:
    file: str
    module: str
    section: str
    size: int
    status: str  # new | present | conflict | updated | skipped
    category: str
    series: str | None
    number: int | None
    confidence: str
    dest: str | None = None
    reason: str = ""
    _cand: Candidate | None = field(default=None, repr=False)

    def public(self) -> dict:
        d = asdict(self)
        d.pop("_cand", None)
        return {k: v for k, v in d.items() if v not in (None, "")}


# --- classification -----------------------------------------------------------

def extract_number(*texts: str) -> int | None:
    for t in texts:
        if not t:
            continue
        m = NUM_RE.search(fold(t))
        if m:
            n = int(m.group(1))
            if 0 < n < 60:
                return n
    return None


def classify(c: Candidate) -> tuple[str | None, int | None, str, str]:
    """Return (series 'Übung'|'KGÜ'|None, number, category, confidence)."""
    stem = c.filename.rsplit(".", 1)[0]
    number = extract_number(c.module_name, c.filepath, stem, c.section_name)
    levels = [fold(stem), fold(c.filepath), fold(c.module_name), fold(c.section_name)]

    if number is None:
        if any(SKRIPT_RE.search(t) or FOLIEN_RE.search(t) for t in levels[:3]):
            return None, None, "Skript", "medium"
        if SKRIPT_RE.search(levels[3]):
            return None, None, "Skript", "low"
        return None, None, "Unsortiert", "low"

    series = "KGÜ" if any(KGUE_RE.search(t) for t in levels) else "Übung"
    for i, t in enumerate(levels):
        conf = "high" if i < 3 else "medium"
        if LOESUNG_RE.search(t):
            return series, number, "Lösung", conf
        if FOLIEN_RE.search(t):
            return series, number, "Folien", conf
        if AUFGABE_RE.search(t):
            return series, number, "Aufgabe", conf
    return series, number, "Aufgabe", "low"


_GENERIC_TITLE = re.compile(
    r"^(?:aufgabenstellung|aufgaben?|angabe|musterloesung|loesung|loesungen|hilfsfolien?|folien|slides|"
    r"praesentation|presentation|blatt|uebungsblatt|zettel|material|materialien|zusatzmaterialien?)"
    r"(?:\s+(?:und|&)\s+\S+)?$"
)


def title_from(name: str) -> str | None:
    if not name:
        return None
    t = nfc(name)
    if not _TITLE_PREFIX.match(t):
        return None
    t = _TITLE_PREFIX.sub("", t, count=1)
    t = re.sub(r"[-_ ]\d{8}$", "", t).strip(" -–—:.")
    t = safe_name(t, fallback="")
    if not t or _GENERIC_TITLE.match(fold(t)):
        return None  # "KGÜ4 Aufgabenstellung" carries no topic
    return t


def _find_named(course_dir: Path, layout: Layout, field: str) -> Path | None:
    """An existing folder named like this preset's `field` prefixes, else like another preset's."""
    if not course_dir.is_dir():
        return None
    children = [c for c in sorted(course_dir.iterdir()) if c.is_dir()]
    for lay in (layout, *others(layout)):
        prefixes = getattr(lay, field)
        for child in children:
            if fold(child.name).lstrip("_ ").startswith(prefixes):
                return child
    return None


def series_root(course_dir: Path, series: str, layout: Layout | None = None) -> Path:
    if series == "Übung":
        return course_dir
    layout = layout or configured_layout()
    return _find_named(course_dir, layout, "group_parent_prefixes") or course_dir / layout.group_parent


def find_uebung_dir(course_dir: Path, number: int, series: str = "Übung",
                    layout: Layout | None = None) -> Path | None:
    """The existing folder of exercise `number`, whatever preset (or person) named it."""
    root = series_root(course_dir, series, layout)
    regex = UEBUNG_DIR_RE if series == "Übung" else KGUE_DIR_RE
    if not root.is_dir():
        return None
    for child in sorted(root.iterdir()):
        if child.is_dir():
            m = regex.match(fold(child.name))
            if m and int(m.group(1)) == number:
                return child
    return None


def archive_stem(filename: str) -> str | None:
    low = filename.lower()
    for ext in ARCHIVE_EXT:
        if low.endswith(ext) and len(filename) > len(ext):
            return filename[: -len(ext)]
    return None


def find_skript_dir(course_dir: Path, layout: Layout | None = None) -> Path:
    layout = layout or configured_layout()
    return _find_named(course_dir, layout, "lecture_prefixes") or course_dir / layout.lecture


def manifest_key(fileurl: str) -> str:
    """Stable id for a Moodle file, ignoring the revision counter in the URL."""
    url = strip_query(fileurl).replace("/webservice/pluginfile.php", "/pluginfile.php")
    return re.sub(r"/(content|introattachment)/\d+/", r"/\1/", url)


# --- manifest -----------------------------------------------------------------

class Manifest:
    """Which Moodle file was filed where. Shared by the MCP server and moodle-sync, so save()
    takes a lock, re-reads the file and merges this instance's changes into it."""

    def __init__(self, path: Path | None = None):
        self.path = path or state_dir() / "filed.json"
        self.data = self._load()
        self._changed: dict[str, dict] = {}
        self._folders: dict[str, str] = {}

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("files", {})
        data.setdefault("course_folders", {})
        return data

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(self.path.name + ".lock"), "a") as lock:
            if fcntl is not None:
                fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._load()
            data["files"].update(self._changed)
            data["course_folders"].update(self._folders)
            fd, tmp = tempfile.mkstemp(prefix=".filed-", suffix=".tmp", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, indent=1, ensure_ascii=False)
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            self.data = data
        self._changed.clear()
        self._folders.clear()

    def get(self, key: str) -> dict | None:
        return self.data["files"].get(key)

    def put(self, key: str, **info: Any) -> None:
        entry = {**info, "recorded_at": int(time.time())}
        self.data["files"][key] = entry
        self._changed[key] = entry

    def set_folder(self, course_id: int | str, folder: str) -> None:
        self.data["course_folders"][str(course_id)] = folder
        self._folders[str(course_id)] = folder


# --- candidate collection ----------------------------------------------------

def _section_labels(contents: list[dict]) -> dict[int, tuple[int, str]]:
    """section number -> (top-level section number, label).

    Moodle 4.5 subsections ("mod_subsection") are delegated sections listed at the end
    of the course; their own name ("Aufgabe und Musterlösung") lacks the week, so the
    label becomes "<parent section> - <subsection>" (e.g. "KGÜ 04 - Aufgabe und Musterlösung")."""
    parent_of_item: dict[int, tuple[int, str]] = {}
    for sec in contents:
        for mod in sec.get("modules", []):
            if mod.get("modname") == "subsection" and mod.get("instance"):
                parent_of_item[int(mod["instance"])] = (sec.get("section"), html_to_text(sec.get("name")))
    labels: dict[int, tuple[int, str]] = {}
    for sec in contents:
        snum, sname = sec.get("section"), html_to_text(sec.get("name"))
        if sec.get("component") == "mod_subsection" and sec.get("itemid") in parent_of_item:
            pnum, pname = parent_of_item[sec["itemid"]]
            labels[snum] = (pnum, f"{pname} - {sname}")
        else:
            labels[snum] = (snum, sname)
    return labels


def collect_candidates(
    client: MoodleClient,
    course_id: int,
    sections: list[int] | None = None,
    skip_sections: str | None = None,
    skip_modules: str | None = None,
) -> list[Candidate]:
    """sections: top-level section numbers to include (subsections count as their parent).
    skip_sections / skip_modules: case-insensitive regexes on section label / module name."""
    contents = client.call("core_course_get_contents", courseid=course_id)
    labels = _section_labels(contents)
    skip_s = re.compile(skip_sections, re.I) if skip_sections else None
    skip_m = re.compile(skip_modules, re.I) if skip_modules else None
    cm_section: dict[int, tuple[int, str]] = {}
    out: list[Candidate] = []
    for sec in contents:
        snum, sname = labels.get(sec.get("section"), (sec.get("section"), html_to_text(sec.get("name"))))
        for mod in sec.get("modules", []):
            cm_section[mod["id"]] = (snum, sname)
            if sections is not None and snum not in sections:
                continue
            if mod.get("modname") not in FILE_MODULES:
                continue
            if (skip_s and skip_s.search(sname)) or (skip_m and skip_m.search(html_to_text(mod.get("name")))):
                continue
            for f in mod.get("contents") or []:
                if f.get("type") != "file" or not f.get("fileurl"):
                    continue
                out.append(Candidate(
                    key=manifest_key(f["fileurl"]),
                    filename=nfc(f.get("filename") or "file"),
                    filepath=nfc(f.get("filepath") or "/"),
                    filesize=int(f.get("filesize") or 0),
                    timemodified=int(f.get("timemodified") or 0),
                    mimetype=f.get("mimetype") or "",
                    fileurl=f["fileurl"],
                    module_name=html_to_text(mod.get("name")),
                    module_type=mod.get("modname") or "",
                    cmid=mod.get("id"),
                    section_num=snum,
                    section_name=sname,
                ))
    # assignment sheets are often attached to the assignment itself
    try:
        res = client.call("mod_assign_get_assignments", courseids=[course_id])
    except MoodleError:
        # no assignment access: course files are still filed, only attached sheets are missing
        res = {"courses": []}
    seen = {c.key for c in out}
    for course in res.get("courses", []):
        for a in course.get("assignments", []):
            snum, sname = cm_section.get(a.get("cmid"), (None, ""))
            if sections is not None and snum not in sections:
                continue
            if (skip_s and skip_s.search(sname)) or (skip_m and skip_m.search(html_to_text(a.get("name")))):
                continue
            for f in a.get("introattachments") or []:
                if not f.get("fileurl"):
                    continue
                key = manifest_key(f["fileurl"])
                if key in seen:
                    continue
                seen.add(key)
                out.append(Candidate(
                    key=key,
                    filename=nfc(f.get("filename") or "file"),
                    filepath=nfc(f.get("filepath") or "/"),
                    filesize=int(f.get("filesize") or 0),
                    timemodified=int(f.get("timemodified") or 0),
                    mimetype=f.get("mimetype") or "",
                    fileurl=f["fileurl"],
                    module_name=html_to_text(a.get("name")),
                    module_type="assign",
                    cmid=a.get("cmid"),
                    section_num=snum,
                    section_name=sname,
                ))
    return out


# --- planning -----------------------------------------------------------------

def _index_local(course_dir: Path, dir_index: dict[str, list[Path]] | None = None) -> dict[int, list[Path]]:
    by_size: dict[int, list[Path]] = {}
    if not course_dir.is_dir():
        return by_size
    for root, dirs, files in os.walk(course_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        if dir_index is not None:
            for d in dirs:
                dir_index.setdefault(nfc(d).lower(), []).append(Path(root) / d)
        for f in files:
            if f.startswith("."):
                continue
            p = Path(root) / f
            try:
                by_size.setdefault(p.stat().st_size, []).append(p)
            except OSError:
                pass
    return by_size


def _rel_subpath(filepath: str) -> list[str]:
    parts = [safe_name(p) for p in filepath.strip("/").split("/") if p and p not in (".", "..")]
    return parts


def build_plan(
    client: MoodleClient,
    course_id: int,
    course_dir: Path,
    sections: list[int] | None = None,
    titles: dict[int, str] | None = None,
    include_videos: bool = False,
    max_file_mb: float = 300,
    ignore_manifest: bool = False,
    manifest: Manifest | None = None,
    exclude_module_ids: list[int] | None = None,
    skip_sections: str | None = None,
    skip_modules: str | None = None,
    layout: Layout | None = None,
) -> list[PlanItem]:
    """layout: names for folders this plan creates (default: MOODLE_LAYOUT, else "de")."""
    layout = layout or configured_layout()
    manifest = manifest or Manifest()
    titles = {str(k): v for k, v in (titles or {}).items()}
    excluded = set(exclude_module_ids or [])
    cands = [c for c in collect_candidates(client, course_id, sections, skip_sections, skip_modules)
             if c.cmid not in excluded]
    local_dirs: dict[str, list[Path]] = {}
    local_by_size = _index_local(course_dir, local_dirs)

    classified = [(c, *classify(c)) for c in cands]

    # choose a folder for every (series, number); reuse existing ones
    new_dir_for: dict[tuple[str, int], Path] = {}
    for key in sorted({(ser, num) for _, ser, num, _, _ in classified if num is not None}):
        ser, n = key
        existing = find_uebung_dir(course_dir, n, ser, layout)
        if existing:
            new_dir_for[key] = existing
            continue
        prefix = layout.exercise if ser == "Übung" else layout.group
        # titles may be keyed with any preset's prefix: "Übung 9", "Exercise 9", "KGÜ 7", ...
        named = (f"{lay.exercise if ser == 'Übung' else lay.group} {n}" for lay in (layout, *others(layout)))
        title = next((titles[k] for k in named if titles.get(k)), None) or (
            titles.get(str(n)) if ser == "Übung" else None)
        if not title:
            ranked = sorted(
                (c for c, s2, num, cat, _ in classified if (s2, num) == key),
                key=lambda c: (0 if AUFGABE_RE.search(fold(c.module_name)) and not LOESUNG_RE.search(fold(c.module_name)) else 1),
            )
            for c in ranked:
                title = title_from(c.module_name) or title_from(c.section_name)
                if title:
                    break
        name = f"{prefix} {n:02d} - {safe_name(title)}" if title else f"{prefix} {n:02d}"
        new_dir_for[key] = series_root(course_dir, ser, layout) / name

    skript_dir = find_skript_dir(course_dir, layout)
    unsorted_dir = pick(course_dir, layout, "unsorted")
    items: list[PlanItem] = []
    for c, series, number, category, conf in classified:
        item = PlanItem(
            file=(c.filepath.rstrip("/") + "/" + c.filename) if c.filepath not in ("", "/") else c.filename,
            module=c.module_name, section=c.section_name, size=c.filesize,
            status="new", category=category, series=series, number=number, confidence=conf, _cand=c,
        )
        items.append(item)

        ext = os.path.splitext(c.filename)[1].lower()
        if not include_videos and (c.mimetype.startswith("video/") or ext in VIDEO_EXT):
            item.status, item.reason = "skipped", "video (include_videos=false)"
            continue
        if c.filesize > max_file_mb * 1024 * 1024:
            item.status, item.reason = "skipped", f"larger than {max_file_mb} MB"
            continue

        # destination
        sub = _rel_subpath(c.filepath)
        if number is not None:
            base = category_dir(new_dir_for[(series, number)], category, layout)
            scope = new_dir_for[(series, number)]
        elif category == "Skript":
            base, scope = skript_dir, skript_dir
        else:
            base = unsorted_dir / safe_name(c.section_name or layout.general) / safe_name(c.module_name or layout.module)
            scope = course_dir
        dest = base.joinpath(*sub, safe_name(c.filename))
        item.dest = str(dest)

        # already filed earlier, unchanged on Moodle, and still on disk?
        prev = None if ignore_manifest else manifest.get(c.key)
        if prev and prev.get("timemodified") == c.timemodified:
            if prev.get("baseline"):  # recorded by `moodle-sync --baseline`: the user has it
                item.status, item.reason, item.dest = "present", "recorded as already on disk", None
                continue
            where = _still_on_disk(prev, local_by_size)
            if where:
                item.status, item.reason, item.dest = "present", "filed earlier", str(where)
                continue
            item.reason = "filed earlier, but no copy is on disk any more; downloading it again"
            prev = None

        # same name + same size somewhere in the Übung folder (or the target dir)? Only for
        # files never filed by this tool: for a known file, a new Moodle date means new content.
        same_name = [] if prev else [
            p for p in local_by_size.get(c.filesize, [])
            if nfc(p.name).lower() == safe_name(c.filename).lower() and _is_within(p, scope)
        ]
        if same_name:
            item.status, item.reason, item.dest = "present", "same name and size exists", str(same_name[0])
            continue

        # archive that was already unpacked (a folder with the archive's name exists)?
        stem = archive_stem(c.filename)
        unpacked = [d for d in local_dirs.get(nfc(stem).lower(), []) if _is_within(d, scope)] if stem else []
        if unpacked:
            item.status, item.reason, item.dest = "present", "archive already unpacked", str(unpacked[0])
            continue

        if prev:
            item.status = "updated"
            item.reason = "changed on Moodle since it was filed; saved next to the old one"
            item.dest = str(_dated(dest, c.timemodified))
            continue

        if dest.exists():
            item.status = "conflict"
            item.reason = "a different file with this name exists; new one gets a date suffix"
            item.dest = str(_dated(dest, c.timemodified))
            continue

        if local_by_size.get(c.filesize) and not item.reason:
            item.reason = "same-size local file(s) exist; content is compared when downloading"
    return items


def _still_on_disk(prev: dict, local_by_size: dict[int, list[Path]]) -> Path | None:
    """The filed copy, or an identical file the user moved elsewhere in the course folder."""
    dest = prev.get("dest")
    if dest and Path(dest).is_file():
        return Path(dest)
    size, digest = prev.get("size"), prev.get("sha256")
    if not size or not digest:  # an empty file equals every other empty file: content finds nothing
        return None
    for p in local_by_size.get(int(size), []):
        try:
            if sha256_file(p) == digest:
                return p
        except OSError:
            continue
    return None


def _is_within(p: Path, parent: Path) -> bool:
    try:
        p.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _dated(dest: Path, ts: int) -> Path:
    stamp = local_dt(ts or time.time()).strftime("%Y-%m-%d")
    return dest.with_name(f"{dest.stem.rstrip()} (Moodle {stamp}){dest.suffix}")


# --- execution ----------------------------------------------------------------

def execute_plan(
    client: MoodleClient,
    items: list[PlanItem],
    course_dir: Path,
    course_id: int,
    extract_zips: bool = False,
    dry_run: bool = True,
    manifest: Manifest | None = None,
    max_zip_mb: float = 2000,
) -> dict:
    """Download and file the planned items. A dry run downloads nothing and writes nothing."""
    if dry_run:
        return {"filed": [], "errors": []}
    manifest = manifest or Manifest()
    local_by_size = _index_local(course_dir)
    filed, errors = [], []

    tmp_root = cache_dir()
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="file-", dir=tmp_root) as tmp_name:
        tmp_dir = Path(tmp_name)
        for item in items:
            c = item._cand
            if c is None or item.status not in ("new", "conflict", "updated"):
                continue
            try:
                tmp, size, digest = client.download_to_temp(c.fileurl, tmp_dir)
            except Exception as e:  # noqa: BLE001 - one broken file must not stop the others
                item.status, item.reason = "error", str(e)
                errors.append({"file": item.file, "error": str(e)})
                continue
            try:
                # not for empty files: any other empty file would count as "the same content"
                match = next((p for p in local_by_size.get(size, []) if _same_digest(p, digest)), None) if size else None
                if match:
                    item.status, item.reason, item.dest = "present", f"identical content already at {match}", str(match)
                    manifest.put(c.key, timemodified=c.timemodified, size=size, sha256=digest, dest=str(match),
                                 course_id=course_id)
                    continue
                final = place_file_no_overwrite(tmp, Path(item.dest))
                item.dest = str(final)
                # files filed in this run are not added to local_by_size on purpose: Moodle sometimes
                # has the same file in two weeks, and each week's folder should still get its copy.
                manifest.put(c.key, timemodified=c.timemodified, size=size, sha256=digest, dest=str(final),
                             course_id=course_id)
                entry: dict[str, Any] = {"file": item.file, "dest": str(final), "category": item.category}
                if extract_zips and final.suffix.lower() == ".zip":
                    entry["extracted"] = _extract_zip_safely(final, max_total=int(max_zip_mb * 1024 * 1024))
                filed.append(entry)
            except OSError as e:
                item.status, item.reason = "error", f"{e.strerror or e}"
                errors.append({"file": item.file, "error": f"could not save: {e.strerror or e}"})
            finally:
                tmp.unlink(missing_ok=True)

    manifest.save()
    return {"filed": filed, "errors": errors}


def _same_digest(path: Path, digest: str) -> bool:
    try:
        return sha256_file(path) == digest
    except OSError:
        return False


ZIP_MAX_ENTRIES = 20_000


def _extract_zip_safely(zpath: Path, max_total: int = 2000 << 20, max_entries: int = ZIP_MAX_ENTRIES) -> dict:
    """Extract next to the zip into a folder named after it; skip files that exist.

    Zip bombs are refused before writing (too many entries, or too large uncompressed per the
    headers) and stopped while writing (headers can lie)."""
    target = zpath.with_suffix("")
    out: dict[str, Any] = {"dir": str(target), "written": 0, "skipped_existing": 0}
    written_bytes = 0
    try:
        with zipfile.ZipFile(zpath) as zf:
            entries = [i for i in zf.infolist()
                       if not i.filename.startswith("__MACOSX/") and not i.filename.endswith(".DS_Store")]
            if len(entries) > max_entries:
                out["error"] = f"not extracted: {len(entries)} entries (limit {max_entries})"
                return out
            declared = sum(i.file_size for i in entries)
            if declared > max_total:
                out["error"] = f"not extracted: {declared / 1e6:.0f} MB uncompressed (limit {max_total / 1e6:.0f} MB)"
                return out
            # "x.zip" containing a single top folder "x/" is unpacked as x/..., not x/x/...
            tops = {i.filename.replace("\\", "/").split("/")[0] for i in entries}
            strip = len(tops) == 1 and nfc(next(iter(tops))) == nfc(target.name) and any("/" in i.filename for i in entries)
            for info in entries:
                parts = [safe_name(p) for p in info.filename.replace("\\", "/").split("/") if p and p not in (".", "..")]
                if strip:
                    parts = parts[1:]
                if not parts or info.is_dir():
                    continue
                dest = target.joinpath(*parts)
                if not _is_within(dest, target):
                    continue
                if dest.exists():
                    out["skipped_existing"] += 1
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with zf.open(info) as src, open(dest, "xb") as dst:
                        while chunk := src.read(1 << 20):
                            written_bytes += len(chunk)
                            if written_bytes > max_total:
                                raise _ZipTooLarge
                            dst.write(chunk)
                except FileExistsError:
                    out["skipped_existing"] += 1
                    continue
                except BaseException:
                    dest.unlink(missing_ok=True)  # only our own half-written file
                    raise
                out["written"] += 1
    except _ZipTooLarge:
        out["error"] = f"stopped: more than {max_total / 1e6:.0f} MB uncompressed"
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, ValueError, OSError) as e:
        # RuntimeError: encrypted entry; NotImplementedError: unsupported compression
        out["error"] = f"{type(e).__name__}: {e}"
    return out


class _ZipTooLarge(Exception):
    pass
