"""Unit tests covering extraction, mocked OCR, sectioning, search, comparison, store, server, and MCP stdio."""
import asyncio
import base64
import concurrent.futures
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from document_context_mcp import extractors
from document_context_mcp import processing
from document_context_mcp import server
from document_context_mcp import store


class ExtractorTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def test_pdf_table_dedup_toc_order_and_no_stdout(self):
        import pymupdf

        pdf_path = self.tmp / "toc_table.pdf"
        with pymupdf.open() as doc:
            p1 = doc.new_page()
            p1.insert_text((72, 72), "1 Overview", fontsize=16)
            p1.insert_text((72, 100), "Intro paragraph on page one.", fontsize=11)

            p2 = doc.new_page()
            p2.insert_text((72, 72), "Trailing overview text on page two.", fontsize=11)
            p2.insert_text((72, 120), "2 Pricing", fontsize=16)
            p2.draw_rect((50, 140, 260, 200))
            p2.draw_line((50, 170), (260, 170))
            p2.draw_line((155, 140), (155, 200))
            p2.insert_text((60, 160), "Plan", fontsize=11)
            p2.insert_text((165, 160), "Cost", fontsize=11)
            p2.insert_text((60, 190), "Pro", fontsize=11)
            p2.insert_text((165, 190), "$20", fontsize=11)
            doc.set_toc([[1, "1 Overview", 1], [1, "2 Pricing", 2]])
            doc.save(pdf_path)

        stdout_buf = io.StringIO()
        with contextlib.redirect_stdout(stdout_buf):
            res = extractors.extract_file(pdf_path)

        self.assertEqual(stdout_buf.getvalue(), "")
        secs = processing.sectionize(res["blocks"])
        self.assertEqual([s["title"] for s in secs], ["1 Overview", "2 Pricing"])
        # Trailing text before the mid-page TOC heading must stay in section 1
        self.assertIn("Trailing overview text on page two.", secs[0]["content"])
        self.assertNotIn("Trailing overview text on page two.", secs[1]["content"])
        # Heading should not be duplicated as body text, and table text should appear as markdown table only
        self.assertEqual(secs[1]["content"].count("Pro"), 1)
        self.assertIn("| Plan | Cost |", secs[1]["content"])
        self.assertEqual(
            extractors._md_table([["Plan", "", "Cost"], ["Pro", "", "$20"]]),
            "| Plan | Cost |\n|---|---|\n| Pro | $20 |",
        )

    def test_pdf_unmatched_toc_heuristic_headings_and_blank_page_no_ocr(self):
        import pymupdf

        toc_pdf = self.tmp / "unmatched_toc.pdf"
        with pymupdf.open() as doc:
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Actual line without matching title.", fontsize=11)
            p2 = doc.new_page()  # blank page
            doc.set_toc([[1, "Bookmark Only", 1]])
            doc.save(toc_pdf)

        with mock.patch("document_context_mcp.extractors._ocr", return_value=None):
            res = extractors.extract_file(toc_pdf)
        secs = processing.sectionize(res["blocks"])
        self.assertEqual(secs[0]["title"], "Bookmark Only")
        self.assertIn("Actual line without matching title.", secs[0]["content"])
        self.assertTrue(any("page 2 has no text layer" in n for n in res["notes"]))

        heur_pdf = self.tmp / "heuristic.pdf"
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((72, 72), "1.1 Subheading Title", fontsize=11)
            p.insert_text((72, 95), "Body sentence explaining details.", fontsize=11)
            p.insert_text((72, 115), "More body context for sizing.", fontsize=11)
            doc.save(heur_pdf)
        secs_h = processing.sectionize(extractors.extract_file(heur_pdf)["blocks"])
        self.assertEqual(secs_h[0]["title"], "1.1 Subheading Title")

    def test_pdf_scanned_pages_with_mocked_ocr(self):
        import pymupdf
        from PIL import Image

        img_bytes = io.BytesIO()
        with Image.new("RGB", (400, 600), color="white") as im:
            im.save(img_bytes, format="PNG")
        raw_png = img_bytes.getvalue()

        pdf_path = self.tmp / "scanned.pdf"
        with pymupdf.open() as doc:
            # Page 1: image-only scanned page
            p1 = doc.new_page()
            p1.insert_image(p1.rect, stream=raw_png)
            # Page 2: tiny watermark + large full-page image
            p2 = doc.new_page()
            p2.insert_image(p2.rect, stream=raw_png)
            p2.insert_text((72, 30), "Page 2", fontsize=10)
            doc.save(pdf_path)

        ocr_outputs = iter(["Scanned line one\nScanned line two", "Full scanned body paragraph from OCR."])
        with mock.patch("document_context_mcp.extractors._ocr", side_effect=lambda _img: next(ocr_outputs)):
            res = extractors.extract_file(pdf_path)

        self.assertEqual(res["notes"], ["page 1 read with OCR", "page 2 read with OCR"])
        self.assertIn("Scanned line one", res["pages"][1])
        self.assertIn("Full scanned body paragraph from OCR.", res["pages"][2])
        # OCR lines should remain text blocks, not spurious headings
        self.assertTrue(all(b["kind"] == "text" for b in res["blocks"]))

    def test_xlsx_exact_max_rows_not_marked_truncated_and_over_limit_is(self):
        import openpyxl

        exact_path = self.tmp / "exact.xlsx"
        over_path = self.tmp / "over.xlsx"

        wb1 = openpyxl.Workbook()
        ws1 = wb1.active
        ws1.title = "Data"
        for i in range(extractors.MAX_SHEET_ROWS):
            ws1.append([i])
        wb1.save(exact_path)
        wb1.close()

        wb2 = openpyxl.Workbook()
        ws2 = wb2.active
        ws2.title = "Data"
        for i in range(extractors.MAX_SHEET_ROWS + 1):
            ws2.append([i])
        wb2.save(over_path)
        wb2.close()

        res1 = extractors.extract_file(exact_path)
        res2 = extractors.extract_file(over_path)
        self.assertEqual(res1["notes"], [])
        self.assertTrue(any("truncated" in n for n in res2["notes"]))

    def test_xlsx_multisheet_empty_sheet_and_xlsm(self):
        import openpyxl

        multi_path = self.tmp / "multi.xlsx"
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "Summary"
        ws1.append(["Metric", "Value"])
        ws1.append(["Users", 42])
        wb.create_sheet("Blank")
        wb.save(multi_path)
        wb.close()

        res = extractors.extract_file(multi_path)
        self.assertEqual(res["metadata"]["page_count"], 2)
        self.assertIn("| Metric | Value |", res["pages"][1])
        self.assertEqual(res["pages"][2], "# Blank")

        xlsm_path = self.tmp / "macro.xlsm"
        wb_m = openpyxl.Workbook()
        ws_m = wb_m.active
        ws_m.title = "Macros"
        ws_m.append(["Key", "Val"])
        ws_m.append(["Mode", "Auto"])
        wb_m.save(xlsm_path)
        wb_m.close()

        res_m = extractors.extract_file(xlsm_path)
        self.assertEqual(res_m["metadata"]["type"], "xlsm")
        self.assertIn("Auto", res_m["pages"][1])

    def test_csv_truncation_note_pipe_escaping_and_empty(self):
        csv_path = self.tmp / "rows.csv"
        lines = ["col|a,colb"] + [f"val|{i},{i}" for i in range(extractors.MAX_SHEET_ROWS + 5)]
        csv_path.write_text("\n".join(lines), encoding="utf-8")

        res = extractors.extract_file(csv_path)
        self.assertTrue(any("truncated" in n for n in res["notes"]))
        self.assertIn("col\\|a", res["pages"][1])
        self.assertIn("val\\|0", res["pages"][1])

        empty_csv = self.tmp / "empty.csv"
        empty_csv.write_text("", encoding="utf-8")
        res_empty = extractors.extract_file(empty_csv)
        self.assertEqual(res_empty["pages"][1], "")
        self.assertEqual(res_empty["notes"], [])

    def test_docx_merged_cells_headings_and_empty(self):
        import docx

        docx_path = self.tmp / "merged.docx"
        doc = docx.Document()
        doc.add_paragraph("Doc Title", style="Title")
        doc.add_heading("Section One", 1)
        doc.add_heading("Subsection A", 2)
        tbl = doc.add_table(rows=2, cols=3)
        tbl.cell(0, 0).merge(tbl.cell(0, 1))
        tbl.cell(0, 0).text = "Group"
        tbl.cell(0, 2).text = "Value"
        tbl.cell(1, 0).text = "A"
        tbl.cell(1, 1).text = "B"
        tbl.cell(1, 2).text = "1"
        doc.save(docx_path)

        res = extractors.extract_file(docx_path)
        table_block = next(b for b in res["blocks"] if b["kind"] == "table")
        self.assertEqual(table_block["text"].count("Group"), 1)
        secs = processing.sectionize(res["blocks"])
        self.assertEqual([s["title"] for s in secs], ["Doc Title", "Section One", "Subsection A"])

        empty_docx = self.tmp / "empty.docx"
        docx.Document().save(empty_docx)
        self.assertEqual(extractors.extract_file(empty_docx)["blocks"], [])

    def test_pptx_tables_notes_untitled_and_empty_notes_frame(self):
        from pptx import Presentation
        from pptx.util import Inches

        prs = Presentation()
        s1 = prs.slides.add_slide(prs.slide_layouts[1])
        s1.shapes.title.text = "Agenda"
        s1.placeholders[1].text = "Kickoff item"
        tbl = s1.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(4), Inches(1.5)).table
        tbl.cell(0, 0).text = "Role"
        tbl.cell(0, 1).text = "Owner"
        tbl.cell(1, 0).text = "Lead"
        tbl.cell(1, 1).text = "Dev"
        s1.notes_slide.notes_text_frame.text = "Keep it under 10 mins."

        s2 = prs.slides.add_slide(prs.slide_layouts[6])  # blank layout, untitled
        tb = s2.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
        tb.text_frame.text = "Slide two body"
        # Create notes slide with cleared text frame
        ns = s2.notes_slide
        if ns.notes_text_frame is not None:
            ns.notes_text_frame.text = "   "

        pptx_path = self.tmp / "deck.pptx"
        prs.save(pptx_path)

        res = extractors.extract_file(pptx_path)
        self.assertEqual(res["metadata"]["page_count"], 2)
        self.assertIn("| Role | Owner |", res["pages"][1])
        self.assertIn("Notes: Keep it under 10 mins.", res["pages"][1])
        secs = processing.sectionize(res["blocks"])
        self.assertEqual([s["title"] for s in secs], ["Slide 1: Agenda", "Slide 2"])

    def test_markdown_code_fences_txt_and_empty(self):
        md_path = self.tmp / "guide.md"
        md_path.write_text(
            "# Real Heading\nIntro text.\n```bash\n# Not a heading\necho hi\n```\n## Sub Heading\nMore text.\n",
            encoding="utf-8",
        )
        res = extractors.extract_file(md_path)
        secs = processing.sectionize(res["blocks"])
        self.assertEqual([s["title"] for s in secs], ["Real Heading", "Sub Heading"])
        self.assertIn("# Not a heading", secs[0]["content"])

        txt_path = self.tmp / "notes.txt"
        txt_path.write_text("Line one.\nLine two.\n", encoding="utf-8")
        res_txt = extractors.extract_file(txt_path)
        self.assertEqual(res_txt["pages"], {})
        self.assertEqual(processing.sectionize(res_txt["blocks"])[0]["title"], "Introduction")

        empty_txt = self.tmp / "empty.txt"
        empty_txt.write_text("", encoding="utf-8")
        self.assertEqual(processing.sectionize(extractors.extract_file(empty_txt)["blocks"]), [])

    def test_json_utf8_bom(self):
        json_path = self.tmp / "bom.json"
        json_path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"ok": True}).encode("utf-8"))
        res = extractors.extract_file(json_path)
        self.assertIn('"ok": true', res["pages"][1])

    def test_image_formats_and_mocked_ocr(self):
        from PIL import Image

        png_path = self.tmp / "blank.png"
        with Image.new("RGB", (120, 80), color="white") as im:
            im.save(png_path)
        with mock.patch("document_context_mcp.extractors._ocr", return_value=None):
            res = extractors.extract_file(png_path)
        self.assertEqual(res["metadata"]["width"], 120)
        self.assertEqual(res["metadata"]["height"], 80)
        self.assertTrue(any("AI vision" in n for n in res["notes"]))

        for ext in (".jpg", ".webp", ".bmp", ".tiff"):
            img_path = self.tmp / f"sample{ext}"
            with Image.new("RGB", (64, 48), color="black") as im:
                im.save(img_path)
            with mock.patch("document_context_mcp.extractors._ocr", return_value=f"Detected {ext}"):
                res_ocr = extractors.extract_file(img_path)
            self.assertEqual(res_ocr["notes"], [])
            self.assertEqual(res_ocr["pages"][1], f"Detected {ext}")

    def test_unsupported_file_type_raises(self):
        bad = self.tmp / "archive.zip"
        bad.write_bytes(b"PK")
        with self.assertRaises(ValueError):
            extractors.extract_file(bad)

    def test_pdf_encrypted_and_corrupt_files(self):
        import pymupdf

        enc_pdf = self.tmp / "encrypted.pdf"
        with pymupdf.open() as doc:
            doc.new_page().insert_text((72, 72), "Confidential")
            doc.save(enc_pdf, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
        with self.assertRaises(ValueError) as ctx:
            extractors.extract_file(enc_pdf)
        self.assertIn("password-protected", str(ctx.exception))

        corrupt_pdf = self.tmp / "bad.pdf"
        corrupt_pdf.write_bytes(b"not a pdf")
        with self.assertRaises(Exception):
            extractors.extract_file(corrupt_pdf)

        corrupt_docx = self.tmp / "bad.docx"
        corrupt_docx.write_bytes(b"not a zip")
        with self.assertRaises(Exception):
            extractors.extract_file(corrupt_docx)

        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            extractors.extract_file(bad_json)

    def test_pdf_multilevel_toc_and_period_lines_not_headings(self):
        import pymupdf

        toc_pdf = self.tmp / "multi_toc.pdf"
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((72, 72), "Chapter 1", fontsize=16)
            p.insert_text((72, 100), "Chapter intro.", fontsize=11)
            p.insert_text((72, 130), "Section 1.1", fontsize=13)
            p.insert_text((72, 155), "Section body.", fontsize=11)
            doc.set_toc([[1, "Chapter 1", 1], [2, "Section 1.1", 1], [1, "Bad Page", -1], [1, "   ", 1]])
            doc.save(toc_pdf)
        secs = processing.sectionize(extractors.extract_file(toc_pdf)["blocks"])
        self.assertEqual([(s["title"], s["level"]) for s in secs], [("Chapter 1", 1), ("Section 1.1", 2)])

        heur_pdf = self.tmp / "period_heading.pdf"
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((72, 72), "Large Sentence Ending With Period.", fontsize=18)
            p.insert_text((72, 100), "Regular body text.", fontsize=11)
            p.insert_text((72, 120), "More regular body text.", fontsize=11)
            doc.save(heur_pdf)
        secs_p = processing.sectionize(extractors.extract_file(heur_pdf)["blocks"])
        self.assertEqual(secs_p[0]["title"], "Introduction")

    def test_csv_bom_embedded_newlines_quotes_and_ragged_rows(self):
        csv_path = self.tmp / "complex.csv"
        raw = '\ufeffname,notes\r\n"Alice","line1\nline2"\r\nBob,simple,extra1,extra2\r\n'
        csv_path.write_bytes(raw.encode("utf-8"))
        res = extractors.extract_file(csv_path)
        md = res["pages"][1]
        self.assertIn("| name | notes |  |  |", md)
        self.assertIn("line1 line2", md)
        self.assertIn("| Bob | simple | extra1 | extra2 |", md)

    def test_xlsx_types_uncached_formula_and_sparse_rows(self):
        import datetime
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Mixed"
        ws.append(["count", "flag", "date", "formula"])
        ws.append([None, None, None, None])  # sparse empty row skipped
        ws.append([7, True, datetime.date(2026, 12, 1), "=1+1"])
        xlsx_path = self.tmp / "mixed.xlsx"
        wb.save(xlsx_path)
        wb.close()

        res = extractors.extract_file(xlsx_path)
        md = res["pages"][1]
        self.assertIn("| 7 | True | 2026-12-01 00:00:00 |  |", md)
        self.assertEqual(len(md.splitlines()), 4)  # header + H1 + separator + 1 data row

    def test_docx_vertical_merged_cells_and_interleaved_order(self):
        import docx

        doc = docx.Document()
        doc.add_heading("Deployment", 1)
        doc.add_paragraph("Before table.")
        tbl = doc.add_table(rows=2, cols=2)
        tbl.cell(0, 0).merge(tbl.cell(1, 0))
        tbl.cell(0, 0).text = "Region"
        tbl.cell(0, 1).text = "us-east"
        tbl.cell(1, 1).text = "eu-west"
        doc.add_paragraph("After table.")
        p = self.tmp / "vmerge.docx"
        doc.save(p)

        res = extractors.extract_file(p)
        content = processing.sectionize(res["blocks"])[0]["content"]
        self.assertEqual(content.count("Region"), 1)
        self.assertLess(content.index("Before table."), content.index("| Region |"))
        self.assertLess(content.index("eu-west"), content.index("After table."))

    def test_text_invalid_utf8_bytes_recovered(self):
        bad_txt = self.tmp / "latin1.txt"
        bad_txt.write_bytes(b"Header\nInvalid bytes: \xff\xfe end.")
        res = extractors.extract_file(bad_txt)
        self.assertIn("Invalid bytes:", res["blocks"][1]["text"])

    def test_ocr_tesseract_cmd_env_and_failure_fallback(self):
        from PIL import Image

        fake_pytesseract = mock.MagicMock()
        fake_pytesseract.pytesseract.tesseract_cmd = "tesseract"
        fake_pytesseract.image_to_string.return_value = " OCR Result \n"
        with Image.new("RGB", (20, 20), color="white") as im:
            with mock.patch.dict(os.environ, {"TESSERACT_CMD": "/custom/bin/tesseract"}):
                with mock.patch.dict(sys.modules, {"pytesseract": fake_pytesseract}):
                    out = extractors._ocr(im)
            self.assertEqual(out, "OCR Result")
            self.assertEqual(fake_pytesseract.pytesseract.tesseract_cmd, "/custom/bin/tesseract")

            fake_pytesseract.image_to_string.side_effect = RuntimeError("tesseract missing")
            with mock.patch.dict(sys.modules, {"pytesseract": fake_pytesseract}):
                self.assertIsNone(extractors._ocr(im))

    @unittest.skipUnless(shutil.which("tesseract"), "tesseract binary not installed")
    def test_live_tesseract_ocr_when_available(self):
        import pymupdf

        png_path = self.tmp / "ocr_sample.png"
        with pymupdf.open() as doc:
            page = doc.new_page(width=400, height=120)
            page.insert_text((30, 70), "HELLO WORLD 2026", fontsize=28)
            page.get_pixmap(dpi=200).save(png_path)
        res = extractors.extract_file(png_path)
        self.assertIn("HELLO", res["pages"][1].upper())
        self.assertEqual(res["notes"], [])


class ProcessingTests(unittest.TestCase):
    def test_unstructured_chunking_preserves_per_chunk_pages(self):
        blocks = [
            {"kind": "text", "text": "A" * 60, "page": 1, "level": 1},
            {"kind": "text", "text": "B" * 60, "page": 2, "level": 1},
            {"kind": "text", "text": "C" * 60, "page": 3, "level": 1},
        ]
        secs = processing.sectionize(blocks, chunk_chars=50)
        self.assertEqual(len(secs), 3)
        self.assertEqual(secs[0]["pages"], [1])
        self.assertEqual(secs[1]["pages"], [2])
        self.assertEqual(secs[2]["pages"], [3])

    def test_sectionize_empty_blocks_empty_headings_and_multiline_fallback(self):
        self.assertEqual(processing.sectionize([]), [])
        secs_empty_h = processing.sectionize([
            {"kind": "heading", "text": "Empty Header", "page": 1, "level": 1},
            {"kind": "heading", "text": "Next Header", "page": 1, "level": 1},
            {"kind": "text", "text": "Body", "page": 1, "level": 1},
        ])
        self.assertEqual([s["title"] for s in secs_empty_h], ["Empty Header", "Next Header"])
        self.assertEqual(secs_empty_h[0]["content"], "")

        multi_blocks = [
            {"kind": "text", "text": ("Line1 " * 10) + "\n" + ("Line2 " * 10), "page": 1, "level": 1},
            {"kind": "text", "text": ("Line3 " * 10), "page": 2, "level": 1},
        ]
        parts = processing.sectionize(multi_blocks, chunk_chars=70)
        self.assertGreaterEqual(len(parts), 2)
        self.assertEqual(parts[0]["pages"], [1])
        self.assertIn(2, parts[-1]["pages"])

    def test_keywords_and_search_title_boost_top_k_and_regex_chars(self):
        kw = processing.keywords("The 2026 API gateway handles gateway routing, authentication, and 12345 retries.")
        self.assertEqual(kw[0], "gateway")
        self.assertNotIn("2026", kw)
        self.assertNotIn("12345", kw)
        self.assertNotIn("api", kw)

        secs = [
            {"id": "s1", "title": "Misc", "pages": [1], "content": "Details about oauth tokens."},
            {"id": "s2", "title": "OAuth Tokens", "pages": [2], "content": "Tokens expire after 1 hour."},
            {"id": "s3", "title": "Special", "pages": [3], "content": "Supports c++ [v2] (beta)? syntax."},
        ]
        hits = processing.search(secs, "oauth", top_k=1)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["section_id"], "s2")
        regex_hits = processing.search(secs, "c++ [v2] (beta)?")
        self.assertEqual(regex_hits[0]["section_id"], "s3")

    def test_compare_identical_and_punctuation_normalized_titles(self):
        a = [{"id": "s1", "title": "1. Auth Spec!", "content": "Exact same text"}]
        b = [{"id": "s1", "title": "1 Auth Spec", "content": "Exact same text"}]
        diff = processing.compare(a, b)
        self.assertEqual(diff["added_sections"], [])
        self.assertEqual(diff["removed_sections"], [])
        self.assertEqual(diff["changed_sections"], [])
        self.assertEqual(diff["unchanged_count"], 1)

    def test_compare_duplicate_titles_added_removed_and_diff_truncation(self):
        a = [
            {"id": "s1", "title": "Notes", "content": "First note old"},
            {"id": "s2", "title": "Notes", "content": "Second note same"},
            {"id": "s3", "title": "Removed", "content": "Old section"},
            {"id": "s4", "title": "BigChange", "content": "\n".join(f"old {i}" for i in range(20))},
        ]
        b = [
            {"id": "s1", "title": "Notes", "content": "First note new"},
            {"id": "s2", "title": "Notes", "content": "Second note same"},
            {"id": "s3", "title": "Notes", "content": "Third note added"},
            {"id": "s4", "title": "BigChange", "content": "\n".join(f"new {i}" for i in range(20))},
            {"id": "s5", "title": "Added", "content": "Brand new section"},
        ]
        diff = processing.compare(a, b)
        self.assertEqual(diff["added_sections"], ["Notes", "Added"])
        self.assertEqual(diff["removed_sections"], ["Removed"])
        self.assertEqual(len(diff["changed_sections"]), 2)
        self.assertEqual(diff["unchanged_count"], 1)
        big = next(c for c in diff["changed_sections"] if c["title"] == "BigChange")
        self.assertTrue(big["diff_truncated"])
        self.assertEqual(len(big["diff"]), 12)

    def test_search_filtering_word_boundary_and_edge_cases(self):
        secs = [
            {"id": "s1", "title": "Setup", "pages": [1], "content": "How to configure the application quickly."},
            {"id": "s2", "title": "Endpoints", "pages": [2], "content": "Use rapid polling or call the api directly."},
            {"id": "s3", "title": "Negation", "pages": [3], "content": "This is not supported."},
        ]
        hits = processing.search(secs, "how is api")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["section_id"], "s2")
        self.assertIn("api directly", hits[0]["snippet"])

        self.assertEqual(processing.search(secs, ""), [])
        self.assertEqual(processing.search(secs, "a"), [])
        self.assertEqual(processing.search(secs, "nonexistent"), [])
        self.assertEqual(processing.search(secs, "api", top_k=0), [])
        # Stopword-only query still works via fallback
        stop_hits = processing.search(secs, "not")
        self.assertEqual(stop_hits[0]["section_id"], "s3")

    def test_summarize_respects_limit(self):
        text = "First sentence here. Second sentence is also quite short."
        s = processing.summarize(text, limit=35)
        self.assertEqual(s, "First sentence here.")
        long_single = "Word " * 100
        self.assertTrue(processing.summarize(long_single, limit=50).endswith("..."))


class StoreAndServerTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self._old_home = os.environ.get("DOC_EXTRACTOR_HOME")
        os.environ["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

    def tearDown(self):
        if self._old_home is None:
            os.environ.pop("DOC_EXTRACTOR_HOME", None)
        else:
            os.environ["DOC_EXTRACTOR_HOME"] = self._old_home
        self._td.cleanup()

    def test_list_documents_empty_and_sec_id_precedence(self):
        self.assertEqual(server.list_documents(), {"count": 0, "documents": []})
        md_path = self.tmp / "doc.md"
        md_path.write_text("# s2\nFirst body\n\n# Real Second\nSecond body\n", encoding="utf-8")
        res = server.extract_document(str(md_path))
        did = res["doc_id"]

        listed = server.list_documents()
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["documents"][0]["doc_id"], did)

        # Requesting 's2' must select section id 's2', not section 's1' titled 's2'
        sec2 = server.get_document_section(did, "s2")
        self.assertEqual(sec2["title"], "Real Second")
        self.assertEqual(sec2["content"], "Second body")

        # Updating file creates a new doc_id
        md_path.write_text("# s2\nUpdated\n", encoding="utf-8")
        res2 = server.extract_document(str(md_path))
        self.assertNotEqual(res2["doc_id"], did)
        self.assertFalse(res2["cached"])

    def test_store_force_non_ascii_collision_and_load_variants(self):
        non_ascii = self.tmp / "日本語レポート.txt"
        non_ascii.write_text("Hello world content.", encoding="utf-8")
        rec1, cached1 = store.extract(non_ascii)
        self.assertFalse(cached1)
        self.assertTrue(rec1["doc_id"].startswith("doc-"))

        rec2, cached2 = store.extract(non_ascii, force=True)
        self.assertFalse(cached2)
        self.assertEqual(rec2["doc_id"], rec1["doc_id"])

        self.assertEqual(store.load(rec1["doc_id"])["doc_id"], rec1["doc_id"])
        self.assertEqual(store.load(str(non_ascii))["doc_id"], rec1["doc_id"])

        # Same filename in two directories resolves to the newest mtime cache file
        d1 = self.tmp / "v1"
        d2 = self.tmp / "v2"
        d1.mkdir()
        d2.mkdir()
        f1 = d1 / "shared.txt"
        f2 = d2 / "shared.txt"
        f1.write_text("Version one", encoding="utf-8")
        f2.write_text("Version two", encoding="utf-8")
        r1, _ = store.extract(f1)
        time.sleep(0.05)
        r2, _ = store.extract(f2)
        c1 = store._extracted_dir() / f"{r1['doc_id']}.json"
        c2 = store._extracted_dir() / f"{r2['doc_id']}.json"
        os.utime(c1, (1000, 1000))
        os.utime(c2, (2000, 2000))
        self.assertEqual(store.load("shared.txt")["doc_id"], r2["doc_id"])

        with self.assertRaises(FileNotFoundError):
            store.extract(self.tmp / "missing.txt")
        with self.assertRaises(ValueError):
            store.load("")
        with self.assertRaises(ValueError):
            store.load("unknown-doc-id")

    def test_server_summary_truncation_and_validation_errors(self):
        csv_path = self.tmp / "wide.csv"
        csv_path.write_text("col1,col2\n" + "\n".join(f"alpha_{i},beta_{i}" for i in range(20)), encoding="utf-8")
        res = server.extract_document(str(csv_path))
        did = res["doc_id"]

        all_sum = server.get_document_summary(did)
        self.assertEqual(len(all_sum["summaries"]), 1)

        sec_clip = server.get_document_section(did, "s1", max_chars=25)
        self.assertTrue(sec_clip["truncated"])
        self.assertEqual(len(sec_clip["content"]), 25)
        self.assertGreater(sec_clip["total_chars"], 25)

        page_clip = server.get_document_page(did, 1, max_chars=25)
        self.assertTrue(page_clip["truncated"])
        self.assertEqual(len(page_clip["content"]), 25)

        with self.assertRaises(ValueError):
            server.search_document(did, "alpha", top_k=0)
        with self.assertRaises(ValueError):
            server.get_document_section(did, "s1", max_chars=0)
        with self.assertRaises(ValueError):
            server.get_document_page(did, 1, max_chars=0)
        with self.assertRaises(ValueError):
            server.get_document_section(did, "s99")
        with self.assertRaises(ValueError):
            server.get_document_page(did, 0)
        with self.assertRaises(ValueError):
            server.get_document_page(did, 2)

    def test_mcp_stdio_all_tool_errors_force_and_truncation(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        md_path = self.tmp / "full.md"
        md_path.write_text("# One\n" + ("alpha " * 30) + "\n\n# Two\nBeta details.\n", encoding="utf-8")
        txt_path = self.tmp / "plain.txt"
        txt_path.write_text("Plain text entry.", encoding="utf-8")
        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

        async def run_checks():
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()

                    r1 = json.loads((await s.call_tool("extract_document", {"path": str(md_path)})).content[0].text)
                    self.assertFalse(r1["cached"])
                    did = r1["doc_id"]

                    r_force = json.loads(
                        (await s.call_tool("extract_document", {"path": str(md_path), "force": True})).content[0].text
                    )
                    self.assertFalse(r_force["cached"])

                    sums = json.loads((await s.call_tool("get_document_summary", {"doc": did})).content[0].text)
                    self.assertEqual(len(sums["summaries"]), 2)

                    clipped = json.loads(
                        (await s.call_tool("get_document_section", {"doc": did, "section_id": "s1", "max_chars": 20})).content[0].text
                    )
                    self.assertTrue(clipped["truncated"])
                    self.assertEqual(len(clipped["content"]), 20)

                    no_hit = json.loads(
                        (await s.call_tool("search_document", {"doc": did, "query": "zzzzmissing"})).content[0].text
                    )
                    self.assertEqual(no_hit["results"], [])

                    # Error responses must return isError=True without killing the server
                    for tool_name, args in [
                        ("extract_document", {"path": str(self.tmp / "nope.pdf")}),
                        ("extract_document", {"path": str(md_path.with_suffix(".exe"))}),
                        ("get_document_section", {"doc": did, "section_id": "missing"}),
                        ("get_document_section", {"doc": did, "section_id": "s1", "max_chars": 0}),
                        ("search_document", {"doc": did, "query": "alpha", "top_k": 0}),
                        ("get_document_page", {"doc": did, "page": 1}),
                    ]:
                        err_res = await s.call_tool(tool_name, args)
                        self.assertTrue(err_res.isError, f"Expected error for {tool_name}({args})")

                    # Server still responds normally after errors
                    r_txt = json.loads((await s.call_tool("extract_document", {"path": str(txt_path)})).content[0].text)
                    self.assertEqual(r_txt["type"], "txt")

        asyncio.run(run_checks())

    def test_surrogate_characters_sanitized(self):
        with mock.patch.dict(extractors.HANDLERS, {".txt": lambda _p: {
            "blocks": [{"kind": "text", "text": "Bad\ud800char", "page": None, "level": 1}],
            "pages": {1: "Page\udfffbad"},
            "notes": ["Note\ud801x"],
            "metadata": {"title": "Doc\ud802"},
        }}):
            fake = self.tmp / "weird.txt"
            fake.write_text("placeholder", encoding="utf-8")
            rec, _ = store.extract(fake)
        encoded = json.dumps(rec, ensure_ascii=False).encode("utf-8")
        self.assertIn(b"Bad", encoded)

    def test_file_uri_quoted_path_and_directory_error(self):
        txt = self.tmp / "uri sample.txt"
        txt.write_text("Loaded via URI and quotes.", encoding="utf-8")

        r_uri = server.extract_document(txt.as_uri())
        self.assertEqual(r_uri["filename"], "uri sample.txt")
        r_quote = server.extract_document(f'"{txt}"')
        self.assertTrue(r_quote["cached"])
        sec = server.get_document_section(txt.as_uri(), "s1")
        self.assertIn("Loaded via URI", sec["content"])

        with self.assertRaises(IsADirectoryError):
            server.extract_document(str(self.tmp))

    def test_offset_pagination_for_section_and_page(self):
        csv_path = self.tmp / "paged.csv"
        csv_path.write_text("k,v\n" + "\n".join(f"key_{i},val_{i}" for i in range(15)), encoding="utf-8")
        did = server.extract_document(str(csv_path))["doc_id"]

        p1 = server.get_document_section(did, "s1", max_chars=40, offset=0)
        self.assertTrue(p1["truncated"])
        self.assertEqual(p1["offset"], 0)
        p2 = server.get_document_section(did, "s1", max_chars=5000, offset=40)
        self.assertFalse(p2["truncated"])
        self.assertEqual(p2["offset"], 40)
        self.assertEqual(p1["content"] + p2["content"], server.get_document_section(did, "s1")["content"])

        pg1 = server.get_document_page(did, 1, max_chars=40, offset=0)
        pg2 = server.get_document_page(did, 1, max_chars=5000, offset=40)
        self.assertTrue(pg1["truncated"])
        self.assertEqual(pg1["content"] + pg2["content"], server.get_document_page(did, 1)["content"])

        with self.assertRaises(ValueError):
            server.get_document_section(did, "s1", offset=-1)
        with self.assertRaises(ValueError):
            server.get_document_page(did, 1, offset=-1)

    def test_mcp_instructions_annotations_and_schema_descriptions(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

        async def check_meta():
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    init = await s.initialize()
                    self.assertTrue(init.instructions and "extract_document" in init.instructions)
                    tools = (await s.list_tools()).tools
                    self.assertEqual(len(tools), 13)
                    for t in tools:
                        self.assertIsNotNone(t.annotations, f"Missing annotations on {t.name}")
                        self.assertFalse(t.annotations.destructiveHint)
                        self.assertFalse(t.annotations.openWorldHint)
                        for prop_name, prop_schema in t.inputSchema.get("properties", {}).items():
                            self.assertIn("description", prop_schema, f"Missing description on {t.name}.{prop_name}")

        asyncio.run(check_meta())

    def test_streamable_http_transport_and_cli(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"HTTP server exited early: {proc.stderr.read().decode('utf-8', 'replace')}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.15)
            else:
                raise TimeoutError("Timed out waiting for streamable-http MCP port")

            async def check_http():
                url = f"http://127.0.0.1:{port}/mcp"
                async with streamable_http_client(url) as (r, w, _get_sid):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        tools = sorted(t.name for t in (await s.list_tools()).tools)
                        self.assertEqual(len(tools), 13)
                        listed = json.loads((await s.call_tool("list_documents", {})).content[0].text)
                        self.assertEqual(listed, {"count": 0, "documents": []})

            asyncio.run(check_http())
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def test_store_tmp_cleanup_concurrent_extract_and_packaged_cache_dir(self):
        bad = self.tmp / "broken.json"
        bad.write_text("{bad", encoding="utf-8")
        with self.assertRaises(json.JSONDecodeError):
            store.extract(bad)
        ex_dir = store._extracted_dir()
        if ex_dir.exists():
            self.assertEqual(list(ex_dir.glob("*.tmp")), [])

        txt = self.tmp / "concurrent.txt"
        txt.write_text("Shared document for thread concurrency check.", encoding="utf-8")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: store.extract(txt), range(6)))
        ids = {r[0]["doc_id"] for r in results}
        self.assertEqual(len(ids), 1)
        # Stray .tmp files ignored by list_docs
        (ex_dir / "stray.tmp").write_text("partial", encoding="utf-8")
        self.assertEqual(len(store.list_docs()), 1)

        # Packaged fallback path when DOC_EXTRACTOR_HOME is unset outside a repo checkout
        fake_store_file = self.tmp / "site-packages" / "store.py"
        fake_store_file.parent.mkdir(parents=True)
        fake_store_file.write_text("", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DOC_EXTRACTOR_HOME", None)
            with mock.patch.object(store, "__file__", str(fake_store_file)):
                expected = Path.home() / ".cache" / "document-context-mcp" / "extracted"
                self.assertEqual(store._extracted_dir(), expected)

    def test_compare_documents_accepts_raw_file_paths(self):
        f1 = self.tmp / "v1.md"
        f2 = self.tmp / "v2.md"
        f1.write_text("# Auth\nOld rule.\n", encoding="utf-8")
        f2.write_text("# Auth\nNew rule.\n\n# Billing\nAdded.\n", encoding="utf-8")
        cmp_res = server.compare_documents(str(f1), str(f2))
        self.assertEqual(cmp_res["added_sections"], ["Billing"])
        self.assertEqual(len(cmp_res["changed_sections"]), 1)

    def test_streamable_http_stateless_all_tools_and_concurrent_calls(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        pdf_a = self.tmp / "http_a.pdf"
        pdf_b = self.tmp / "http_b.pdf"
        import pymupdf
        for path, body in ((pdf_a, "Token auth v1."), (pdf_b, "Token auth v2 with refresh.")):
            with pymupdf.open() as d:
                p = d.new_page()
                p.insert_text((72, 72), "1 Auth", fontsize=16)
                p.insert_text((72, 100), body, fontsize=11)
                d.save(path)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")
        proc = subprocess.Popen(
            [
                sys.executable, str(ROOT / "server.py"),
                "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port), "--stateless",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"Stateless HTTP server exited early: {proc.stderr.read().decode('utf-8', 'replace')}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.15)
            else:
                raise TimeoutError("Timed out waiting for stateless streamable-http MCP port")

            async def run_all():
                url = f"http://127.0.0.1:{port}/mcp"
                async with streamable_http_client(url) as (r, w, _get_sid):
                    async with ClientSession(r, w) as s:
                        await s.initialize()
                        ra, rb = await asyncio.gather(
                            s.call_tool("extract_document", {"path": str(pdf_a)}),
                            s.call_tool("extract_document", {"path": str(pdf_b)}),
                        )
                        da = json.loads(ra.content[0].text)["doc_id"]
                        db = json.loads(rb.content[0].text)["doc_id"]

                        r_sum, r_search, r_sec, r_page, r_cmp, r_list = await asyncio.gather(
                            s.call_tool("get_document_summary", {"doc": da}),
                            s.call_tool("search_document", {"doc": da, "query": "token"}),
                            s.call_tool("get_document_section", {"doc": da, "section_id": "s1"}),
                            s.call_tool("get_document_page", {"doc": da, "page": 1}),
                            s.call_tool("compare_documents", {"doc_a": da, "doc_b": db}),
                            s.call_tool("list_documents", {}),
                        )
                        self.assertEqual(len(json.loads(r_sum.content[0].text)["summaries"]), 1)
                        self.assertEqual(json.loads(r_search.content[0].text)["results"][0]["section_id"], "s1")
                        self.assertIn("Token auth v1", json.loads(r_sec.content[0].text)["content"])
                        self.assertIn("1 Auth", json.loads(r_page.content[0].text)["content"])
                        self.assertEqual(len(json.loads(r_cmp.content[0].text)["changed_sections"]), 1)
                        self.assertEqual(json.loads(r_list.content[0].text)["count"], 2)

            asyncio.run(run_all())
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def test_large_multipage_pdf_and_pagination_stdio(self):
        import pymupdf
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        big_pdf = self.tmp / "thirty_pages.pdf"
        with pymupdf.open() as doc:
            for pno in range(1, 31):
                page = doc.new_page()
                page.insert_text((72, 72), f"Chapter {pno}", fontsize=16)
                page.insert_text((72, 100), f"Detailed specification content for module_{pno} " * 4, fontsize=11)
            doc.save(big_pdf)

        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

        async def run_big():
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    ex = json.loads((await s.call_tool("extract_document", {"path": str(big_pdf)})).content[0].text)
                    self.assertEqual(ex["page_count"], 30)
                    self.assertEqual(len(ex["sections"]), 30)
                    did = ex["doc_id"]

                    hits = json.loads((await s.call_tool("search_document", {"doc": did, "query": "module_27"})).content[0].text)
                    self.assertEqual(hits["results"][0]["section_id"], "s27")

                    c1 = json.loads((await s.call_tool("get_document_section", {"doc": did, "section_id": "s27", "max_chars": 50, "offset": 0})).content[0].text)
                    c2 = json.loads((await s.call_tool("get_document_section", {"doc": did, "section_id": "s27", "max_chars": 500, "offset": 50})).content[0].text)
                    self.assertTrue(c1["truncated"])
                    self.assertIn("module_27", c1["content"] + c2["content"])

        asyncio.run(run_big())


class AiFeaturesTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self._old_env = dict(os.environ)
        os.environ["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")
        for var in (
            "DOC_EMBEDDING_PROVIDER", "DOC_EMBEDDING_MODEL", "DOC_LLM_PROVIDER", "DOC_LLM_MODEL",
            "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST",
        ):
            os.environ.pop(var, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        self._td.cleanup()

    def test_local_ngram_semantic_and_hybrid_search(self):
        md = self.tmp / "auth.md"
        md.write_text(
            "# Authentication Rules\nUsers authenticate using biometric credentials and refresh tokens.\n\n"
            "# Billing Cycles\nMonthly invoices settle through bank transfer.\n",
            encoding="utf-8",
        )
        ex = server.extract_document(str(md), embed=True)
        did = ex["doc_id"]
        self.assertGreater(ex["total_tokens"], 0)
        self.assertTrue((store._base_dir() / "embeddings" / f"{did}.json").exists())
        # Embedding cache must not pollute list_documents()
        self.assertEqual(server.list_documents()["count"], 1)

        # Morphological query 'authenticating' matches via local-ngram semantic vectors, even when exact keyword misses
        self.assertEqual(server.search_document(did, "authenticating", mode="keyword")["results"], [])
        sem = server.search_document(did, "authenticating", mode="semantic")
        self.assertEqual(sem["embedding_provider"], "local-ngram")
        self.assertEqual(sem["results"][0]["section_id"], "s1")

        hyb = server.search_document(did, "authenticating", mode="hybrid")
        self.assertEqual(hyb["results"][0]["section_id"], "s1")
        self.assertEqual(hyb["results"][0]["match_type"], "semantic")

        with self.assertRaises(ValueError):
            server.search_document(did, "authenticating", mode="invalid")

    def test_neural_embedding_providers_and_hybrid_fallback(self):
        from document_context_mcp import ai_features

        md = self.tmp / "vecs.md"
        md.write_text("# Security\nZero trust gateway.\n\n# Cooking\nSimmer pasta sauce.\n", encoding="utf-8")
        did = server.extract_document(str(md))["doc_id"]

        def make_client_cls(handler):
            class _FakeResp:
                def __init__(self, payload):
                    self._payload = payload

                def raise_for_status(self):
                    return None

                def json(self):
                    return self._payload

            class _FakeClient:
                def __init__(self, *args, **kwargs):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def post(self, url, **kwargs):
                    return _FakeResp(handler(url, kwargs))

            return _FakeClient

        # OpenAI provider
        def openai_handler(_url, kwargs):
            inputs = kwargs["json"]["input"]
            data = []
            for idx, txt in enumerate(inputs):
                vec = [1.0, 0.0] if ("Security" in txt or "login" in txt) else [0.0, 1.0]
                data.append({"index": idx, "embedding": vec})
            return {"data": data}

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}):
            with mock.patch("httpx.Client", make_client_cls(openai_handler)):
                res = server.search_document(did, "login", mode="semantic")
                self.assertEqual(res["embedding_provider"], "openai")
                self.assertEqual(res["results"][0]["section_id"], "s1")

        # Gemini provider
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gm-test"}):
            def gemini_handler(_url, kwargs):
                embs = []
                for req in kwargs["json"]["requests"]:
                    txt = req["content"]["parts"][0]["text"]
                    embs.append({"values": [1.0, 0.0] if ("Security" in txt or "gateway" in txt) else [0.0, 1.0]})
                return {"embeddings": embs}

            with mock.patch("httpx.Client", make_client_cls(gemini_handler)):
                vecs, prov, _ = ai_features.embed_texts(["Security", "Cooking"])
                self.assertEqual(prov, "gemini")
                self.assertEqual(vecs[0], [1.0, 0.0])

        # Ollama provider + hybrid fallback when API fails
        with mock.patch.dict(os.environ, {"OLLAMA_HOST": "http://127.0.0.1:11434"}):
            def fail_handler(_url, _kwargs):
                raise ConnectionError("ollama down")

            with mock.patch("httpx.Client", make_client_cls(fail_handler)):
                hyb = server.search_document(did, "gateway", mode="hybrid")
                self.assertEqual(hyb["mode"], "keyword")
                self.assertIn("note", hyb)
                self.assertEqual(hyb["results"][0]["section_id"], "s1")

    def test_ai_summaries_cached_multi_provider_and_fallback(self):
        md = self.tmp / "sum.md"
        md.write_text("# API Design\nUse REST endpoints with bearer JWT tokens and 429 rate limiting.\n", encoding="utf-8")
        did = server.extract_document(str(md))["doc_id"]

        # Unconfigured LLM falls back cleanly to extractive
        fb = server.get_document_summary(did, ai=True)
        self.assertEqual(fb["summary_type"], "extractive")
        self.assertIn("No LLM provider configured", fb["note"])

        call_count = 0

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, **kwargs):
                nonlocal call_count
                call_count += 1

                class _R:
                    def raise_for_status(self):
                        return None

                    def json(self):
                        if "anthropic" in url:
                            return {"content": [{"type": "text", "text": "Anthropic concise summary."}]}
                        if "generativelanguage" in url:
                            return {"candidates": [{"content": {"parts": [{"text": "Gemini concise summary."}]}}]}
                        if "/api/chat" in url:
                            return {"message": {"content": "Ollama concise summary."}}
                        return {"choices": [{"message": {"content": "OpenAI concise summary."}}]}

                return _R()

        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}):
            with mock.patch("httpx.Client", _FakeClient):
                s1 = server.get_document_summary(did, ai=True)
                s2 = server.get_document_summary(did, ai=True)  # cached hit
        self.assertEqual(s1["summary_type"], "ai")
        self.assertEqual(s1["summaries"][0]["summary"], "OpenAI concise summary.")
        self.assertEqual(s2["summaries"][0]["summary"], "OpenAI concise summary.")
        self.assertEqual(call_count, 1)

        # Verify Anthropic, Gemini, Ollama formatting
        for env_patch, expected in [
            ({"ANTHROPIC_API_KEY": "ant-test"}, "Anthropic concise summary."),
            ({"GEMINI_API_KEY": "gem-test"}, "Gemini concise summary."),
            ({"OLLAMA_HOST": "http://127.0.0.1:11434"}, "Ollama concise summary."),
        ]:
            with mock.patch.dict(os.environ, env_patch):
                with mock.patch("httpx.Client", _FakeClient):
                    res = server.get_document_summary(did, ai=True)
                    self.assertEqual(res["summaries"][0]["summary"], expected)

    def test_token_usage_measurement_savings_and_reset(self):
        md = self.tmp / "long_spec.md"
        sections_txt = "\n\n".join(
            f"# Module {i}\n" + ("Detailed architecture specification sentence with configuration rules. " * 15)
            for i in range(1, 7)
        )
        md.write_text(sections_txt, encoding="utf-8")

        ex = server.extract_document(str(md))
        did = ex["doc_id"]
        self.assertGreater(ex["total_tokens"], 500)
        server.search_document(did, "module_none", mode="keyword")
        server.get_document_section(did, "s1", max_chars=200)

        u_all = server.get_token_usage()
        self.assertEqual(u_all["total_calls"], 3)
        self.assertEqual(u_all["baseline_full_tokens"], ex["total_tokens"])
        self.assertGreater(u_all["tokens_saved"], 0)
        self.assertGreater(u_all["savings_percent"], 0.0)
        self.assertIn("get_document_section", u_all["by_tool"])

        u_doc = server.get_token_usage(doc=did)
        self.assertEqual(u_doc["doc_id"], did)
        self.assertEqual(u_doc["calls"], 3)

        u_reset = server.get_token_usage(reset=True)
        self.assertTrue(u_reset["reset"])
        self.assertEqual(u_reset["total_calls"], 0)

    def test_mcp_stdio_all_new_features(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        md = self.tmp / "mcp_next.md"
        md.write_text(
            "# Auth Flow\nUsers authenticate with hardware security keys.\n\n"
            "# Retention\nAudit logs are retained for 90 days.\n" + ("Archive policy details. " * 40),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

        async def run_new():
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    ex = json.loads((await s.call_tool("extract_document", {"path": str(md), "embed": True})).content[0].text)
                    did = ex["doc_id"]
                    self.assertGreater(ex["total_tokens"], 50)

                    sem = json.loads((await s.call_tool("search_document", {"doc": did, "query": "authenticating", "mode": "semantic"})).content[0].text)
                    self.assertEqual(sem["results"][0]["section_id"], "s1")

                    ai_fb = json.loads((await s.call_tool("get_document_summary", {"doc": did, "ai": True})).content[0].text)
                    self.assertEqual(ai_fb["summary_type"], "extractive")

                    usage = json.loads((await s.call_tool("get_token_usage", {"doc": did})).content[0].text)
                    self.assertEqual(usage["calls"], 3)
                    self.assertGreater(usage["baseline_full_tokens"], 50)

        asyncio.run(run_new())

    def test_extract_folder_batch_filtering_and_errors(self):
        docs_dir = self.tmp / "docs"
        sub_dir = docs_dir / "nested"
        skip_dir = docs_dir / ".git"
        cache_dir = docs_dir / "storage"
        sub_dir.mkdir(parents=True)
        skip_dir.mkdir(parents=True)
        cache_dir.mkdir(parents=True)

        (docs_dir / "a.md").write_text("# Alpha\nKubernetes deployment architecture.", encoding="utf-8")
        (sub_dir / "b.txt").write_text("Database migration checklist.", encoding="utf-8")
        (sub_dir / "bad.json").write_text("{corrupt", encoding="utf-8")
        (skip_dir / "ignored.md").write_text("# Secret\nShould be skipped.", encoding="utf-8")
        (cache_dir / "ignored2.md").write_text("# Storage\nShould be skipped.", encoding="utf-8")

        res = server.extract_folder(str(docs_dir), embed=True)
        self.assertEqual(res["processed_count"], 2)
        self.assertEqual(res["error_count"], 1)
        self.assertEqual(res["total_matching"], 3)
        self.assertFalse(res["truncated"])
        names = {d["filename"] for d in res["documents"]}
        self.assertEqual(names, {"a.md", "b.txt"})
        self.assertTrue(res["errors"][0]["path"].endswith("bad.json"))

        # Non-recursive + extension filter + max_files truncation
        (docs_dir / "c.md").write_text("# Gamma\nExtra doc.", encoding="utf-8")
        res_filt = server.extract_folder(str(docs_dir), recursive=False, extensions=["md"], max_files=1)
        self.assertEqual(res_filt["processed_count"], 1)
        self.assertEqual(res_filt["total_matching"], 2)
        self.assertTrue(res_filt["truncated"])

        with self.assertRaises(NotADirectoryError):
            server.extract_folder(str(docs_dir / "a.md"))
        with self.assertRaises(FileNotFoundError):
            server.extract_folder(str(self.tmp / "missing_dir"))
        with self.assertRaises(ValueError):
            server.extract_folder(str(docs_dir), extensions=["exe"])

    def test_search_all_documents_global_and_scoped(self):
        # Empty cache returns clean empty result
        empty = server.search_all_documents("anything")
        self.assertEqual(empty["searched_docs"], 0)
        self.assertEqual(empty["results"], [])

        d1 = self.tmp / "auth.md"
        d2 = self.tmp / "payments.md"
        d1.write_text("# Overview\nUsers authenticate with hardware passkeys and OAuth.", encoding="utf-8")
        d2.write_text("# Overview\nPayments retry failed UPI settlements automatically.", encoding="utf-8")
        id1 = server.extract_document(str(d1))["doc_id"]
        id2 = server.extract_document(str(d2))["doc_id"]

        # Both docs have section id 's1' titled 'Overview'; results must distinguish doc_id and filename cleanly
        hits_all = server.search_all_documents("passkeys", mode="hybrid")
        self.assertEqual(hits_all["searched_docs"], 2)
        self.assertEqual(hits_all["results"][0]["doc_id"], id1)
        self.assertEqual(hits_all["results"][0]["filename"], "auth.md")

        # Morphological semantic search across all docs
        sem_all = server.search_all_documents("authenticating", mode="semantic")
        self.assertEqual(sem_all["results"][0]["doc_id"], id1)

        # Scoped search to payments doc only
        scoped = server.search_all_documents("Overview", docs=[id2], mode="keyword")
        self.assertEqual(scoped["searched_docs"], 1)
        self.assertEqual(scoped["results"][0]["doc_id"], id2)

    def test_mcp_resources_and_prompts_stdio(self):
        import pymupdf
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        pdf_path = self.tmp / "guide.pdf"
        with pymupdf.open() as doc:
            p1 = doc.new_page()
            p1.insert_text((72, 72), "1 Setup Guide", fontsize=16)
            p1.insert_text((72, 100), "Install dependencies first.", fontsize=11)
            doc.save(pdf_path)

        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

        async def run_rp():
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    ex = json.loads((await s.call_tool("extract_document", {"path": str(pdf_path)})).content[0].text)
                    did = ex["doc_id"]

                    res_uris = {str(item.uri) for item in (await s.list_resources()).resources}
                    self.assertIn("doc://documents", res_uris)
                    self.assertIn("doc://usage", res_uris)

                    tpl_uris = {t.uriTemplate for t in (await s.list_resource_templates()).resourceTemplates}
                    self.assertIn("doc://{doc_id}/outline", tpl_uris)
                    self.assertIn("doc://{doc_id}/section/{section_id}", tpl_uris)
                    self.assertIn("doc://{doc_id}/page/{page}", tpl_uris)

                    docs_json = json.loads((await s.read_resource("doc://documents")).contents[0].text)
                    self.assertEqual(docs_json["count"], 1)

                    usage_json = json.loads((await s.read_resource("doc://usage")).contents[0].text)
                    self.assertEqual(usage_json["total_calls"], 1)

                    outline_json = json.loads((await s.read_resource(f"doc://{did}/outline")).contents[0].text)
                    self.assertEqual(outline_json["filename"], "guide.pdf")

                    # Read by URL-encoded section title and by page number
                    sec_md = (await s.read_resource(f"doc://{did}/section/1%20Setup%20Guide")).contents[0].text
                    self.assertIn("Install dependencies first.", sec_md)
                    pg_txt = (await s.read_resource(f"doc://{did}/page/1")).contents[0].text
                    self.assertIn("1 Setup Guide", pg_txt)

                    prompts = {p.name for p in (await s.list_prompts()).prompts}
                    self.assertEqual(prompts, {"analyze_document", "inspect_screenshot", "compare_versions", "search_knowledge_base"})

                    p_an = await s.get_prompt("analyze_document", {"path": str(pdf_path), "focus": "setup"})
                    self.assertIn("setup", p_an.messages[0].content.text)
                    p_img = await s.get_prompt("inspect_screenshot", {"path": str(pdf_path), "focus": "red card"})
                    self.assertIn("inspect_image", p_img.messages[0].content.text)
                    p_cmp = await s.get_prompt("compare_versions", {"doc_a": "v1.pdf", "doc_b": "v2.pdf"})
                    self.assertIn("compare_documents", p_cmp.messages[0].content.text)
                    p_kb = await s.get_prompt("search_knowledge_base", {"question": "auth", "folder": str(self.tmp)})
                    self.assertIn("extract_folder", p_kb.messages[0].content.text)

        asyncio.run(run_rp())

    def test_inspect_image_screenshot_colors_crop_resize_and_pdf_page(self):
        import pymupdf
        from PIL import Image

        shot_path = self.tmp / "mobile_ui.png"
        with Image.new("RGB", (400, 800), color=(25, 118, 210)) as im:
            for y in range(400, 800):
                for x in range(400):
                    im.putpixel((x, y), (211, 47, 47))
            im.save(shot_path)

        outline = server.extract_document(str(shot_path))
        self.assertEqual(outline["image"]["width"], 400)
        self.assertEqual(outline["image"]["height"], 800)
        self.assertEqual(outline["image"]["orientation"], "portrait")
        self.assertTrue(outline["image"]["dominant_colors"])

        # Crop normalized bottom half (red alert card region)
        cropped = server.inspect_image(str(shot_path), crop="0.0,0.5,1.0,0.5", max_dim=0)
        self.assertEqual(len(cropped), 2)
        c_meta = json.loads(cropped[0].text)
        self.assertEqual(c_meta["width"], 400)
        self.assertEqual(c_meta["height"], 400)
        self.assertEqual(c_meta["dominant_colors"], ["#d32f2f"])
        self.assertEqual(cropped[1].mimeType, "image/png")

        # Downscale wide image + include_image=False
        wide_path = self.tmp / "wide.jpg"
        with Image.new("RGB", (1600, 800), color=(30, 140, 60)) as wim:
            wim.save(wide_path, format="JPEG")
        resized = server.inspect_image(str(wide_path), max_dim=200)
        r_meta = json.loads(resized[0].text)
        self.assertEqual((r_meta["delivered_width"], r_meta["delivered_height"]), (200, 100))
        self.assertEqual(resized[1].mimeType, "image/jpeg")

        no_img = server.inspect_image(str(wide_path), include_image=False)
        self.assertEqual(len(no_img), 1)
        self.assertFalse(json.loads(no_img[0].text)["image_returned"])

        # Render PDF page 2 as screenshot/diagram image
        pdf_path = self.tmp / "slides.pdf"
        with pymupdf.open() as doc:
            doc.new_page().insert_text((72, 72), "Page One", fontsize=16)
            doc.new_page().insert_text((72, 72), "Page Two Diagram", fontsize=16)
            doc.save(pdf_path)
        pdf_view = server.inspect_image(str(pdf_path), page=2, max_dim=600)
        self.assertEqual(len(pdf_view), 2)
        p_meta = json.loads(pdf_view[0].text)
        self.assertEqual(p_meta["page"], 2)
        self.assertEqual(pdf_view[1].mimeType, "image/png")

        with self.assertRaises(ValueError):
            server.inspect_image(str(pdf_path), page=9)
        with self.assertRaises(ValueError):
            server.inspect_image(str(shot_path), crop="bad")

    def test_inspect_image_ocr_boxes_and_ai_vision_mocked(self):
        from PIL import Image

        shot = self.tmp / "trip_summary.png"
        with Image.new("RGB", (300, 200), color="white") as im:
            im.save(shot)

        fake_pt = mock.MagicMock()
        fake_pt.pytesseract.tesseract_cmd = "tesseract"
        fake_pt.Output.DICT = "dict"
        fake_pt.image_to_string.return_value = "19 Boarded\nNot got off"
        fake_pt.image_to_data.return_value = {
            "text": ["19", "Boarded", "", "Not", "got", "off"],
            "block_num": [1, 1, 1, 2, 2, 2],
            "par_num": [1, 1, 1, 1, 1, 1],
            "line_num": [1, 1, 1, 1, 1, 1],
            "left": [10, 35, 0, 12, 50, 82],
            "top": [20, 20, 0, 90, 90, 90],
            "width": [20, 60, 0, 32, 28, 25],
            "height": [14, 14, 0, 14, 14, 14],
            "conf": ["95", "92", "-1", "91", "89", "90"],
        }

        with mock.patch.dict(sys.modules, {"pytesseract": fake_pt}):
            fb = server.inspect_image(str(shot), ai_vision=True)
        fb_meta = json.loads(fb[0].text)
        self.assertEqual(fb_meta["ocr_line_count"], 2)
        self.assertEqual(fb_meta["ocr_lines"][0]["text"], "19 Boarded")
        self.assertEqual(fb_meta["ocr_lines"][0]["bbox"], [10, 20, 85, 14])
        self.assertIn("No external vision LLM configured", fb_meta["vision_note"])

        class _FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, **kwargs):
                class _R:
                    def raise_for_status(self):
                        return None

                    def json(self):
                        if "anthropic" in url:
                            return {"content": [{"type": "text", "text": "Anthropic screenshot analysis."}]}
                        if "generativelanguage" in url:
                            return {"candidates": [{"content": {"parts": [{"text": "Gemini screenshot analysis."}]}}]}
                        if "/api/chat" in url:
                            return {"message": {"content": "Ollama screenshot analysis."}}
                        return {"choices": [{"message": {"content": "OpenAI screenshot analysis."}}]}

                return _R()

        for env_patch, expected in [
            ({"OPENAI_API_KEY": "sk-test"}, "OpenAI screenshot analysis."),
            ({"ANTHROPIC_API_KEY": "ant-test"}, "Anthropic screenshot analysis."),
            ({"GEMINI_API_KEY": "gem-test"}, "Gemini screenshot analysis."),
            ({"OLLAMA_HOST": "http://127.0.0.1:11434"}, "Ollama screenshot analysis."),
        ]:
            with mock.patch.dict(os.environ, env_patch):
                with mock.patch("httpx.Client", _FakeClient):
                    res = server.inspect_image(str(shot), prompt="Check cards", include_image=False, ai_vision=True)
            self.assertEqual(len(res), 1)
            meta = json.loads(res[0].text)
            self.assertEqual(meta["vision_analysis"], expected)

    def test_inspect_image_mcp_stdio(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from PIL import Image

        shot = self.tmp / "device_screen.png"
        with Image.new("RGB", (320, 640), color=(211, 47, 47)) as im:
            im.save(shot)
        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(self.tmp / "storage")

        async def run_img():
            params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    res = await s.call_tool("inspect_image", {"target": str(shot)})
                    self.assertFalse(res.isError)
                    self.assertEqual(len(res.content), 2)
                    self.assertEqual(res.content[0].type, "text")
                    self.assertEqual(res.content[1].type, "image")
                    meta = json.loads(res.content[0].text)
                    self.assertEqual((meta["width"], meta["height"]), (320, 640))
                    raw = base64.b64decode(res.content[1].data)
                    with Image.open(io.BytesIO(raw)) as decoded:
                        self.assertEqual((decoded.width, decoded.height), (320, 640))

        asyncio.run(run_img())

    def test_extract_inline_base64_text_mime_and_extensionless_magic(self):
        import docx
        import pymupdf
        from pptx import Presentation

        # 1. Base64 PPTX with NO filename and NO mime_type -> sniffed via zip entries
        prs = Presentation()
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = "MCP Deck"
        s.placeholders[1].text = "Monorepo governance rules."
        pptx_buf = io.BytesIO()
        prs.save(pptx_buf)
        res_pptx = server.extract_inline(base64.b64encode(pptx_buf.getvalue()).decode("ascii"))
        self.assertEqual(res_pptx["type"], "pptx")
        self.assertEqual(res_pptx["sections"][0]["title"], "Slide 1: MCP Deck")

        # 2. Data URI PDF -> sniffed & inspectable by page
        pdf_path = self.tmp / "src.pdf"
        with pymupdf.open() as d:
            p = d.new_page()
            p.insert_text((72, 72), "1 Inline PDF", fontsize=16)
            p.insert_text((72, 100), "Decoded directly from base64.", fontsize=11)
            d.save(pdf_path)
        data_uri = "data:application/pdf;base64," + base64.b64encode(pdf_path.read_bytes()).decode("ascii")
        res_pdf = server.extract_inline(data_uri, filename="deck_attachment")
        self.assertEqual(res_pdf["type"], "pdf")
        self.assertIn("Decoded directly from base64.", server.get_document_page(res_pdf["doc_id"], 1)["content"])

        # 3. Inline text Markdown & JSON
        res_md = server.extract_inline("# Topic\nAttached markdown notes.", encoding="text", filename="notes.md")
        self.assertEqual(res_md["type"], "md")
        self.assertEqual(res_md["sections"][0]["title"], "Topic")

        res_json = server.extract_inline('{"service": "auth", "ttl": 300}', encoding="text")
        self.assertEqual(res_json["type"], "json")

        # 4. Extensionless DOCX file on disk (like UI media uploads)
        d_doc = docx.Document()
        d_doc.add_heading("Design Tokens", 1)
        d_doc.add_paragraph("Primary brand teal.")
        blob_path = self.tmp / "media_1796117778362"
        d_doc.save(blob_path)
        res_blob = server.extract_document(str(blob_path))
        self.assertEqual(res_blob["type"], "docx")
        self.assertEqual(res_blob["sections"][0]["title"], "Design Tokens")

        with self.assertRaises(ValueError):
            server.extract_inline("!!!not-base64!!!", encoding="base64")
        with self.assertRaises(ValueError):
            server.extract_inline("abc", encoding="hex")

    def test_path_home_fallback_and_extension_alias(self):
        import docx

        fake_home = self.tmp / "fake_home"
        dl = fake_home / "Downloads"
        dl.mkdir(parents=True)
        real_docx = dl / "SMS Design Spec.docx"
        d = docx.Document()
        d.add_heading("Palette", 1)
        d.add_paragraph("Brand color tokens.")
        d.save(real_docx)

        with mock.patch("pathlib.Path.home", return_value=fake_home):
            # Relative path under ~/Downloads with .word typo resolves cleanly to .docx
            res = server.extract_document(os.path.join("Downloads", "SMS Design Spec.word"))
        self.assertEqual(res["filename"], "SMS Design Spec.docx")
        self.assertEqual(res["sections"][0]["title"], "Palette")

    def test_summary_pagination_compact_outline_and_batch_sections(self):
        # 85-section document (similar to large specs)
        md_path = self.tmp / "big_spec.md"
        md_text = "\n\n".join(
            f"# Section {i}\n" + ("Design rule description sentence with tokens and guidelines. " * 4)
            for i in range(1, 86)
        )
        md_path.write_text(md_text, encoding="utf-8")

        ex = server.extract_document(str(md_path))
        did = ex["doc_id"]
        self.assertEqual(len(ex["sections"]), 85)
        self.assertTrue(all(len(s["keywords"]) <= 3 for s in ex["sections"]))

        # Default summary call caps tokens/sections instead of dumping all 85 sections
        s_page1 = server.get_document_summary(did)
        self.assertTrue(s_page1["truncated"])
        self.assertEqual(s_page1["total_sections"], 85)
        self.assertEqual(s_page1["offset"], 0)
        self.assertLessEqual(len(s_page1["summaries"]), 25)

        s_page2 = server.get_document_summary(did, offset=s_page1["next_offset"], limit=10)
        self.assertEqual(s_page2["summaries"][0]["id"], f"s{s_page1['next_offset'] + 1}")

        # Batch fetch multiple sections in a single round-trip
        batch = server.get_document_sections(did, ["s1", "s42", "s85"], max_chars=5000)
        self.assertEqual([x["id"] for x in batch["sections"]], ["s1", "s42", "s85"])
        self.assertFalse(batch["truncated"])

        batch_tight = server.get_document_sections(did, ["s1", "s2", "s3"], max_chars=120)
        self.assertTrue(batch_tight["truncated"])
        self.assertLessEqual(batch_tight["returned_chars"], 120)

        # Efficiency tip appears when delivered tokens exceed doc baseline
        small_md = self.tmp / "tiny.md"
        small_md.write_text("# Tiny\nOne line.", encoding="utf-8")
        small_id = server.extract_document(str(small_md))["doc_id"]
        server.get_document_summary(small_id)
        usage_tiny = server.get_token_usage(doc=small_id)
        self.assertIn("efficiency_tip", usage_tiny)


if __name__ == "__main__":
    unittest.main()
