"""MCP server: progressive document context for AI coding agents.  Run: python server.py"""
import argparse
import os
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

import store
from ai_features import detect_embedding_provider, embed_texts
from processing import _query_tokens, compare, hybrid_search

INSTRUCTIONS = (
    "Progressive document reader: use 3 levels to save context tokens. "
    "(1) Call extract_document(path) first to get section outlines, pages, token counts, keywords, and notes. "
    "(2) Use search_document (supports mode='hybrid', 'semantic', or 'keyword') or get_document_summary (optional ai=True) to locate relevant sections. "
    "(3) Call get_document_section or get_document_page only for needed parts (pass offset to paginate truncated results). "
    "Call get_token_usage() to inspect token savings vs loading full documents. "
    "If notes indicate OCR is unavailable on an image or scanned PDF, inspect the original file with vision."
)

mcp = FastMCP("document-context-extractor", instructions=INSTRUCTIONS)

_RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def _clip(text, max_chars, offset=0):
    if offset < 0:
        raise ValueError("offset must be non-negative.")
    if max_chars <= 0:
        raise ValueError("max_chars must be positive.")
    chunk = text[offset:offset + max_chars]
    return chunk, (offset + len(chunk)) < len(text)


def _sec(rec, section_id):
    for s in rec["sections"]:
        if s["id"] == section_id:
            return s
    needle = section_id.lower().strip()
    for s in rec["sections"]:
        if s["title"].lower().strip() == needle:
            return s
    raise ValueError(f"Section '{section_id}' not found. Valid ids: {[s['id'] for s in rec['sections']]}")


@mcp.tool(annotations=ToolAnnotations(title="Extract Document", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def extract_document(
    path: Annotated[str, Field(description="Local file path or file:// URI (PDF, DOCX, XLSX, XLSM, PPTX, image, CSV, JSON, TXT, MD).")],
    force: Annotated[bool, Field(description="Re-extract even if already cached for the current file hash.")] = False,
    embed: Annotated[bool, Field(description="Precompute and cache section embeddings immediately for semantic search.")] = False,
) -> dict:
    """Extract a file (PDF, DOCX, XLSX, XLSM, PPTX, image, CSV, JSON, TXT, MD) once and cache it by file hash.
    Returns Level 1 metadata only: section names, pages, token counts, and keywords. Use the returned doc_id in other tools."""
    rec, cached = store.extract(path, force)
    notes = list(rec["notes"])
    if embed:
        try:
            store.get_embeddings(rec)
        except Exception as exc:
            notes.append(f"embedding precomputation failed ({exc})")
    out = {
        "doc_id": rec["doc_id"],
        "filename": rec["name"],
        "type": rec["type"],
        "cached": cached,
        "page_count": rec["metadata"].get("page_count"),
        "total_tokens": store.doc_total_tokens(rec),
        "notes": notes,
        "sections": [
            {
                "id": s["id"],
                "title": s["title"],
                "pages": s["pages"],
                "tokens": store.section_tokens(s),
                "keywords": s["keywords"][:5],
            }
            for s in rec["sections"]
        ],
    }
    store.record_usage("extract_document", [rec], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Get Document Summary", **_RO.model_dump(exclude={"title"})))
def get_document_summary(
    doc: Annotated[str, Field(description="Document ID (e.g. 'spec-1a2b3c4d'), cached filename, or local file path.")],
    section_id: Annotated[str, Field(description="Optional section ID (e.g. 's1') or title; omit for all sections.")] = "",
    ai: Annotated[bool, Field(description="Use configured LLM provider for AI-written summaries (cached), falling back to extractive summaries if unconfigured.")] = False,
) -> dict:
    """Level 2 context: short summaries. Whole document, or one section if section_id is given."""
    rec = store.load(doc)
    secs = [_sec(rec, section_id)] if section_id else rec["sections"]
    items, info = store.get_summaries(rec, secs, ai=ai)
    out = {"doc_id": rec["doc_id"], **info, "summaries": items}
    store.record_usage("get_document_summary", [rec], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Search Document", **_RO.model_dump(exclude={"title"})))
def search_document(
    doc: Annotated[str, Field(description="Document ID, cached filename, or local file path.")],
    query: Annotated[str, Field(description="Search keywords or natural-language question.")],
    top_k: Annotated[int, Field(description="Maximum number of ranked sections to return (positive integer).")] = 5,
    mode: Annotated[str, Field(description="Search strategy: 'hybrid' (BM25 + embeddings), 'semantic' (embeddings only), or 'keyword' (BM25 only).")] = "hybrid",
) -> dict:
    """Hybrid BM25 + embedding search over sections. Returns ranked section ids with short snippets, not full content."""
    if top_k <= 0:
        raise ValueError("top_k must be positive.")
    if mode not in ("hybrid", "semantic", "keyword"):
        raise ValueError("mode must be 'hybrid', 'semantic', or 'keyword'.")
    rec = store.load(doc)
    sec_vecs, query_vec, note = None, None, None
    prov = "none"
    used_mode = mode
    if mode != "keyword" and query.strip() and rec["sections"]:
        try:
            sec_vecs, prov, _ = store.get_embeddings(rec)
            q_text = " ".join(_query_tokens(query)) if prov == "local-ngram" else query.strip()
            if q_text:
                query_vec = embed_texts([q_text])[0][0]
        except Exception as exc:
            if mode == "semantic":
                raise
            used_mode = "keyword"
            prov = detect_embedding_provider()
            note = f"Embedding search failed ({exc}); fell back to keyword BM25."

    results = hybrid_search(
        rec["sections"],
        query,
        sec_vecs=sec_vecs,
        query_vec=query_vec,
        top_k=top_k,
        mode=used_mode,
        provider=prov,
    )
    out = {"doc_id": rec["doc_id"], "query": query, "mode": used_mode, "embedding_provider": prov, "results": results}
    if note:
        out["note"] = note
    store.record_usage("search_document", [rec], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Get Document Section", **_RO.model_dump(exclude={"title"})))
def get_document_section(
    doc: Annotated[str, Field(description="Document ID, cached filename, or local file path.")],
    section_id: Annotated[str, Field(description="Section ID (e.g. 's3') or case-insensitive section title.")],
    max_chars: Annotated[int, Field(description="Maximum characters to return per call.")] = 6000,
    offset: Annotated[int, Field(description="Character offset to start reading from (for paginating truncated sections).")] = 0,
) -> dict:
    """Level 3 context: full text of one section (by id like 's3' or by title). Truncated at max_chars."""
    rec = store.load(doc)
    s = _sec(rec, section_id)
    text, cut = _clip(s["content"], max_chars, offset)
    out = {"doc_id": rec["doc_id"], "id": s["id"], "title": s["title"], "pages": s["pages"], "content": text,
           "offset": offset, "truncated": cut, "total_chars": s["chars"]}
    store.record_usage("get_document_section", [rec], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Get Document Page", **_RO.model_dump(exclude={"title"})))
def get_document_page(
    doc: Annotated[str, Field(description="Document ID, cached filename, or local file path.")],
    page: Annotated[int, Field(description="1-based page, slide, or sheet number.")],
    max_chars: Annotated[int, Field(description="Maximum characters to return per call.")] = 6000,
    offset: Annotated[int, Field(description="Character offset to start reading from (for paginating truncated pages).")] = 0,
) -> dict:
    """Text of one page (PDF page, slide number, sheet number, image = 1). DOCX/TXT are not paged: use sections."""
    rec = store.load(doc)
    if not rec["pages"]:
        raise ValueError("This file type has no pages. Use get_document_section instead.")
    if str(page) not in rec["pages"]:
        raise ValueError(f"Page {page} not found. Valid range: 1-{len(rec['pages'])}")
    full_page = rec["pages"][str(page)]
    text, cut = _clip(full_page, max_chars, offset)
    out = {"doc_id": rec["doc_id"], "page": page, "content": text, "offset": offset, "truncated": cut,
           "total_chars": len(full_page), "original_path": rec["path"]}
    store.record_usage("get_document_page", [rec], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Compare Documents", **_RO.model_dump(exclude={"title"})))
def compare_documents(
    doc_a: Annotated[str, Field(description="Baseline document ID, cached filename, or local file path.")],
    doc_b: Annotated[str, Field(description="Updated document ID, cached filename, or local file path.")],
) -> dict:
    """Compare two versions of a document section by section: added, removed and changed sections."""
    a, b = store.load(doc_a), store.load(doc_b)
    out = {"a": a["doc_id"], "b": b["doc_id"], **compare(a["sections"], b["sections"])}
    store.record_usage("compare_documents", [a, b], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="List Documents", **_RO.model_dump(exclude={"title"})))
def list_documents() -> dict:
    """List documents already extracted and cached."""
    docs = store.list_docs()
    return {"count": len(docs), "documents": docs}


@mcp.tool(annotations=ToolAnnotations(title="Get Token Usage", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def get_token_usage(
    doc: Annotated[str, Field(description="Optional document ID, filename, or path to scope metrics; omit for totals across all documents.")] = "",
    reset: Annotated[bool, Field(description="Reset cumulative token-usage metrics.")] = False,
) -> dict:
    """Measure delivered tokens vs full-document baseline tokens to quantify progressive context savings."""
    return store.get_usage(doc, reset)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Document Context MCP Server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default=os.environ.get("MCP_TRANSPORT", "stdio"),
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"), help="Bind host for HTTP/SSE")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8000")), help="Port for HTTP/SSE")
    parser.add_argument("--path", default=os.environ.get("MCP_PATH", "/mcp"), help="Streamable HTTP endpoint path")
    parser.add_argument("--stateless", action="store_true", help="Enable stateless HTTP mode for Streamable HTTP")
    args = parser.parse_args(argv)

    if args.transport != "stdio":
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        mcp.settings.streamable_http_path = args.path
        mcp.settings.stateless_http = args.stateless
    mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
