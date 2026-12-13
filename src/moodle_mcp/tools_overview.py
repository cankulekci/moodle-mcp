"""One call for "what do I have to do?": deadlines, announcements, notifications, new material."""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .app import RO, moodle_message, tool
from .client import MoodleError


def _part(fn, warnings: list[str], label: str, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except (MoodleError, ToolError) as e:
        warnings.append(f"{label}: {moodle_message(e) if isinstance(e, MoodleError) else e}")
        return None


@tool(RO)
def overview(
    days: Annotated[float, Field(gt=0, le=60, description="Deadlines ahead and news behind, in days.")] = 7,
) -> dict:
    """Start here: deadlines in the next days (plus the last two days' missed ones; assignments
    with the user's submission_status), recent announcements, unread notifications and which
    courses have new material. Each part can be opened with its own tool (upcoming_deadlines,
    recent_posts, notifications, whats_new)."""
    from .tools_calendar import upcoming_deadlines
    from .tools_courses import whats_new
    from .tools_coursework import notifications, recent_posts

    warnings: list[str] = []
    out: dict[str, Any] = {}
    deadlines = _part(upcoming_deadlines, warnings, "deadlines", days=days, include_overdue_days=2, limit=40)
    if deadlines:
        out["deadlines"] = deadlines["events"]
        warnings += deadlines.get("warnings", [])
    posts = _part(recent_posts, warnings, "announcements", days=days, announcements_only=True, limit=8)
    if posts:
        out["announcements"] = [{k: v for k, v in p.items() if k != "message"} | {"message": (p.get("message") or "")[:300]}
                                for p in posts["posts"]]
        warnings += posts.get("warnings", [])
    notes = _part(notifications, warnings, "notifications", days=days, limit=8, unread_only=True)
    if notes:
        out["unread_notifications"] = notes.get("unread_count")
        out["notifications"] = notes.get("notifications", [])
    news = _part(whats_new, warnings, "new material", days=days)
    if news:
        out["new_material"] = [
            {"course": c.get("course"), "course_id": c.get("course_id"),
             "activities": [ch.get("activity") for ch in c.get("changes", [])][:8],
             "count": len(c.get("changes", []))}
            for c in news.get("courses", [])
        ]
        warnings += news.get("warnings", [])
    if warnings:
        out["warnings"] = warnings
    return out
