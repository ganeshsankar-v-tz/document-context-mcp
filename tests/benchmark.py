"""Reproducible benchmark comparing WITH vs WITHOUT document-context-mcp over MCP stdio."""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from document_context_mcp.ai_features import count_tokens
from document_context_mcp import extractors


def _build_corpus(work: Path):
    import docx
    import openpyxl
    import pymupdf
    from pptx import Presentation

    # 1. 20-page PDF spec (~6,000+ tokens)
    pdf_v1 = work / "architecture_v1.pdf"
    pdf_v2 = work / "architecture_v2.pdf"
    topics = [
        ("Introduction", "System overview and design goals for the distributed platform."),
        ("Identity Service", "Handles user profiles, tenant isolation, and workspace memberships."),
        ("Authentication", "Uses OAuth2 PKCE with short-lived JWT access tokens and rotating refresh tokens."),
        ("Authorization", "Role-based access control enforced at API gateway and service boundaries."),
        ("Rate Limiting", "Token-bucket throttling configured at 120 requests per minute per tenant key."),
        ("Database Layer", "PostgreSQL primary with read replicas and connection pooling via PgBouncer."),
        ("Caching Strategy", "Redis cluster caches hot session lookups with 300-second TTL eviction."),
        ("Event Bus", "Kafka partitions domain events by tenant_id with at-least-once delivery."),
        ("Billing Engine", "Usage meters aggregate hourly API calls into monthly Stripe invoices."),
        ("Payment Retries", "Failed UPI and card settlements retry with exponential backoff up to 5 times."),
        ("Notifications", "Email OTP and webhook dispatches run asynchronously in worker queues."),
        ("Audit Logging", "Immutable JSON audit trails retained for 365 days in object storage."),
        ("Search Indexing", "Document sections are indexed with BM25 and vector similarity."),
        ("File Storage", "S3-compatible buckets store encrypted user uploads using SSE-KMS."),
        ("Observability", "OpenTelemetry traces, Prometheus metrics, and structured stderr logs."),
        ("Deployment", "Multi-region Kubernetes clusters with blue-green progressive rollouts."),
        ("Disaster Recovery", "Automated daily snapshots achieve RPO 15 minutes and RTO 60 minutes."),
        ("Compliance", "SOC2 Type II controls, GDPR data export, and PII field masking."),
        ("SDK Clients", "Official TypeScript and Python clients support automatic retries."),
        ("Appendix", "Glossary of operational runbooks, SLO targets, and escalation contacts."),
    ]
    for path, is_v2 in ((pdf_v1, False), (pdf_v2, True)):
        with pymupdf.open() as doc:
            for idx, (title, blurb) in enumerate(topics, 1):
                p = doc.new_page()
                p.insert_text((72, 72), f"{idx}. {title}", fontsize=18)
                body = blurb
                if is_v2 and title == "Rate Limiting":
                    body = "Token-bucket throttling updated to 300 requests per minute with burst quota 50 and Redis sliding window."
                y = 104
                for line_idx in range(14):
                    txt = f"[{title} #{line_idx + 1}] {body} Operational parameter validation and error handling rules apply."
                    p.insert_text((72, y), txt, fontsize=10)
                    y += 16
            doc.save(path)

    # 2. 15-section DOCX spec
    docx_path = work / "api_handbook.docx"
    d = docx.Document()
    for i in range(1, 16):
        d.add_heading(f"Service Endpoint {i}", 1)
        if i == 9:
            d.add_paragraph("Webhook signatures use HMAC-SHA256 in the X-Signature-256 header with a 5-minute replay window.")
        d.add_paragraph(("Standard HTTP status codes, idempotency keys, and pagination cursors apply across requests. ") * 14)
    t = d.add_table(rows=4, cols=3)
    for r_i, row in enumerate([("Endpoint", "Method", "Auth"), ("/v1/tokens", "POST", "PKCE"), ("/v1/webhooks", "POST", "HMAC"), ("/v1/health", "GET", "Public")]):
        for c_i, val in enumerate(row):
            t.cell(r_i, c_i).text = val
    d.save(docx_path)

    # 3. 3-sheet XLSX workbook (300 rows)
    xlsx_path = work / "metrics_report.xlsx"
    wb = openpyxl.Workbook()
    for s_idx, name in enumerate(("Traffic", "Latency_SLO", "Errors")):
        ws = wb.active if s_idx == 0 else wb.create_sheet(name)
        ws.title = name
        ws.append(["day", "service", "p95_ms", "notes"])
        for row_i in range(1, 101):
            note = "Checkout latency spike resolved via index" if (name == "Latency_SLO" and row_i == 42) else f"Routine measurement batch {row_i}"
            ws.append([f"2026-11-{(row_i % 28) + 1:02d}", f"svc_{row_i % 5}", 25 + (row_i % 40), note])
    wb.save(xlsx_path)
    wb.close()

    # 4. 8-slide PPTX deck
    pptx_path = work / "roadmap_deck.pptx"
    prs = Presentation()
    for i in range(1, 9):
        sl = prs.slides.add_slide(prs.slide_layouts[1])
        sl.shapes.title.text = f"Quarter {i} Milestone"
        sl.placeholders[1].text = ("Key engineering deliverables, reliability targets, and rollout checkpoints. ") * 6
    prs.save(pptx_path)

    # 5. Extra MD & JSON files for 10-doc multi-doc folder benchmark
    for idx in range(1, 4):
        (work / f"runbook_{idx}.md").write_text(
            f"# Runbook {idx}\n" + ("Standard incident triage and rollback steps. " * 25)
            + ("\n## Circuit Breaker\nTrips after 5 consecutive 503 upstream timeouts for 30 seconds.\n" if idx == 2 else ""),
            encoding="utf-8",
        )
    (work / "config_schema.json").write_text(
        json.dumps({f"setting_{i}": {"enabled": True, "timeout_ms": 1000 + i * 50, "desc": "Service configuration entry."} for i in range(40)}, indent=2),
        encoding="utf-8",
    )
    (work / "changelog.txt").write_text(("Release notes entry detailing minor bug fixes and dependency bumps.\n") * 60, encoding="utf-8")

    return {
        "pdf_v1": pdf_v1,
        "pdf_v2": pdf_v2,
        "docx": docx_path,
        "xlsx": xlsx_path,
        "pptx": pptx_path,
    }


def _full_text_tokens(path: Path) -> int:
    data = extractors.extract_file(path)
    if data["pages"]:
        full_txt = "\n".join(data["pages"][k] for k in sorted(data["pages"]))
    else:
        full_txt = "\n".join(b["text"] for b in data["blocks"])
    return count_tokens(full_txt)


async def run_benchmark():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tmp = Path(tempfile.mkdtemp())
    try:
        docs_dir = tmp / "corpus"
        docs_dir.mkdir()
        paths = _build_corpus(docs_dir)
        all_files = sorted(docs_dir.iterdir())
        raw_tokens_by_name = {p.name: _full_text_tokens(p) for p in all_files}
        total_corpus_tokens = sum(raw_tokens_by_name.values())

        env = dict(os.environ)
        env["DOC_EXTRACTOR_HOME"] = str(tmp / "storage")
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env)

        results = []
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()

                async def timed_call(name, args):
                    t0 = time.perf_counter()
                    res = await s.call_tool(name, args)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    assert not res.isError, res.content
                    raw = res.content[0].text
                    return json.loads(raw), count_tokens(raw), dt_ms

                # Scenario 1: 20-page PDF targeted lookup
                t_s1 = time.perf_counter()
                ex1, tok_ex1, ms_cold = await timed_call("extract_document", {"path": str(paths["pdf_v1"])})
                sr1, tok_sr1, ms_sr1 = await timed_call("search_document", {"doc": ex1["doc_id"], "query": "rate limiting throttling"})
                sec1, tok_sec1, ms_sec1 = await timed_call("get_document_section", {"doc": ex1["doc_id"], "section_id": sr1["results"][0]["section_id"]})
                ms_s1 = (time.perf_counter() - t_s1) * 1000.0
                with_tok_1 = tok_ex1 + tok_sr1 + tok_sec1
                without_tok_1 = raw_tokens_by_name["architecture_v1.pdf"]
                results.append(("1. 20-page PDF Q&A", without_tok_1, with_tok_1, ms_s1, f"cold={ms_cold:.0f}ms, hit={sr1['results'][0]['title']}"))

                # Scenario 2: Warm-cache repeat query on same PDF
                t_s2 = time.perf_counter()
                ex1_w, tok_ex1_w, ms_warm = await timed_call("extract_document", {"path": str(paths["pdf_v1"])})
                sr1_w, tok_sr1_w, _ = await timed_call("search_document", {"doc": ex1["doc_id"], "query": "disaster recovery RPO"})
                sec1_w, tok_sec1_w, _ = await timed_call("get_document_section", {"doc": ex1["doc_id"], "section_id": sr1_w["results"][0]["section_id"]})
                ms_s2 = (time.perf_counter() - t_s2) * 1000.0
                results.append(("2. Warm-cache PDF Q&A", without_tok_1, tok_ex1_w + tok_sr1_w + tok_sec1_w, ms_s2, f"cached={ex1_w['cached']}, warm_extract={ms_warm:.0f}ms"))

                # Scenario 3: 15-section DOCX targeted lookup via summary + section
                t_s3 = time.perf_counter()
                ex_d, tok_ed, _ = await timed_call("extract_document", {"path": str(paths["docx"])})
                sum_d, tok_sd, _ = await timed_call("get_document_summary", {"doc": ex_d["doc_id"], "section_id": "s9"})
                sec_d, tok_secd, _ = await timed_call("get_document_section", {"doc": ex_d["doc_id"], "section_id": "s9"})
                ms_s3 = (time.perf_counter() - t_s3) * 1000.0
                results.append(("3. 15-section DOCX lookup", raw_tokens_by_name["api_handbook.docx"], tok_ed + tok_sd + tok_secd, ms_s3, "HMAC webhook section + table"))

                # Scenario 4: 3-sheet XLSX (300 rows) single sheet inspection
                t_s4 = time.perf_counter()
                ex_x, tok_ex, _ = await timed_call("extract_document", {"path": str(paths["xlsx"])})
                pg_x, tok_px, _ = await timed_call("get_document_page", {"doc": ex_x["doc_id"], "page": 2, "max_chars": 6000})
                ms_s4 = (time.perf_counter() - t_s4) * 1000.0
                results.append(("4. 3-sheet XLSX (1 sheet)", raw_tokens_by_name["metrics_report.xlsx"], tok_ex + tok_px, ms_s4, f"truncated={pg_x['truncated']}"))

                # Scenario 5: Version comparison (two 20-page PDFs)
                t_s5 = time.perf_counter()
                ex2, tok_ex2, _ = await timed_call("extract_document", {"path": str(paths["pdf_v2"])})
                cmp_r, tok_cmp, _ = await timed_call("compare_documents", {"doc_a": ex1["doc_id"], "doc_b": ex2["doc_id"]})
                ms_s5 = (time.perf_counter() - t_s5) * 1000.0
                without_cmp = raw_tokens_by_name["architecture_v1.pdf"] + raw_tokens_by_name["architecture_v2.pdf"]
                results.append(("5. Version diff (2x 20p PDF)", without_cmp, tok_ex2 + tok_cmp, ms_s5, f"changed={len(cmp_r['changed_sections'])}"))

                # Scenario 6: 10-document knowledge base batch extract + search + 1 section
                t_s6 = time.perf_counter()
                batch, tok_batch, _ = await timed_call("extract_folder", {"folder": str(docs_dir)})
                all_hits, tok_all_sr, _ = await timed_call("search_all_documents", {"query": "circuit breaker 503 timeouts", "top_k": 3})
                top_hit = all_hits["results"][0]
                top_sec, tok_top_sec, _ = await timed_call("get_document_section", {"doc": top_hit["doc_id"], "section_id": top_hit["section_id"]})
                ms_s6 = (time.perf_counter() - t_s6) * 1000.0
                results.append(("6. 10-doc KB search", total_corpus_tokens, tok_batch + tok_all_sr + tok_top_sec, ms_s6, f"top={top_hit['filename']}:{top_hit['section_id']}"))

                usage, _, _ = await timed_call("get_token_usage", {})

        print("\n=== DOCUMENT-CONTEXT-MCP BENCHMARK (Over Live MCP Stdio) ===")
        print(f"Corpus: {len(all_files)} files, {total_corpus_tokens} total extracted tokens\n")
        print(f"{'Scenario':<28} | {'Without':>9} | {'With':>8} | {'Saved':>9} | {'Latency':>9} | Notes")
        print("-" * 105)
        tot_without = 0
        tot_with = 0
        for name, wo, wi, ms, note in results:
            saved_pct = 100.0 * (wo - wi) / wo if wo else 0.0
            tot_without += wo
            tot_with += wi
            print(f"{name:<28} | {wo:>9} | {wi:>8} | {saved_pct:>8.1f}% | {ms:>7.0f}ms | {note}")
        tot_pct = 100.0 * (tot_without - tot_with) / tot_without if tot_without else 0.0
        print("-" * 105)
        print(f"{'TOTAL (6 scenarios)':<28} | {tot_without:>9} | {tot_with:>8} | {tot_pct:>8.1f}% |")
        print(
            f"\nServer get_token_usage(): baseline_full_tokens={usage['baseline_full_tokens']}, "
            f"tokens_delivered={usage['tokens_delivered']}, tokens_saved={usage['tokens_saved']} ({usage['savings_percent']}%)"
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_benchmark())
