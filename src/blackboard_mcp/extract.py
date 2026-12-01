"""Turn Blackboard HTML and course files into plain text an agent can read."""

from __future__ import annotations

import io
import re
import zipfile
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit

from markdownify import markdownify

_PLACEHOLDER_RE = re.compile(r"@X@EmbeddedFile\.(?:requestUrlStub|location)@X@")
_DROP_BLOCKS_RE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.I | re.S)
_DATA_IMG_RE = re.compile(r"!\[([^\]]*)\]\(data:[^)]*\)")
_REL_ATTR_RE = re.compile(r"""\b(href|src)\s*=\s*(["'])/(?!/)""", re.I)

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".tex", ".bib", ".rtf",
    ".py", ".ipynb", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".js", ".ts", ".go", ".rs", ".rb", ".php",
    ".sql", ".r", ".m", ".sh", ".hs", ".scala", ".kt", ".swift", ".ini", ".cfg", ".log",
}
TEXT_TYPES = {"application/json", "application/xml", "application/x-tex", "application/javascript"}


class UnsupportedFile(Exception):
    pass


def fix_blackboard_html(html: str, base_url: str) -> str:
    html = _PLACEHOLDER_RE.sub(base_url + "/", html)
    return _REL_ATTR_RE.sub(lambda m: f"{m.group(1)}={m.group(2)}{base_url}/", html)


def html_to_markdown(html: str | None, base_url: str) -> str:
    if not html:
        return ""
    html = _DROP_BLOCKS_RE.sub("", fix_blackboard_html(html, base_url))
    text = markdownify(html, heading_style="ATX", bullets="-")
    text = _DATA_IMG_RE.sub(lambda m: f"[image{': ' + m.group(1) if m.group(1) else ''}]", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class _LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v for k, v in attrs if v}
        if tag == "a" and a.get("href"):
            self._href, self._text = a["href"], []
        elif tag in ("img", "iframe", "embed", "source", "video", "audio") and a.get("src"):
            label = a.get("alt") or a.get("title") or tag
            self.links.append((label, a["src"]))

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((" ".join("".join(self._text).split()), self._href))
            self._href = None


def extract_links(html: str | None, base_url: str) -> list[tuple[str, str]]:
    """(text, absolute url) for every link, image and embed in a body. data: URIs are skipped."""
    if not html:
        return []
    parser = _LinkCollector()
    parser.feed(fix_blackboard_html(html, base_url))
    seen, out = set(), []
    for text, url in parser.links:
        url = urljoin(base_url + "/", url.strip())
        if url.startswith(("data:", "javascript:", "mailto:", "#")) or url in seen:
            continue
        seen.add(url)
        out.append((text or url.rsplit("/", 1)[-1], url))
    return out


def is_blackboard_file_url(url: str, hostname: str) -> bool:
    parts = urlsplit(url)
    path = parts.path
    is_file = "/bbcswebdav/" in path or ("/attachments/" in path and path.endswith("/download"))
    return (parts.hostname or "").lower() == hostname and is_file


# ----- files ---------------------------------------------------------------


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:  # noqa: BLE001
            raise UnsupportedFile("The PDF is password protected.") from exc
    parts = []
    chars = 0
    for number, page in enumerate(reader.pages, 1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:  # noqa: BLE001 - one broken page shouldn't sink the file
            text = "[text of this page couldn't be extracted]"
        chars += len(text)
        parts.append(f"--- page {number} ---\n{text}")
    out = "\n\n".join(parts)
    if reader.pages and chars < 15 * len(reader.pages):
        out = "[This PDF has little or no text layer. It is probably scanned images.]\n\n" + out
    return out


def _docx(data: bytes) -> str:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(io.BytesIO(data))
    lines: list[str] = []
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = Paragraph(child, document)
            text = para.text.strip()
            if not text:
                continue
            style = (para.style.name or "") if para.style is not None else ""
            if style.startswith("Heading"):
                level = "".join(ch for ch in style if ch.isdigit()) or "1"
                text = "#" * min(int(level), 6) + " " + text
            elif style.startswith("List"):
                text = "- " + text
            lines.append(text)
        elif tag == "tbl":
            for row in Table(child, document).rows:
                cells = [" ".join(cell.text.split()) for cell in row.cells]
                lines.append("| " + " | ".join(cells) + " |")
    return "\n\n".join(lines)


def _pptx(data: bytes) -> str:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    def shape_text(shape) -> list[str]:  # noqa: ANN001
        out = []
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            for inner in shape.shapes:
                out.extend(shape_text(inner))
        elif getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
            out.append(shape.text_frame.text.strip())
        elif getattr(shape, "has_table", False):
            for row in shape.table.rows:
                out.append("| " + " | ".join(" ".join(c.text.split()) for c in row.cells) + " |")
        return out

    prs = Presentation(io.BytesIO(data))
    parts = []
    for number, slide in enumerate(prs.slides, 1):
        texts = []
        for shape in slide.shapes:
            texts.extend(shape_text(shape))
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip() if slide.notes_slide.notes_text_frame else ""
            if notes:
                texts.append(f"Speaker notes: {notes}")
        parts.append(f"--- slide {number} ---\n" + "\n".join(texts))
    return "\n\n".join(parts)


def _xlsx(data: bytes) -> str:
    """Minimal reader: shared strings and inline values, one block per sheet."""
    import xml.etree.ElementTree as ET

    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{ns['m']}}}t")))
        sheets = sorted(n for n in zf.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n))
        parts = []
        for name in sheets:
            root = ET.fromstring(zf.read(name))
            rows = []
            for row in root.iter(f"{{{ns['m']}}}row"):
                cells = []
                for c in row.findall("m:c", ns):
                    v = c.find("m:v", ns)
                    if c.get("t") == "s" and v is not None and v.text and v.text.isdigit():
                        cells.append(shared[int(v.text)] if int(v.text) < len(shared) else "")
                    elif c.get("t") == "inlineStr":
                        cells.append("".join(t.text or "" for t in c.iter(f"{{{ns['m']}}}t")))
                    else:
                        cells.append(v.text if v is not None and v.text else "")
                if any(cells):
                    rows.append(" | ".join(cells))
            parts.append(f"--- {PurePosixPath(name).stem} ---\n" + "\n".join(rows))
    return "\n\n".join(parts)


def _zip_kind(data: bytes) -> str | None:
    if not data.startswith(b"PK"):
        return None
    try:
        names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    except zipfile.BadZipFile:
        return None
    if "word/document.xml" in names:
        return "docx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    return None


def extract_text(data: bytes, filename: str, content_type: str, base_url: str) -> str:
    ext = PurePosixPath(filename.lower()).suffix
    ctype = content_type.split(";")[0].strip().lower()
    if data[:5] == b"%PDF-" or ext == ".pdf" or ctype == "application/pdf":
        return _pdf(data)
    kind = _zip_kind(data)
    if kind == "docx":
        return _docx(data)
    if kind == "pptx":
        return _pptx(data)
    if kind == "xlsx":
        return _xlsx(data)
    if ext in (".html", ".htm") or ctype in ("text/html", "application/xhtml+xml"):
        return html_to_markdown(_decode(data), base_url)
    if ext == ".ipynb":
        import json

        try:
            nb = json.loads(_decode(data))
            cells = [
                f"--- {c.get('cell_type', 'cell')} cell ---\n" + "".join(c.get("source", []))
                for c in nb.get("cells", [])
            ]
            return "\n\n".join(cells)
        except ValueError:
            return _decode(data)
    if ext in TEXT_EXTENSIONS or ctype.startswith("text/") or ctype in TEXT_TYPES:
        return _decode(data)
    if ext in (".doc", ".ppt", ".xls"):
        raise UnsupportedFile(f"{filename} is an old Office format (pre-2007) that can't be read as text.")
    raise UnsupportedFile(f"Can't extract text from {filename} ({ctype or 'unknown type'}).")
