"""moodle-sync: mirror new Moodle material into ~/Downloads/Ders without an agent.

    uv run moodle-sync            # download + file new material
    uv run moodle-sync --dry-run  # only show what would happen
    uv run moodle-sync --baseline # mark everything on Moodle as known
    uv run moodle-sync --install --every 120   # macOS: every 2 h via launchd
    uv run moodle-sync --uninstall

Which courses go where is configured in ~/.config/moodle-mcp/sync.toml (created on first run).
Never overwrites or deletes files (same rules as file_new_material).
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from . import config
from .calendar import action_events
from .client import MoodleClient, MoodleError
from .filing import Manifest, build_plan, execute_plan
from .hubs import is_hub
from .notes import sync_notes
from .util import fmt_ts, html_to_text

CONFIG_PATH = Path(config.setting("MOODLE_SYNC_CONFIG", "~/.config/moodle-mcp/sync.toml")).expanduser()
LABEL = "local.moodle-mcp.sync"
PLIST_PATH = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()

DEFAULT_CONFIG = """\
# moodle-sync configuration: which Moodle courses are mirrored into which folder.
# folder: relative to ~/Downloads/Ders (or absolute). Course ids: list_courses.
# Optional per course:
#   skip_sections = "regex"   skip sections whose name matches (subsections: "<Woche> - <Unterabschnitt>")
#   skip_modules  = "regex"   skip modules whose name matches
#   sections      = [1, 2]    only these top-level section numbers
#   extract_zips  = true      unpack new .zip files next to them
#   max_file_mb   = 300
# Files go to <folder>/Übung NN - Titel/{Aufgabe,Lösung,Folien}/ and
# <folder>/Kleingruppenübungen/KGÜ NN - Titel/{Aufgabe,Lösung,Folien}/ (see README).

# Notify about deadlines that are this close (each deadline only once). 0 = off.
remind_deadlines_hours = 48
# Notify about new announcements (Ankündigungen) in the synced courses.
announcements = true

[[course]]
id = 0              # replace with a course id from list_courses
folder = "course"
# skip_modules = "Handreichung|First Steps"
# extract_zips = true
# skip_sections = "Zusatzmaterialien|Tutoren"
"""


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(DEFAULT_CONFIG, encoding="utf-8")
        print(f"Created {CONFIG_PATH}")
    with open(CONFIG_PATH, "rb") as fh:
        return tomllib.load(fh)


def notify(title: str, message: str) -> None:
    if sys.platform != "darwin":
        return
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    script = f'display notification "{esc(message[:240])}" with title "{esc(title)}"'
    subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, timeout=20)


def _state_path() -> Path:
    return config.state_dir() / "sync_state.json"


def _load_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    _state_path().write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")


_ABBREV = [
    (r"Grundgebiete der Informatik", "GdI"), (r"Grundgebiete der Elektrotechnik", "GET"),
    (r"Höhere Mathematik", "HM"), (r"Mathematische Methoden der Elektrotechnik", "MMET"),
    (r"Elektrotechnisches Praktikum", "ET-Prak."), (r"Praktikum", "Prak."),
    (r"Kleingruppenübung|Kleingruppen", "KGÜ"), (r"Betriebssysteme und Systemsicherheit", "BS"),
    (r"Einführung in die Schaltungsanalyse", ""), (r"Signale und Systeme", "SuS"),
    (r"Computer Engineering", "CE"), (r"\bfür\b", ""), (r"Programmiersprachen", "PS"),
    (r"Theoretische Informationstechnik", "TI"), (r"Einführung in die Medizintechnik", "Medizintechnik"),
    (r"Kommunikationstechnik", "KT"), (r"Kommunikationsnetze", "KN"),
    (r"Entrepreneurship 101\s*[-–]\s*", "E101 "), (r"Thinking (?:&|and) Acting Like an Entrepreneur", "Think & Act"),
    (r"Thinking like an entrepreneur and becoming one", "Think like one"),
]


def short_course(name: str | None) -> str:
    """'(VU) Grundgebiete der Informatik 3 - Betriebssysteme …' -> 'GdI 3 - BS'."""
    import re
    t = html_to_text(name or "")
    t = re.sub(r"^\([A-Z0-9]+\)\s*", "", t)
    t = re.sub(r"^\[[^\]]*\]\s*(?:\d{1,2}\.\d{1,2}\.\d{2,4}\s*-\s*)?", "", t)   # "[81PV00031] 11.08.2026 - "
    t = re.sub(r"\s*\[[^\]]*\]\s*$", "", t)          # "[26ws-61.30511]"
    t = re.sub(r"\s*\((?:VO|VU|UE|TU|PR|SE|PT)\)\s*$", "", t)
    t = re.sub(r"\s+\d{2}[ws]$", "", t)
    for pat, rep in _ABBREV:
        t = re.sub(pat, rep, t)
    t = re.sub(r"\s*-\s*-\s*", " - ", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -")
    return t[:28]


def _announcements(client: MoodleClient, course_ids: list[int], since: int, names: dict[int, str] | None = None) -> list[dict]:
    out = []
    try:
        forums = client.call("mod_forum_get_forums_by_courses", courseids=course_ids)
    except MoodleError:
        return out
    for f in forums:
        if f.get("type") != "news" or not f.get("numdiscussions", 1):
            continue
        try:
            res = client.call("mod_forum_get_forum_discussions", forumid=f["id"], sortorder=-1, page=0, perpage=5)
        except MoodleError:
            continue
        for d in res.get("discussions", []):
            if (d.get("created") or 0) > since:
                out.append({"course_id": f.get("course"), "course": short_course((names or {}).get(f.get("course"))),
                            "subject": html_to_text(d.get("subject")), "author": d.get("userfullname"),
                            "time": d.get("created"), "when": fmt_ts(d.get("created")),
                            "forum": html_to_text(f.get("name")),
                            "discussion_id": d.get("discussion"),
                            "replies": d.get("numreplies") or 0,
                            "message": html_to_text(d.get("message"), 8000),
                            "attachments": [{"name": a.get("filename"), "size": a.get("filesize"),
                                             "fileurl": (a.get("fileurl") or "").split("?")[0]}
                                            for a in d.get("attachments") or [] if a.get("fileurl")],
                            "url": f"{client.base_url}/mod/forum/discuss.php?d={d.get('discussion')}"})
    out.sort(key=lambda x: -(x["time"] or 0))
    return out


def _deadlines(client: MoodleClient, hours: int, already: set[int] | None = None, back_hours: int = 0) -> list[dict]:
    now = int(time.time())
    try:
        events = action_events(
            client.call, now - back_hours * 3600, now + hours * 3600,
        )
    except MoodleError:
        return []
    out = []
    for ev in events:
        if already and ev["id"] in already:
            continue
        action = ev.get("action") or {}
        out.append({"id": ev["id"], "name": html_to_text(ev.get("activityname") or ev.get("name")),
                    "course_id": (ev.get("course") or {}).get("id"),
                    "course": short_course((ev.get("course") or {}).get("fullname") or (ev.get("course") or {}).get("shortname")),
                    "type": ev.get("modulename"), "time": ev.get("timesort"), "when": fmt_ts(ev.get("timesort")),
                    "overdue": (ev.get("timesort") or 0) < now, "action": action.get("name"),
                    "url": ev.get("url") or action.get("url")})
    return out


def _client() -> tuple[MoodleClient | None, str | None]:
    token, _src = config.find_token()
    if not token:
        return None, "no_token: run `moodle-mcp-token` in a terminal"
    client = MoodleClient(config.moodle_url(), token)
    try:
        client.site_info()
    except MoodleError as e:
        return None, f"moodle_error: {e}"
    return client, None


def _course_dir(folder: str) -> Path:
    d = Path(os.path.expanduser(folder))
    return d if d.is_absolute() else config.ders_dir() / d


def _plan_course(client: MoodleClient, course: dict, manifest: Manifest):
    return build_plan(
        client, int(course["id"]), _course_dir(course["folder"]), sections=course.get("sections"),
        skip_sections=course.get("skip_sections"), skip_modules=course.get("skip_modules"),
        include_videos=course.get("include_videos", False), max_file_mb=course.get("max_file_mb", 300),
        manifest=manifest,
    )


def status() -> dict:
    """Deadlines, pending files and announcements, without changing any course folder."""
    cfg = load_config()
    state = _load_state()
    client, err = _client()
    res: dict = {"ok": client is not None, "generated_at": int(time.time()), "last_sync": state.get("last_run"),
                 "last_filed": state.get("last_filed", []), "ders_dir": str(config.ders_dir()),
                 "courses": [{"id": int(c["id"]), "folder": c["folder"], "dir": str(_course_dir(c["folder"]))}
                             for c in cfg.get("course", [])],
                 "deadlines": [], "pending": [], "announcements": [], "errors": []}
    if not client:
        res["errors"].append(err)
        return res
    info = client.site_info()
    res["user"] = info.get("fullname")
    res["site"] = info.get("sitename")
    manifest = Manifest()
    for course in cfg.get("course", []):
        try:
            plan = _plan_course(client, course, manifest)
            execute_plan(client, plan, _course_dir(course["folder"]), int(course["id"]), dry_run=True, manifest=manifest)
        except MoodleError as e:
            res["errors"].append(f"{course['folder']}: {e}")
            continue
        todo = [it for it in plan if it.status in ("new", "conflict", "updated")]
        cdir = _course_dir(course["folder"])
        note_files = []
        try:
            noted = sync_notes(client, int(course["id"]), cdir, dry_run=True)
            note_files = [{"path": i["path"], "size": 0, "status": i["status"]}
                          for i in noted.get("items", []) if i.get("status") in ("new", "updated")]
        except MoodleError as e:
            res["errors"].append(f"{course['folder']} notes: {e}")
        res["pending"].append({
            "course_id": int(course["id"]), "folder": course["folder"], "count": len(todo) + len(note_files),
            "bytes": sum(it.size for it in todo),
            "files": [{"path": str(Path(it.dest).relative_to(cdir)) if it.dest else it.file, "size": it.size,
                       "status": it.status} for it in todo] + note_files,
        })
    try:
        res["all_courses"] = courses()["courses"]
        current = {c["id"]: c["fullname"] for c in res["all_courses"] if not c.get("dormant")}
    except MoodleError:
        res["all_courses"], current = [], {}
    res["deadlines"] = _deadlines(client, int(cfg.get("menu_deadline_days", 14)) * 24, back_hours=14 * 24)
    if current:
        res["announcements"] = _announcements(client, list(current), int(time.time()) - 7 * 86400, current)[:8]
    return res


def run(dry_run: bool, baseline: bool, quiet_notify: bool) -> tuple[int, dict]:
    cfg = load_config()
    client, err = _client()
    result: dict = {"ok": False, "dry_run": dry_run, "baseline": baseline, "filed": [], "would_file": [],
                    "announcements": [], "deadlines": [], "errors": [], "lines": []}
    if not client:
        result["errors"].append(err)
        if not quiet_notify:
            notify("Moodle-Sync", "Token yok – moodle-mcp-token çalıştır" if err.startswith("no_token") else err[:200])
        return 2, result

    manifest = Manifest()
    state = _load_state()
    now = int(time.time())
    lines = result["lines"]

    for course in cfg.get("course", []):
        cid, folder = int(course["id"]), course["folder"]
        course_dir = _course_dir(folder)
        try:
            plan = _plan_course(client, course, manifest)
        except MoodleError as e:
            result["errors"].append(f"{folder}: {e}")
            continue
        todo = [it for it in plan if it.status in ("new", "conflict", "updated")]
        if baseline:
            for it in todo:
                c = it._cand
                manifest.put(c.key, timemodified=c.timemodified, size=c.filesize, sha256=None, dest=None,
                             course_id=cid, baseline=True)
            lines.append(f"[{folder}] baseline: {len(todo)} file(s) marked as known, nothing downloaded")
            continue
        out = execute_plan(client, plan, course_dir, cid, extract_zips=course.get("extract_zips", False),
                           dry_run=dry_run, manifest=manifest)
        result["errors"] += [f"{folder}: {e['file']}: {e['error']}" for e in out["errors"]]
        if dry_run:
            would = [it for it in plan if it.status in ("new", "conflict", "updated")]
            lines.append(f"[{folder}] would file {len(would)} file(s):")
            for it in would:
                rel = str(Path(it.dest).relative_to(course_dir)) if it.dest else it.file
                result["would_file"].append({"folder": folder, "path": rel, "size": it.size})
                lines.append(f"    {rel}  ({it.size // 1024} KB)")
        else:
            rel = [str(Path(f["dest"]).relative_to(course_dir)) for f in out["filed"]]
            result["filed"] += [{"folder": folder, "path": r, "abs": str(course_dir / r)} for r in rel]
            lines.append(f"[{folder}] filed {len(rel)} new file(s)" + (":" if rel else ""))
            lines += [f"    {r}" for r in rel]
            manifest.data["course_folders"][str(cid)] = folder
        if not baseline:
            noted = sync_notes(client, cid, course_dir, dry_run=dry_run)
            fresh = [i for i in noted.get("items", []) if i.get("status") in ("new", "updated")]
            if dry_run:
                for i in fresh:
                    result["would_file"].append({"folder": folder, "path": i["path"], "size": 0})
                    lines.append(f"    {i['path']}  (page/link)")
            else:
                wrote = [i for i in noted.get("items", []) if i.get("wrote")]
                result["filed"] += [{"folder": folder, "path": i["path"], "abs": str(course_dir / i["path"])} for i in wrote]
                if wrote:
                    lines.append(f"[{folder}] filed {len(wrote)} page/link note(s)")
                    lines += [f"    {i['path']}" for i in wrote]
            if noted.get("error"):
                result["errors"].append(f"{folder} notes: {noted['error']}")

    if not dry_run and not baseline:
        since = state.get("last_run", now - 3 * 86400)
        if cfg.get("announcements", True):
            result["announcements"] = _announcements(client, [int(c["id"]) for c in cfg.get("course", [])], since)
            for n in result["announcements"]:
                lines.append(f"[Ankündigung] {n['when']} {n['subject']} ({n['author']}) {n['url']}")
        hours = int(cfg.get("remind_deadlines_hours", 0) or 0)
        if hours:
            notified = set(state.get("notified_events", []))
            result["deadlines"] = _deadlines(client, hours, notified)
            for d in result["deadlines"]:
                lines.append(f"[Frist] {d['when']} {d['name']} – {d['course']}")
            state["notified_events"] = sorted(notified | {d["id"] for d in result["deadlines"]})[-500:]

    if not dry_run:
        manifest.save()
        state["last_run"] = now
        if result["filed"]:
            state["last_filed"] = ([{"time": now, **f} for f in result["filed"]] + state.get("last_filed", []))[:30]
        _save_state(state)
        with open(config.state_dir() / "sync.log", "a", encoding="utf-8") as fh:
            fh.write(f"\n=== {fmt_ts(now)}\n" + "\n".join(lines + [f"ERROR {e}" for e in result["errors"]]) + "\n")

    if not quiet_notify and not dry_run and not baseline:
        parts = []
        filed = result["filed"]
        if filed:
            names = ", ".join(Path(f["path"]).name for f in filed[:4])
            parts.append(f"{len(filed)} yeni dosya: {names}" + (" …" if len(filed) > 4 else ""))
        news, due = result["announcements"], result["deadlines"]
        if news:
            parts.append(f"Duyuru: {news[0]['subject']}" + (f" (+{len(news) - 1})" if len(news) > 1 else ""))
        if due:
            parts.append(f"Teslim {due[0]['when']}: {due[0]['name']}" + (f" (+{len(due) - 1})" if len(due) > 1 else ""))
        if result["errors"]:
            parts.append(f"{len(result['errors'])} hata (sync.log)")
        if parts:
            notify("Moodle", " · ".join(parts))
    result["ok"] = not result["errors"]
    return (1 if result["errors"] else 0), result


# --- browsing (JSON, for a local UI) ------------------------------------------

def courses() -> dict:
    """Current courses with short labels, a stable colour slot, and their sync folder."""
    cfg = load_config()
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err], "courses": []}
    now = time.time()
    folders = {int(c["id"]): c["folder"] for c in cfg.get("course", [])}
    raw = client.call("core_enrol_get_users_courses", userid=client.userid)
    def running(c: dict) -> bool:
        return not (c.get("enddate") and c["enddate"] < now)

    def dormant(c: dict) -> bool:
        # hidden from the dashboard and untouched for 45 days (old workshops etc.)
        return bool(c.get("hidden")) and (c.get("lastaccess") or 0) < now - 45 * 86400

    def hub(c: dict) -> bool:
        return is_hub(c.get("fullname"), c.get("shortname"))

    # colour slots go to the active courses first, so listing dormant ones never shifts them
    active = sorted((c for c in raw if running(c) and not dormant(c) and not hub(c)), key=lambda c: c["id"])
    rest = sorted((c for c in raw if running(c) and (dormant(c) or hub(c))), key=lambda c: c["id"])
    current = active + rest
    out = []
    for i, c in enumerate(current):
        full = html_to_text(c.get("fullname"))
        out.append({
            "id": c["id"], "short": short_course(full or c.get("shortname")), "fullname": full,
            "color": i, "folder": folders.get(c["id"]),
            "dir": str(_course_dir(folders[c["id"]])) if c["id"] in folders else None,
            "favourite": bool(c.get("isfavourite")), "hidden": bool(c.get("hidden")),
            "dormant": dormant(c) or hub(c), "hub": hub(c),
            "last_access": c.get("lastaccess"), "url": f"{client.base_url}/course/view.php?id={c['id']}",
        })
    # two courses with the same label (lecture + exercise) get their type: "TI 1 (VO)", "TI 1 (UE)"
    import re
    seen: dict[str, int] = {}
    for o in out:
        seen[o["short"]] = seen.get(o["short"], 0) + 1
    for o in out:
        m = re.search(r"\((VO|VU|UE|TU|PR|SE|PT)\)", o["fullname"] or "")
        if seen[o["short"]] > 1 and m:
            o["short"] = f"{o['short']} ({m.group(1)})"
    return {"ok": True, "errors": [], "courses": out}


def _local_index(course_id: int) -> dict[str, str]:
    """manifest key -> local path for files known to be on disk."""
    m = Manifest()
    out = {}
    for key, info in m.data.get("files", {}).items():
        if info.get("course_id") == course_id and info.get("dest") and Path(info["dest"]).exists():
            out[key] = info["dest"]
    return out


def contents(course_id: int) -> dict:
    from .filing import _section_labels, manifest_key
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err], "sections": []}
    raw = client.call("core_course_get_contents", courseid=course_id)
    labels = _section_labels(raw)
    local = _local_index(course_id)
    # files already in the synced folder (filed earlier, unzipped, or downloaded by hand) count as on disk
    on_disk: dict[tuple[str, int], str] = {}
    folder = {int(c["id"]): c["folder"] for c in load_config().get("course", [])}.get(course_id)
    if folder:
        import os, unicodedata
        for root, dirs, files in os.walk(_course_dir(folder)):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                fp = Path(root) / fn
                try:
                    on_disk.setdefault((unicodedata.normalize("NFC", fn).lower(), fp.stat().st_size), str(fp))
                except OSError:
                    pass
    cache = config.cache_dir() / "files" / str(course_id)
    sections: dict[int, dict] = {}
    order: list[int] = []
    for sec in raw:
        top, label = labels.get(sec.get("section"), (sec.get("section"), html_to_text(sec.get("name"))))
        if top not in sections:
            # a delegated subsection is folded into its parent week
            parent_name = label.split(" - ")[0] if sec.get("component") == "mod_subsection" else html_to_text(sec.get("name"))
            sections[top] = {"number": top, "name": parent_name or f"Section {top}", "summary": html_to_text(sec.get("summary"), 300) or None, "modules": []}
            order.append(top)
        sub = label.split(" - ", 1)[1] if sec.get("component") == "mod_subsection" and " - " in label else None
        for m in sec.get("modules", []):
            if m.get("modname") in ("subsection",):
                continue
            files = []
            for f in m.get("contents") or []:
                if f.get("type") != "file" or not f.get("fileurl") or not f.get("filesize"):
                    continue
                key = manifest_key(f["fileurl"])
                cached = cache / (f.get("filename") or "file")
                import unicodedata as _u
                lp = (local.get(key)
                      or on_disk.get((_u.normalize("NFC", f.get("filename") or "").lower(), f.get("filesize")))
                      or (str(cached) if cached.exists() and cached.stat().st_size == f.get("filesize") else None))
                files.append({"name": f.get("filename"), "path": f.get("filepath") if f.get("filepath") not in (None, "/") else None,
                              "size": f.get("filesize"), "modified": f.get("timemodified"), "mime": f.get("mimetype"),
                              "fileurl": f["fileurl"].split("?")[0], "local": lp})
            links = [f["fileurl"] for f in m.get("contents") or [] if f.get("type") == "url" and f.get("fileurl")]
            if m.get("modname") == "label" and not files:
                continue
            sections[top]["modules"].append({
                "cmid": m["id"], "name": html_to_text(m.get("name")), "type": m.get("modname"), "group": sub,
                "url": m.get("url"), "available": bool(m.get("uservisible", True)),
                "description": html_to_text(m.get("description"), 240) or None, "files": files,
                "links": links,
            })
    secs = [sections[n] for n in order if sections[n]["modules"] or sections[n]["summary"]]
    return {"ok": True, "errors": [], "course_id": course_id, "sections": secs}


def discussion(discussion_id: int) -> dict:
    """All posts of a forum discussion, oldest first (for the announcement reader)."""
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err], "posts": []}
    res = client.call("mod_forum_get_discussion_posts", discussionid=discussion_id, sortby="created", sortdirection="ASC")
    posts = []
    for p in res.get("posts", []):
        posts.append({
            "id": p.get("id"), "parent": p.get("parentid") or None,
            "author": (p.get("author") or {}).get("fullname"),
            "time": p.get("timecreated"), "subject": html_to_text(p.get("subject")),
            "message": html_to_text(p.get("message"), 12000),
            "attachments": [{"name": a.get("filename"), "size": a.get("filesize"),
                             "fileurl": (a.get("fileurl") or a.get("url") or "").split("?")[0]}
                            for a in p.get("attachments") or [] if (a.get("fileurl") or a.get("url"))],
        })
    return {"ok": True, "errors": [], "posts": posts}


def open_file(fileurl: str, course_id: int, filename: str) -> dict:
    """Return a local path for a Moodle file: the filed copy when there is one, else a cached download."""
    from .filing import manifest_key
    from .client import place_file_no_overwrite
    local = _local_index(course_id).get(manifest_key(fileurl))
    if local:
        return {"ok": True, "path": local, "source": "filed"}
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err]}
    cache = config.cache_dir() / "files" / str(course_id)
    target = cache / Path(filename).name
    tmp, size, _digest = client.download_to_temp(fileurl, config.cache_dir() / "tmp")
    if target.exists() and target.stat().st_size == size:
        tmp.unlink()
        return {"ok": True, "path": str(target), "source": "cache"}
    if target.exists():
        target.unlink()  # cache only, never a user folder
    final = place_file_no_overwrite(tmp, target)
    return {"ok": True, "path": str(final), "source": "download"}


# --- launchd -------------------------------------------------------------------

def _sync_command() -> list[str]:
    """How launchd should start moodle-sync: the installed entry point, else uv run in a checkout."""
    beside = Path(sys.executable).parent / "moodle-sync"
    if beside.is_file():
        return [str(beside)]
    found = shutil.which("moodle-sync")
    if found:
        return [found]
    uv = shutil.which("uv") or str(Path("~/.local/bin/uv").expanduser())
    return [uv, "run", "--quiet", "--directory", str(config.PROJECT_DIR), "moodle-sync"]


def install(every_minutes: int) -> None:
    command = _sync_command()
    log = config.state_dir() / "launchd.log"
    plist = {
        "Label": LABEL,
        "ProgramArguments": command,
        "StartInterval": every_minutes * 60,
        "RunAtLoad": True,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:" + str(Path(command[0]).parent)},
        "ProcessType": "Background",
    }
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    with open(PLIST_PATH, "wb") as fh:
        plistlib.dump(plist, fh)
    res = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST_PATH)], capture_output=True, text=True)
    if res.returncode != 0:
        sys.exit(f"launchctl bootstrap failed: {res.stderr.strip()}")
    print(f"Installed {PLIST_PATH}: runs now and every {every_minutes} min. Log: {log}")


def uninstall() -> None:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    if PLIST_PATH.exists():
        PLIST_PATH.unlink()
        print(f"Removed {PLIST_PATH}")
    else:
        print("Not installed.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Mirror new Moodle material into ~/Downloads/Ders.")
    ap.add_argument("--dry-run", action="store_true", help="only show what would be filed")
    ap.add_argument("--baseline", action="store_true",
                    help="mark everything currently on Moodle as known (no download); later runs only fetch new files")
    ap.add_argument("--no-notify", action="store_true", help="no macOS notification")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--status", action="store_true", help="deadlines, pending files, announcements (changes nothing)")
    ap.add_argument("--install", action="store_true", help="run automatically via launchd")
    ap.add_argument("--every", type=int, default=120, help="minutes between automatic runs (default 120)")
    ap.add_argument("--uninstall", action="store_true", help="remove the launchd job")
    ap.add_argument("--config", action="store_true", help="print the config path and exit")
    ap.add_argument("--courses", action="store_true", help="current courses (JSON)")
    ap.add_argument("--contents", type=int, metavar="COURSE_ID", help="sections/modules/files of a course (JSON)")
    ap.add_argument("--open", metavar="FILEURL", help="local path for a Moodle file (downloads to cache if needed)")
    ap.add_argument("--course", type=int, help="course id for --open")
    ap.add_argument("--discussion", type=int, metavar="DISCUSSION_ID", help="posts of a forum discussion (JSON)")
    ap.add_argument("--grades", action="store_true", help="grades of all current courses (JSON)")
    ap.add_argument("--assignments", action="store_true", help="assignments with submission status (JSON)")
    ap.add_argument("--assignment", type=int, metavar="ASSIGN_ID", help="one assignment in full (JSON)")
    ap.add_argument("--submit", type=int, metavar="ASSIGN_ID", help="WRITE: submit --file(s)/--text to an assignment")
    ap.add_argument("--file", action="append", default=[], help="file to submit (repeatable)")
    ap.add_argument("--text", help="online text to submit")
    ap.add_argument("--final", action="store_true", help="also 'submit for grading' when the assignment uses drafts")
    ap.add_argument("--accept-statement", action="store_true", help="accept the submission statement")
    ap.add_argument("--forums", type=int, metavar="COURSE_ID", help="forums of a course (JSON)")
    ap.add_argument("--discussions", type=int, metavar="FORUM_ID", help="discussions of a forum (JSON)")
    ap.add_argument("--reply", type=int, metavar="POST_ID", help="WRITE: reply to a forum post with --subject/--message")
    ap.add_argument("--subject", help="subject for --reply")
    ap.add_argument("--message", help="message for --reply")
    ap.add_argument("--activity", type=int, metavar="CMID", help="in-app view of a page/quiz/assign/forum (with --course, --kind)")
    ap.add_argument("--kind", help="module type for --activity")
    ap.add_argument("--name", help="file name for --open")
    args = ap.parse_args()
    desk_cmds = (args.grades or args.assignments or args.assignment or args.submit or args.forums
                 or args.discussions or args.reply or args.activity)
    if desk_cmds:
        from . import desk
        client, err = _client()
        if not client:
            print(json.dumps({"ok": False, "errors": [err]}))
            sys.exit(2)
        try:
            ids = [c["id"] for c in courses()["courses"]] if (args.grades or args.assignments or args.assignment or args.submit or args.activity) else []
            if args.grades:
                res = desk.grades(client, ids)
            elif args.assignments:
                res = desk.assignments(client, ids)
            elif args.assignment:
                res = desk.assignment(client, args.assignment, ids)
            elif args.submit:
                res = desk.submit(client, args.submit, args.file, args.text, args.final, args.accept_statement, ids)
            elif args.forums:
                res = desk.forums(client, args.forums)
            elif args.discussions:
                res = desk.discussions(client, args.discussions)
            elif args.reply:
                if not args.message:
                    res = {"ok": False, "errors": ["--message is required"]}
                else:
                    res = desk.reply(client, args.reply, args.subject or "Re:", args.message)
            else:
                res = desk.activity(client, args.activity, args.course or 0, args.kind or "", ids)
        except MoodleError as e:
            res = {"ok": False, "errors": [str(e)]}
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 2)
    if args.courses or args.contents or args.open or args.discussion:
        try:
            if args.discussion:
                res = discussion(args.discussion)
            elif args.courses:
                res = courses()
            elif args.contents:
                res = contents(args.contents)
            else:
                res = open_file(args.open, args.course or 0, args.name or Path(args.open).name)
        except MoodleError as e:
            res = {"ok": False, "errors": [str(e)]}
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res.get("ok") else 2)
    if args.config:
        load_config()
        print(CONFIG_PATH)
        return
    if args.install:
        load_config()
        install(max(15, args.every))
        return
    if args.uninstall:
        uninstall()
        return
    if args.status:
        res = status()
        print(json.dumps(res, ensure_ascii=False, indent=None if args.json else 1))
        sys.exit(0 if res["ok"] else 2)
    code, res = run(args.dry_run, args.baseline, args.no_notify)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print("\n".join(res["lines"]) if res["lines"] else "Nothing configured.")
        for e in res["errors"]:
            print(f"ERROR {e}")
    sys.exit(code)


if __name__ == "__main__":
    main()
