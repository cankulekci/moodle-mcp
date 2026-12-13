"""Text helpers and file reading."""

import json
import zipfile

import pytest

from moodle_mcp.extract import can_extract, extract_text, parse_pages
from moodle_mcp.util import fmt_ts, html_to_text, loose, redact, safe_name


def test_html_to_text_tables_links_and_hidden_parts():
    html = (
        '<p>Hi <a href="https://x.org/a">link</a> <img alt="Plot"> '
        '<span style="display:none">H1</span><span class="sr-only">H2</span><div hidden>H3</div>'
        '<span aria-hidden="true">H4</span><input type="hidden" value="H6"></p>'
        '<style>.secret{display:none}</style><p class="secret">H5</p>'
        '<script>alert("H7")</script>'
        '<table><tr><td>A</td><td>B</td></tr><tr><td>1</td><td>2</td></tr></table>after'
    )
    text = html_to_text(html)
    assert text == "Hi link <https://x.org/a> [image: Plot]\n\nA | B\n1 | 2\nafter"
    for hidden in ("H1", "H2", "H3", "H4", "H5", "H6", "H7"):
        assert hidden not in text
    assert "javascript" not in html_to_text('<a href="javascript:alert(1)">x</a>')
    assert len(html_to_text("<p>" + "word " * 1000 + "</p>", 50)) <= 51


def test_redact_hides_tokens_in_urls():
    text = ("a https://m.org/webservice/pluginfile.php/1/a.pdf?token=abcdef123&x=1 "
            "b https://m.org/tokenpluginfile.php/abc123/1/f.pdf sesskey=zzz wstoken=qqq")
    out = redact(text)
    for secret in ("abcdef123", "abc123", "zzz", "qqq"):
        assert secret not in out
    assert "x=1" in out and "/1/f.pdf" in out
    assert "secret" not in html_to_text('<a href="https://m.org/x?token=secret">x</a>')


def test_safe_name():
    assert safe_name("CON.txt") == "_CON.txt"
    assert safe_name("") == "unbenannt" and safe_name("..", "file") == "file"
    assert "/" not in safe_name("a/b\\c:d") and ":" not in safe_name("a:b")
    long = safe_name("x" * 300 + ".pdf")
    assert long.endswith(".pdf") and len(long) <= 150
    umlauts = safe_name("ü" * 300 + ".pdf")
    assert umlauts.endswith(".pdf") and len(umlauts.encode()) <= 240


def test_fmt_ts_uses_the_configured_zone(monkeypatch):
    ts = 1797375540  # 2026-12-15 22:59 UTC
    assert fmt_ts(ts) == "2026-12-15 23:59 Tue +01:00"
    monkeypatch.setenv("MOODLE_TIMEZONE", "UTC")
    assert fmt_ts(ts) == "2026-12-15 22:59 Tue +00:00"
    assert fmt_ts(None) is None and fmt_ts(0) is None


def test_loose_ignores_layout():
    assert loose("Blatt 2:\n\n  Aufgabe [image: x] 1") == loose("blatt 2 aufgabe 1")


def test_parse_pages():
    assert parse_pages("1-3,7,2", 10) == [1, 2, 3, 7]
    assert parse_pages("8-", 10) == [8, 9, 10]
    assert parse_pages(None, 3) == [1, 2, 3]
    assert parse_pages("50-60", 10) == []
    with pytest.raises(ValueError):
        parse_pages("a-b", 10)


def test_can_extract_decides_before_download():
    assert can_extract("Blatt.PDF") and can_extract("main.rs") and can_extract("nb.ipynb")
    assert not can_extract("lecture.mp4", "video/mp4") and not can_extract("img.png", "image/png")
    assert can_extract("README", "text/plain")


def _zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'


def test_docx(tmp_path):
    doc = f'<w:document {W}><w:body><w:p><w:r><w:t>Aufgabe 1</w:t></w:r></w:p>' \
          f'<w:p><w:r><w:t>Teil</w:t><w:tab/><w:t>b</w:t></w:r></w:p></w:body></w:document>'
    got = extract_text(_zip(tmp_path / "a.docx", {"word/document.xml": doc}), 1000)
    assert got["ok"] and got["kind"] == "docx" and got["text"] == "Aufgabe 1\nTeil\tb"


def test_pptx_slides_and_pages(tmp_path):
    slides = {f"ppt/slides/slide{i}.xml": f'<p:sld xmlns:p="p" {A}><a:p><a:r><a:t>Folie {i}</a:t></a:r></a:p></p:sld>'
              for i in (1, 2, 10)}
    path = _zip(tmp_path / "s.pptx", slides)
    got = extract_text(path, 1000, pages="2-3")
    assert got["slides"] == 3 and got["slides_read"] == "2-3"
    assert "Folie 2" in got["text"] and "Folie 10" in got["text"] and "Folie 1\n" not in got["text"]
    assert extract_text(path, 1000, pages="x")["ok"] is False


def test_notebook_and_broken_notebook(tmp_path):
    nb = {"cells": [{"cell_type": "markdown", "source": ["# Blatt 4"]},
                    {"cell_type": "code", "source": "print(1)", "outputs": [{"text": ["1\n"]}]}]}
    p = tmp_path / "b.ipynb"
    p.write_text(json.dumps(nb))
    got = extract_text(p, 1000)
    assert "--- cell 1 (markdown) ---" in got["text"] and "[output]\n1" in got["text"]
    p.write_text("{broken")
    bad = extract_text(p, 1000)
    assert bad["ok"] is False and "notebook" in bad["error"]


def _pdf(path, texts):
    """A small real PDF with one line of text per page."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(texts)))
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Count {len(texts)} /Kids [{kids}] >>",
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(texts):
        stream = f"BT /F1 12 Tf 30 200 Td ({text}) Tj ET"
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents {5 + 2 * i} 0 R "
                       "/Resources << /Font << /F1 3 0 R >> >> >>")
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    body, offsets = "%PDF-1.4\n", []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body += f"{number} 0 obj\n{obj}\nendobj\n"
    table = "".join(f"{o:010d} 00000 n \n" for o in offsets)
    body += (f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table}"
             f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{len(body)}\n%%EOF\n")
    path.write_bytes(body.encode("ascii"))
    return path


def test_pdf_pages_and_a_moodle_name_with_a_space(tmp_path):
    pdf = _pdf(tmp_path / "skript.pdf", ["Kapitel eins", "Kapitel zwei", "Kapitel drei"])
    whole = extract_text(pdf, 1000)
    assert whole["kind"] == "pdf" and whole["pages"] == 3 and whole["pages_read"] == "1-3" and not whole["truncated"]
    assert "--- page 2 ---\nKapitel zwei" in whole["text"]
    part = extract_text(pdf, 1000, pages="2-")
    assert part["pages_read"] == "2-3" and "eins" not in part["text"] and "Kapitel drei" in part["text"]
    first = extract_text(pdf, 200, pages="1-2")  # 200 characters is the smallest window
    assert first["chars"] < 200 and "next_offset" not in first
    # a temporary copy is read by its Moodle name, also when that name ends with a space
    copy = pdf.rename(tmp_path / "download.part")
    assert can_extract("Skript.PDF ") and extract_text(copy, 1000, name="Skript.PDF ")["pages"] == 3


def test_zip_is_listed_not_unpacked(tmp_path):
    got = extract_text(_zip(tmp_path / "code.zip", {"src/main.c": "int main(){}"}), 1000)
    assert got["kind"] == "zip-listing" and "src/main.c" in got["text"]
    assert not (tmp_path / "code").exists()


def test_long_text_pages_by_offset(tmp_path):
    p = tmp_path / "long.txt"
    p.write_text("".join(f"line {i:04d}\n" for i in range(200)))
    first = extract_text(p, 200)
    assert first["truncated"] and first["next_offset"] == 200
    second = extract_text(p, 200, offset=first["next_offset"])
    assert second["offset"] == 200 and second["text"] != first["text"]
    assert (first["text"] + second["text"]).startswith("line 0000\nline 0001")


def test_latin1_text_file(tmp_path):
    p = tmp_path / "alt.txt"
    p.write_bytes("Übung für Prüfung\n".encode("cp1252") * 50)
    assert "Übung für Prüfung" in extract_text(p, 1000)["text"]
