# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-13

### Changed
- Forum posts and notifications show their authors with the names Moodle shows. The "Participant N" pseudonyms are gone, and so is the extra teacher lookup per call. Your own posts are still marked "(you)".
- `moodle-sync` notifications are in English unless `sync.toml` sets `language = "de"` or `"tr"`. The system language is no longer read; `"auto"` and unknown values mean English.

### Documentation
- Writing to Moodle is off by default and meant to stay off: the README says what `--submit`, `--reply` and an app's Submit or Reply button answer while `allow_writes = false`, and that a missing line means the same.
- Moodle's private messages are not read; README and CONTRIBUTING say so.

## [0.2.0] - 2026-12-13

### Security
- `moodle-sync --submit` and `--reply` ignored `--dry-run` and submitted for real. A dry run now only previews. Every write needs `allow_writes = true` in `sync.toml` (off in the template) and a confirmation for that write: the terminal prompt, or `--yes` after the user confirmed in a UI. A refused write prints JSON with the reason and a preview and exits with 2.
- A token belongs to one site: a token from the environment or a `.env` file is only sent to the `MOODLE_URL` next to it. The Keychain is looked up per Moodle host.
- `MOODLE_URL` must use https (plain http only for localhost, or with `MOODLE_ALLOW_HTTP=1`) and must not contain a user name or password.
- File downloads send the token only to this Moodle's `webservice/pluginfile.php`. Other URLs are refused (also paths with `..` segments), `tokenpluginfile` links and `token=` parameters are rewritten, and a redirect to another host is followed without the token and only over https. Web service calls no longer follow redirects.
- Tokens are masked in every error message, and `token=`, `wstoken=`, `sesskey=` and `tokenpluginfile` tokens are masked in tool output.
- Tools read and write only inside the course folder, the cache and `MOODLE_EXTRA_DIRS`. Symlinks are resolved first, and hidden files and folders (`.env`, `.git`, …) are refused.
- Text hidden in Moodle HTML (`display:none`, `hidden`, `aria-hidden`, screen-reader-only classes, CSS rules, scripts) no longer reaches the agent, and the server instructions tell the agent that Moodle text is data, not instructions.
- Zip extraction refuses archives with more than 20 000 entries or more than 2 GB unpacked, stops when an archive turns out larger than it claims, and never writes outside its folder.
- Other students' names in forum posts and notifications become "Participant N". You, teachers and announcement authors keep their names; a reply under an announcement is treated like any other post.
- macOS SSO capture: the URL handler gets only file paths as arguments, writes through a private temp file, accepts a callback only while the helper waits, and is unregistered afterwards. The token helper no longer echoes pasted text.
- `moodle-sync` notifications pass their text to `osascript` as arguments, never inside the script.
- State files (`grades.json`, `sync_state.json`, `.env`) are written atomically with mode 600.

### Added
- New tools: `overview` (what is due, announcements, unread notifications, new material in one call), `search` (across names, files, page and assignment texts; umlauts and case ignored), `course_progress`, `my_groups`, `download_attachments`, `grade_changes`, `export_calendar` (`.ics`).
- Every `course_id` also takes a unique part of the course name.
- Long results come in pages: `offset`, `limit` and `next_offset`.
- `read_material` reads Word, PowerPoint, Jupyter notebooks, HTML and code, lists zip archives, selects PDF/PPTX `pages`, continues long texts at `offset`, and reads assignment and forum attachments (`assignment_id`, `discussion_id`).
- `course_pages` includes book chapters.
- `upcoming_deadlines` and `overview` say whether an assignment is handed in: assignment due dates carry `submission_status`, `submitted_at`, `grading_status` and, for a granted extension, `extension_due`. Handed-in work is no longer marked overdue. `with_status=false` skips the extra call per assignment.
- Settings: `MOODLE_COURSES_DIR`, `MOODLE_EXTRA_DIRS`, `MOODLE_TIMEZONE`, `MOODLE_CACHE_DIR`, `MOODLE_ALLOW_HTTP`. The server also reads `~/.config/moodle-mcp/.env`.
- `moodle-mcp --version` and `moodle-mcp --check`; `moodle-sync --version`; a `rwth-moodle-mcp` command so `uvx rwth-moodle-mcp` works.
- `moodle-mcp-token --timeout`; `--forget` also removes the token from the `.env` files.
- `moodle-sync`: `language = "auto" | "en" | "de" | "tr"` for notifications, `[abbreviations]` for short course labels, `--yes`, `--dry-run` previews for writes, `--size` for `--open`.
- `whoami` reports the server version, the time zone, the course folder and the folder layout.
- Folder layouts for filing: `de` (the default, unchanged) and `en` (`Exercise NN - Title/{Task,Solution,Slides}`, `Small-group exercises/Group exercise NN`, `_Lecture notes & slides`, `_New from Moodle`, `_Pages & links`, `_Attachments/<title>/{Task,Submission,Feedback}`). Set `MOODLE_LAYOUT=en`, or `layout = "en"` in `sync.toml` (top level or per course); `file_new_material`, `download_attachments` and `moodle-sync` all follow it. A layout only names new folders: existing ones are found under either name, so switching moves, renames and downloads nothing. `titles` also accepts `"Exercise 9"` / `"Group exercise 7"`.
- More than 130 offline tests: the HTTP client against a fake transport, token lookup, path confinement, text extraction, filing, notes, zip limits, the tool list and its hints, error messages, name privacy, calendar export, and the `moodle-sync` write gate.

### Changed
- Every tool now sets all four MCP hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) explicitly.
- Tool results are compact JSON in one text block (smaller; umlauts stay umlauts). This stays the output format: no `structuredContent` or `outputSchema`, which would send each result twice and add a schema per tool to every session. Keys are only added, not renamed or removed.
- Times carry their UTC offset ("2026-12-15 23:59 Tue +01:00").
- The default course folder is `~/Moodle`; an existing `~/Downloads/Ders` is still used. `MOODLE_DERS_DIR` still works.
- `read_material` no longer keeps a copy of Moodle files in the cache. It reads from a temporary copy that is deleted afterwards, so the tool is read-only as declared. It no longer returns a `path` for Moodle files; use `download_files` to keep one. Copies that earlier versions left in the cache folder under `read/` are not deleted; remove that folder yourself if you want the space back.
- `download_files` keeps its temporary downloads in a directory that is removed when the call ends.
- Read calls are retried after timeouts and 429/502/503/504 answers (honouring `Retry-After`); calls that change data are never repeated. Short-lived caching and parallel requests make multi-course tools faster.
- A new token from `moodle-mcp-token` is picked up on the next call, without restarting the server.
- Dependencies: `mcp>=2.3,<3`; `mcp-types` and `pydantic` are declared because the server imports them.
- CI runs ruff, pyflakes and the tests on Python 3.12 and 3.14, builds the wheel and runs its commands. Actions are pinned to commit SHAs. A manual publish run only publishes a commit tagged with the package version.

### Fixed
- A page that changed on Moodle was saved again on every run; now one copy is kept, and layout-only changes are ignored.
- `false` and `0` were dropped from results ("not marked", "grade 0").
- A failing course or forum no longer hides silently: results carry `warnings`.
- Help desk detection: "Hilfe zu RWTHmoodle" is recognised, and real courses such as "Allgemeine Informationen zur Elektrotechnik 1" are no longer hidden as noticeboards.
- Dates such as "Übung 12.05.2025" were read as exercise number 12.
- The same-name check compared Moodle's name with the saved name, so files with characters like `:` were downloaded again.
- The manifest could lose entries when the MCP server and `moodle-sync` saved at the same time.
- `list_assignments` ignored a granted extension; `upcoming_deadlines` now shows it as `extension_due`.
- A course filter also showed personal and site events.
- `read_material` picked the first of several matching files; it now asks which one. Unsupported or oversized files are refused before downloading.
- Dry runs downloaded files.
- Temporary folders could be left behind after an error.
- Empty files were never filed.
- Repeating `download_files`, `download_attachments` or `export_calendar` over a file that differs locally saved one more numbered copy every time (`a (2).pdf`, `a (3).pdf`, …). The copy from the first call is now recognised, so a repeated call adds nothing, as the tools' idempotent hint says.
- A filed file that was deleted from disk was never fetched again; a moved one is now found by its content.
- `quiz_status` reported "never" when Moodle did not answer; it now says "unknown". A closed quiz is no longer shown as open.
- `attendance_status` could show another student's record.
- `notifications(unread_only=true)` came back short; it now pages through Moodle.
- Calendar export: lines are folded and text escaped as RFC 5545 requires, and an unchanged calendar produces an identical file.
- Long file names lost their extension when shortened; Windows reserved names (`CON`, `NUL`, …) are prefixed.
- `moodle-sync`: `--text` was dropped silently when the assignment does not accept online text; announcements older than the last five per forum were missed after a pause, and a failed check lost them; opened files were downloaded again every time and the previous cached copy was deleted; empty files were missing from `--contents`; the `id = 0` template entry caused a Moodle error; a broken `sync.toml` crashed `--status`; "Created sync.toml" was printed into the JSON output; `sync.log` grew without limit; `--assignments` listed the assignments of every past course when no course is current.

## [0.1.4] - 2026-12-09

### Removed
- Removed the `mensa` tool and its Studierendenwerk Aachen menu fetcher.

## [0.1.3] - 2026-12-09

### Fixed
- Error messages and `moodle-sync --install` pointed at `uv run --directory <checkout>`, which does not exist for a `uv tool install`. They now use the installed `moodle-mcp-token` / `moodle-sync` commands.
- `mensa` raises an error when the Studierendenwerk page changes shape, instead of returning an empty menu. An empty list now only means no menu that day.
- Narrower exception handling: a real bug in group lookup or assignment filing is no longer swallowed.

### Changed
- `server.py` split into `app.py` and `tools_courses`, `tools_calendar`, `tools_coursework`, `tools_extras`. Tool names and behaviour are unchanged.
- Install and update instructions use the PyPI name: `uv tool install rwth-moodle-mcp`, `uv tool upgrade rwth-moodle-mcp`.

### Added
- CI: tests and pyflakes on Ubuntu and macOS for every push; publishing to PyPI waits for them and checks that the tag matches the version.
- Offline tests for `quiz_status`, `vpl_status`, `attendance_status`, group lookup, the canteen page check, tool registration, and the launchd command.

## [0.1.2] - 2026-12-09

### Changed
- Distribution renamed to `rwth-moodle-mcp` for PyPI (`moodle-mcp` is taken there). The import package stays `moodle_mcp`, and all commands keep their names.

### Added
- PyPI trusted-publishing workflow (`.github/workflows/publish.yml`). First release published to PyPI as `rwth-moodle-mcp` 0.1.2.

## [0.1.1] - 2026-12-09

### Changed
- Install instructions pin a release tag instead of tracking the latest commit.
- Repo description now states that the automatic SSO callback is macOS-only (paste fallback elsewhere).
- The canteen menu tool is documented under Extras, separately from the Moodle tools.
- Package metadata (authors, keywords, classifiers, project URLs) completed for a future PyPI publish. Not yet on PyPI.

### Added
- Banner and project page (`docs/`).
- `CONTRIBUTING.md`.

## [0.1.0] - 2026-12-09

First public release.

### Added
- MCP server for Claude Code, Codex, and Antigravity: courses, contents, downloads,
  filing into a local layout, deadlines and full future calendar, assignments, forums,
  grades, quiz / VPL / attendance status, notifications, page and link notes, PDF reading.
- `moodle-sync` background filing, `moodle-mcp-token` helper (default-browser SSO on macOS,
  paste and password methods), and a Studierendenwerk canteen menu tool.
