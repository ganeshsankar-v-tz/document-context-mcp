"""Unit tests covering extraction, mocked OCR, sectioning, search, comparison, store, server, and MCP stdio."""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import extractors
import processing
import server
import store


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

    def test_pdf_unmatched_toc_heuristic_headings_and_blank_page_no_ocr(self):
        import pymupdf

        toc_pdf = self.tmp / "unmatched_toc.pdf"
        with pymupdf.open() as doc:
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Actual line without matching title.", fontsize=11)
            p2 = doc.new_page()  # blank page
            doc.set_toc([[1, "Bookmark Only", 1]])
            doc.save(toc_pdf)

        with mock.patch("extractors._ocr", return_value=None):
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
        with mock.patch("extractors._ocr", side_effect=lambda _img: next(ocr_outputs)):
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
        with mock.patch("extractors._ocr", return_value=None):
            res = extractors.extract_file(png_path)
        self.assertEqual(res["metadata"]["width"], 120)
        self.assertEqual(res["metadata"]["height"], 80)
        self.assertTrue(any("AI vision" in n for n in res["notes"]))

        for ext in (".jpg", ".webp", ".bmp", ".tiff"):
            img_path = self.tmp / f"sample{ext}"
            with Image.new("RGB", (64, 48), color="black") as im:
                im.save(img_path)
            with mock.patch("extractors._ocr", return_value=f"Detected {ext}"):
                res_ocr = extractors.extract_file(img_path)
            self.assertEqual(res_ocr["notes"], [])
            self.assertEqual(res_ocr["pages"][1], f"Detected {ext}")

    def test_unsupported_file_type_raises(self):
        bad = self.tmp / "archive.zip"
        bad.write_bytes(b"PK")
        with self.assertRaises(ValueError):
            extractors.extract_file(bad)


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


if __name__ == "__main__":
    unittest.main()
