"""
Browser-free PDF renderer: the last resort when headless Chromium is missing, hangs or crashes
(Render's free tier often can't keep it alive). Writes a plain, single-column, text-based PDF with
the standard Helvetica fonts, so nothing is embedded and nothing has to be installed. Text stays
selectable and in reading order, which is what an ATS parser needs.

Font widths come from pdfminer (installed with pdfplumber), so lines wrap correctly.
"""

from __future__ import annotations

import re
import unicodedata
import zlib
from pathlib import Path

from pdfminer.fontmetrics import FONT_METRICS

PAGE_W, PAGE_H = 612.0, 792.0          # US Letter, points
MARGIN_X, MARGIN_Y = 46.0, 42.0
TEXT_W = PAGE_W - 2 * MARGIN_X

_FONTS = {"R": "Helvetica", "B": "Helvetica-Bold", "I": "Helvetica-Oblique"}
_WIDTHS = {k: FONT_METRICS[v][1] for k, v in _FONTS.items()}

_ASCII_SUBS = {
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
    "•": "•", " ": " ", "→": "->", "≤": "<=", "≥": ">=", "…": "...",
}


def _clean(text) -> str:
    """Keep only what Helvetica (WinAnsi) can show; never leave a blank box."""
    if text is None:
        return ""
    out = []
    for ch in str(text):
        ch = _ASCII_SUBS.get(ch, ch)
        try:
            ch.encode("cp1252")
            out.append(ch)
        except UnicodeEncodeError:
            folded = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode()
            out.append(folded)
    return re.sub(r"[ \t]+", " ", "".join(out).replace("\r", " ").replace("\n", " ")).strip()


def _width(text: str, font: str, size: float) -> float:
    w = _WIDTHS[font]
    return sum(w.get(ch, 556) for ch in text) * size / 1000.0


def _escape(text: str) -> str:
    raw = text.encode("cp1252", "replace").decode("latin-1")
    return raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _wrap(text: str, font: str, size: float, max_w: float) -> list[str]:
    words = text.split(" ")
    lines, cur = [], ""
    for word in words:
        trial = f"{cur} {word}" if cur else word
        if _width(trial, font, size) <= max_w:
            cur = trial
            continue
        if cur:
            lines.append(cur)
        # A single word wider than the line (a long URL): break it by characters.
        while _width(word, font, size) > max_w:
            cut = len(word)
            while cut > 1 and _width(word[:cut], font, size) > max_w:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]
        cur = word
    if cur:
        lines.append(cur)
    return lines or [""]


class _Layout:
    def __init__(self):
        self.pages: list[list[str]] = []
        self._new_page()

    def _new_page(self):
        self.ops: list[str] = []
        self.pages.append(self.ops)
        self.y = PAGE_H - MARGIN_Y

    def _need(self, h: float):
        if self.y - h < MARGIN_Y:
            self._new_page()

    def _text(self, x: float, y: float, text: str, font: str, size: float):
        if text:
            self.ops.append(f"BT /F{font} {size:.2f} Tf {x:.2f} {y:.2f} Td ({_escape(text)}) Tj ET")

    def gap(self, h: float):
        self.y -= h

    def centered(self, text: str, font: str, size: float, lead: float = 1.25):
        for line in _wrap(_clean(text), font, size, TEXT_W):
            self._need(size * lead)
            self.y -= size * lead
            self._text(MARGIN_X + (TEXT_W - _width(line, font, size)) / 2, self.y, line, font, size)

    def para(self, text: str, font: str = "R", size: float = 10, indent: float = 0,
             first_prefix: str = "", lead: float = 1.3):
        text = _clean(text)
        if not text:
            return
        hang = _width(first_prefix, font, size) if first_prefix else 0
        lines = _wrap(text, font, size, TEXT_W - indent - hang)
        for i, line in enumerate(lines):
            self._need(size * lead)
            self.y -= size * lead
            if i == 0 and first_prefix:
                self._text(MARGIN_X + indent, self.y, first_prefix, font, size)
            self._text(MARGIN_X + indent + hang, self.y, line, font, size)

    def labeled(self, label: str, text: str, size: float = 10, lead: float = 1.3):
        """'Label: values' with a bold label, wrapping the values under the line start."""
        label, text = _clean(label), _clean(text)
        full = f"{label} {text}".strip()
        lines = _wrap(full, "R", size, TEXT_W)
        for i, line in enumerate(lines):
            self._need(size * lead)
            self.y -= size * lead
            if i == 0 and label and line.startswith(label):
                self._text(MARGIN_X, self.y, label, "B", size)
                rest = line[len(label):]
                self._text(MARGIN_X + _width(label, "B", size), self.y, rest, "R", size)
            else:
                self._text(MARGIN_X, self.y, line, "R", size)

    def bullet(self, text: str, size: float = 10):
        self.para(text, "R", size, indent=8, first_prefix="•  ")

    def two_col(self, left: str, right: str, lfont: str = "B", rfont: str = "R", size: float = 10.5):
        left, right = _clean(left), _clean(right)
        rw = _width(right, rfont, size) if right else 0
        lines = _wrap(left, lfont, size, TEXT_W - rw - 12 if right else TEXT_W)
        for i, line in enumerate(lines):
            self._need(size * 1.3)
            self.y -= size * 1.3
            self._text(MARGIN_X, self.y, line, lfont, size)
            if i == 0 and right:
                self._text(MARGIN_X + TEXT_W - rw, self.y, right, rfont, size)

    def section(self, title: str, size: float = 11):
        self._need(size * 1.6 + 30)  # keep a heading with its first lines
        self.y -= 8 + size * 1.2
        self._text(MARGIN_X, self.y, _clean(title).upper(), "B", size)
        self.y -= 3.5
        self.ops.append(f"0.6 w {MARGIN_X:.2f} {self.y:.2f} m {MARGIN_X + TEXT_W:.2f} {self.y:.2f} l S")
        self.y -= 2


def _write_pdf(pages: list[list[str]], out_path: str, title: str = "", author: str = "") -> None:
    objs: list[bytes] = []

    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)

    catalog = add(b"")  # filled in below
    pages_id = add(b"")
    font_ids = {}
    for key, name in _FONTS.items():
        font_ids[key] = add(
            f"<< /Type /Font /Subtype /Type1 /BaseFont /{name} /Encoding /WinAnsiEncoding >>".encode()
        )
    fonts = " ".join(f"/F{k} {i} 0 R" for k, i in font_ids.items())
    kids = []
    for ops in pages:
        stream = zlib.compress("\n".join(ops).encode("latin-1"))
        cid = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(stream) + stream + b"\nendstream")
        kids.append(add(
            f"<< /Type /Page /Parent {pages_id} 0 R /MediaBox [0 0 {PAGE_W:.0f} {PAGE_H:.0f}] "
            f"/Resources << /Font << {fonts} >> >> /Contents {cid} 0 R >>".encode()
        ))
    objs[catalog - 1] = f"<< /Type /Catalog /Pages {pages_id} 0 R >>".encode()
    objs[pages_id - 1] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{k} 0 R' for k in kids)}] /Count {len(kids)} >>".encode()
    )
    info = add(
        f"<< /Title ({_escape(_clean(title))}) /Author ({_escape(_clean(author))}) "
        f"/Creator ({_escape(_clean(author))}) /Producer ({_escape(_clean(author))}) >>".encode()
    )

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root {catalog} 0 R /Info {info} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(out_path) + ".tmp")
    tmp.write_bytes(bytes(out))
    tmp.replace(out_path)


def render_resume_pdf(resume: dict, out_path: str, role: str = "") -> bool:
    """Lay the structured resume out the same way, in the same order, as the HTML template."""
    if not isinstance(resume, dict) or not (resume.get("name") or resume.get("experience")):
        return False
    lay = _Layout()
    name = resume.get("name") or "Candidate"
    lay.centered(str(name).upper(), "B", 17, lead=1.15)

    target = (resume.get("target_role") or resume.get("target_title") or role or "").strip()
    try:
        from scraper import clean_role_title
        target = clean_role_title(target) if target else ""
    except Exception:
        pass
    if target and target.upper() not in ("UNKNOWN", "NONE", "TARGET ROLE", "PROFESSIONAL TITLE",
                                         "TARGET ROLE / PROFESSIONAL TITLE"):
        lay.centered(target, "R", 11)

    contact = resume.get("contact") or {}
    parts, seen = [], set()
    for key in ("email", "phone", "location", "linkedin", "github", "portfolio"):
        val = _clean(contact.get(key))
        if key == "phone" and re.search(r"[a-zA-Z]", val):
            continue
        if val and val.lower().rstrip("/") not in seen:
            seen.add(val.lower().rstrip("/"))
            parts.append(val)
    if parts:
        lay.centered("  |  ".join(parts), "R", 9.5)

    headings = resume.get("section_headings") or {}

    def heading(key, default):
        return headings.get(key) or default

    def summary():
        if resume.get("summary"):
            lay.section(heading("summary", "Professional Summary"))
            lay.para(resume["summary"])

    def skills():
        sk = resume.get("skills")
        if not sk:
            return
        lay.section(heading("skills", "Technical Skills"))
        if isinstance(sk, dict):
            groups = sk
        else:
            try:
                from resume_builder import _categorize_skills
                groups = _categorize_skills(sk)
            except Exception:
                groups = {"Skills": sk}
        for cat, items in groups.items():
            items = [items] if isinstance(items, str) else list(items or [])
            if items:
                lay.labeled(f"{cat}:", ", ".join(str(i) for i in items))

    def experience():
        exps = [e for e in (resume.get("experience") or []) if isinstance(e, dict)]
        if not exps:
            return
        lay.section(heading("experience", "Professional Experience"))
        for i, exp in enumerate(exps):
            if i:
                lay.gap(4)
            dates = exp.get("dates") or exp.get("date") or exp.get("period") or exp.get("duration") or ""
            if not dates and exp.get("start_date"):
                dates = f"{exp.get('start_date')} - {exp.get('end_date') or 'Present'}"
            lay.two_col(exp.get("title") or exp.get("role") or "", dates)
            if exp.get("company") or exp.get("location"):
                lay.two_col(exp.get("company") or "", exp.get("location") or "", "I", "I", 10)
            for b in exp.get("bullets") or []:
                if _clean(b) and len(_clean(b)) > 5:
                    lay.bullet(b)

    def education():
        edus = [e for e in (resume.get("education") or []) if isinstance(e, dict)]
        if not edus:
            return
        lay.section(heading("education", "Education"))
        for edu in edus:
            deg, fld, inst = edu.get("degree") or "", edu.get("field") or "", edu.get("institution") or ""
            title = f"{deg} in {fld}" if deg and fld and not deg.lower().endswith("in") else (deg or fld or inst)
            date = edu.get("graduation_date") or edu.get("grad_date") or edu.get("date") or edu.get("year") or ""
            lay.two_col(title, str(date))
            if inst and inst != title:
                lay.para(inst, "I")
            if edu.get("gpa"):
                lay.para(f"GPA: {edu['gpa']}", size=9.5)

    def certifications():
        certs = resume.get("certifications") or []
        if certs:
            lay.section(heading("certifications", "Certifications"))
            for c in certs:
                lay.bullet(c.get("name", "") if isinstance(c, dict) else c)

    def projects():
        projs = [p for p in (resume.get("projects") or []) if isinstance(p, dict)]
        if not projs:
            return
        lay.section(heading("projects", "Key Projects"))
        for p in projs:
            lay.para(p.get("name") or "", "B", 10.5)
            if p.get("description"):
                lay.para(p["description"])
            for b in p.get("bullets") or []:
                lay.bullet(b)

    renderers = {"summary": summary, "skills": skills, "experience": experience,
                 "education": education, "certifications": certifications, "projects": projects}
    order = ((resume.get("editor_styles") or {}).get("sectionOrder")
             or ["summary", "skills", "experience", "education", "certifications", "projects"])
    for sec in order:
        if sec in renderers:
            renderers[sec]()

    _write_pdf(lay.pages, out_path, title=f"{name} - Resume", author=str(name))
    return Path(out_path).exists() and Path(out_path).stat().st_size > 500


def render_docx_pdf(docx_path: str, out_path: str) -> bool:
    """No structured resume at hand: print the Word file's paragraphs in order."""
    try:
        from docx import Document
        from resume_html import _get_all_paragraphs_from_doc
        doc = Document(docx_path)
    except Exception:
        return False
    lay = _Layout()
    author = doc.core_properties.author or ""
    first = True
    for p in _get_all_paragraphs_from_doc(doc):
        text = _clean(p.text)
        if not text:
            continue
        style = (p.style.name if p.style is not None else "").lower()
        bold = bool(p.runs) and all(r.bold for r in p.runs if r.text.strip())
        if first:
            lay.centered(text.upper(), "B", 17, lead=1.15)
            first = False
        elif style.startswith("heading") or (bold and text.isupper() and len(text) < 50):
            lay.section(text)
        elif "list" in style or text[:1] in ("•", "-", "*"):
            lay.bullet(text.lstrip("•-* ").strip())
        else:
            lay.para(text, "B" if bold else "R")
    if first:
        return False
    _write_pdf(lay.pages, out_path, title=f"{author} - Resume".strip(" -"), author=author)
    return Path(out_path).exists() and Path(out_path).stat().st_size > 500
