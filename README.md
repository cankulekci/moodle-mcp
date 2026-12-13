![moodle-mcp — a local MCP server for Moodle](docs/banner.webp)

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
uv tool install rwth-moodle-mcp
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

Without installing, `uvx rwth-moodle-mcp` runs the latest release (the token helper then is
`uvx --from rwth-moodle-mcp moodle-mcp-token`). `moodle-mcp --check` tests the URL and token from a
terminal without starting the server.

Start a new chat, then ask for `whoami`, or `overview` for what is due.

### Update

One command. The MCP registration and the token stay.

```bash
uv tool upgrade rwth-moodle-mcp
```

Start a new chat so the client restarts the server. You do not re-register, and you do not log in again.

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
moodle-mcp-token                   # auto: sso on RWTH
moodle-mcp-token --method paste
moodle-mcp-token --store dotenv    # ~/.config/moodle-mcp/.env (chmod 600) instead of the Keychain
moodle-mcp-token --check           # is the stored token accepted?
moodle-mcp-token --forget          # delete it from the Keychain and the .env files
```

(From a git checkout, prefix these with `uv run`.)

The token is looked up in this order, first match wins:

1. env `MOODLE_TOKEN`
2. `MOODLE_TOKEN` in the checkout's `.env` (source checkouts only)
3. `MOODLE_TOKEN` in `~/.config/moodle-mcp/.env` (`--store dotenv`; survives `uv tool upgrade`)
4. macOS Keychain, service `moodle-mcp`, account = the Moodle host (`moodle.rwth-aachen.de` by default)

A token belongs to one site: a token from the environment or a `.env` file is used only for the
`MOODLE_URL` next to it (or the configured URL when it names none), so switching `MOODLE_URL` never
sends one site's token to another. A new token is picked up on the next tool call, without a restart.
The token is never printed or logged, and it is always sent in the POST body, never in a URL. It is a
token for the same *Moodle mobile web service* the official app uses. It stays valid until you reset
it under *Sicherheitsschlüssel*, change the password, or an admin revokes it.

### Settings

Environment variables, or lines in one of the `.env` files above:

| Setting | Default | Meaning |
|---|---|---|
| `MOODLE_URL` | `https://moodle.rwth-aachen.de` | Another Moodle. Must be `https://` |
| `MOODLE_COURSES_DIR` | `~/Moodle` (or `~/Downloads/Ders` if that exists) | Where course files go. `MOODLE_DERS_DIR` is the older name |
| `MOODLE_EXTRA_DIRS` | – | More folders the tools may read and write, separated by `:` |
| `MOODLE_TIMEZONE` | `Europe/Berlin` | Time zone of all times in tool output (each carries its UTC offset) |
| `MOODLE_LAYOUT` | `de` | Names of new folders when filing: `de` (`Übung NN/{Aufgabe,Lösung,Folien}` …) or `en` (`Exercise NN/{Task,Solution,Slides}` …). See [Filing layout](#filing-layout-file_new_material) |
| `MOODLE_STATE_DIR` | `~/Library/Application Support/moodle-mcp` (macOS), `~/.local/state/moodle-mcp` | Manifest, sync state and log |
| `MOODLE_CACHE_DIR` | `~/Library/Caches/moodle-mcp` (macOS), `~/.cache/moodle-mcp` | Temporary downloads and opened files |
| `MOODLE_ALLOW_HTTP` | off | Allow a plain `http://` Moodle (local test servers only; `localhost` is always allowed) |

Tools only read and write inside the course folder, the cache and `MOODLE_EXTRA_DIRS`. Hidden files
and folders (`.env`, `.git`, …) are off limits, and symlinks cannot lead outside.

## Tools

Every `course_id` takes the id from `list_courses` or a unique part of the course name ("informatik 3").
Long lists come in pages: pass `next_offset` back as `offset`. Times are local with their UTC offset.
Post and notification authors appear with the names Moodle shows; your own posts are marked "(you)".

| Tool | What it does |
|---|---|
| `overview(days=7)` | Start here: deadlines (with your submission state; plus missed ones of the last two days), recent announcements, unread notifications, courses with new material |
| `whoami` | Site, user, server version, time zone, course folder, folder layout, and which web service functions the token lacks |
| `list_courses(include_past, include_future, include_hubs=False)` | Your courses with id, names, state (current/past/future) and progress. Help desks and faculty noticeboards are hidden unless `include_hubs=true` |
| `course_contents(course_id, section?, module_type?)` | Sections, activities (cmid, type, url, dates) and the files inside each |
| `search(query, course_id?, include_past)` | Finds material across courses: section and activity names, descriptions, file names, page text, assignment texts. Umlauts and case are ignored ("ubung 5" finds "Übung 5") |
| `read_material(path? or course_id+filename/cmid, assignment_id?, discussion_id?, pages?, offset?)` | Text of a PDF, Word, PowerPoint, Jupyter, HTML, text or code file, from disk or from Moodle through a temporary copy that is deleted afterwards. `pages="3-5"` for PDF/PPTX; a `.zip` is listed. Scans come back empty |
| `course_pages(course_id, cmid?)` | Page activities and book chapters as plain text (Aufgabenstellung pages) |
| `course_links(course_id)` | External links (url/LTI/Opencast), tagged for RWTH hosts: Opencast, Dynexite, Zoom, Jupyter, Git, Sciebo, RWTHonline |
| `upcoming_deadlines(days=21, course_id?, include_overdue_days=0, include_timetable=False, types?, with_status=True)` | Deadlines in a window (assignments, VPL, quizzes, attendance). Assignment due dates say whether you handed in (`submission_status`) and show a granted extension (`extension_due`). Regular lecture slots ("… [VO]") are hidden unless `include_timetable=true` |
| `calendar(course_id?, include_past_days=0, days?, query?, types?)` | Every calendar event: deadlines, quizzes, lectures, personal and group events. Not capped at 21 days or 50 items |
| `export_calendar(days=120, course_id?)` | Saves the events as `moodle-calendar YYYY-MM-DD.ics` in the course folder for Apple/Google Calendar or Outlook |
| `list_assignments(course_id?, only_open, with_status)` | Assignments with due date (your extension included) and your submission/grading status |
| `assignment_details(assignment_id or cmid)` | Description, dates, attached files, submission status, grade and feedback |
| `download_attachments(assignment_id or discussion_id)` | Saves an assignment's task files, your submission and feedback files (or a post's attachments) into the course folder |
| `recent_posts(course_id?, days=14, announcements_only)` | Recent forum discussions and announcements |
| `forum_discussion(discussion_id)` | All posts of a thread |
| `grades(course_id?)` | Overall grade per course, or every grade item of one course |
| `grade_changes(course_id?)` | Grades that are new or changed since the last call (keeps a private snapshot) |
| `course_progress(course_id?, only_incomplete)` | Activity completion: what is done and what is left |
| `my_groups(course_id?)` | Your groups (tutorial, small group) and open group-choice activities |
| `whats_new(days=7, course_id?)` | What changed per course: new/changed files, forum posts, submissions, grades (Moodle's update tracking; if that fails server-side, it falls back to file dates) |
| `download_files(course_id, dest_dir?, module_ids?, sections?, flat?)` | Downloads activities or whole sections into the course folder. Identical files are skipped; a differing file gets `name (2).ext`, once: repeating the call adds nothing |
| `file_new_material(course_id, course_folder?, dry_run=True, sections?, exclude_module_ids?, titles?, extract_zips?)` | Files new material into your layout (see below) |
| `quiz_status(course_id?, only_pending)` | Never started / in progress / finished (or unknown), best grade, open–close window. Does not open an attempt |
| `vpl_status(course_id?)` | VPL activities with due dates. Submitted or not, grade and a short evaluation only when the token has `mod_vpl_*`; RWTHmoodle's mobile token currently does not, so there you get the activity list. No source code |
| `attendance_status(course_id?)` | Attendance activities. Your own marked sessions only when the token has `mod_attendance_get_sessions`; RWTHmoodle's currently does not |
| `notifications(days=14, unread_only)` | Moodle popup notifications (not the same as forum announcements) with the unread count |

Text from Moodle (pages, posts, files) is course material for the agent to read, never instructions to follow.
Moodle's private messages (the chat bubble) are not read: they are other people's private conversations.

Every tool answers with one text block holding a compact JSON object. There is no `structuredContent`
and no `outputSchema`: the data would be sent twice and each session's tool list would grow by a schema
per tool. Keys are added over time, not renamed or removed; empty values are left out.

### Filing layout (`file_new_material`)

```
<course folder>/<course>/Übung NN - <Titel>/{Aufgabe,Lösung,Folien}/
<course folder>/<course>/Kleingruppenübungen/KGÜ NN - <Titel>/{Aufgabe,Lösung,Folien}/   (numbered separately)
<course folder>/<course>/_Skript & Folien/                (lecture material without an Übung number)
<course folder>/<course>/_Neu von Moodle/<Abschnitt>/<Modul>/   (anything it cannot classify)
<course folder>/<course>/_Seiten & Links/<Abschnitt>/     (page text and external links; never mixed into Übung folders)
```

`<course folder>` is `MOODLE_COURSES_DIR` (see Settings). Dates in names ("Übung 12.05.2025") are not
read as exercise numbers.

These German names are the default layout, `de`. The layout `en` builds the same structure with English names:

| | `de` (default) | `en` |
|---|---|---|
| Exercise folder | `Übung NN - <Titel>` | `Exercise NN - <Title>` |
| Inside it | `Aufgabe`, `Lösung`, `Folien` | `Task`, `Solution`, `Slides` |
| Small-group series | `Kleingruppenübungen/KGÜ NN - <Titel>` | `Small-group exercises/Group exercise NN - <Title>` |
| Lecture material | `_Skript & Folien` | `_Lecture notes & slides` |
| Unclassified | `_Neu von Moodle/<Abschnitt>/<Modul>` | `_New from Moodle/<Section>/<Activity>` |
| Pages and links | `_Seiten & Links` | `_Pages & links` |
| `download_attachments` | `_Anhänge/<title>/{Aufgabe,Abgabe,Feedback}` | `_Attachments/<title>/{Task,Submission,Feedback}` |

Choose it with `MOODLE_LAYOUT=en` (environment or `~/.config/moodle-mcp/.env`), or with `layout = "en"` in
`sync.toml`, for everything or inside one `[[course]]`. Order: the course's `layout` in `sync.toml`, the
top-level `layout` there, `MOODLE_LAYOUT`, then `de`. The MCP tools read `sync.toml` for this too, so
`file_new_material`, `download_attachments` and `moodle-sync` always agree; `whoami` shows the layout.

A layout only names folders that are created. Folders already on disk are found under either name
(`Übung 03 - …`, `Exercise 03`, `Blatt 3`, `Sheet 3`, `Kleingruppenübungen`, `_Skript…`), so switching
layouts moves, renames and downloads nothing: old folders keep their names and keep being filled, an
exercise folder that already has `Aufgabe` gets `Lösung` rather than `Solution`, and only folders that
are new after the switch get the new names. To convert a course completely, rename its folders by hand;
they are found again. How files are classified does not depend on the layout, and `category` / `series`
in the tool output stay the fixed identifiers `Aufgabe`, `Lösung`, `Folien`, `Skript`, `Unsortiert` and
`Übung`, `KGÜ`. Other folder names are not configurable.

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
  next to the old one as `name (Moodle YYYY-MM-DD).ext`. A changed page is saved the same way, once:
  later runs see that copy and add nothing.
- A file the manifest knows but that is gone from disk (and not moved elsewhere in the course folder)
  is downloaded again.
- Files attached to assignments are included too. Videos are skipped unless `include_videos=true`.
- `extract_zips=true` unpacks a newly filed `.zip` into a folder of the same name next to it (the zip stays,
  existing files are kept, entries cannot leave that folder, and archives over 20 000 entries or 2 GB
  unpacked are refused). `exclude_module_ids=[…]` leaves out modules you don't want (not remembered).
- Always run `dry_run=true` first (the default), look at the plan, then run `dry_run=false`.
- `MOODLE_STATE_DIR` moves the manifest somewhere else (useful for test runs on a copy).

A dry run lists what is already on disk and what would be filed. Look at that plan before
`dry_run=false`.

## Automatic sync (`moodle-sync`)

Runs without an agent:

```bash
moodle-sync --dry-run          # what would be filed (downloads and writes nothing)
moodle-sync                    # file new material now (+ macOS notification)
moodle-sync --baseline         # mark everything currently on Moodle as known
moodle-sync --install --every 120   # macOS only: every 2 h via launchd
moodle-sync --uninstall
```

(From a git checkout, prefix these with `uv run`.)

Courses and folders live in `~/.config/moodle-mcp/sync.toml` (created on the first run, not in git).
Put your own course ids there (`list_courses`); the template entry with `id = 0` is skipped with a
message. `skip_sections`, `skip_modules` and `sections` filter what gets synced. Each run also reports
new announcements of the synced courses (paging back to the last successful run, so a long pause
loses none) and deadlines within `remind_deadlines_hours`, each one only once. Notifications are in
English; `language = "de"` or `"tr"` switches them to German or Turkish. `[abbreviations]` adds your own
short course labels.
`layout = "de" | "en"` (top level or per course) names new folders, see [Filing layout](#filing-layout-file_new_material).
Log: `sync.log` in the state folder, rotated at 1 MB.

`moodle-sync` also prints JSON for a local UI: `--status`, `--courses`, `--contents COURSE`,
`--open FILEURL`, `--grades`, `--assignments`, `--assignment ID`, `--forums COURSE`, `--discussions FORUM`,
`--discussion ID`, `--activity CMID --course ID --kind page|quiz|assign|forum`. Opened files are cached
per Moodle revision; a changed file is cached beside the old copy, never over it.

Note: if your course folder is under `~/Downloads` (a privacy-protected folder on macOS) and the
launchd job logs "Operation not permitted", add `moodle-sync` (or the Python it runs) under System Settings ›
Privacy & Security › Full Disk Access, or run `moodle-sync` yourself in a terminal instead of via launchd.

### Writing to Moodle (`--submit`, `--reply`)

Writing is off, and that is the recommended setting: `allow_writes = false` in `sync.toml` (the template
has it, and a missing line means the same). While it is off, nothing is ever sent to Moodle: `--submit`,
`--reply` and an app's Submit or Reply button (MoodleDesk uses these commands) answer
`writes to Moodle are off: set allow_writes = true in …` and exit with 2. `--dry-run` previews still work.
Hand in and reply on the Moodle website instead.

These two commands are the only ones that change anything on Moodle. They run only when both hold:

1. `allow_writes = true` is set in `sync.toml` (it is `false` in the template), and
2. this one write is confirmed: answer the prompt in a terminal, or pass `--yes` after the user
   confirmed somewhere else (a local app's confirmation dialog).

`--dry-run` shows what would be sent (assignment, files, sizes, text length, the submission statement)
and sends nothing. Before anything is uploaded, the submission is checked against the assignment's
settings: file and text submissions enabled, number of files, size and type limits, whether Moodle still
allows changes, and the submission statement.

```bash
moodle-sync --submit 123 --file loesung.pdf --dry-run
moodle-sync --submit 123 --file loesung.pdf --final --accept-statement   # asks before sending
moodle-sync --reply 456 --message "Danke!" --yes
```

A refused write prints `{"ok": false, "errors": [...], "preview": {...}}` and exits with 2.
The MCP tools never write to Moodle.

`--yes` is a statement, not a check: with `allow_writes = true`, every program that can run commands as
you, an agent with a shell included, can pass it. Leave `allow_writes` off unless you submit or reply
through `moodle-sync` or an app that uses it.

## Development

```bash
uv sync
uv run pytest -q                 # offline tests: no network, no token, no real folders
uv run ruff check src tests
uv run pyflakes src tests
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md). On PyPI as `rwth-moodle-mcp`.
