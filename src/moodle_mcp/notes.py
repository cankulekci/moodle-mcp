"""Page activities and external links (Dynexite, Opencast, Zoom, Jupyter, Git).

Filed as text under <course>/_Seiten & Links/, never overwriting an existing file.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .client import MoodleClient, MoodleError, place_file_no_overwrite
from .util import html_to_text, safe_name

NOTES_DIR = "_Seiten & Links"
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


def redact(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"(token=)[A-Za-z0-9._~-]+", r"\1***", text)
    text = re.sub(r"(tokenpluginfile\.php/)[A-Za-z0-9]+/", r"\1***/", text)
    return text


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


def collect_notes(client: MoodleClient, course_id: int) -> list[Note]:
    contents = client.call("core_course_get_contents", courseid=course_id)
    sections = _section_of(contents)
    notes: list[Note] = []
    seen: set[str] = set()

    pages = _call(client, "mod_page_get_pages_by_courses", courseids=[course_id]) or {}
    for p in pages.get("pages") or []:
        cmid = p.get("coursemodule")
        body = html_to_text(redact(p.get("content") or ""), 20_000)
        intro = html_to_text(redact(p.get("intro") or ""), 2000)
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
            # pages already filed; still pick external links out of other modules' descriptions only for link mods
            moodle_host = urlsplit(client.base_url).netloc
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


def _dest(course_dir: Path, note: Note) -> Path:
    return course_dir / NOTES_DIR / safe_name(note.section or "Allgemein", "Abschnitt") / f"{safe_name(note.name, note.kind)}.txt"


def _render(note: Note) -> str:
    lines = [note.name, f"type: {note.kind}"]
    if note.host_kind:
        lines.append(f"kind: {note.host_kind}")
    if note.url:
        lines.append(note.url)
    if note.kind == "page" and note.body:
        lines += ["", note.body]
    elif note.kind == "link" and note.body and note.body != note.url:
        lines += ["", note.body]
    return "\n".join(lines).rstrip() + "\n"


def sync_notes(client: MoodleClient, course_id: int, course_dir: Path, dry_run: bool = True) -> dict:
    """Write new or changed pages/links. An existing file is never replaced."""
    try:
        notes = collect_notes(client, course_id)
    except MoodleError as e:
        return {"ok": False, "error": str(e), "items": []}
    items = []
    for note in notes:
        dest = _dest(course_dir, note)
        body = _render(note).encode("utf-8")
        digest = hashlib.sha256(body).hexdigest()
        status = "new"
        if dest.exists():
            try:
                same = hashlib.sha256(dest.read_bytes()).hexdigest() == digest
            except OSError:
                same = False
            status = "present" if same else "updated"
        rel = str(dest.relative_to(course_dir))
        item = {"path": rel, "status": status, "kind": note.kind, "name": note.name,
                "host_kind": note.host_kind, "url": note.url, "cmid": note.cmid}
        if not dry_run and status != "present":
            tmp_dir = course_dir / ".moodle-tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix="note-", suffix=".txt", dir=tmp_dir)
            os.close(fd)
            tmp = Path(tmp_name)
            tmp.write_bytes(body)
            target = dest
            if status == "updated":
                stamp = note.modified or 0
                import time
                day = time.strftime("%Y-%m-%d", time.localtime(stamp or time.time()))
                target = dest.with_name(f"{dest.stem} (Moodle {day}){dest.suffix}")
            final = place_file_no_overwrite(tmp, target)
            item["path"] = str(final.relative_to(course_dir))
            item["wrote"] = True
        items.append({k: v for k, v in item.items() if v is not None})
    return {
        "ok": True,
        "dir": str(course_dir / NOTES_DIR),
        "dry_run": dry_run,
        "counts": {s: sum(1 for i in items if i["status"] == s) for s in ("new", "updated", "present")},
        "items": items,
    }


def pages_for_tool(client: MoodleClient, course_id: int, cmid: int | None = None, limit: int = 8000) -> list[dict]:
    out = []
    for n in collect_notes(client, course_id):
        if n.kind != "page" or (cmid and n.cmid != cmid):
            continue
        text = n.body
        out.append({
            "cmid": n.cmid, "name": n.name, "section": n.section, "url": n.url,
            "truncated": len(text) > limit,
            "content": text[:limit],
        })
    return out


def links_for_tool(client: MoodleClient, course_id: int) -> list[dict]:
    return [
        {"cmid": n.cmid, "name": n.name, "section": n.section, "url": n.url, "kind": n.host_kind}
        for n in collect_notes(client, course_id) if n.kind == "link"
    ]
