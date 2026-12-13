"""Turn a local course file into text an agent can read.

PDF (pypdf), Word .docx, PowerPoint .pptx, Jupyter .ipynb, HTML and plain text/code.
A .zip is listed, not unpacked. Long results are paged with offset (characters) and,
for PDF and PPTX, pages ("1-5", "3,7-9", "10-").
"""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from .util import html_to_text

TEXT_EXT = {
    ".txt", ".md", ".markdown", ".rst", ".csv", ".tsv", ".json", ".xml", ".html", ".htm",
    ".py", ".c", ".h", ".cpp", ".cc", ".hpp", ".java", ".rs", ".go", ".js", ".ts", ".swift",
    ".tex", ".bib", ".sty", ".cls", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".sh", ".zsh", ".bash",
    ".m", ".r", ".jl", ".kt", ".scala", ".hs", ".ml", ".lisp", ".scm", ".asm", ".s", ".vhd", ".vhdl",
    ".v", ".sv", ".sql", ".php", ".rb", ".pl", ".lua", ".dart", ".cs", ".fs", ".bat", ".ps1", ".mk",
    ".cmake", ".gradle", ".properties", ".log", ".srt", ".vtt", ".gp", ".plt", ".pro", ".css",
}
DOC_EXT = {".pdf", ".docx", ".pptx", ".ipynb", ".zip"}
SUPPORTED_EXT = TEXT_EXT | DOC_EXT
MAX_CHARS = 40_000
_MAX_TEXT_BYTES = 8 << 20      # read at most 8 MB of a text file
_MAX_XML_BYTES = 64 << 20      # and at most 64 MB of XML inside a docx/pptx


def can_extract(name: str, mimetype: str | None = None) -> bool:
    """Whether a file is worth downloading for extract_text (decided before the download)."""
    ext = Path(name.strip().lower()).suffix
    if ext in SUPPORTED_EXT:
        return True
    mt = (mimetype or "").lower()
    return mt.startswith("text/") or mt in ("application/json", "application/xml", "application/x-ipynb+json") \
        or (not ext and not mt)


def parse_pages(spec: str | None, total: int) -> list[int]:
    """'1-5', '3,7-9', '10-' -> 1-based page numbers within 1..total, in order, no repeats."""
    if not spec or not spec.strip():
        return list(range(1, total + 1))
    out: list[int] = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        if not re.fullmatch(r"\d*-?\d*", part) or part == "-":
            raise ValueError(f"pages must look like '1-5', '3,7-9' or '10-' (got {spec!r})")
        if "-" in part:
            a, _, b = part.partition("-")
            start, end = int(a or 1), int(b or total)
        else:
            start = end = int(part)
        out.extend(range(max(1, start), min(total, end) + 1))
    return list(dict.fromkeys(out))


def _span(nums: list[int]) -> str:
    """[1,2,3,7] -> '1-3,7'."""
    runs: list[str] = []
    for n in nums:
        if runs and int(runs[-1].split("-")[-1]) == n - 1:
            runs[-1] = f"{runs[-1].split('-')[0]}-{n}"
        else:
            runs.append(str(n))
    return ",".join(runs)


def extract_text(path: Path, max_chars: int = 12_000, name: str | None = None,
                 offset: int = 0, pages: str | None = None) -> dict:
    """Return {ok, kind, text, truncated, next_offset?, chars?, pages?...}. Never raises for a bad file.

    name: original file name, used for the type when path is a temp file."""
    limit = max(200, min(int(max_chars), MAX_CHARS))
    offset = max(0, int(offset or 0))
    if not path.is_file():
        return {"ok": False, "error": "not a file"}
    fname = (name or path.name).strip().lower()
    ext = Path(fname).suffix
    try:
        if ext == ".pdf":
            return _pdf(path, limit, offset, pages)
        if ext == ".pptx":
            return _pptx(path, limit, offset, pages)
        if ext == ".docx":
            return _pack(_docx(path), limit, offset, "docx")
        if ext == ".ipynb":
            return _pack(_ipynb(path), limit, offset, "notebook")
        if ext == ".zip":
            return _pack(_zip_listing(path), limit, offset, "zip-listing",
                         note="archive contents only; file_new_material with extract_zips=true unpacks new archives")
        if ext in {".html", ".htm"}:
            return _pack(html_to_text(_read_text(path)), limit, offset, "html")
        if ext in TEXT_EXT or _looks_text(path):
            return _pack(_read_text(path), limit, offset, "text")
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 - a broken file must not crash the tool
        return {"ok": False, "error": f"could not read this {ext or 'file'}: {type(e).__name__}: {e}"}
    return {"ok": False, "error": f"no text extractor for {ext or 'this file type'}"}


def _pack(text: str, limit: int, offset: int, kind: str, **extra) -> dict:
    text = text.replace("\x00", "").strip()
    part = text[offset: offset + limit]
    out = {"ok": True, "kind": kind, "chars": len(text), "offset": offset,
           "truncated": offset + len(part) < len(text), "text": part, **extra}
    if out["truncated"]:
        out["next_offset"] = offset + len(part)
    if not text:
        out["note"] = "no extractable text (a scan, an image or an empty file)"
    elif offset >= len(text):
        out["note"] = f"offset {offset} is past the end ({len(text)} characters)"
    return out


def _read_text(path: Path) -> str:
    with open(path, "rb") as fh:
        raw = fh.read(_MAX_TEXT_BYTES + 1)
    clipped = len(raw) > _MAX_TEXT_BYTES
    text = raw[:_MAX_TEXT_BYTES].decode("utf-8", errors="replace")
    if text.count("�") > max(8, len(text) // 200):  # not UTF-8: Windows/Latin-1 course files
        text = raw[:_MAX_TEXT_BYTES].decode("cp1252", errors="replace")
    return text + ("\n[… file cut at 8 MB]" if clipped else "")


def _looks_text(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            sample = fh.read(4096)
    except OSError:
        return False
    if not sample or b"\x00" in sample:
        return False
    return sum(b < 9 or 13 < b < 32 for b in sample) / len(sample) < 0.05


def _pdf(path: Path, limit: int, offset: int, pages: str | None) -> dict:
    try:
        from pypdf import PdfReader
    except ImportError:
        return {"ok": False, "error": "pypdf is missing: reinstall rwth-moodle-mcp (uv tool install --reinstall rwth-moodle-mcp)"}
    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": "the PDF is password-protected"}
    total = len(reader.pages)
    wanted = parse_pages(pages, total)
    return _paged_doc(lambda n: reader.pages[n - 1].extract_text() or "", wanted, total, limit, offset, "pdf", "page")


def _paged_doc(page_text, wanted: list[int], total: int, limit: int, offset: int, kind: str, unit: str) -> dict:
    """Extract only as many pages as the requested window needs."""
    parts: list[str] = []
    read: list[int] = []
    used = 0
    for n in wanted:
        chunk = f"--- {unit} {n} ---\n{(page_text(n) or '').strip()}\n"
        parts.append(chunk)
        read.append(n)
        used += len(chunk) + 1
        if used > offset + limit:
            break
    text = "\n".join(parts).replace("\x00", "")
    complete = len(read) == len(wanted)
    part = text[offset: offset + limit]
    more = offset + len(part) < len(text) or not complete
    out = {"ok": True, "kind": kind, f"{unit}s": total, f"{unit}s_read": _span(read), "offset": offset,
           "truncated": more, "text": part}
    if complete:
        out["chars"] = len(text)
    if more:
        out["next_offset"] = offset + len(part)
    if not any(p.split("\n", 1)[1].strip() for p in parts):
        out["note"] = "no extractable text on these pages (probably a scan)"
    return out


def _zip_xml(zf: zipfile.ZipFile, member: str) -> ElementTree.Element:
    info = zf.getinfo(member)
    if info.file_size > _MAX_XML_BYTES:
        raise ValueError(f"{member} is too large to read")
    with zf.open(info) as fh:
        data = fh.read(_MAX_XML_BYTES + 1)
    if len(data) > _MAX_XML_BYTES:
        raise ValueError(f"{member} is too large to read")
    return ElementTree.fromstring(data)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


_DOCX_RUN = {"tab": "\t", "br": "\n", "cr": "\n"}


def _docx(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        root = _zip_xml(zf, "word/document.xml")
    lines: list[str] = []
    for para in root.iter():
        if _local(para.tag) != "p":
            continue
        text = "".join(_DOCX_RUN.get(_local(el.tag), "") if _local(el.tag) != "t" else (el.text or "")
                       for el in para.iter())
        lines.append(text)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def _pptx(path: Path, limit: int, offset: int, pages: str | None) -> dict:
    zf = zipfile.ZipFile(path)
    try:
        slides = sorted(
            (n for n in zf.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
            key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)),
        )
        wanted = parse_pages(pages, len(slides))

        def slide_text(n: int) -> str:
            root = _zip_xml(zf, slides[n - 1])
            paras = []
            for p in root.iter():
                if _local(p.tag) == "p":
                    t = "".join(el.text or "" for el in p.iter() if _local(el.tag) == "t")
                    if t.strip():
                        paras.append(t)
            return "\n".join(paras)

        return _paged_doc(slide_text, wanted, len(slides), limit, offset, "pptx", "slide")
    finally:
        zf.close()


def _ipynb(path: Path) -> str:
    try:
        nb = json.loads(_read_text(path))
    except ValueError:
        raise ValueError("not a valid Jupyter notebook (broken JSON)") from None
    if not isinstance(nb, dict):
        raise ValueError("not a valid Jupyter notebook")
    out: list[str] = []
    for i, cell in enumerate(nb.get("cells") or [], 1):
        src = cell.get("source") or ""
        src = "".join(src) if isinstance(src, list) else str(src)
        kind = cell.get("cell_type") or "cell"
        out.append(f"--- cell {i} ({kind}) ---\n{src.strip()}")
        texts = []
        for o in cell.get("outputs") or []:
            t = o.get("text") or (o.get("data") or {}).get("text/plain") or ""
            t = "".join(t) if isinstance(t, list) else str(t)
            if t.strip():
                texts.append(t.strip()[:2000])
        if texts:
            out.append("[output]\n" + "\n".join(texts))
    return "\n\n".join(out)


def _zip_listing(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
    lines = [f"{len(infos)} entries"]
    for info in infos[:2000]:
        lines.append(f"{info.filename}\t{info.file_size} bytes" if not info.is_dir() else f"{info.filename}")
    if len(infos) > 2000:
        lines.append(f"… {len(infos) - 2000} more")
    return "\n".join(lines)
