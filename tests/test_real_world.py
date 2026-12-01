"""Real-world end-to-end MCP scenario tests (large specs, attachments, UI screenshots, multi-doc KB, repo docs)."""
import asyncio
import base64
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _near_color(hex_colors, rgb, tol=16):
    """True if any '#rrggbb' in hex_colors is within tol per channel of rgb.

    _dominant_colors() thumbnails then median-cut quantizes, so the reported hex is a
    cluster average that shifts slightly with Pillow's resampling/quantizer version.
    """
    for h in hex_colors or ():
        h = h.lstrip("#")
        if len(h) != 6:
            continue
        got = tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
        if max(abs(a - b) for a, b in zip(got, rgb)) <= tol:
            return True
    return False


def _build_large_design_spec(path: Path):
    """Create an 84-section (~12k+ token) DOCX design & API specification."""
    import docx

    doc = docx.Document()
    doc.add_paragraph("Mobile App Design & Architecture Specification", style="Title")
    doc.add_paragraph("Unified Parent & Teacher Flutter application specification.")
    for i in range(1, 84):
        if i == 12:
            doc.add_heading("Webhook Signature Verification", 1)
            doc.add_paragraph(
                "All inbound webhooks must verify HMAC-SHA256 using X-Signature-256 and reject timestamps older than 300 seconds."
            )
            tbl = doc.add_table(rows=3, cols=3)
            for r_i, row in enumerate([("Header", "Format", "Required"), ("X-Signature-256", "sha256=<hex>", "Yes"), ("X-Timestamp", "unix_epoch", "Yes")]):
                for c_i, val in enumerate(row):
                    tbl.cell(r_i, c_i).text = val
        elif i == 59:
            doc.add_heading("Trip Attendance & Dropout Rules", 1)
            doc.add_paragraph(
                "Morning pickup transitions students from Waiting to Boarded; ending a trip with unboarded/undropped riders surfaces the red Not-got-off alert card and Call Parent action."
            )
        else:
            doc.add_heading(f"Component Specification {i}", 1)
            doc.add_paragraph(
                (f"Section {i} defines layout spacing, Semantics accessibility labels, localization keys, "
                 "controller loading state wiring, and token-backed theme rules for mobile screens. ") * 6
            )
    doc.save(path)


def _build_project_docs(folder: Path):
    """Create a realistic mixed-format project documentation folder."""
    import openpyxl
    import pymupdf
    from pptx import Presentation

    # 1. Versioned 12-page PDFs (PRD v1 and v2)
    topics = [
        ("Executive Summary", "Unified transport and attendance platform for schools."),
        ("Authentication", "Phone OTP login with JWT access and refresh token rotation."),
        ("Parent Dashboard", "Displays live bus ETA, child boarding status, and alerts."),
        ("Driver Trip Console", "Supports start trip, board student, drop student, and SOS."),
        ("Incident Alerts", "Triggers push notifications when a student has not got off."),
        ("Notifications", "Firebase Cloud Messaging with SMS fallback after 45 seconds."),
        ("Geofencing", "200-meter stop arrival radius triggers automated arrival events."),
        ("Offline Queue", "Stores scan events in SQLite and replays in FIFO order on reconnect."),
        ("Reporting", "Exports monthly attendance and route punctuality summaries to CSV."),
        ("Security Controls", "Role-based tenant isolation and encrypted local storage."),
        ("Observability", "Structured error telemetry and latency histograms per route."),
        ("Rollout Plan", "Phased pilot across 3 campuses before full production launch."),
    ]
    for ver, path in ((1, folder / "prd_v1.pdf"), (2, folder / "prd_v2.pdf")):
        with pymupdf.open() as pdf:
            for idx, (title, blurb) in enumerate(topics, 1):
                p = pdf.new_page()
                p.insert_text((72, 72), f"{idx}. {title}", fontsize=18)
                body = blurb
                if ver == 2 and title == "Incident Alerts":
                    body = "Triggers urgent red alert card, Call Parent button, and supervisor SMS escalation when a student has not got off at trip end."
                y = 104
                for ln in range(8):
                    p.insert_text((72, y), f"[{title} #{ln + 1}] {body} Acceptance criteria verified before release.", fontsize=10)
                    y += 16
            pdf.save(path)

    # 2. Multi-sheet QA Matrix (.xlsx)
    wb = openpyxl.Workbook()
    for s_idx, sheet_name in enumerate(("Smoke_Cases", "Trip_Flows", "Regression")):
        ws = wb.active if s_idx == 0 else wb.create_sheet(sheet_name)
        ws.title = sheet_name
        ws.append(["id", "feature", "expected", "status"])
        for r in range(1, 61):
            exp = "Red Not-got-off card visible with Call Parent button" if (sheet_name == "Trip_Flows" and r == 14) else f"Behavior {r} passes"
            ws.append([f"{sheet_name[:2]}-{r:02d}", f"Flow_{r}", exp, "PASS"])
    wb.save(folder / "qa_matrix.xlsx")
    wb.close()

    # 3. Presentation deck (.pptx) with table & speaker notes
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "MCP Adoption Plan"
    s1.placeholders[1].text = "Use progressive document extraction and scoped tools to cut context tokens."
    s1.notes_slide.notes_text_frame.text = "Remind team to call search_document before full section reads."
    prs.save(folder / "team_briefing.pptx")

    # 4. Runbook Markdown with code fences
    (folder / "deploy_runbook.md").write_text(
        "# Release Checklist\nRun unit tests and smoke checks.\n```bash\n# Ignored bash comment\npython -m unittest\n```\n"
        "## Rollback Procedure\nRevert deployment tag and drain Kafka consumer groups cleanly.\n",
        encoding="utf-8",
    )

    # 5. JSON API schema
    (folder / "api_limits.json").write_text(
        json.dumps({"rate_limit_rpm": 240, "burst": 40, "retry_backoff_ms": [250, 500, 1000]}, indent=2),
        encoding="utf-8",
    )


def _build_mobile_ui_screenshot(path: Path):
    """Create a 1080x2400 Android-style UI screenshot with header, green card, and bottom red alert card."""
    from PIL import Image, ImageDraw

    with Image.new("RGB", (1080, 2400), color=(248, 249, 250)) as im:
        draw = ImageDraw.Draw(im)
        # Top purple/teal app bar
        draw.rectangle((0, 0, 1080, 180), fill=(15, 110, 92))
        # Green summary card ("19 Boarded / 19 Dropped")
        draw.rectangle((60, 240, 1020, 900), fill=(46, 125, 50))
        # Bottom red alert card ("Not got off" + "Call parent")
        draw.rectangle((60, 1500, 1020, 2240), fill=(211, 47, 47))
        im.save(path, format="PNG")


class RealWorldScenarioTests(unittest.TestCase):
    def test_real_world_end_to_end_workflows_over_mcp_stdio(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from PIL import Image

        tmp = Path(tempfile.mkdtemp())
        try:
            env = dict(os.environ)
            env["DOC_EXTRACTOR_HOME"] = str(tmp / "storage")
            # Keep the run hermetic: an inherited OPENAI_API_KEY/GEMINI_API_KEY/OLLAMA_HOST would make
            # embed=True and every hybrid search POST these fixtures to a live provider (real cost,
            # network dependency, and non-deterministic ranking vs. the local-ngram scores asserted below).
            for _var in (
                "DOC_EMBEDDING_PROVIDER", "DOC_EMBEDDING_MODEL", "DOC_LLM_PROVIDER", "DOC_LLM_MODEL",
                "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OLLAMA_HOST",
            ):
                env.pop(_var, None)

            large_docx = tmp / "mobile_design_spec.docx"
            _build_large_design_spec(large_docx)

            docs_dir = tmp / "project_docs"
            docs_dir.mkdir()
            _build_project_docs(docs_dir)

            screenshot = tmp / "evening_trip_screen.png"
            _build_mobile_ui_screenshot(screenshot)

            # Extensionless attachment on disk + inline base64 PPTX attachment
            extless_upload = tmp / "media_upload_blob"
            shutil.copy2(docs_dir / "team_briefing.pptx", extless_upload)
            inline_pptx_b64 = base64.b64encode((docs_dir / "team_briefing.pptx").read_bytes()).decode("ascii")

            async def run_scenarios():
                params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
                async with stdio_client(params) as (r, w):
                    async with ClientSession(r, w) as s:
                        await s.initialize()

                        async def call_json(name, args):
                            res = await s.call_tool(name, args)
                            self.assertFalse(res.isError, f"{name} failed: {res.content}")
                            return json.loads(res.content[0].text)

                        ms_s1 = 0.0

                        # Scenario 1: Large 84-section DOCX targeted Q&A (avoiding -18% summary bloat)
                        with self.subTest(scenario="1-large-docx-targeted-qa"):
                            t0 = time.perf_counter()
                            ex_spec = await call_json("extract_document", {"path": str(large_docx)})
                            self.assertGreater(ex_spec["total_tokens"], 8000)
                            self.assertEqual(len(ex_spec["sections"]), 84)
                            # kw_limit drops to 3 for >20-section docs, but keywords must still be produced.
                            self.assertTrue(all(1 <= len(sec["keywords"]) <= 3 for sec in ex_spec["sections"]))

                            # Summary pagination protects context budget on 84-section doc
                            sum_spec = await call_json("get_document_summary", {"doc": ex_spec["doc_id"]})
                            self.assertTrue(sum_spec["truncated"])
                            self.assertEqual(sum_spec["total_sections"], 84)

                            # Targeted hybrid search + batch multi-section fetch
                            hits = await call_json("search_document", {"doc": ex_spec["doc_id"], "query": "HMAC webhook signature and red Not got off alert", "top_k": 3})
                            hit_by_title = {h["title"]: h["section_id"] for h in hits["results"]}
                            self.assertIn("Webhook Signature Verification", hit_by_title)
                            self.assertIn("Trip Attendance & Dropout Rules", hit_by_title)
                            target_ids = [hit_by_title["Webhook Signature Verification"], hit_by_title["Trip Attendance & Dropout Rules"]]
                            batch = await call_json("get_document_sections", {"doc": ex_spec["doc_id"], "section_ids": target_ids})
                            joined_text = "\n".join(x["content"] for x in batch["sections"])
                            self.assertIn("X-Signature-256", joined_text)
                            self.assertIn("Call Parent", joined_text)
                            ms_s1 = (time.perf_counter() - t0) * 1000.0

                        # Scenario 2: Directly attached base64 + extensionless upload
                        with self.subTest(scenario="2-inline-and-extensionless-attachments"):
                            inl = await call_json("extract_inline", {"data": inline_pptx_b64, "encoding": "base64", "filename": "chat_deck.pptx"})
                            self.assertEqual(inl["type"], "pptx")
                            self.assertIn("MCP Adoption Plan", inl["sections"][0]["title"])

                            blob = await call_json("extract_document", {"path": str(extless_upload)})
                            self.assertEqual(blob["type"], "pptx")

                        # Scenario 3: Android UI screenshot inspection + crop zoom on red card
                        with self.subTest(scenario="3-screenshot-inspection"):
                            shot_res = await s.call_tool("inspect_image", {"target": str(screenshot), "crop": "0.0,0.6,1.0,0.4", "max_dim": 800})
                            self.assertFalse(shot_res.isError)
                            self.assertEqual(len(shot_res.content), 2)
                            shot_meta = json.loads(shot_res.content[0].text)
                            self.assertEqual((shot_meta["original_width"], shot_meta["original_height"]), (1080, 2400))
                            self.assertTrue(
                                _near_color(shot_meta["dominant_colors"], (211, 47, 47)),
                                f"red alert card not among dominant colors: {shot_meta['dominant_colors']}",
                            )
                            self.assertLessEqual(max(shot_meta["delivered_width"], shot_meta["delivered_height"]), 800)
                            with Image.open(io.BytesIO(base64.b64decode(shot_res.content[1].data))) as cropped_im:
                                self.assertEqual((cropped_im.width, cropped_im.height), (shot_meta["delivered_width"], shot_meta["delivered_height"]))

                        # Scenario 4: Mixed-format project folder + cross-doc search + version diff
                        with self.subTest(scenario="4-multi-doc-kb-and-version-diff"):
                            folder_res = await call_json("extract_folder", {"folder": str(docs_dir), "embed": True})
                            self.assertEqual(folder_res["processed_count"], 6)
                            self.assertEqual(folder_res["error_count"], 0)

                            kb_hits = await call_json("search_all_documents", {"query": "FIFO offline SQLite replay", "top_k": 3})
                            top_hit = kb_hits["results"][0]
                            # prd_v1 and prd_v2 share a byte-identical "Offline Queue" section, so their scores
                            # tie exactly; which one sorts first is an implementation detail, not behaviour.
                            self.assertIn(top_hit["filename"], {"prd_v1.pdf", "prd_v2.pdf"})
                            self.assertIn("Offline Queue", top_hit["title"])

                            diff = await call_json("compare_documents", {"doc_a": "prd_v1.pdf", "doc_b": "prd_v2.pdf"})
                            self.assertEqual(len(diff["changed_sections"]), 1)
                            self.assertEqual(diff["changed_sections"][0]["title"], "5. Incident Alerts")

                        # Scenario 5: Real repo docs search
                        with self.subTest(scenario="5-repo-markdown-search"):
                            repo_res = await call_json("extract_folder", {"folder": str(ROOT), "recursive": True, "extensions": ["md"]})
                            self.assertGreaterEqual(repo_res["processed_count"], 2)
                            # Scope to whatever Markdown the repo actually ships, so moving/renaming a doc
                            # does not turn into an "Unknown document" tool error here.
                            repo_docs = [d["filename"] for d in repo_res["documents"]]
                            self.assertIn("README.md", repo_docs)
                            repo_hits = await call_json("search_all_documents", {"query": "MCP server document extraction tools", "docs": repo_docs})
                            self.assertTrue(repo_hits["results"])

                        # Final token-usage check across the whole real-world workflow
                        usage = await call_json("get_token_usage", {})
                        self.assertGreater(usage["baseline_full_tokens"], usage["tokens_delivered"])
                        self.assertGreater(usage["tokens_saved"], 0)
                        print(
                            f"\n[Real-World Scenario Summary] "
                            f"spec_84_ms={ms_s1:.0f}ms, "
                            f"baseline={usage['baseline_full_tokens']} tokens, "
                            f"delivered={usage['tokens_delivered']} tokens, "
                            f"saved={usage['tokens_saved']} ({usage['savings_percent']}%)"
                        )

            asyncio.run(run_scenarios())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
