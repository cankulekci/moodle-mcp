# Contributing

Personal project, MIT licensed. Issues and pull requests are welcome.

## Develop

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest -q
```

Tests are offline. Do not add a test that needs a real Moodle account or a token. CI runs `pyflakes` and the tests on Ubuntu and macOS for every push (`.github/workflows/tests.yml`).

## Rules

- Never commit `.env`, tokens, captured SSO links, or course files. The token and downloads stay local.
- MCP tools stay read-only on Moodle. Writes live only in `moodle-sync --submit` / `--reply`, after an explicit user confirmation.
- Never overwrite or delete a downloaded file. New content goes beside the old one.
- Do not fetch other students' personal data (names, emails, grades) into tool output.
- Do not open or solve quiz attempts. Status only.
- Keep the version in `pyproject.toml` as the single source. The User-Agent reads it from package metadata.
- Update `CHANGELOG.md` under an Unreleased heading.

## Releases

1. Bump `version` in `pyproject.toml`.
2. Move the Unreleased section in `CHANGELOG.md` to the new version with today's date.
3. Tag `vX.Y.Z` and publish a GitHub release with those notes. That also publishes to PyPI (see below).
4. Users install with `uv tool install rwth-moodle-mcp` and update with `uv tool upgrade rwth-moodle-mcp`.

PyPI: the distribution is `rwth-moodle-mcp` (`moodle-mcp` is taken on PyPI). Publishing uses trusted publishing — no token stored in the repo (publisher: owner `cankulekci`, repo `moodle-mcp`, workflow `publish.yml`, environment `pypi`). Cutting a GitHub release runs `.github/workflows/publish.yml` and uploads to PyPI.
