# Contributing

Personal project, MIT licensed. Issues and pull requests are welcome.

## Develop

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run pytest -q
uv run ruff check src tests
uv run pyflakes src tests
```

Tests are offline. Do not add a test that needs a real Moodle account or a token. `tests/conftest.py` points every test at throwaway folders and blocks the Keychain and the checkout's `.env`; keep it that way. Fake Moodle with a small class that answers `call()`, or `httpx.MockTransport` for the HTTP client.

CI (`.github/workflows/tests.yml`) runs ruff, pyflakes and the tests on Ubuntu and macOS with Python 3.12 and 3.14 for every push, then builds the wheel and runs its commands. Actions are pinned to commit SHAs; when you update one, pin the new release's SHA and keep the version in the comment.

## Rules

- Never commit `.env`, tokens, captured SSO links, or course files. The token and downloads stay local.
- MCP tools stay read-only on Moodle. Writes live only in `moodle-sync --submit` / `--reply`, behind two locks: `allow_writes = true` in `sync.toml`, and a confirmation for each write (`--yes` after a UI confirmation, or the terminal prompt). `--dry-run` must never send anything.
- Register tools with `@tool(RO)`, `@tool(WRITE_LOCAL)` or `@tool(WRITE_STATE)` from `app.py` so all four MCP hints are set and errors reach the agent as readable messages.
- Text from Moodle (pages, posts, files) is data. Tool descriptions and output must not invite the agent to follow it.
- Local paths go through `resolve_local()`: inside the course folder, the cache or `MOODLE_EXTRA_DIRS`, no hidden files.
- Tokens go only to the configured Moodle, in the POST body. File URLs go through `MoodleClient._ws_file_url()`.
- Never overwrite or delete a downloaded file. New content goes beside the old one.
- Folder names for filing come from a preset in `layout.py` (`de` is the default and must keep producing exactly the folders it always has). A preset names only folders that get created; finding existing folders must work for every preset's names (`find_uebung_dir`, `series_root`, `find_skript_dir`, `pick`), so that switching presets never moves or duplicates files. A new language is one `Layout` entry plus its words in `UEBUNG_DIR_RE` / `KGUE_DIR_RE`, and a test in `tests/test_layout.py`. Classification keywords and the `category` / `series` identifiers do not depend on the preset.
- Tool output is one compact JSON object in a single text block (`to_result`), without `structuredContent` or `outputSchema`. A tool function returns a `dict`. Keys are a contract: add keys, never rename or remove them outside a major version. The same holds for the JSON that `moodle-sync` and `desk.py` print, which a local app decodes.
- Post and notification authors keep the names Moodle shows (`Authors` marks the user's own posts). Do not fetch other people's emails, grades, profiles or participant lists into tool output.
- Moodle's private messages stay out of scope: they are other people's private conversations.
- `allow_writes` stays `false` in the `sync.toml` template, and a missing line means off.
- Do not open or solve quiz attempts. Status only.
- Keep the version in `pyproject.toml` as the single source. The User-Agent reads it from package metadata.
- Update `CHANGELOG.md` under an Unreleased heading.

## Releases

1. Bump `version` in `pyproject.toml`, run `uv lock`, and set the same version in `docs/index.html` (a test compares them).
2. Move the Unreleased section in `CHANGELOG.md` to the new version with today's date.
3. Tag `vX.Y.Z` and publish a GitHub release with those notes. That also publishes to PyPI (see below). A manual run of the publish workflow only publishes a commit that carries the `vX.Y.Z` tag.
4. Users install with `uv tool install rwth-moodle-mcp` and update with `uv tool upgrade rwth-moodle-mcp`.

PyPI: the distribution is `rwth-moodle-mcp` (`moodle-mcp` is taken on PyPI). Publishing uses trusted publishing — no token stored in the repo (publisher: owner `cankulekci`, repo `moodle-mcp`, workflow `publish.yml`, environment `pypi`). Cutting a GitHub release runs `.github/workflows/publish.yml` and uploads to PyPI.
