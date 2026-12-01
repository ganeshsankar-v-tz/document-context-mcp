"""MCP server: progressive document context for AI coding agents.  Run: python server.py"""
from mcp.server.fastmcp import FastMCP

import store
from processing import compare, search

mcp = FastMCP("document-context-extractor")


def _clip(text, max_chars):
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def _sec(rec, section_id):
    for s in rec["sections"]:
        if s["id"] == section_id:
            return s
    needle = section_id.lower().strip()
    for s in rec["sections"]:
        if s["title"].lower().strip() == needle:
            return s
    raise ValueError(f"Section '{section_id}' not found. Valid ids: {[s['id'] for s in rec['sections']]}")


@mcp.tool()
def extract_document(path: str, force: bool = False) -> dict:
    """Extract a file (PDF, DOCX, XLSX, PPTX, image, CSV, JSON, TXT, MD) once and cache it by file hash.
    Returns Level 1 metadata only: section names, pages and keywords. Use the returned doc_id in other tools."""
    rec, cached = store.extract(path, force)
    return {"doc_id": rec["doc_id"], "filename": rec["name"], "type": rec["type"], "cached": cached,
            "page_count": rec["metadata"].get("page_count"), "notes": rec["notes"],
            "sections": [{"id": s["id"], "title": s["title"], "pages": s["pages"], "keywords": s["keywords"][:5]}
                         for s in rec["sections"]]}


@mcp.tool()
def get_document_summary(doc: str, section_id: str = "") -> dict:
    """Level 2 context: short summaries. Whole document, or one section if section_id is given."""
    rec = store.load(doc)
    secs = [_sec(rec, section_id)] if section_id else rec["sections"]
    return {"doc_id": rec["doc_id"], "summaries": [
        {"id": s["id"], "title": s["title"], "pages": s["pages"], "summary": s["summary"]} for s in secs]}


@mcp.tool()
def search_document(doc: str, query: str, top_k: int = 5) -> dict:
    """Keyword search (BM25) over sections. Returns ranked section ids with short snippets, not full content."""
    if top_k <= 0:
        raise ValueError("top_k must be positive.")
    rec = store.load(doc)
    return {"doc_id": rec["doc_id"], "query": query, "results": search(rec["sections"], query, top_k)}


@mcp.tool()
def get_document_section(doc: str, section_id: str, max_chars: int = 6000) -> dict:
    """Level 3 context: full text of one section (by id like 's3' or by title). Truncated at max_chars."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive.")
    rec = store.load(doc)
    s = _sec(rec, section_id)
    text, cut = _clip(s["content"], max_chars)
    return {"doc_id": rec["doc_id"], "id": s["id"], "title": s["title"], "pages": s["pages"], "content": text,
            "truncated": cut, "total_chars": s["chars"]}


@mcp.tool()
def get_document_page(doc: str, page: int, max_chars: int = 6000) -> dict:
    """Text of one page (PDF page, slide number, sheet number, image = 1). DOCX/TXT are not paged: use sections."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive.")
    rec = store.load(doc)
    if not rec["pages"]:
        raise ValueError("This file type has no pages. Use get_document_section instead.")
    if str(page) not in rec["pages"]:
        raise ValueError(f"Page {page} not found. Valid range: 1-{len(rec['pages'])}")
    text, cut = _clip(rec["pages"][str(page)], max_chars)
    return {"doc_id": rec["doc_id"], "page": page, "content": text, "truncated": cut, "original_path": rec["path"]}


@mcp.tool()
def compare_documents(doc_a: str, doc_b: str) -> dict:
    """Compare two versions of a document section by section: added, removed and changed sections."""
    a, b = store.load(doc_a), store.load(doc_b)
    return {"a": a["doc_id"], "b": b["doc_id"], **compare(a["sections"], b["sections"])}


@mcp.tool()
def list_documents() -> dict:
    """List documents already extracted and cached."""
    docs = store.list_docs()
    return {"count": len(docs), "documents": docs}


if __name__ == "__main__":
    mcp.run()
