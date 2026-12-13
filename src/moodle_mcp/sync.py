"""moodle-sync: mirror new Moodle material into the course folder without an agent.

    moodle-sync            # download + file new material
    moodle-sync --dry-run  # only show what would happen (downloads and writes nothing)
    moodle-sync --baseline # mark everything on Moodle as known
    moodle-sync --install --every 120   # macOS: every 2 h via launchd
    moodle-sync --uninstall

The course folder is MOODLE_COURSES_DIR (default ~/Moodle, or ~/Downloads/Ders when that
already exists). Which courses go where is configured in ~/.config/moodle-mcp/sync.toml
(created on first run). Never overwrites or deletes files (same rules as file_new_material).

--submit and --reply write to Moodle. They run only with `allow_writes = true` in sync.toml
and a confirmation (--yes, or answering the prompt in a terminal); --dry-run previews them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import config
from . import layout as layouts
from .calendar import action_events
from .client import VERSION, MoodleClient, MoodleError, place_file_no_overwrite, sha256_file
from .filing import Manifest, _section_labels, build_plan, execute_plan, manifest_key
from .hubs import is_hub
from .notes import sync_notes
from .util import fmt_ts, html_to_text, local_dt, safe_name

CONFIG_PATH = Path(config.setting("MOODLE_SYNC_CONFIG", "~/.config/moodle-mcp/sync.toml")).expanduser()
LABEL = "local.moodle-mcp.sync"
PLIST_PATH = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()

DEFAULT_CONFIG = """\
# moodle-sync configuration: which Moodle courses are mirrored into which folder.
# folder: relative to the course folder (MOODLE_COURSES_DIR), or absolute. Course ids: list_courses.
# Optional per course:
#   skip_sections = "regex"   skip sections whose name matches (subsections: "<Woche> - <Unterabschnitt>")
#   skip_modules  = "regex"   skip modules whose name matches
#   sections      = [1, 2]    only these top-level section numbers
#   extract_zips  = true      unpack new .zip files next to them
#   max_file_mb   = 300
#   layout        = "en"      folder names for this course only (see below)
# Files go to <folder>/Übung NN - Titel/{Aufgabe,Lösung,Folien}/ and
# <folder>/Kleingruppenübungen/KGÜ NN - Titel/{Aufgabe,Lösung,Folien}/ (see README).

# Names of NEW folders: "de" (above) or "en" (Exercise NN - Title/{Task,Solution,Slides}/ ...).
# Existing folders keep their names and are still used. The MCP tools read this line too.
# Without it: MOODLE_LAYOUT, else "de".
# layout = "en"

# Notify about deadlines that are this close (each deadline only once). 0 = off.
remind_deadlines_hours = 48
# Notify about new announcements (Ankündigungen) in the synced courses.
announcements = true
# Language of notifications: "auto" (system language), "en", "de" or "tr".
language = "auto"
# --submit and --reply (also used by MoodleDesk) change things on Moodle. They stay off
# until you set this to true; each write then still needs a confirmation.
allow_writes = false

# Short course labels: regex = replacement, tried before the built-in RWTH list.
# [abbreviations]
# "Lineare Algebra" = "LA"

[[course]]
id = 0              # replace with a course id from list_courses (0 is skipped)
folder = "course"
# skip_modules = "Handreichung|First Steps"
# extract_zips = true
# skip_sections = "Zusatzmaterialien|Tutoren"
"""


class ConfigFileError(RuntimeError):
    pass


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(DEFAULT_CONFIG, encoding="utf-8")
        print(f"Created {CONFIG_PATH}", file=sys.stderr)  # stdout carries JSON for MoodleDesk
    try:
        with open(CONFIG_PATH, "rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as e:
        raise ConfigFileError(f"{CONFIG_PATH} is not valid TOML: {e}") from None


def configured_courses(cfg: dict, errors: list[str] | None = None) -> list[dict]:
    """[[course]] entries that can be synced; the template's id = 0 and broken entries are reported."""
    out = []
    for i, c in enumerate(cfg.get("course", []) or [], 1):
        try:
            cid = int(c.get("id") or 0)
        except (TypeError, ValueError):
            cid = 0
        if cid <= 0 or not str(c.get("folder") or "").strip():
            if errors is not None:
                errors.append(f"sync.toml course #{i}: set id (from list_courses) and folder")
            continue
        out.append({**c, "id": cid, "folder": str(c["folder"])})
    return out


def layout_for(course_id: int | str | None = None, cfg: dict | None = None) -> layouts.Layout:
    """Folder names for a course: its `layout` in sync.toml, else the top-level `layout` there,
    else MOODLE_LAYOUT, else "de". Shared by moodle-sync and the MCP tools, so both file one
    course the same way. Reads sync.toml only when it exists (never creates it); raises
    config.ConfigError for a broken file or an unknown name rather than guess a layout."""
    if cfg is None:
        cfg = {}
        if CONFIG_PATH.exists():
            try:
                with open(CONFIG_PATH, "rb") as fh:
                    cfg = tomllib.load(fh)
            except (OSError, tomllib.TOMLDecodeError) as e:
                raise config.ConfigError(f"{CONFIG_PATH} cannot be read for its layout setting: {e}") from None
    name = None
    if course_id is not None:
        for c in cfg.get("course") or []:
            if isinstance(c, dict) and str(c.get("id")) == str(course_id) and c.get("layout"):
                name = c["layout"]
    name = name or cfg.get("layout")
    return layouts.get(name) if name else layouts.configured()


# --- notifications ---------------------------------------------------------------------

MESSAGES = {
    "no_token": {"en": "No token – run moodle-mcp-token", "de": "Kein Token – moodle-mcp-token ausführen",
                 "tr": "Token yok – moodle-mcp-token çalıştır"},
    "new_files": {"en": "{n} new file(s): {names}", "de": "{n} neue Datei(en): {names}", "tr": "{n} yeni dosya: {names}"},
    "announcement": {"en": "Announcement: {subject}", "de": "Ankündigung: {subject}", "tr": "Duyuru: {subject}"},
    "due": {"en": "Due {when}: {name}", "de": "Fällig {when}: {name}", "tr": "Teslim {when}: {name}"},
    "errors": {"en": "{n} error(s) (sync.log)", "de": "{n} Fehler (sync.log)", "tr": "{n} hata (sync.log)"},
}


def language(cfg: dict) -> str:
    lang = str(cfg.get("language") or "auto").lower()
    if lang == "auto":
        lang = ""
        if sys.platform == "darwin":
            try:
                out = subprocess.run(["/usr/bin/defaults", "read", "-g", "AppleLanguages"], capture_output=True,
                                     text=True, timeout=5).stdout
                m = re.search(r"[A-Za-z]{2}", out)
                lang = m.group(0).lower() if m else ""
            except (OSError, subprocess.TimeoutExpired):
                lang = ""
        lang = lang or (os.environ.get("LC_ALL") or os.environ.get("LANG") or "en")[:2].lower()
    return lang if lang in ("en", "de", "tr") else "en"


def msg(key: str, lang: str, **kw) -> str:
    table = MESSAGES[key]
    return table.get(lang, table["en"]).format(**kw)


def notify(title: str, message: str) -> None:
    """macOS notification. Text goes in as osascript arguments, never into the script source."""
    if sys.platform != "darwin":
        return
    script = ["on run argv", "display notification (item 2 of argv) with title (item 1 of argv)", "end run"]
    cmd = ["/usr/bin/osascript"] + [x for line in script for x in ("-e", line)] + [title[:80], message[:240]]
    try:
        subprocess.run(cmd, capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _state_path() -> Path:
    return config.state_dir() / "sync_state.json"


def _load_state() -> dict:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    config.write_private_text(_state_path(), json.dumps(state, indent=1, ensure_ascii=False))


_LOG_MAX = 1 << 20


def _append_log(text: str) -> None:
    """sync.log, rotated to sync.log.1 at 1 MB so it cannot grow forever."""
    log = config.state_dir() / "sync.log"
    try:
        if log.exists() and log.stat().st_size > _LOG_MAX:
            os.replace(log, log.with_name("sync.log.1"))
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(text)
    except OSError:
        pass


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


_USER_ABBREV: list[tuple[str, str]] | None = None


def _abbreviations() -> list[tuple[str, str]]:
    """[abbreviations] from sync.toml first, then the built-in RWTH list."""
    global _USER_ABBREV
    if _USER_ABBREV is None:
        try:
            table = load_config().get("abbreviations") or {} if CONFIG_PATH.exists() else {}
        except ConfigFileError:
            table = {}
        pairs = []
        for pat, rep in table.items():
            try:
                re.compile(pat)
                pairs.append((pat, str(rep)))
            except re.error:
                continue
        _USER_ABBREV = pairs
    return _USER_ABBREV + _ABBREV


def short_course(name: str | None) -> str:
    """'(VU) Grundgebiete der Informatik 3 - Betriebssysteme …' -> 'GdI 3 - BS'."""
    t = html_to_text(name or "")
    t = re.sub(r"^\([A-Z0-9]+\)\s*", "", t)
    t = re.sub(r"^\[[^\]]*\]\s*(?:\d{1,2}\.\d{1,2}\.\d{2,4}\s*-\s*)?", "", t)   # "[81PV00031] 11.08.2026 - "
    t = re.sub(r"\s*\[[^\]]*\]\s*$", "", t)          # "[26ws-61.30511]"
    t = re.sub(r"\s*\((?:VO|VU|UE|TU|PR|SE|PT)\)\s*$", "", t)
    t = re.sub(r"\s+\d{2}[ws]$", "", t)
    for pat, rep in _abbreviations():
        t = re.sub(pat, rep, t)
    t = re.sub(r"\s*-\s*-\s*", " - ", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -")
    return t[:28]


def _announcements(client: MoodleClient, course_ids: list[int], since: int,
                   names: dict[int, str] | None = None, errors: list[str] | None = None) -> list[dict]:
    """News-forum posts created after `since`, newest first. Pages back until older posts, so a
    long pause between runs does not lose any. Failures go to `errors`."""
    out: list[dict] = []
    if not course_ids:
        return out
    try:
        forums = client.call("mod_forum_get_forums_by_courses", courseids=course_ids)
    except MoodleError as e:
        if errors is not None:
            errors.append(f"announcements: {e}")
        return out
    for f in forums:
        if f.get("type") != "news" or not f.get("numdiscussions", 1):
            continue
        found = []
        for page in range(5):
            try:
                res = client.call("mod_forum_get_forum_discussions", forumid=f["id"], sortorder=-1, page=page, perpage=20)
            except MoodleError as e:
                if errors is not None:
                    errors.append(f"announcements in {html_to_text(f.get('name'))}: {e}")
                break
            batch = res.get("discussions", [])
            fresh = [d for d in batch if (d.get("created") or 0) > since]
            found += fresh
            # pinned posts come first, so an old pinned post does not end the paging early
            if len(batch) < 20 or not [d for d in batch if not d.get("pinned") and (d.get("created") or 0) > since]:
                break
        for d in found:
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


def _deadlines(client: MoodleClient, hours: int, already: set[int] | None = None, back_hours: int = 0,
               errors: list[str] | None = None) -> list[dict]:
    now = int(time.time())
    try:
        events = action_events(client.call, now - back_hours * 3600, now + hours * 3600)
    except MoodleError as e:
        if errors is not None:
            errors.append(f"deadlines: {e}")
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
    try:
        url = config.check_url(config.moodle_url())
    except config.ConfigError as e:
        return None, f"config_error: {e}"
    token, _src = config.find_token(url)
    if not token:
        return None, "no_token: run `moodle-mcp-token` in a terminal"
    client = MoodleClient(url, token, token_provider=lambda: config.find_token(url)[0])
    try:
        client.site_info()
    except MoodleError as e:
        return None, f"moodle_error: {e}"
    return client, None


def _course_dir(folder: str) -> Path:
    d = Path(os.path.expanduser(folder))
    return d if d.is_absolute() else config.courses_dir() / d


def _plan_course(client: MoodleClient, course: dict, manifest: Manifest, layout: layouts.Layout | None = None):
    return build_plan(
        client, int(course["id"]), _course_dir(course["folder"]), sections=course.get("sections"),
        skip_sections=course.get("skip_sections"), skip_modules=course.get("skip_modules"),
        include_videos=course.get("include_videos", False), max_file_mb=course.get("max_file_mb", 300),
        manifest=manifest, layout=layout,
    )


def _rel_to(path: str | Path, base: Path) -> str:
    try:
        return str(Path(path).relative_to(base))
    except ValueError:
        return str(path)


def _short_when(ts: int | None) -> str:
    return local_dt(ts).strftime("%d.%m. %H:%M") if ts else ""


def status() -> dict:
    """Deadlines, pending files and announcements, without changing any course folder."""
    errors: list[str] = []
    try:
        cfg = load_config()
    except ConfigFileError as e:
        cfg = {}
        errors.append(str(e))
    state = _load_state()
    configured = configured_courses(cfg, errors)
    client, err = _client()
    res: dict = {"ok": client is not None, "generated_at": int(time.time()), "last_sync": state.get("last_run"),
                 "last_filed": state.get("last_filed", []), "ders_dir": str(config.courses_dir()),
                 "courses": [{"id": c["id"], "folder": c["folder"], "dir": str(_course_dir(c["folder"]))}
                             for c in configured],
                 "deadlines": [], "pending": [], "announcements": [], "errors": errors}
    if not client:
        res["errors"].append(err)
        return res
    info = client.site_info()
    res["user"] = info.get("fullname")
    res["site"] = info.get("sitename")
    manifest = Manifest()
    for course in configured:
        cdir = _course_dir(course["folder"])
        try:
            lay = layout_for(course["id"], cfg)
            plan = _plan_course(client, course, manifest, lay)
        except (MoodleError, config.ConfigError) as e:
            res["errors"].append(f"{course['folder']}: {e}")
            continue
        todo = [it for it in plan if it.status in ("new", "conflict", "updated")]
        noted = sync_notes(client, course["id"], cdir, dry_run=True, layout=lay)
        if noted.get("error"):
            res["errors"].append(f"{course['folder']} notes: {noted['error']}")
        note_files = [{"path": i["path"], "size": 0, "status": i["status"]}
                      for i in noted.get("items", []) if i.get("status") in ("new", "updated")]
        res["pending"].append({
            "course_id": course["id"], "folder": course["folder"], "count": len(todo) + len(note_files),
            "bytes": sum(it.size for it in todo),
            "files": [{"path": _rel_to(it.dest, cdir) if it.dest else it.file, "size": it.size,
                       "status": it.status} for it in todo] + note_files,
        })
    try:
        res["all_courses"] = courses()["courses"]
        current = {c["id"]: c["fullname"] for c in res["all_courses"] if not c.get("dormant")}
    except (MoodleError, ConfigFileError) as e:
        res["errors"].append(f"courses: {e}")
        res["all_courses"], current = [], {}
    res["deadlines"] = _deadlines(client, int(cfg.get("menu_deadline_days", 14)) * 24, back_hours=14 * 24,
                                  errors=res["errors"])
    if current:
        res["announcements"] = _announcements(client, list(current), int(time.time()) - 7 * 86400, current,
                                              res["errors"])[:8]
    return res


def run(dry_run: bool, baseline: bool, quiet_notify: bool) -> tuple[int, dict]:
    result: dict = {"ok": False, "dry_run": dry_run, "baseline": baseline, "filed": [], "would_file": [],
                    "announcements": [], "deadlines": [], "errors": [], "lines": []}
    try:
        cfg = load_config()
    except ConfigFileError as e:
        result["errors"].append(str(e))
        return 2, result
    lang = language(cfg)
    configured = configured_courses(cfg, result["errors"])
    client, err = _client()
    if not client:
        result["errors"].append(err)
        if not quiet_notify:
            notify("Moodle-Sync", msg("no_token", lang) if err.startswith("no_token") else err[:200])
        return 2, result

    manifest = Manifest()
    state = _load_state()
    now = int(time.time())
    lines = result["lines"]

    for course in configured:
        cid, folder = course["id"], course["folder"]
        course_dir = _course_dir(folder)
        try:
            lay = layout_for(cid, cfg)
            plan = _plan_course(client, course, manifest, lay)
        except (MoodleError, config.ConfigError) as e:
            result["errors"].append(f"{folder}: {e}")
            continue
        todo = [it for it in plan if it.status in ("new", "conflict", "updated")]
        if baseline:
            for it in todo:
                c = it._cand
                manifest.put(c.key, timemodified=c.timemodified, size=c.filesize, sha256=None, dest=None,
                             course_id=cid, baseline=True)
            lines.append(f"[{folder}] baseline: {len(todo)} file(s) marked as known, nothing downloaded"
                         + (" (dry run, not saved)" if dry_run else ""))
            continue
        if dry_run:
            lines.append(f"[{folder}] would file {len(todo)} file(s)" + (":" if todo else ""))
            for it in todo:
                rel = _rel_to(it.dest, course_dir) if it.dest else it.file
                result["would_file"].append({"folder": folder, "path": rel, "size": it.size})
                lines.append(f"    {rel}  ({it.size // 1024} KB)")
        else:
            out = execute_plan(client, plan, course_dir, cid, extract_zips=course.get("extract_zips", False),
                               dry_run=False, manifest=manifest, max_zip_mb=course.get("max_zip_mb", 2000))
            result["errors"] += [f"{folder}: {e['file']}: {e['error']}" for e in out["errors"]]
            rel = [_rel_to(f["dest"], course_dir) for f in out["filed"]]
            result["filed"] += [{"folder": folder, "path": r, "abs": str(course_dir / r)} for r in rel]
            lines.append(f"[{folder}] filed {len(rel)} new file(s)" + (":" if rel else ""))
            lines += [f"    {r}" for r in rel]
            manifest.set_folder(cid, folder)
        noted = sync_notes(client, cid, course_dir, dry_run=dry_run, layout=lay)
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
        if cfg.get("announcements", True) and configured:
            since = int(state.get("announcements_since") or state.get("last_run") or now - 3 * 86400)
            seen = set(state.get("notified_posts", []))
            ann_errors: list[str] = []
            news = [n for n in _announcements(client, [c["id"] for c in configured], since, None, ann_errors)
                    if n.get("discussion_id") not in seen]
            result["announcements"] = news
            result["errors"] += ann_errors
            for n in news:
                lines.append(f"[announcement] {n['when']} {n['subject']} ({n['author']}) {n['url']}")
            state["notified_posts"] = sorted(seen | {n["discussion_id"] for n in news if n.get("discussion_id")})[-500:]
            if not ann_errors:
                # only moves on when every news forum was read, so a failed run is caught up later
                state["announcements_since"] = now
        hours = int(cfg.get("remind_deadlines_hours", 0) or 0)
        if hours:
            notified = set(state.get("notified_events", []))
            result["deadlines"] = _deadlines(client, hours, notified, errors=result["errors"])
            for d in result["deadlines"]:
                lines.append(f"[deadline] {d['when']} {d['name']} – {d['course']}")
            state["notified_events"] = sorted(notified | {d["id"] for d in result["deadlines"]})[-500:]

    if not dry_run:
        manifest.save()
        state["last_run"] = now
        if result["filed"]:
            state["last_filed"] = ([{"time": now, **f} for f in result["filed"]] + state.get("last_filed", []))[:30]
        _save_state(state)
        _append_log(f"\n=== {fmt_ts(now)}\n" + "\n".join(lines + [f"ERROR {e}" for e in result["errors"]]) + "\n")

    if not quiet_notify and not dry_run and not baseline:
        parts = []
        filed = result["filed"]
        if filed:
            names = ", ".join(Path(f["path"]).name for f in filed[:4]) + (" …" if len(filed) > 4 else "")
            parts.append(msg("new_files", lang, n=len(filed), names=names))
        news, due = result["announcements"], result["deadlines"]
        if news:
            parts.append(msg("announcement", lang, subject=news[0]["subject"])
                         + (f" (+{len(news) - 1})" if len(news) > 1 else ""))
        if due:
            parts.append(msg("due", lang, when=_short_when(due[0]["time"]), name=due[0]["name"])
                         + (f" (+{len(due) - 1})" if len(due) > 1 else ""))
        if result["errors"]:
            parts.append(msg("errors", lang, n=len(result["errors"])))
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
    folders = {c["id"]: c["folder"] for c in configured_courses(cfg)}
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


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", name or "").lower()


def _cache_folder(course_id: int, fileurl: str, root: Path | None = None) -> Path:
    """One cache folder per Moodle file URL. The URL carries Moodle's revision number, so a
    changed file lands in a new folder and an unchanged one is never downloaded twice."""
    path = urlsplit(fileurl).path
    path = re.sub(r"/tokenpluginfile\.php/[^/]+/", "/pluginfile.php/", path)
    path = path.replace("/webservice/pluginfile.php", "/pluginfile.php")
    key = hashlib.sha256(path.encode("utf-8")).hexdigest()[:16]
    return (root or config.cache_dir()) / "files" / str(int(course_id or 0)) / key


def _cache_versions(folder: Path) -> list[Path]:
    try:
        return [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")]
    except OSError:
        return []


def _cached_copy(course_id: int, fileurl: str, size: int | None = None, root: Path | None = None) -> Path | None:
    """The newest cached copy of a Moodle file (of the given size, when known)."""
    found = _cache_versions(_cache_folder(course_id, fileurl, root))
    if size is not None:
        found = [p for p in found if p.stat().st_size == size]
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def contents(course_id: int) -> dict:
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err], "sections": []}
    raw = client.call("core_course_get_contents", courseid=course_id)
    labels = _section_labels(raw)
    local = _local_index(course_id)
    # files already in the synced folder (filed earlier, unzipped, or downloaded by hand) count as on disk
    on_disk: dict[tuple[str, int], str] = {}
    folder = {c["id"]: c["folder"] for c in configured_courses(load_config())}.get(course_id)
    if folder:
        for root, dirs, files in os.walk(_course_dir(folder)):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for fn in files:
                if fn.startswith("."):
                    continue
                fp = Path(root) / fn
                try:
                    on_disk.setdefault((_fold(fn), fp.stat().st_size), str(fp))
                except OSError:
                    pass
    cache_root = config.cache_dir()
    sections: dict[int, dict] = {}
    order: list[int] = []
    for sec in raw:
        top, label = labels.get(sec.get("section"), (sec.get("section"), html_to_text(sec.get("name"))))
        if top not in sections:
            # a delegated subsection is folded into its parent week
            parent_name = label.split(" - ")[0] if sec.get("component") == "mod_subsection" else html_to_text(sec.get("name"))
            sections[top] = {"number": top, "name": parent_name or f"Section {top}",
                             "summary": html_to_text(sec.get("summary"), 300) or None, "modules": []}
            order.append(top)
        sub = label.split(" - ", 1)[1] if sec.get("component") == "mod_subsection" and " - " in label else None
        for m in sec.get("modules", []):
            if m.get("modname") in ("subsection",):
                continue
            files = []
            for f in m.get("contents") or []:
                if f.get("type") != "file" or not f.get("fileurl"):
                    continue
                size = int(f.get("filesize") or 0)   # empty files are real files too
                cached = _cached_copy(course_id, f["fileurl"], size, cache_root)
                lp = (local.get(manifest_key(f["fileurl"]))
                      or on_disk.get((_fold(f.get("filename") or ""), size))
                      or (str(cached) if cached else None))
                folder_path = f.get("filepath") if f.get("filepath") not in (None, "/") else None
                files.append({"name": f.get("filename"), "path": folder_path,
                              "size": size, "modified": f.get("timemodified"), "mime": f.get("mimetype"),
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


def open_file(fileurl: str, course_id: int, filename: str, size: int | None = None) -> dict:
    """A local path for a Moodle file: the filed copy when there is one, else a cached download.

    The cache never replaces anything: a changed file goes beside the old copy, and a copy
    that is already there (same size when known) is opened without downloading again."""
    local = _local_index(course_id).get(manifest_key(fileurl))
    if local:
        return {"ok": True, "path": local, "source": "filed"}
    root = config.cache_dir()
    hit = _cached_copy(course_id, fileurl, size, root)
    if hit:
        return {"ok": True, "path": str(hit), "source": "cache"}
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err]}
    folder = _cache_folder(course_id, fileurl, root)
    name = safe_name(Path(filename or "").name, "file")
    with tempfile.TemporaryDirectory(prefix=".moodle-tmp-", dir=root) as tmp_dir:
        tmp, got, digest = client.download_to_temp(fileurl, Path(tmp_dir))
        for old in _cache_versions(folder):
            if old.stat().st_size == got and sha256_file(old) == digest:
                return {"ok": True, "path": str(old), "source": "cache"}
        final = place_file_no_overwrite(tmp, folder / name)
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


def _emit(res: dict) -> None:
    print(json.dumps(res, ensure_ascii=False))


def _confirm(preview: dict) -> bool:
    """Ask in the terminal. The question goes to stderr because stdout carries JSON."""
    print(json.dumps(preview, ensure_ascii=False, indent=1), file=sys.stderr)
    sys.stderr.write("Send this to Moodle? Type yes to confirm: ")
    sys.stderr.flush()
    try:
        return sys.stdin.readline().strip().lower() in ("y", "yes")
    except (OSError, KeyboardInterrupt):
        return False


def write_gate(cfg: dict, yes: bool, preview: dict) -> str | None:
    """None when a write to Moodle may go ahead, else the reason it may not.

    Two separate locks: `allow_writes = true` in sync.toml, and a confirmation for this one
    write (--yes after the user confirmed in a UI, or answering the prompt in a terminal)."""
    if cfg.get("allow_writes") is not True:
        return f"writes to Moodle are off: set allow_writes = true in {CONFIG_PATH}"
    if yes:
        return None
    if sys.stdin.isatty() and sys.stderr.isatty():
        return None if _confirm(preview) else "not confirmed; nothing was sent"
    return "needs a confirmation: run it in a terminal, or pass --yes after the user confirmed"


def _write_command(args, client: MoodleClient, cfg: dict, ids: list[int]) -> dict:
    from . import desk
    subject = (args.subject or "Re:").strip()[:255] or "Re:"
    if args.submit is not None:
        pre = desk.prepare_submission(client, args.submit, args.file, args.text, args.final,
                                      args.accept_statement, ids)
    else:
        pre = desk.prepare_reply(client, args.reply, subject, args.message or "")
    if not pre.get("ok"):
        return pre
    if args.dry_run:
        return {"ok": True, "errors": [], "dry_run": True, "preview": pre["preview"]}
    why = write_gate(cfg, args.yes, pre["preview"])
    if why:
        return {"ok": False, "errors": [why], "preview": pre["preview"]}
    if args.submit is not None:
        return desk.submit(client, args.submit, args.file, args.text, args.final, args.accept_statement, ids)
    return desk.reply(client, args.reply, subject, args.message)


def _desk(args) -> dict:
    from . import desk
    try:
        cfg = load_config()
    except ConfigFileError as e:
        return {"ok": False, "errors": [str(e)]}
    client, err = _client()
    if not client:
        return {"ok": False, "errors": [err]}
    try:
        need_ids = (args.grades or args.assignments or args.assignment is not None or args.submit is not None
                    or args.activity is not None)
        ids = [c["id"] for c in courses()["courses"]] if need_ids else []
        if args.submit is not None or args.reply is not None:
            return _write_command(args, client, cfg, ids)
        if args.grades:
            return desk.grades(client, ids)
        if args.assignments:
            return desk.assignments(client, ids)
        if args.assignment is not None:
            return desk.assignment(client, args.assignment, ids)
        if args.forums is not None:
            return desk.forums(client, args.forums)
        if args.discussions is not None:
            return desk.discussions(client, args.discussions)
        return desk.activity(client, args.activity, args.course or 0, args.kind or "", ids)
    except MoodleError as e:
        return {"ok": False, "errors": [str(e)]}


def _browse(args) -> dict:
    try:
        if args.discussion is not None:
            return discussion(args.discussion)
        if args.courses:
            return courses()
        if args.contents is not None:
            return contents(args.contents)
        name = args.name or unquote(Path(urlsplit(args.open).path).name)
        return open_file(args.open, args.course or 0, name, args.size)
    except (MoodleError, ConfigFileError) as e:
        return {"ok": False, "errors": [str(e)]}
    except OSError as e:
        return {"ok": False, "errors": [f"{type(e).__name__}: {e.strerror or e}"]}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Mirror new Moodle material into the course folder (MOODLE_COURSES_DIR).")
    ap.add_argument("--version", action="version", version=f"rwth-moodle-mcp {VERSION}")
    ap.add_argument("--dry-run", action="store_true",
                    help="only show what would be filed; with --submit/--reply, only a preview (nothing is sent)")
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
    ap.add_argument("--course", type=int, help="course id for --open and --activity")
    ap.add_argument("--name", help="file name for --open")
    ap.add_argument("--size", type=int, help="expected size in bytes for --open (picks the matching cached copy)")
    ap.add_argument("--discussion", type=int, metavar="DISCUSSION_ID", help="posts of a forum discussion (JSON)")
    ap.add_argument("--grades", action="store_true", help="grades of all current courses (JSON)")
    ap.add_argument("--assignments", action="store_true", help="assignments with submission status (JSON)")
    ap.add_argument("--assignment", type=int, metavar="ASSIGN_ID", help="one assignment in full (JSON)")
    ap.add_argument("--submit", type=int, metavar="ASSIGN_ID",
                    help="WRITE: submit --file(s)/--text to an assignment (needs allow_writes and a confirmation)")
    ap.add_argument("--file", action="append", default=[], help="file to submit (repeatable)")
    ap.add_argument("--text", help="online text to submit")
    ap.add_argument("--final", action="store_true", help="also 'submit for grading' when the assignment uses drafts")
    ap.add_argument("--accept-statement", action="store_true", help="accept the submission statement")
    ap.add_argument("--forums", type=int, metavar="COURSE_ID", help="forums of a course (JSON)")
    ap.add_argument("--discussions", type=int, metavar="FORUM_ID", help="discussions of a forum (JSON)")
    ap.add_argument("--reply", type=int, metavar="POST_ID",
                    help="WRITE: reply to a forum post with --subject/--message (needs allow_writes and a confirmation)")
    ap.add_argument("--subject", help="subject for --reply")
    ap.add_argument("--message", help="message for --reply")
    ap.add_argument("--yes", action="store_true",
                    help="the user has already confirmed this --submit/--reply (still needs allow_writes = true)")
    ap.add_argument("--activity", type=int, metavar="CMID",
                    help="in-app view of a page/quiz/assign/forum (with --course, --kind)")
    ap.add_argument("--kind", help="module type for --activity")
    args = ap.parse_args(argv)

    if (args.grades or args.assignments or args.assignment is not None or args.submit is not None
            or args.forums is not None or args.discussions is not None or args.reply is not None
            or args.activity is not None):
        res = _desk(args)
        _emit(res)
        sys.exit(0 if res.get("ok") else 2)
    if args.courses or args.contents is not None or args.open or args.discussion is not None:
        res = _browse(args)
        _emit(res)
        sys.exit(0 if res.get("ok") else 2)
    try:
        if args.config:
            load_config()
            print(CONFIG_PATH)
            return
        if args.install:
            load_config()
            install(max(15, args.every))
            return
    except ConfigFileError as e:
        sys.exit(f"moodle-sync: {e}")
    if args.uninstall:
        uninstall()
        return
    if args.status:
        res = status()
        print(json.dumps(res, ensure_ascii=False, indent=None if args.json else 1))
        sys.exit(0 if res["ok"] else 2)
    code, res = run(args.dry_run, args.baseline, args.no_notify)
    if args.json:
        _emit(res)
    else:
        print("\n".join(res["lines"]) if res["lines"] else "Nothing to do.")
        for e in res["errors"]:
            print(f"ERROR {e}")
    sys.exit(code)


if __name__ == "__main__":
    main()
