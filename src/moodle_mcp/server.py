"""moodle-mcp: MCP server for a Moodle site (default: RWTHmoodle).

Read-only towards Moodle. The only writes are downloads to local disk, which
never overwrite or delete existing files. Tools live in the tools_* modules;
importing them registers them on the shared app.
"""

from __future__ import annotations

import argparse
import sys

from . import tools_calendar, tools_courses, tools_coursework, tools_overview
from .app import mcp
from .client import VERSION

# importing the tool modules registers their tools on mcp
__all__ = ["main", "mcp", "tools_calendar", "tools_courses", "tools_coursework", "tools_overview"]


def check() -> int:
    """Test settings and token without starting the server. Prints no secret."""
    from . import config
    from .client import MoodleClient, MoodleError

    try:
        url = config.check_url(config.moodle_url())
    except config.ConfigError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    token, source = config.find_token(url)
    if not token:
        print(f"✗ No token for {url}. Run `moodle-mcp-token` in your terminal.", file=sys.stderr)
        return 1
    try:
        info = MoodleClient(url, token).site_info()
    except MoodleError as e:
        print(f"✗ Token from {source} does not work on {url}: {e}", file=sys.stderr)
        return 1
    print(f"✓ {info.get('fullname')} on {info.get('sitename')} ({url})")
    print(f"✓ token from {source}; course folder {config.courses_dir()}")
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="moodle-mcp",
        description="MCP server for Moodle over stdio. Claude Code, Codex or another MCP client starts it; "
                    "you do not run it by hand. Set up a token with moodle-mcp-token.",
    )
    ap.add_argument("--version", action="version", version=f"rwth-moodle-mcp {VERSION}")
    ap.add_argument("--check", action="store_true", help="test the Moodle URL and token, then exit")
    args = ap.parse_args(argv)
    if args.check:
        sys.exit(check())
    if sys.stdin.isatty():
        print("moodle-mcp talks MCP on stdin/stdout and waits for a client. Register it in Claude Code or "
              "Codex (see README); try `moodle-mcp --check` to test the token. Ctrl-C quits.", file=sys.stderr)
    mcp.run()


if __name__ == "__main__":
    main()
