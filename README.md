![moodle-mcp](docs/banner.svg)

# moodle-mcp

A local MCP server that lets an agent work with your Moodle (default: **RWTHmoodle**,
`https://moodle.rwth-aachen.de`). It uses the official Moodle Web Services REST API
(`/webservice/rest/server.php`) with **your own user token**. MCP tools are read-only on
Moodle. Downloads go to your disk and never overwrite or delete files.

Not affiliated with RWTH Aachen University, the IT Center, CLS, or Moodle Pty Ltd.
Moodle is a trademark of Moodle Pty Ltd. This is a personal client for your own account.
It does not ship course files, grades, or tokens. Do not commit those, and do not publish
material from a course room. Your university's terms still apply to what you do with the data.

Built with Python, the official `mcp` SDK (v2, `MCPServer`, formerly FastMCP) and `uv`.
MIT licensed.

## Setup

### Tell the agent

Paste this into Claude Code, Codex, or Antigravity. The agent installs the tool, starts the token helper in your terminal, and registers the server. Your password never goes into the chat.

```text
Set up Moodle from https://github.com/cankulekci/moodle-mcp.
Read .agents/skills/moodle-setup/SKILL.md and follow it for this client
(Claude Code, Codex, or Antigravity). Never ask me for a password or a token.
```

### By hand

Needs [uv](https://docs.astral.sh/uv/). One install, then the token helper. Do not put the token in the MCP config.

```bash
uv tool install "git+https://github.com/cankulekci/moodle-mcp@v0.1.1"
moodle-mcp-token          # macOS: Keychain, SSO callback in your default browser.
moodle-mcp-token --check
```

On macOS the token goes to the Keychain. Elsewhere it goes to `~/.config/moodle-mcp/.env`, which an upgrade does not delete. Register the installed command, not a git checkout:

```bash
BIN="$(uv tool dir --bin)/moodle-mcp"
```

Claude Code:

```bash
claude mcp add --scope user moodle -- "$BIN"
```

Codex:

```bash
codex mcp add moodle -- "$BIN"
```

Antigravity:

```bash
agy mcp add moodle -- "$BIN"
```

Or `~/.gemini/config/mcp_config.json`, with the same absolute path in `command` and `"timeoutSeconds": 180`.

Start a new chat, then ask for `whoami`.

### Update

Installs pin a release tag, so updating means installing the new tag. The MCP registration and the token stay.

```bash
uv tool install --force "git+https://github.com/cankulekci/moodle-mcp@v0.1.1"
```

Replace `v0.1.1` with the latest tag from [Releases](https://github.com/cankulekci/moodle-mcp/releases). Start a new chat so the client restarts the server. You do not re-register, and you do not log in again. If you forked and track `main`, `uv tool upgrade moodle-mcp` still works for that install.

## Getting the token (you do this yourself, and your password never goes through this tool)

RWTHmoodle logs in through **RWTH Single Sign On** (Shibboleth). There is no Moodle password,
so the classic `/login/token.php` username/password route does not work there. The site does
have web services and the *Moodle mobile web service* switched on, which is the same route the
official Moodle app uses. The helper offers three methods:

| Method | When | How |
|---|---|---|
| `sso` (default here) | SSO sites such as RWTH | On macOS, opens the launch URL in your **default browser** (Safari, Chrome, Firefox, Arc, Edge, …). Log in there. Moodle calls back `moodlemcp://token=…`; a local handler checks `md5(wwwroot+passport)` and stores only the web service token. Allow “open moodle-mcp”, or click “click here to launch the app”. The password is typed only in that browser. Other systems, and a failed capture, fall back to pasting the link (`--no-browser` skips the browser). |
| `paste` | If Moodle shows the key under **Profil › Einstellungen › Sicherheitsschlüssel** | Copy the key for "Moodle mobile web service" and paste it. |
| `password` | Only for Moodle sites with local accounts | Classic `/login/token.php`. The password is read with `getpass` and sent only to the Moodle site. It does **not** work on RWTHmoodle. |

```bash
uv run moodle-mcp-token                   # auto: sso on RWTH
uv run moodle-mcp-token --method paste
uv run moodle-mcp-token --store dotenv    # ~/.config/moodle-mcp/.env (chmod 600) instead of the Keychain
uv run moodle-mcp-token --forget          # delete it from the Keychain
```

The token is looked up in this order: env `MOODLE_TOKEN` → `.env` in this folder → macOS Keychain
(service `moodle-mcp`, account = the Moodle host, `moodle.rwth-aachen.de` by default). It is never
printed or logged, and it is always sent in the POST body, never in a URL. It is a token for the
same *Moodle mobile web service* the official app uses. It stays valid until you reset it under
*Sicherheitsschlüssel*, change the password, or an admin revokes it.

Other settings (env or `.env`): `MOODLE_URL` (another Moodle) and `MOODLE_DERS_DIR`
(default `~/Downloads/Ders`).

## Tools

| Tool | What it does |
|---|---|
| `whoami` | Site, user, and which needed WS functions are available (connection check) |
| `list_courses(include_past, include_future, include_hubs=False)` | Your courses with id, shortname, state (current/past/future). Help desks and faculty noticeboards are hidden unless `include_hubs=true` |
| `course_contents(course_id, section?)` | Sections, modules (cmid, type, url, dates), and the files inside each module |
| `download_files(course_id, dest_dir, module_ids?, sections?, flat?)` | Downloads modules or whole sections to `dest_dir` (absolute or relative to `~/Downloads/Ders`). Identical files are skipped; a differing file gets `name (2).ext` |
| `calendar(course_id?, include_past_days=0)` | Every future calendar event: deadlines, quizzes, lectures, personal and group events. Not capped at 21 days or 50 items. RWTHonline lecture slots are included and marked `timetable` |
| `upcoming_deadlines(days=21, course_id?, include_overdue_days=0, include_timetable=False)` | Deadlines in a window (assignment/VPL, quizzes, attendance), paged so a busy week is not cut at 50. Regular lecture slots ("… [VO]") are hidden unless `include_timetable=true` |
| `list_assignments(course_id?, only_open, with_status)` | Assignments with due date and your submission/grading status |
| `assignment_details(assignment_id or cmid)` | Description, dates, attached files, submission status, grade and feedback |
| `recent_posts(course_id?, days=14, announcements_only)` | Recent forum discussions / announcements |
| `forum_discussion(discussion_id)` | All posts of a thread |
| `grades(course_id?)` | Overview per course, or every grade item of one course |
| `file_new_material(course_id, course_folder, dry_run=True, sections?, exclude_module_ids?, titles?, extract_zips?)` | Files new material into your layout (see below) |
| `whats_new(days=7, course_id?)` | What changed per course: new/changed files, forum posts, submissions, grades (Moodle's update tracking; if that call fails server-side, it falls back to file dates) |
| `course_pages(course_id, cmid?)` | HTML page activities as plain text (Aufgabenstellung pages) |
| `course_links(course_id)` | External links (url/LTI/Opencast), tagged for RWTH hosts: Opencast, Dynexite, Zoom, Jupyter, Git, Sciebo, RWTHonline |
| `quiz_status(course_id?, only_pending)` | Never started / in progress / finished, best grade, open–close window. Does not open an attempt |
| `vpl_status(course_id?)` | VPL due date, submitted or not, grade and a short evaluation. No source code. Falls back to the course-page entry if `mod_vpl_*` is not on the token |
| `attendance_status(course_id?)` | Attendance activities and, when the token allows it, whether each session was marked |
| `notifications(days=14, unread_only)` | Moodle popup notifications (not the same as forum announcements) |
| `read_material(path? or course_id+filename)` | PDF or text of a file already on disk, or downloaded to the cache. Scans come back empty |

### Extras (not Moodle)

| Tool | What it does |
|---|---|
| `mensa(which="academica", day?)` | Studierendenwerk Aachen menu from its public page. `academica`, `ahorn`, `vita`, `bayernallee`, `eupener`, `juelich`, `kmac`, `suedpark`, `templergraben`, to-go spots, or `all`. Student price included. The page structure can change without notice |

### Filing layout (`file_new_material`)

```
~/Downloads/Ders/<course>/Übung NN - <Titel>/{Aufgabe,Lösung,Folien}/
~/Downloads/Ders/<course>/Kleingruppenübungen/KGÜ NN - <Titel>/{Aufgabe,Lösung,Folien}/   (numbered separately)
~/Downloads/Ders/<course>/_Skript & Folien/                (lecture material without an Übung number)
~/Downloads/Ders/<course>/_Neu von Moodle/<Abschnitt>/<Modul>/   (anything it cannot classify)
~/Downloads/Ders/<course>/_Seiten & Links/<Abschnitt>/     (page text and external links; never mixed into Übung folders)
```

- Only `resource` and `folder` modules and files attached to assignments are filed into
  Übung folders (not the images embedded in pages). Page activities and external links
  are written as `.txt` under `_Seiten & Links/` by sync and `file_new_material`.
- The Übung number comes from the module name, then the folder path, file name and section
  name ("Übung 2 …", "Lösung 5 …", `folien01.pdf`, `uebung06-…`, "Blatt 3", `KGUE03`).
- The category comes from keywords (Lösung/solution → `Lösung`, Folien/slides → `Folien`,
  Übung/Aufgabe/Blatt/template → `Aufgabe`).
- An existing `Übung NN - …` folder is reused. A new one is named after the Moodle module
  ("Übung 9: Dateisysteme" → `Übung 09 - Dateisysteme`). To pick another title, pass
  `titles={"9": "…"}` or `{"KGÜ 7": "…"}`.
- Kleingruppenübungen ("Kleingruppenübung N …", `kguebungNN`, `kgloesungNN`, `PresentationKGÜN`) are a separate
  series, so KGÜ 2 does not end up in `Übung 02`.
- A file is skipped if any of these hold: the same name and size exist inside that Übung folder;
  an archive (`x.zip`, `x.tar.gz`) whose folder `x/` already exists there (it was already unpacked);
  the same content (sha256) exists anywhere in the course folder; or the manifest
  (`~/Library/Application Support/moodle-mcp/filed.json`) says it was already filed.
- If the name exists with different content, or the file changed on Moodle, the new file is saved
  next to the old one as `name (Moodle YYYY-MM-DD).ext`.
- Files attached to assignments are included too. Videos are skipped unless `include_videos=true`.
- `extract_zips=true` unpacks a newly filed `.zip` into a folder of the same name next to it (the zip stays,
  existing files are kept). `exclude_module_ids=[…]` leaves out modules you don't want (not remembered).
- Always run `dry_run=true` first (the default), look at the plan, then run `dry_run=false`.
- `MOODLE_STATE_DIR` moves the manifest somewhere else (useful for test runs on a copy).

A dry run lists what is already on disk and what would be filed. Look at that plan before
`dry_run=false`.

## Automatic sync (`moodle-sync`)

Runs without an agent. From the checkout:

```bash
uv run moodle-sync --dry-run          # what would be filed
uv run moodle-sync                    # file new material now (+ macOS notification)
uv run moodle-sync --baseline         # mark everything currently on Moodle as known
uv run moodle-sync --install --every 120   # macOS only: every 2 h via launchd
uv run moodle-sync --uninstall
```

`moodle-sync` also prints JSON for a local UI: `--grades`, `--assignments`, `--assignment ID`, `--forums COURSE`,
`--discussions FORUM`, `--discussion ID`, `--activity CMID --course ID --kind page|quiz|assign|forum`, and the two
**write** commands `--submit ID --file … [--text …]` and `--reply POST_ID --message …`.

Courses and folders live in `~/.config/moodle-mcp/sync.toml` (created on the first run, not in git).
Put your own course ids there (`list_courses`). `skip_sections`, `skip_modules` and `sections` filter what gets
synced. Each run also reports new announcements of the synced courses and deadlines within
`remind_deadlines_hours`, each one only once. Log: `~/Library/Application Support/moodle-mcp/sync.log`.

Note: `~/Downloads` is a privacy-protected folder on macOS. If the launchd job logs
"Operation not permitted", add `uv` (or the Python it runs) under System Settings › Privacy & Security ›
Full Disk Access, or run `moodle-sync` yourself in a terminal instead of via launchd.

## Development

```bash
uv run pytest -q    # offline tests (classification, filing, token decoding, no-overwrite)
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md). Not on PyPI yet; install from a tagged git ref.
