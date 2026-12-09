"""Sort Moodle course material into the local layout

    <Ders>/<course>/Übung NN - <Titel>/{Aufgabe,Lösung,Folien}/
    <Ders>/<course>/_Skript & Folien/          (lecture material without an Übung number)
    <Ders>/<course>/_Neu von Moodle/<Abschnitt>/<Modul>/   (anything we cannot classify)

Rules: never overwrite, never delete. Files that already exist locally (same
name and size inside the Übung folder, or identical content anywhere in the
course folder, or filed earlier according to the manifest) are skipped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .client import MoodleClient, MoodleError, place_file_no_overwrite, sha256_file, strip_query
from .config import cache_dir, state_dir
from .util import fold, html_to_text, nfc, safe_name

CATEGORIES = ("Aufgabe", "Lösung", "Folien")
SKRIPT_DIR_DEFAULT = "_Skript & Folien"
UNSORTED_DIR = "_Neu von Moodle"
KGUE_PARENT_DEFAULT = "Kleingruppenübungen"
FILE_MODULES = {"resource", "folder"}  # plus files attached to assignments
ARCHIVE_EXT = (".zip", ".tar.gz", ".tgz", ".tar")

# All patterns run on fold()-ed text: lowercase, ä->ae, ö->oe, ü->ue, ß->ss.
_NUM_WORDS = (
    r"uebungsblatt|aufgabenblatt|hausaufgabe|uebung|ubung|exercises?|sheet|blatt|tutorium|tutorial|"
    r"loesung|losung|solutions?|folien|slides|kgue|(?<![a-z])gue|(?<![a-z])ue|(?<![a-z])ha"
)
NUM_RE = re.compile(rf"(?:{_NUM_WORDS})\s*(?:nr\.?|no\.?|nummer)?\s*[-_#.:]?\s*0*(\d{{1,2}})(?!\d)")
UEBUNG_DIR_RE = re.compile(r"^(?:uebung|ubung|blatt|exercise|sheet|tutorium)\s*0*(\d{1,2})(?!\d)")
KGUE_DIR_RE = re.compile(r"^(?:kgue|kg|kleingruppenuebung|kleingruppe)\s*0*(\d{1,2})(?!\d)")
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

    series = "KGÜ" if any(KGUE_RE.search(t) for t in (levels[2], levels[0], levels[3])) else "Übung"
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


def series_root(course_dir: Path, series: str) -> Path:
    if series == "Übung":
        return course_dir
    if course_dir.is_dir():
        for child in sorted(course_dir.iterdir()):
            if child.is_dir() and fold(child.name).lstrip("_ ").startswith("kleingruppen"):
                return child
    return course_dir / KGUE_PARENT_DEFAULT


def find_uebung_dir(course_dir: Path, number: int, series: str = "Übung") -> Path | None:
    root = series_root(course_dir, series)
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


def find_skript_dir(course_dir: Path) -> Path:
    if course_dir.is_dir():
        for child in sorted(course_dir.iterdir()):
            if child.is_dir() and fold(child.name).lstrip("_ ").startswith("skript"):
                return child
    return course_dir / SKRIPT_DIR_DEFAULT


def manifest_key(fileurl: str) -> str:
    """Stable id for a Moodle file, ignoring the revision counter in the URL."""
    url = strip_query(fileurl).replace("/webservice/pluginfile.php", "/pluginfile.php")
    return re.sub(r"/(content|introattachment)/\d+/", r"/\1/", url)


# --- manifest -----------------------------------------------------------------

class Manifest:
    def __init__(self, path: Path | None = None):
        self.path = path or state_dir() / "filed.json"
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("files", {})
        self.data.setdefault("course_folders", {})

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str) -> dict | None:
        return self.data["files"].get(key)

    def put(self, key: str, **info: Any) -> None:
        self.data["files"][key] = {**info, "recorded_at": int(time.time())}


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
                if f.get("type") != "file" or not f.get("fileurl") or not f.get("filesize"):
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
) -> list[PlanItem]:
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
        existing = find_uebung_dir(course_dir, n, ser)
        if existing:
            new_dir_for[key] = existing
            continue
        prefix = "Übung" if ser == "Übung" else "KGÜ"
        title = titles.get(f"{prefix} {n}") or (titles.get(str(n)) if ser == "Übung" else None)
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
        new_dir_for[key] = series_root(course_dir, ser) / name

    skript_dir = find_skript_dir(course_dir)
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
            base = new_dir_for[(series, number)] / category
            scope = new_dir_for[(series, number)]
        elif category == "Skript":
            base, scope = skript_dir, skript_dir
        else:
            base = course_dir / UNSORTED_DIR / safe_name(c.section_name or "Allgemein") / safe_name(c.module_name or "Modul")
            scope = course_dir
        dest = base.joinpath(*sub, safe_name(c.filename))
        item.dest = str(dest)

        # already filed earlier?
        prev = None if ignore_manifest else manifest.get(c.key)
        if prev and prev.get("timemodified") == c.timemodified:
            item.status, item.reason = "present", f"filed earlier -> {prev.get('dest')}"
            item.dest = prev.get("dest")
            continue

        # same name + same size somewhere in the Übung folder (or the target dir)?
        same_name = [
            p for p in local_by_size.get(c.filesize, [])
            if nfc(p.name).lower() == c.filename.lower() and _is_within(p, scope)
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

        if local_by_size.get(c.filesize):
            item.reason = "same-size local file(s) exist; content is compared after download"
    return items


def _is_within(p: Path, parent: Path) -> bool:
    try:
        p.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _dated(dest: Path, ts: int) -> Path:
    stamp = time.strftime("%Y-%m-%d", time.localtime(ts or time.time()))
    return dest.with_name(f"{dest.stem} (Moodle {stamp}){dest.suffix}")


# --- execution ----------------------------------------------------------------

def execute_plan(
    client: MoodleClient,
    items: list[PlanItem],
    course_dir: Path,
    course_id: int,
    extract_zips: bool = False,
    dry_run: bool = True,
    manifest: Manifest | None = None,
) -> dict:
    """Download/compare files. In dry_run, only size-matched candidates are
    downloaded (to the cache) so the plan can tell 'identical copy exists'."""
    manifest = manifest or Manifest()
    local_by_size = _index_local(course_dir)
    tmp_dir = cache_dir() / "tmp"
    filed, errors = [], []
    recorded = False

    for item in items:
        c = item._cand
        if c is None or item.status not in ("new", "conflict", "updated"):
            continue
        same_size = local_by_size.get(c.filesize, [])
        if dry_run and not same_size:
            continue
        try:
            tmp, size, digest = client.download_to_temp(c.fileurl, tmp_dir)
        except Exception as e:  # noqa: BLE001
            item.status, item.reason = "error", str(e)
            errors.append({"file": item.file, "error": str(e)})
            continue
        try:
            match = next((p for p in local_by_size.get(size, []) if sha256_file(p) == digest), None)
            if match:
                item.status, item.reason, item.dest = "present", f"identical content already at {match}", str(match)
                # recorded even in dry runs (only the app's own state file is written), so the
                # next run does not have to download the file again just to compare it
                manifest.put(c.key, timemodified=c.timemodified, size=size, sha256=digest, dest=str(match), course_id=course_id)
                recorded = True
                continue
            if dry_run:
                item.reason = "same size but different content"
                continue
            final = place_file_no_overwrite(tmp, Path(item.dest))
            item.dest = str(final)
            # files filed in this run are not added to local_by_size on purpose: Moodle sometimes
            # has the same file in two weeks, and each week's folder should still get its copy.
            manifest.put(c.key, timemodified=c.timemodified, size=size, sha256=digest, dest=str(final), course_id=course_id)
            entry = {"file": item.file, "dest": str(final), "category": item.category}
            if extract_zips and final.suffix.lower() == ".zip":
                entry["extracted"] = _extract_zip_safely(final)
            filed.append(entry)
        finally:
            if tmp.exists():
                tmp.unlink()

    if not dry_run or recorded:
        manifest.save()
    return {"filed": filed, "errors": errors}


def _extract_zip_safely(zpath: Path) -> dict:
    """Extract next to the zip into a folder named after it; skip files that exist."""
    target = zpath.with_suffix("")
    out = {"dir": str(target), "written": 0, "skipped_existing": 0}
    try:
        with zipfile.ZipFile(zpath) as zf:
            entries = [i for i in zf.infolist()
                       if not i.filename.startswith("__MACOSX/") and not i.filename.endswith(".DS_Store")]
            # "x.zip" containing a single top folder "x/" is unpacked as x/..., not x/x/...
            tops = {i.filename.replace("\\", "/").split("/")[0] for i in entries}
            strip = len(tops) == 1 and nfc(next(iter(tops))) == nfc(target.name) and any("/" in i.filename for i in entries)
            for info in entries:
                name = info.filename
                parts = [safe_name(p) for p in name.replace("\\", "/").split("/") if p and p not in (".", "..")]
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
                with zf.open(info) as src, open(dest, "xb") as dst:
                    shutil.copyfileobj(src, dst)
                out["written"] += 1
    except zipfile.BadZipFile as e:
        out["error"] = str(e)
    return out
