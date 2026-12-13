"""Page activities, book chapters and external links (Dynexite, Opencast, Zoom, Jupyter, Git).

Pages and links are filed as text under <course>/_Seiten & Links/ (layout "de"; "_Pages & links"
in "en", see layout.py), never overwriting an
existing file. A changed page is saved beside the old file as "Name (Moodle YYYY-MM-DD).txt",
once: a later run finds the identical copy and writes nothing.
"""

from __future__ import annotations

import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .client import MoodleClient, MoodleError, place_file_no_overwrite
from .layout import Layout, pick
from .layout import configured as configured_layout
from .util import html_to_text, loose, nfc, redact, safe_name

__all__ = ["NOTES_DIR", "Note", "collect_notes", "sync_notes", "link_kind", "redact", "book_chapters", "chapter_text"]

NOTES_DIR = "_Seiten & Links"  # the "de" preset's name; kept for scripts that import it
_NO_SECTION = "Allgemein"  # what collect_notes calls a section without a name (also in tool output)
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")

# First match wins. Host and path, lowercased.
_KINDS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"video\.rwth-aachen\.de|opencast"), "Opencast"),
    (re.compile(r"dynexite|exam\.rwth"), "Dynexite"),
    (re.compile(r"zoom\.us|rwth\.zoom|zoom\.rwth"), "Zoom"),
    (re.compile(r"jupyter|jupyterhub|lab\.rwth"), "Jupyter"),
    (re.compile(r"git\.rwth|gitlab"), "Git"),
    (re.compile(r"sciebo"), "Sciebo"),
    (re.compile(r"online\.rwth-aachen|rwthonline"), "RWTHonline"),
    (re.compile(r"bigbluebutton|(?:^|\.)bbb\."), "BigBlueButton"),
    (re.compile(r"moodle\.rwth-aachen\.de"), "Moodle"),
]
_LINK_MODS = {"url", "lti", "opencast"}


def link_kind(url: str | None) -> str | None:
    if not url:
        return None
    host = urlsplit(url).netloc.lower()
    blob = f"{host}{urlsplit(url).path.lower()}"
    for pat, name in _KINDS:
        if pat.search(blob) or pat.search(host):
            return name
    return None


@dataclass
class Note:
    key: str
    kind: str  # page | link
    name: str
    section: str
    body: str
    modified: int
    url: str | None = None
    host_kind: str | None = None
    cmid: int | None = None


def _call(client: MoodleClient, fn: str, **params):
    try:
        return client.call(fn, **params)
    except MoodleError:
        return None


def _section_of(contents: list[dict]) -> dict[int, str]:
    out: dict[int, str] = {}
    for sec in contents:
        name = html_to_text(sec.get("name")) or "Allgemein"
        for mod in sec.get("modules") or []:
            out[mod["id"]] = name
    return out


def collect_notes(client: MoodleClient, course_id: int, contents: list[dict] | None = None) -> list[Note]:
    if contents is None:
        contents = client.call("core_course_get_contents", courseid=course_id)
    sections = _section_of(contents)
    notes: list[Note] = []
    seen: set[str] = set()

    pages = _call(client, "mod_page_get_pages_by_courses", courseids=[course_id]) or {}
    for p in pages.get("pages") or []:
        cmid = p.get("coursemodule")
        body = html_to_text(p.get("content") or "", 20_000)
        intro = html_to_text(p.get("intro") or "", 2000)
        text = body or intro
        if not text and not p.get("name"):
            continue
        key = f"page:{cmid}"
        seen.add(key)
        notes.append(Note(
            key=key, kind="page", name=html_to_text(p.get("name")) or f"Seite {cmid}",
            section=sections.get(cmid, "Allgemein"), body=text,
            modified=int(p.get("timemodified") or 0), cmid=cmid,
            url=f"{client.base_url}/mod/page/view.php?id={cmid}",
        ))

    urls = _call(client, "mod_url_get_urls_by_courses", courseids=[course_id]) or {}
    external: dict[int, str] = {}
    for u in urls.get("urls") or []:
        if u.get("coursemodule") and u.get("externalurl"):
            external[u["coursemodule"]] = u["externalurl"]

    moodle_host = urlsplit(client.base_url).netloc
    for sec in contents:
        sname = html_to_text(sec.get("name")) or "Allgemein"
        for mod in sec.get("modules") or []:
            cmid = mod.get("id")
            modname = mod.get("modname") or ""
            found: list[str] = []
            if cmid in external:
                found.append(external[cmid])
            for f in mod.get("contents") or []:
                if f.get("type") == "url" and f.get("fileurl"):
                    found.append(f["fileurl"].split("?")[0] if "pluginfile" in f["fileurl"] else f["fileurl"])
            if modname in _LINK_MODS:
                blob = " ".join(filter(None, [mod.get("description"), mod.get("url")]))
                found += _URL_RE.findall(html_to_text(blob) + " " + (blob or ""))
            for raw in found:
                url = redact(raw).rstrip(".,)")
                if not url.startswith("http"):
                    continue
                if "pluginfile.php" in url or "webservice/" in url:
                    continue
                parts = urlsplit(url)
                if parts.netloc == moodle_host and "/mod/" in parts.path:
                    continue
                key = f"link:{cmid}:{url}"
                if key in seen:
                    continue
                seen.add(key)
                kind = link_kind(url)
                name = html_to_text(mod.get("name")) or url
                if kind and kind.lower() not in name.lower():
                    name = f"{name} ({kind})"
                notes.append(Note(
                    key=key, kind="link", name=name, section=sname, body=url,
                    modified=int(mod.get("timemodified") or 0), url=url, host_kind=kind, cmid=cmid,
                ))
    return notes


# --- Books ---------------------------------------------------------------------------

def book_chapters(client: MoodleClient, course_id: int, contents: list[dict] | None = None) -> list[dict]:
    """Chapters of book activities, in book order. Text is fetched separately (chapter_text)."""
    if contents is None:
        contents = client.call("core_course_get_contents", courseid=course_id)
    out = []
    for sec in contents:
        sname = html_to_text(sec.get("name")) or "Allgemein"
        for mod in sec.get("modules") or []:
            if mod.get("modname") != "book":
                continue
            book = html_to_text(mod.get("name"))
            for f in mod.get("contents") or []:
                if f.get("type") != "file" or f.get("filename") != "index.html" or not f.get("fileurl"):
                    continue
                chapter = (f.get("filepath") or "").strip("/")
                title = html_to_text(f.get("content")) or f"Chapter {chapter}"
                out.append({
                    "cmid": mod["id"], "book": book, "chapter_id": int(chapter) if chapter.isdigit() else None,
                    "name": f"{book} › {title}", "section": sname, "fileurl": f["fileurl"],
                    "modified": int(f.get("timemodified") or 0),
                    "url": f"{client.base_url}/mod/book/view.php?id={mod['id']}"
                           + (f"&chapterid={chapter}" if chapter.isdigit() else ""),
                })
    return out


def chapter_text(client: MoodleClient, fileurl: str, max_bytes: int = 4 << 20) -> str:
    with tempfile.TemporaryDirectory(prefix="moodle-book-") as tmp:
        path, _size, _digest = client.download_to_temp(fileurl, Path(tmp), max_bytes=max_bytes)
        html = path.read_text(encoding="utf-8", errors="replace")
    return html_to_text(html, 40_000)


# --- Filing ----------------------------------------------------------------------------

def _dest(course_dir: Path, note: Note, layout: Layout) -> Path:
    root = pick(course_dir, layout, "notes")
    if (note.section or _NO_SECTION) == _NO_SECTION:
        section_dir = pick(root, layout, "general")
    else:
        section_dir = root / safe_name(note.section, layout.section)
    return section_dir / f"{safe_name(note.name, note.kind)}.txt"


def _render(note: Note) -> str:
    lines = [note.name, f"type: {note.kind}"]
    if note.host_kind:
        lines.append(f"kind: {note.host_kind}")
    if note.url:
        lines.append(note.url)
    if note.kind == "page" and note.body or note.kind == "link" and note.body and note.body != note.url:
        lines += ["", note.body]
    return "\n".join(lines).rstrip() + "\n"


def _versions(dest: Path) -> list[Path]:
    """dest and the copies written beside it: 'X.txt', 'X (Moodle 2026-01-31).txt', 'X (2).txt'..."""
    if not dest.parent.is_dir():
        return []
    pat = re.compile(
        rf"^{re.escape(nfc(dest.stem).rstrip())}(?: \(Moodle \d{{4}}-\d{{2}}-\d{{2}}\))?(?: \(\d+\))?"
        rf"{re.escape(dest.suffix)}$"
    )
    return [p for p in dest.parent.iterdir() if p.is_file() and pat.match(nfc(p.name))]


def _same_text(path: Path, key: str) -> bool:
    try:
        return loose(path.read_text(encoding="utf-8", errors="replace")) == key
    except OSError:
        return False


def sync_notes(client: MoodleClient, course_id: int, course_dir: Path, dry_run: bool = True,
               only_cmids: set[int] | None = None, layout: Layout | None = None) -> dict:
    """Write new or changed pages/links. An existing file is never replaced.

    A note counts as present when the file or any copy beside it has the same text, ignoring
    layout (so a formatting change in this tool does not create copies).
    only_cmids: limit to these activities (the sections chosen in file_new_material).
    layout: names for folders that do not exist yet (default: MOODLE_LAYOUT, else "de")."""
    layout = layout or configured_layout()
    try:
        notes = collect_notes(client, course_id)
    except MoodleError as e:
        return {"ok": False, "error": str(e), "items": []}
    if only_cmids is not None:
        notes = [n for n in notes if n.cmid in only_cmids]
    items = []
    tmp_ctx = None
    try:
        for note in notes:
            dest = _dest(course_dir, note, layout)
            text = _render(note)
            key = loose(text)
            versions = _versions(dest)
            if not versions:
                status = "new"
            elif any(_same_text(p, key) for p in versions):
                status = "present"
            else:
                status = "updated"
            item = {"path": str(dest.relative_to(course_dir)), "status": status, "kind": note.kind, "name": note.name,
                    "host_kind": note.host_kind, "url": note.url, "cmid": note.cmid}
            if not dry_run and status != "present":
                if tmp_ctx is None:
                    course_dir.mkdir(parents=True, exist_ok=True)
                    tmp_ctx = tempfile.TemporaryDirectory(prefix=".moodle-tmp-", dir=course_dir)
                fd, tmp_name = tempfile.mkstemp(prefix="note-", suffix=".txt", dir=tmp_ctx.name)
                with open(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                target = dest
                if status == "updated":
                    day = time.strftime("%Y-%m-%d", time.localtime(note.modified or time.time()))
                    target = dest.with_name(f"{dest.stem.rstrip()} (Moodle {day}){dest.suffix}")
                final = place_file_no_overwrite(Path(tmp_name), target)
                item["path"] = str(final.relative_to(course_dir))
                item["wrote"] = True
            items.append({k: v for k, v in item.items() if v is not None})
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    return {
        "ok": True,
        "dir": str(pick(course_dir, layout, "notes")),
        "dry_run": dry_run,
        "counts": {s: sum(1 for i in items if i["status"] == s) for s in ("new", "updated", "present")},
        "items": items,
    }


def pages_for_tool(client: MoodleClient, course_id: int, cmid: int | None = None, limit: int = 8000) -> list[dict]:
    """Page activities as text (kept for scripts; the course_pages tool pages and adds books)."""
    out = []
    for n in collect_notes(client, course_id):
        if n.kind != "page" or (cmid and n.cmid != cmid):
            continue
        out.append({"cmid": n.cmid, "name": n.name, "section": n.section, "url": n.url,
                    "chars": len(n.body), "truncated": len(n.body) > limit, "content": n.body[:limit]})
    return out


def links_for_tool(client: MoodleClient, course_id: int) -> list[dict]:
    return [
        {"cmid": n.cmid, "name": n.name, "section": n.section, "url": n.url, "kind": n.host_kind}
        for n in collect_notes(client, course_id) if n.kind == "link"
    ]
