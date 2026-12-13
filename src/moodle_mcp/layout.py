"""Folder names for filed material, as presets.

"de" is the default and the layout every release so far has written:

    Übung NN - <Titel>/{Aufgabe,Lösung,Folien}/     Kleingruppenübungen/KGÜ NN - <Titel>/...
    _Skript & Folien/   _Neu von Moodle/   _Seiten & Links/   _Anhänge/<title>/{Aufgabe,Abgabe,Feedback}/

"en" writes the same structure with English names. A preset only names folders that are
*created*. Folders that already exist are found whatever preset named them (see pick() and
the finders in filing.py), so switching presets never moves, renames or duplicates anything:
old folders keep their names and keep being filled, new ones get the new names.

Which Moodle file belongs where (classification) does not depend on the preset.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import config

DEFAULT = "de"


@dataclass(frozen=True)
class Layout:
    name: str
    exercise: str                 # "<exercise> NN - <title>"
    group: str                    # "<group> NN - <title>", the separately numbered small-group series
    group_parent: str             # folder that holds the small-group series
    task: str
    solution: str
    slides: str
    lecture: str                  # lecture material without an exercise number
    unsorted: str                 # what could not be classified
    notes: str                    # page text and links
    attachments: str              # download_attachments
    submission: str
    feedback: str
    general: str                  # a Moodle section without a name
    module: str                   # an activity without a name
    section: str                  # fallback when a section name has no usable character
    attachment: str               # fallback for an attachment folder without a usable title
    # an existing folder whose fold()-ed name (leading "_" and spaces dropped) starts with one of these counts
    group_parent_prefixes: tuple[str, ...]
    lecture_prefixes: tuple[str, ...]

    def category(self, category: str) -> str:
        """Folder name for a classify() category ('Aufgabe', 'Lösung', 'Folien')."""
        return getattr(self, _CATEGORY_FIELD[category])


# classify() keeps returning these identifiers whatever the preset: they are part of the tool output.
_CATEGORY_FIELD = {"Aufgabe": "task", "Lösung": "solution", "Folien": "slides"}

LAYOUTS: dict[str, Layout] = {
    "de": Layout(
        name="de", exercise="Übung", group="KGÜ", group_parent="Kleingruppenübungen",
        task="Aufgabe", solution="Lösung", slides="Folien",
        lecture="_Skript & Folien", unsorted="_Neu von Moodle", notes="_Seiten & Links",
        attachments="_Anhänge", submission="Abgabe", feedback="Feedback",
        general="Allgemein", module="Modul", section="Abschnitt", attachment="Anhang",
        group_parent_prefixes=("kleingruppen",), lecture_prefixes=("skript",),
    ),
    "en": Layout(
        name="en", exercise="Exercise", group="Group exercise", group_parent="Small-group exercises",
        task="Task", solution="Solution", slides="Slides",
        lecture="_Lecture notes & slides", unsorted="_New from Moodle", notes="_Pages & links",
        attachments="_Attachments", submission="Submission", feedback="Feedback",
        general="General", module="Activity", section="Section", attachment="Attachment",
        group_parent_prefixes=("small-group", "small group"), lecture_prefixes=("lecture notes",),
    ),
}


def get(name: str | None) -> Layout:
    """The preset called `name` (None or '' -> the default). ConfigError for an unknown name."""
    key = str(name or DEFAULT).strip().lower()
    if key not in LAYOUTS:
        raise config.ConfigError(
            f"Unknown layout {name!r}. Use one of: {', '.join(sorted(LAYOUTS))} "
            "(MOODLE_LAYOUT, or layout in sync.toml)."
        )
    return LAYOUTS[key]


def configured() -> Layout:
    """MOODLE_LAYOUT from the environment or a .env file, else the default."""
    return get(config.setting("MOODLE_LAYOUT"))


def others(layout: Layout) -> list[Layout]:
    return [other for other in LAYOUTS.values() if other is not layout]


def pick(parent: Path, layout: Layout, field: str) -> Path:
    """parent/<name of `field`>: this preset's folder when it exists, else another preset's
    existing folder (the user switched presets), else this preset's name for a new folder."""
    own = parent / getattr(layout, field)
    if own.is_dir():
        return own
    for other in others(layout):
        candidate = parent / getattr(other, field)
        if candidate.is_dir():
            return candidate
    return own


def category_dir(exercise_dir: Path, category: str, layout: Layout) -> Path:
    """The Aufgabe/Lösung/Folien folder of one exercise.

    An exercise folder that already has category folders keeps their language: with "en", a new
    solution for an old 'Übung 03/Aufgabe' goes to 'Übung 03/Lösung', not 'Übung 03/Solution'."""
    field = _CATEGORY_FIELD[category]
    own = exercise_dir / getattr(layout, field)
    if own.is_dir():
        return own
    fields = tuple(_CATEGORY_FIELD.values())
    if not any((exercise_dir / getattr(layout, f)).is_dir() for f in fields):
        for other in others(layout):
            if any((exercise_dir / getattr(other, f)).is_dir() for f in fields):
                return exercise_dir / getattr(other, field)
    return own
