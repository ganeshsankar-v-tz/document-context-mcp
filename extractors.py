"""File -> {blocks, pages, notes, metadata}. Blocks are ordered heading/text/table pieces."""
import contextlib
import csv
import io
import json
import os
import re
import shutil
import sys
from collections import Counter
from pathlib import Path

MAX_SHEET_ROWS = 1000


def _preimport_parsers():
    """Eagerly load heavy parser C extensions before FastMCP starts stdio threads."""
    with contextlib.redirect_stdout(sys.stderr):
        for mod in ("pymupdf", "docx", "openpyxl", "pptx", "PIL.Image"):
            try:
                __import__(mod)
            except ImportError:
                pass


_preimport_parsers()


def _md_table(rows):
    rows = [
        [("" if c is None else str(c)).replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("|", "\\|").strip() for c in r]
        for r in rows
        if r
    ]
    if not rows:
        return ""
    w = max(len(r) for r in rows)
    rows = [r + [""] * (w - len(r)) for r in rows]
    keep = [c for c in range(w) if any(r[c] for r in rows)]
    if not keep:
        return ""
    rows = [[r[c] for c in keep] for r in rows]
    w = len(keep)
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * w]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _clean_text(text):
    """Ensure extracted text contains only valid UTF-8 characters (strip lone surrogates)."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _ocr(img):
    try:
        import pytesseract
        cmd = os.environ.get("TESSERACT_CMD")
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
        elif shutil.which(pytesseract.pytesseract.tesseract_cmd) is None:
            for candidate in (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            ):
                if os.path.isfile(candidate):
                    pytesseract.pytesseract.tesseract_cmd = candidate
                    break
        return _clean_text(pytesseract.image_to_string(img).strip())
    except Exception:
        return None


def _b(kind, text, page=None, level=1):
    return {"kind": kind, "text": _clean_text(text), "page": page, "level": level}


def _norm_heading(text):
    return re.sub(r"\s+", " ", text).strip().lower()


def _in_any_bbox(line_bbox, bboxes):
    x0, y0, x1, y1 = line_bbox
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return any(bx0 <= cx <= bx1 and by0 <= cy <= by1 for bx0, by0, bx1, by1 in bboxes)


def _pdf(path):
    import pymupdf
    from PIL import Image

    with pymupdf.open(path) as doc:
        if doc.needs_pass:
            raise ValueError(f"PDF is password-protected/encrypted and cannot be extracted without a password: {Path(path).name}")
        toc_by_page = {}
        for lvl, title, pg in doc.get_toc():
            clean = title.strip()
            if pg >= 1 and clean:
                toc_by_page.setdefault(pg, []).append((lvl, clean))
        lines, sizes, tables, notes = {}, Counter(), {}, []
        for pno, page in enumerate(doc, 1):
            page_tables = []
            try:
                for t in page.find_tables().tables:
                    raw = t.extract()
                    md = _md_table(raw)
                    if md:
                        page_tables.append((t.bbox, md))
            except Exception:
                pass
            if page_tables:
                tables[pno] = page_tables
            table_bboxes = [bbox for bbox, _ in page_tables]

            got = []
            for blk in page.get_text("dict")["blocks"]:
                for ln in blk.get("lines", []):
                    t = "".join(s["text"] for s in ln["spans"]).strip()
                    if not t or _in_any_bbox(ln["bbox"], table_bboxes):
                        continue
                    size = round(max(s["size"] for s in ln["spans"]))
                    sizes[size] += len(t)
                    got.append((ln["bbox"][1], t, size))

            # Fallback to OCR when no digital text/tables exist, or when a page is mostly a full-page image
            page_area = abs(page.rect.width * page.rect.height) or 1.0
            char_count = sum(len(t) for _, t, _ in got)
            large_image = any(
                abs((info["bbox"][2] - info["bbox"][0]) * (info["bbox"][3] - info["bbox"][1])) >= 0.5 * page_area
                for info in page.get_image_info()
            )
            if not got and not page_tables:
                pix = page.get_pixmap(dpi=200)
                with Image.open(io.BytesIO(pix.tobytes("png"))) as ocr_img:
                    txt = _ocr(ocr_img)
                if txt:
                    got = [(float(idx), t.strip(), -1) for idx, t in enumerate(txt.splitlines()) if t.strip()]
                    notes.append(f"page {pno} read with OCR")
                else:
                    notes.append(f"page {pno} has no text layer and OCR is unavailable; use the page image")
            elif char_count < 30 and not page_tables and large_image:
                pix = page.get_pixmap(dpi=200)
                with Image.open(io.BytesIO(pix.tobytes("png"))) as ocr_img:
                    txt = _ocr(ocr_img)
                if txt and len(txt) > char_count * 2:
                    got = [(float(idx), t.strip(), -1) for idx, t in enumerate(txt.splitlines()) if t.strip()]
                    notes.append(f"page {pno} read with OCR")

            lines[pno] = got

        body = sizes.most_common(1)[0][0] if sizes else 0
        blocks, pages = [], {}
        for pno in range(1, len(doc) + 1):
            toc_entries = list(toc_by_page.get(pno, []))
            matched_toc = set()
            line_toc_lvl = {}
            for idx, (_, t, _) in enumerate(lines[pno]):
                nt = _norm_heading(t)
                for ti, (lvl, title) in enumerate(toc_entries):
                    if ti not in matched_toc and nt == _norm_heading(title):
                        matched_toc.add(ti)
                        line_toc_lvl[idx] = (lvl, title)
                        break

            # Emit TOC headings that had no matching line on the page before page content
            for ti, (lvl, title) in enumerate(toc_entries):
                if ti not in matched_toc:
                    blocks.append(_b("heading", title, pno, lvl))

            items = []
            for idx, (y0, t, size) in enumerate(lines[pno]):
                if idx in line_toc_lvl:
                    lvl, title = line_toc_lvl[idx]
                    items.append((y0, _b("heading", title, pno, lvl), title))
                else:
                    is_head = (not toc_by_page) and len(t) <= 90 and not t.endswith(".") and (
                        size >= body + 2 or (re.match(r"^\d+(\.\d+)*[.)]?\s+[A-Z]", t) and size >= body and len(t) <= 70)
                    )
                    items.append((y0, _b("heading" if is_head else "text", t, pno), t))

            for bbox, md in tables.get(pno, []):
                items.append((bbox[1], _b("table", md, pno), md))

            items.sort(key=lambda item: item[0])
            for _, blk, _ in items:
                blocks.append(blk)
            pages[pno] = "\n".join(text for _, _, text in items)

        return {"blocks": blocks, "pages": pages, "notes": notes,
                "metadata": {"title": doc.metadata.get("title") or "", "page_count": len(doc)}}


def _docx(path):
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    d = docx.Document(path)
    blocks = []
    for el in d.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, d)
            t = p.text.strip()
            if not t:
                continue
            sn = p.style.name if p.style is not None else ""
            m = re.match(r"Heading\s+(\d+)", sn or "", re.I)
            if m:
                blocks.append(_b("heading", t, None, int(m.group(1))))
            elif sn.lower() == "title":
                blocks.append(_b("heading", t, None, 1))
            else:
                blocks.append(_b("text", t))
        elif tag == "tbl":
            seen_tc = set()
            rows = []
            for r in Table(el, d).rows:
                row_cells = []
                for c in r.cells:
                    if c._tc in seen_tc:
                        row_cells.append("")
                    else:
                        seen_tc.add(c._tc)
                        row_cells.append(c.text)
                rows.append(row_cells)
            md = _md_table(rows)
            if md:
                blocks.append(_b("table", md))
    return {"blocks": blocks, "pages": {}, "notes": ["DOCX has no fixed pages; use sections."],
            "metadata": {"title": d.core_properties.title or ""}}


def _xlsx(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    blocks, pages, notes = [], {}, []
    try:
        for i, ws in enumerate(wb.worksheets, 1):
            rows = []
            for r in ws.iter_rows(values_only=True):
                if any(c is not None for c in r):
                    if len(rows) >= MAX_SHEET_ROWS:
                        notes.append(f"sheet '{ws.title}' truncated at {MAX_SHEET_ROWS} rows")
                        break
                    rows.append(r)
            md = _md_table(rows)
            blocks.append(_b("heading", ws.title, i))
            if md:
                blocks.append(_b("table", md, i))
            pages[i] = f"# {ws.title}\n{md}" if md else f"# {ws.title}"
    finally:
        wb.close()
    return {"blocks": blocks, "pages": pages, "notes": notes, "metadata": {"page_count": len(pages), "unit": "sheet"}}


def _pptx(path):
    from pptx import Presentation
    prs = Presentation(path)
    blocks, pages = [], {}
    for i, sl in enumerate(prs.slides, 1):
        ts = sl.shapes.title
        title = ts.text_frame.text.strip() if ts is not None and ts.has_text_frame and ts.text_frame.text.strip() else ""
        blocks.append(_b("heading", f"Slide {i}: {title}" if title else f"Slide {i}", i))
        parts = []
        for sh in sl.shapes:
            if ts is not None and sh.shape_id == ts.shape_id:
                continue
            if sh.has_text_frame and sh.text_frame.text.strip():
                parts.append(_b("text", sh.text_frame.text.strip(), i))
            if getattr(sh, "has_table", False) and sh.has_table:
                md = _md_table([[c.text for c in r.cells] for r in sh.table.rows])
                if md:
                    parts.append(_b("table", md, i))
        if sl.has_notes_slide and sl.notes_slide.notes_text_frame is not None and sl.notes_slide.notes_text_frame.text.strip():
            parts.append(_b("text", "Notes: " + sl.notes_slide.notes_text_frame.text.strip(), i))
        blocks += parts
        pages[i] = "\n".join(([title] if title else []) + [p["text"] for p in parts])
    return {"blocks": blocks, "pages": pages, "notes": [], "metadata": {"page_count": len(pages), "unit": "slide"}}


def _image(path):
    from PIL import Image
    with Image.open(path) as img:
        txt = _ocr(img)
        width, height = img.width, img.height
    notes = [] if txt else ["No OCR text (Tesseract missing or image has no text). Send the original image to AI vision."]
    txt = txt or ""
    return {"blocks": [_b("heading", Path(path).name, 1), _b("text", txt, 1)], "pages": {1: txt}, "notes": notes,
            "metadata": {"width": width, "height": height, "page_count": 1}}


def _csv(path):
    rows, notes = [], []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.reader(f):
            if len(rows) >= MAX_SHEET_ROWS:
                notes.append(f"CSV truncated at {MAX_SHEET_ROWS} rows")
                break
            rows.append(r)
    md = _md_table(rows)
    return {"blocks": [_b("heading", Path(path).name, 1), *([_b("table", md, 1)] if md else [])],
            "pages": {1: md}, "notes": notes, "metadata": {"page_count": 1}}


def _json(path):
    with open(path, encoding="utf-8-sig") as f:
        txt = json.dumps(json.load(f), indent=2, ensure_ascii=False)
    return {"blocks": [_b("heading", Path(path).name, 1), _b("text", txt, 1)], "pages": {1: txt}, "notes": [],
            "metadata": {"page_count": 1}}


def _text(path):
    raw = Path(path).read_text(encoding="utf-8", errors="replace")
    md = Path(path).suffix.lower() == ".md"
    blocks, fence = [], False
    for ln in raw.splitlines():
        if ln.strip().startswith("```"):
            fence = not fence
        m = re.match(r"^(#{1,6})\s+(.*)", ln) if md and not fence else None
        if m:
            blocks.append(_b("heading", m.group(2).strip(), None, len(m.group(1))))
        elif ln.strip():
            blocks.append(_b("text", ln))
    return {"blocks": blocks, "pages": {}, "notes": [], "metadata": {}}


HANDLERS = {".pdf": _pdf, ".docx": _docx, ".xlsx": _xlsx, ".xlsm": _xlsx, ".pptx": _pptx, ".csv": _csv,
            ".json": _json, ".txt": _text, ".md": _text,
            **{e: _image for e in (".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif", ".webp")}}


def extract_file(path):
    ext = Path(path).suffix.lower()
    if ext not in HANDLERS:
        raise ValueError(f"Unsupported file type '{ext}'. Supported: {', '.join(sorted(HANDLERS))}")
    with contextlib.redirect_stdout(sys.stderr):
        out = HANDLERS[ext](str(path))
    out["blocks"] = [{**b, "text": _clean_text(b["text"])} for b in out["blocks"]]
    out["pages"] = {k: _clean_text(v) for k, v in out["pages"].items()}
    out["notes"] = [_clean_text(n) for n in out["notes"]]
    out["metadata"] = {k: (_clean_text(v) if isinstance(v, str) else v) for k, v in out["metadata"].items()}
    out["metadata"]["type"] = ext.lstrip(".")
    return out
