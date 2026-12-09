"""moodle-mcp: MCP server for a Moodle site (default: RWTHmoodle).

Read-only towards Moodle. The only writes are downloads to local disk, which
never overwrite or delete existing files. Tools live in the tools_* modules;
importing them registers them on the shared app.
"""

from __future__ import annotations

from . import tools_calendar, tools_courses, tools_coursework, tools_extras
from .app import mcp

# importing the tool modules registers their tools on mcp
__all__ = ["main", "mcp", "tools_calendar", "tools_courses", "tools_coursework", "tools_extras"]


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
