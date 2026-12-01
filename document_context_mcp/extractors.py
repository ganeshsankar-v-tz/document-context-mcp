"""File -> {blocks, pages, notes, metadata}. Blocks are ordered heading/text/table pieces."""
import base64
import contextlib
import csv
import io
import json
import os
import re
import shutil
import sys
import zipfile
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


def _ensure_tesseract():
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
    return pytesseract


def _ocr(img):
    try:
        pytesseract = _ensure_tesseract()
        return _clean_text(pytesseract.image_to_string(img).strip())
    except Exception:
        return None


def _ocr_with_boxes(img, max_lines=200):
    """Return line-level OCR text + bounding boxes [x, y, w, h] when Tesseract is installed."""
    try:
        pytesseract = _ensure_tesseract()
        data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    except Exception:
        return []

    lines = {}
    n = len(data.get("text", []))
    for i in range(n):
        word = (data["text"][i] or "").strip()
        if not word:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        x, y, w, h = int(data["left"][i]), int(data["top"][i]), int(data["width"][i]), int(data["height"][i])
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        entry = lines.setdefault(key, {"words": [], "x0": x, "y0": y, "x1": x + w, "y1": y + h, "confs": []})
        entry["words"].append(_clean_text(word))
        entry["x0"] = min(entry["x0"], x)
        entry["y0"] = min(entry["y0"], y)
        entry["x1"] = max(entry["x1"], x + w)
        entry["y1"] = max(entry["y1"], y + h)
        if conf >= 0:
            entry["confs"].append(conf)

    out = []
    for entry in lines.values():
        avg_conf = round(sum(entry["confs"]) / len(entry["confs"]), 1) if entry["confs"] else None
        out.append({
            "text": " ".join(entry["words"]),
            "bbox": [entry["x0"], entry["y0"], entry["x1"] - entry["x0"], entry["y1"] - entry["y0"]],
            **({"confidence": avg_conf} if avg_conf is not None else {}),
        })
        if len(out) >= max_lines:
            break
    return out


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


def _dominant_colors(img, n=5):
    if img.width <= 0 or img.height <= 0:
        return []
    thumb = img.convert("RGB")
    thumb.thumbnail((64, 64))
    q = thumb.quantize(colors=n)
    pal = q.getpalette() or []
    counts = sorted(q.getcolors() or [], reverse=True)
    colors = []
    for _, idx in counts[:n]:
        base = idx * 3
        if base + 2 < len(pal):
            colors.append(f"#{pal[base]:02x}{pal[base + 1]:02x}{pal[base + 2]:02x}")
    return colors


def _image_info_dict(img, file_size=None, fmt=None):
    w, h = img.width, img.height
    orientation = "landscape" if w > h else ("portrait" if h > w else "square")
    info = {
        "width": w,
        "height": h,
        "aspect_ratio": round(w / h, 3) if h else None,
        "orientation": orientation,
        "format": fmt or img.format or "PNG",
        "mode": img.mode,
        "dominant_colors": _dominant_colors(img),
    }
    if file_size is not None:
        info["file_size_bytes"] = file_size
    try:
        from PIL import ExifTags
        raw_exif = img.getexif()
        exif = {}
        for tag_id, val in (raw_exif.items() if raw_exif else ()):
            if isinstance(val, (str, int, float)) and len(str(val)) <= 120:
                name = str(ExifTags.TAGS.get(tag_id, tag_id))
                exif[name] = val
            if len(exif) >= 15:
                break
        if exif:
            info["exif"] = exif
    except Exception:
        pass
    return info


def _parse_crop(crop, width, height):
    parts = [p.strip() for p in crop.split(",")]
    if len(parts) != 4:
        raise ValueError("crop must be 'x,y,width,height' (pixels or normalized 0..1 floats).")
    vals = [float(p) for p in parts]
    is_norm = any("." in p for p in parts) and all(0.0 <= v <= 1.0 for v in vals)
    x, y, cw, ch = vals
    if is_norm:
        x, y, cw, ch = x * width, y * height, cw * width, ch * height
    if cw <= 0 or ch <= 0:
        raise ValueError("crop width and height must be positive.")
    left = max(0, min(width - 1, int(round(x))))
    top = max(0, min(height - 1, int(round(y))))
    right = max(left + 1, min(width, int(round(x + cw))))
    bottom = max(top + 1, min(height, int(round(y + ch))))
    return (left, top, right, bottom)


def _image(path):
    from PIL import Image
    p = Path(path)
    fsize = p.stat().st_size if p.exists() else None
    with Image.open(path) as img:
        txt = _ocr(img)
        meta = _image_info_dict(img, file_size=fsize)
    meta["page_count"] = 1
    notes = [] if txt else ["No OCR text (Tesseract missing or image has no text). Call inspect_image or use AI vision on the original image."]
    txt = txt or ""
    return {"blocks": [_b("heading", p.name, 1), _b("text", txt, 1)], "pages": {1: txt}, "notes": notes, "metadata": meta}


def load_image_for_inspection(path, page=1, max_dim=1280, crop="", include_image=True):
    """Load an image file or render a PDF page, extract metadata/OCR bounds, optionally crop/resize, and base64-encode."""
    from PIL import Image
    import pymupdf

    if max_dim < 0:
        raise ValueError("max_dim must be >= 0.")
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".pdf":
        with pymupdf.open(path) as doc:
            if doc.needs_pass:
                raise ValueError(f"PDF is password-protected/encrypted and cannot be rendered without a password: {p.name}")
            if page < 1 or page > len(doc):
                raise ValueError(f"Page {page} not found. Valid range: 1-{len(doc)}")
            pix = doc[page - 1].get_pixmap(dpi=150)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            img.load()
            orig_fmt = "PNG"
            fsize = None
    elif ext in {e for e, fn in HANDLERS.items() if fn is _image}:
        with Image.open(path) as src:
            orig_fmt = src.format or ext.lstrip(".").upper()
            img = src.copy()
        fsize = p.stat().st_size if p.exists() else None
    else:
        raise ValueError(f"inspect_image supports image files and PDF pages, not '{ext}'.")

    with img:
        orig_w, orig_h = img.width, img.height
        applied_crop = None
        if crop and crop.strip():
            box = _parse_crop(crop, orig_w, orig_h)
            img = img.crop(box)
            applied_crop = list(box)

        info = _image_info_dict(img, file_size=fsize, fmt=orig_fmt)
        info["original_width"] = orig_w
        info["original_height"] = orig_h
        if ext == ".pdf":
            info["page"] = page
        if applied_crop is not None:
            info["crop_box"] = applied_crop

        ocr_txt = _ocr(img) or ""
        ocr_boxes = _ocr_with_boxes(img)
        info["ocr_text"] = ocr_txt
        info["ocr_line_count"] = len(ocr_boxes)
        info["ocr_lines"] = ocr_boxes

        b64_data, mime_type = None, None
        if include_image:
            out_img = img
            if max_dim > 0 and max(out_img.width, out_img.height) > max_dim:
                out_img = out_img.copy()
                out_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            info["delivered_width"] = out_img.width
            info["delivered_height"] = out_img.height

            buf = io.BytesIO()
            use_jpeg = orig_fmt in ("JPEG", "JPG") and out_img.mode in ("RGB", "L") and not applied_crop
            if use_jpeg:
                out_img.save(buf, format="JPEG", quality=85, optimize=True)
                mime_type = "image/jpeg"
            else:
                if out_img.mode not in ("RGB", "RGBA", "L", "LA"):
                    out_img = out_img.convert("RGBA" if "transparency" in out_img.info else "RGB")
                out_img.save(buf, format="PNG", optimize=True)
                mime_type = "image/png"
            b64_data = base64.b64encode(buf.getvalue()).decode("ascii")
            info["delivered_bytes"] = len(buf.getvalue())

        return info, b64_data, mime_type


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
    md = Path(path).suffix.lower() in (".md", ".markdown")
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

EXT_ALIASES = {".word": ".docx", ".excel": ".xlsx", ".ppt": ".pptx", ".markdown": ".md"}

MIME_TO_EXT = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-excel.sheet.macroenabled.12": ".xlsm",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/csv": ".csv",
    "application/csv": ".csv",
    "application/json": ".json",
    "text/json": ".json",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "text/plain": ".txt",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
}


def sniff_extension(raw_bytes=b"", filename="", mime_type="", path=None):
    """Infer a supported extension from filename, MIME type, or file magic bytes."""
    ext = Path(filename).suffix.lower() if filename else ""
    if ext in HANDLERS:
        return ext
    if ext in EXT_ALIASES:
        return EXT_ALIASES[ext]
    if mime_type:
        base_mime = mime_type.split(";")[0].strip().lower()
        if base_mime in MIME_TO_EXT:
            return MIME_TO_EXT[base_mime]
    if ext:
        raise ValueError(f"Unsupported file type '{ext}'. Supported: {', '.join(sorted(HANDLERS))}")

    head = raw_bytes[:4096]
    if not head and path is not None:
        with open(path, "rb") as f:
            head = f.read(4096)

    if head.startswith(b"%PDF-"):
        return ".pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(head) >= 12 and head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"BM"):
        return ".bmp"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return ".tiff"
    if head.startswith(b"PK\x03\x04"):
        try:
            zf_src = path if path is not None else io.BytesIO(raw_bytes)
            with zipfile.ZipFile(zf_src) as zf:
                names = zf.namelist()
            if any(n.startswith("word/") for n in names):
                return ".docx"
            if any(n.startswith("xl/") for n in names):
                return ".xlsx"
            if any(n.startswith("ppt/") for n in names):
                return ".pptx"
        except Exception:
            pass

    sample = raw_bytes if raw_bytes else head
    if not sample and path is not None:
        sample = Path(path).read_bytes()[:65536]
    try:
        txt = sample.decode("utf-8-sig").strip()
        if txt.startswith(("{", "[")):
            try:
                json.loads(txt)
                return ".json"
            except Exception:
                pass
        return ".txt"
    except UnicodeDecodeError:
        raise ValueError("Unable to detect supported document or image format from content.")


def extract_file(path):
    p = Path(path)
    ext = p.suffix.lower()
    if not ext:
        ext = sniff_extension(path=p)
    elif ext in EXT_ALIASES:
        ext = EXT_ALIASES[ext]
    elif ext not in HANDLERS:
        raise ValueError(f"Unsupported file type '{ext}'. Supported: {', '.join(sorted(HANDLERS))}")
    with contextlib.redirect_stdout(sys.stderr):
        out = HANDLERS[ext](str(path))
    out["blocks"] = [{**b, "text": _clean_text(b["text"])} for b in out["blocks"]]
    out["pages"] = {k: _clean_text(v) for k, v in out["pages"].items()}
    out["notes"] = [_clean_text(n) for n in out["notes"]]
    out["metadata"] = {k: (_clean_text(v) if isinstance(v, str) else v) for k, v in out["metadata"].items()}
    out["metadata"]["type"] = ext.lstrip(".")
    return out
