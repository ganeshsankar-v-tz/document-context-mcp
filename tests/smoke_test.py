"""Creates sample files, then calls the MCP server over stdio like a coding agent would."""
import asyncio
import base64
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def make_pdf(path, login_text="The application supports email login with JWT authentication."):
    import pymupdf
    with pymupdf.open() as d:
        p = d.new_page()
        y = 72
        for text, size in [("1 Login Module", 18), (login_text, 11), ("Users reset passwords by email OTP.", 11),
                           ("2 Payment Module", 18), ("Payments use UPI and card gateways with retry rules.", 11)]:
            p.insert_text((72, y), text, fontsize=size)
            y += size + 14
        p2 = d.new_page()
        p2.insert_text((72, 72), "3 Reports", fontsize=18)
        p2.insert_text((72, 100), "Monthly delivery reports are exported as PDF.", fontsize=11)
        d.save(path)


def make_others(tmp):
    import docx
    import openpyxl
    from pptx import Presentation
    d = docx.Document()
    d.add_heading("Auth Spec", 1)
    d.add_paragraph("Tokens expire after 30 minutes.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Endpoint"
    t.cell(0, 1).text = "Method"
    t.cell(1, 0).text = "/login"
    t.cell(1, 1).text = "POST"
    d.save(tmp / "spec.docx")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Users"
    ws.append(["id", "name"])
    ws.append([1, "Asha"])
    wb.save(tmp / "data.xlsx")

    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "Roadmap"
    s.placeholders[1].text = "Phase 1: extractor"
    prs.save(tmp / "deck.pptx")

    from PIL import Image
    with Image.new("RGB", (240, 120), color=(211, 47, 47)) as im:
        im.save(tmp / "screen.png")


async def main():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tmp = Path(tempfile.mkdtemp())
    try:
        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(tmp / "storage")
        make_pdf(tmp / "req.pdf")
        make_pdf(tmp / "req_v2.pdf", "Login now supports biometric login and JWT refresh tokens.")
        make_others(tmp)
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = sorted(t.name for t in (await s.list_tools()).tools)
                print("TOOLS:", tools)
                assert len(tools) == 13

                async def call(name, args):
                    return await s.call_tool(name, args)

                def out(res):
                    assert not res.isError, res.content
                    return json.loads(res.content[0].text)

                e = out(await call("extract_document", {"path": str(tmp / "req.pdf")}))
                print("extract:", e["doc_id"], "cached=", e["cached"], [x["title"] for x in e["sections"]])
                assert e["cached"] is False
                assert [x["title"] for x in e["sections"]] == ["1 Login Module", "2 Payment Module", "3 Reports"]

                e_cached = out(await call("extract_document", {"path": str(tmp / "req.pdf")}))
                print("again  : cached=", e_cached["cached"])
                assert e_cached["cached"] is True

                did = e["doc_id"]
                hits = out(await call("search_document", {"doc": did, "query": "login authentication"}))["results"]
                print("search :", [(x["section_id"], x["title"], x["pages"]) for x in hits])
                assert hits and hits[0]["section_id"] == "s1"

                sec1 = out(await call("get_document_section", {"doc": did, "section_id": "s1"}))["content"]
                print("section:", sec1)
                assert "JWT authentication" in sec1

                p2 = out(await call("get_document_page", {"doc": did, "page": 2}))["content"]
                print("page 2 :", p2[:60].replace("\n", " | "))
                assert "Reports" in p2

                sum2 = out(await call("get_document_summary", {"doc": did, "section_id": "s2"}))["summaries"][0]["summary"]
                print("summary:", sum2)
                assert "UPI" in sum2

                v2 = out(await call("extract_document", {"path": str(tmp / "req_v2.pdf")}))["doc_id"]
                cmp_res = out(await call("compare_documents", {"doc_a": did, "doc_b": v2}))["changed_sections"]
                print("compare:", json.dumps(cmp_res))
                assert len(cmp_res) == 1 and cmp_res[0]["title"] == "1 Login Module"

                for f in ("spec.docx", "data.xlsx", "deck.pptx"):
                    x = out(await call("extract_document", {"path": str(tmp / f)}))
                    print(f, "->", [t["title"] for t in x["sections"]])
                    assert x["sections"]

                docx_sec = out(await call("get_document_section", {"doc": "spec.docx", "section_id": "s1"}))["content"]
                print("docx table:", docx_sec.replace("\n", " / "))
                assert "| Endpoint | Method |" in docx_sec

                page_err = await call("get_document_page", {"doc": "spec.docx", "page": 1})
                print("DOCX page err:", page_err.isError)
                assert page_err.isError

                listed = out(await call("list_documents", {}))
                print("listed:", [d["name"] for d in listed["documents"]])
                assert listed["count"] == 5

                multi = out(await call("search_all_documents", {"query": "biometric refresh tokens"}))
                print("multi  :", [(r["filename"], r["section_id"]) for r in multi["results"][:2]])
                assert multi["searched_docs"] == 5 and multi["results"][0]["filename"] == "req_v2.pdf"

                img_res = await call("inspect_image", {"target": str(tmp / "screen.png")})
                assert not img_res.isError and len(img_res.content) == 2 and img_res.content[1].type == "image"
                img_meta = json.loads(img_res.content[0].text)
                print("image  :", img_meta["width"], "x", img_meta["height"], img_meta["dominant_colors"], img_res.content[1].mimeType)
                assert img_meta["width"] == 240 and img_meta["image_returned"] is True

                b64_pptx = base64.b64encode((tmp / "deck.pptx").read_bytes()).decode("ascii")
                inl = out(await call("extract_inline", {"data": b64_pptx, "encoding": "base64", "filename": "deck.pptx"}))
                print("inline :", inl["doc_id"], inl["type"], inl["cached"])
                assert inl["type"] == "pptx" and inl["cached"] is True

                batch_secs = out(await call("get_document_sections", {"doc": did, "section_ids": ["s1", "s2"]}))
                print("batch  :", [x["id"] for x in batch_secs["sections"]])
                assert len(batch_secs["sections"]) == 2

                usage = out(await call("get_token_usage", {}))
                print("usage  :", usage["baseline_full_tokens"], "->", usage["tokens_delivered"], f"saved={usage['tokens_saved']}")
                assert usage["total_calls"] > 0 and usage["baseline_full_tokens"] > 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
