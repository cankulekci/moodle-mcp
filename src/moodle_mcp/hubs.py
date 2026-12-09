"""Courses that are not courses: RWTH help desks, faculty noticeboards, portals."""

from __future__ import annotations

import re

from .util import fold, html_to_text

# Matched against the folded full name and short name, not against section titles.
_HUB = re.compile(
    r"rwtmoodle\s*hilfe|hilfe\s+zu\s+rwtmoodle|moodle[-\s]?hilfe|help\s*desk|"
    r"informationen\s+fuer\s+(?:alle\s+)?studierende|studierendenportal|"
    r"fakultaetsinformationen|allgemeine\s+informationen|"
    r"nutzungsbedingungen|erste\s+schritte\s+mit\s+moodle|"
    r"^(?:hilfe|help|info|portal)$"
)


def is_hub(fullname: str | None, shortname: str | None = None) -> bool:
    """True for info/help enrolments that should not crowd the course list."""
    for raw in (fullname, shortname):
        text = fold(html_to_text(raw))
        if text and _HUB.search(text):
            return True
    return False
