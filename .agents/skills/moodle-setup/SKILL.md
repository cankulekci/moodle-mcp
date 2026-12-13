---
name: moodle-setup
description: Install and register the moodle-mcp server for Claude Code, Codex, or Antigravity. Use when the user says set up Moodle, install moodle-mcp, connect Moodle, or pastes the setup prompt from the README.
---

# Set up moodle-mcp

Install this repo's MCP server for the agent that is actually running. Do the work yourself. Stop and ask only when a step needs the user (SSO login, or which client if you cannot tell).

Never ask for a Moodle password, a token, or a pasted launch link in the chat. On SSO the password is typed only in the user's browser. On a non-SSO site the helper reads the password itself, in the user's terminal, with no echo. The token is stored in the macOS Keychain, or in `.env` if that is what the helper printed. Do not put a token in a chat, a commit, or an MCP config `env` block.

## 0. Which client

Use the client you are running in:

- Claude Code if you have `claude` and this session is Claude Code.
- Codex if you have `codex` and this session is Codex.
- Antigravity if you have `agy` and this session is Antigravity.

If the user named one, use that one. If they said all three, register all three that are installed. Skip a missing CLI and say so.

## 1. Install the tool

Do not clone a checkout for the user. Install the command with uv so a later update is one line.

Install uv if `uv` is not on `PATH` (`curl -LsSf https://astral.sh/uv/install.sh | sh`). Then:

```bash
uv tool install rwth-moodle-mcp
```

The binary is `$(uv tool dir --bin)/moodle-mcp`. Call that path `BIN`. Use `BIN` in every registration below so a GUI app can find it. Do not register `uv run --directory`.

Course files go to `~/Moodle` by default (or `~/Downloads/Ders` if that folder already exists). If the user wants another folder, put `MOODLE_COURSES_DIR=/absolute/path` into `~/.config/moodle-mcp/.env`, not into the MCP config. New folders get German names (`Übung 03/Aufgabe`); `MOODLE_LAYOUT=en` in the same file gives English ones. The other settings are listed in the README under Settings.

## 2. Token, in the user's terminal

Check first:

```bash
moodle-mcp-token --check
```

If that prints `OK — token from … works`, skip login. If not, start the helper in a terminal the user can see and type into. Do not pipe a password into it.

```bash
moodle-mcp-token
```

On macOS and an SSO site this opens the user's default browser. They sign in there and allow the “open moodle-mcp” prompt if the browser asks. Wait until the helper prints that the token was stored. If capture fails, or the machine is not macOS, rerun with `--no-browser` and tell the user to paste the launch link into that same terminal, not into the chat.

Then run `--check` again. Do not continue until it succeeds.

## 3. Register the server

Use the absolute `BIN`. The server reads the token from the Keychain or from `~/.config/moodle-mcp/.env`, and picks up a new token on its next call without a restart. Do not pass `MOODLE_TOKEN` or any other `env` block.

Claude Code, user scope:

```bash
claude mcp remove --scope user moodle 2>/dev/null || true
claude mcp add --scope user moodle -- "$BIN"
claude mcp list
```

Codex, user scope (`~/.codex/config.toml`):

```bash
codex mcp remove moodle 2>/dev/null || true
codex mcp add moodle -- "$BIN"
codex mcp list
```

Antigravity, user scope (`~/.gemini/config/mcp_config.json`). Prefer the CLI:

```bash
agy mcp add moodle -- "$BIN"
```

If `agy mcp add` is missing, merge this into `~/.gemini/config/mcp_config.json` without dropping other servers. Set `timeoutSeconds` to 180 so a slow course call is not cut off at a short client default. Codex's per-tool default is 60s; if a call times out, set `tool_timeout_sec = 180` under `[mcp_servers.moodle]` in `~/.codex/config.toml`.

```json
{
  "mcpServers": {
    "moodle": {
      "command": "BIN",
      "timeoutSeconds": 180
    }
  }
}
```

Replace `BIN` with the absolute path. Do not commit that file.

To update later, the user runs `uv tool upgrade rwth-moodle-mcp` and starts a new chat. Do not re-register unless `BIN` moved.

## 4. Prove it

Ask the user to start a new chat if the client only loads MCP servers at startup. Then call `whoami`. A good result has `site`, `user`, `token_source`, `server_version` and `courses_dir`. `missing_functions` lists web service functions the token lacks; tools that need them say so instead of failing silently. If the tool is not listed, the registration did not land. Fix that. Do not invent a Moodle answer.

From a terminal, `"$BIN" --check` tests the URL and token without an MCP client.

Tell the user, in one short note:

- which clients were registered
- where the token was stored (Keychain or `.env`), and that it is not in the chat
- that course files stay on their machine, in `courses_dir` from `whoami`
- that the tools only read Moodle; nothing is submitted or posted
- to ask for `overview` (what is due, news, new material) in a new chat, or `whoami` if this one started before registration
