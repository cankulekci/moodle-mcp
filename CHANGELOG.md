# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed
- Install and update instructions now use the PyPI name: `uv tool install rwth-moodle-mcp`, `uv tool upgrade rwth-moodle-mcp`.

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
