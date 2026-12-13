# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed
- Every tool now sets all four MCP hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) explicitly.
- `read_material` no longer keeps a copy of Moodle files in the cache. It reads from a temporary copy that is deleted afterwards, so the tool is read-only as declared. It no longer returns a `path` for Moodle files; use `download_files` to keep one.
- `download_files` keeps its temporary downloads in a directory that is removed when the call ends.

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
