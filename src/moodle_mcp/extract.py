"""Turn a local course file into text an agent can read. PDF needs pypdf."""

from __future__ import annotations

from pathlib import Path

from .util import html_to_text

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".xml", ".html", ".htm",
    ".py", ".c", ".h", ".cpp", ".hpp", ".java", ".rs", ".go", ".js", ".ts", ".swift",
    ".tex", ".bib", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".sh", ".zsh",
}
MAX_CHARS = 40_000


def extract_text(path: Path, max_chars: int = 12_000, name: str | None = None) -> dict:
    """Return {text, truncated, pages?, kind}. Never raises for an unreadable file.

    name: original file name, used for the type when path is a temp file."""
    limit = max(200, min(int(max_chars), MAX_CHARS))
    if not path.is_file():
        return {"ok": False, "error": f"not a file: {path}"}
    fname = (name or path.name).lower()
    ext = Path(fname).suffix
    if fname.endswith(".tar.gz"):
        ext = ".tar.gz"
    try:
        if ext == ".pdf":
            return _pdf(path, limit)
        if ext in {".html", ".htm"}:
            text = html_to_text(path.read_text(encoding="utf-8", errors="replace"))
            return _pack(text, limit, "html")
        if ext in TEXT_EXT or _looks_text(path):
            text = path.read_text(encoding="utf-8", errors="replace")
            return _pack(text, limit, "text")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "path": str(path)}
    return {"ok": False, "error": f"no text extractor for {ext or 'this file'}", "path": str(path)}


def _pack(text: str, limit: int, kind: str, **extra) -> dict:
    text = text.replace("\x00", "").strip()
    truncated = len(text) > limit
    out = {"ok": True, "kind": kind, "chars": len(text), "truncated": truncated, "text": text[:limit], **extra}
    if not text:
        out["note"] = "no extractable text (a scan or an empty file)"
    return out


def _looks_text(path: Path) -> bool:
    try:
        sample = path.read_bytes()[:4096]
    except OSError:
        return False
    if not sample or b"\x00" in sample:
        return False
    return sum(b < 9 or 13 < b < 32 for b in sample) / len(sample) < 0.05


def _pdf(path: Path, limit: int) -> dict:
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"ok": False, "error": "pypdf is not installed (uv sync in the moodle-mcp folder)", "path": str(path)}
    reader = PdfReader(str(path))
    parts: list[str] = []
    used = 0
    for i, page in enumerate(reader.pages):
        chunk = page.extract_text() or ""
        parts.append(chunk)
        used += len(chunk)
        if used >= limit:
            break
        if i >= 40:
            break
    packed = _pack("\n\n".join(parts), limit, "pdf", pages=len(reader.pages))
    packed["path"] = str(path)
    return packed
