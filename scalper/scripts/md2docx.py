"""Конвертер отчёта Markdown -> .docx (заголовки, абзацы, списки, таблицы, **жирный**, `код`).

  python -m scripts.md2docx docs/audit_2026-12-20.md
"""
import re
import sys
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

INLINE = re.compile(r"(\*\*.+?\*\*|`.+?`)")


def runs(par, text, size=None):
    for part in INLINE.split(text):
        if not part:
            continue
        if part.startswith("**"):
            r = par.add_run(part[2:-2]); r.bold = True
        elif part.startswith("`"):
            r = par.add_run(part[1:-1]); r.font.name = "Consolas"
            r._element.rPr.rFonts.set(qn("w:eastAsia"), "Consolas")
            r.font.size = Pt((size or 10.5) - 1)
            continue
        else:
            r = par.add_run(part)
        if size:
            r.font.size = Pt(size)


def shade(cell, color):
    tc = cell._element.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), color)
    tc.append(shd)


def convert(src: Path) -> Path:
    doc = Document()
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = Cm(2.0)
    sec.top_margin = sec.bottom_margin = Cm(2.0)
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(10.5)
    for name, size in (("Title", 20), ("Heading 1", 14)):
        s = doc.styles[name]
        s.font.name, s.font.size, s.font.color.rgb = "Calibri", Pt(size), RGBColor(0x1F, 0x2A, 0x44)
    lines = src.read_text().splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            i += 1
        elif ln.startswith("# "):
            doc.add_paragraph(ln[2:], style="Title"); i += 1
        elif ln.startswith("## "):
            doc.add_paragraph(ln[3:], style="Heading 1"); i += 1
        elif ln.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(set(c) <= set("-: ") for c in cells):
                    rows.append(cells)
                i += 1
            t = doc.add_table(rows=len(rows), cols=len(rows[0]))
            t.style, t.alignment = "Table Grid", WD_TABLE_ALIGNMENT.CENTER
            for r, cells in enumerate(rows):
                for c, text in enumerate(cells):
                    cell = t.cell(r, c)
                    p = cell.paragraphs[0]
                    runs(p, f"**{text}**" if r == 0 else text, 9.5)
                    if r == 0:
                        shade(cell, "E7ECF3")
            doc.add_paragraph()
        elif ln.startswith("- "):
            runs(doc.add_paragraph(style="List Bullet"), ln[2:]); i += 1
        elif re.match(r"\d+\. ", ln):
            runs(doc.add_paragraph(style="List Number"), ln.split(". ", 1)[1]); i += 1
        else:
            runs(doc.add_paragraph(), ln); i += 1
    out = src.with_suffix(".docx")
    doc.save(out)
    return out


if __name__ == "__main__":
    print(convert(Path(sys.argv[1])))
