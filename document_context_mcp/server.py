"""MCP server: progressive document context for AI coding agents.  Run: python server.py"""
import argparse
import json
import os
import urllib.parse
from typing import Annotated

import mcp.types as types
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from document_context_mcp import store
from document_context_mcp.ai_features import analyze_image_with_ai, detect_embedding_provider, embed_texts
from document_context_mcp.extractors import load_image_for_inspection
from document_context_mcp.processing import _query_tokens, compare, hybrid_search

INSTRUCTIONS = (
    "Progressive document and image/screenshot reader: use 3 levels to save context tokens. "
    "(1) Call extract_document(path), extract_folder(folder), or extract_inline(data, encoding='base64'|'text', filename=..., mime_type=...) for attached/pasted files first to get section outlines, pages, image dimensions/colors, token counts, and notes. "
    "(2) Prefer search_document / search_all_documents (mode='hybrid', 'semantic', or 'keyword') to locate relevant sections; use get_document_summary (paginated via limit/offset, optional ai=True) for a brief overview. "
    "(3) Call get_document_section, get_document_sections (batch multiple IDs), or get_document_page only for needed parts (pass offset to paginate truncated results). "
    "(4) For PNG/JPG/WEBP screenshots, UI images, diagrams, or scanned PDF pages, call inspect_image(target) to get structured metadata, dominant colors, OCR text with line bounding boxes, cropped regions, optional AI vision analysis, and MCP ImageContent directly. "
    "You can also read doc:// resources or use built-in prompts (analyze_document, inspect_screenshot, compare_versions, search_knowledge_base). "
    "Call get_token_usage() to inspect token savings vs loading full documents."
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


def _outline(rec, cached=None, notes=None):
    kw_limit = 3 if len(rec["sections"]) > 20 else 5
    out = {
        "doc_id": rec["doc_id"],
        "filename": rec["name"],
        "type": rec["type"],
        "page_count": rec["metadata"].get("page_count"),
        "total_tokens": store.doc_total_tokens(rec),
        "notes": list(rec["notes"]) if notes is None else notes,
        "sections": [
            {
                "id": s["id"],
                "title": s["title"],
                "pages": s["pages"],
                "tokens": store.section_tokens(s),
                "keywords": s["keywords"][:kw_limit],
            }
            for s in rec["sections"]
        ],
    }
    if cached is not None:
        out["cached"] = cached
    meta = rec.get("metadata", {})
    if "width" in meta and "height" in meta:
        out["image"] = {k: meta[k] for k in ("width", "height", "aspect_ratio", "orientation", "format", "mode", "dominant_colors") if k in meta}
    return out


def _finalize_extract(tool_name, rec, cached, embed):
    notes = list(rec["notes"])
    if embed:
        try:
            store.get_embeddings(rec)
        except Exception as exc:
            notes.append(f"embedding precomputation failed ({exc})")
    out = _outline(rec, cached=cached, notes=notes)
    store.record_usage(tool_name, [rec], out)
    return out


def _search_records(records, query, top_k, mode, include_doc_fields=False):
    if top_k <= 0:
        raise ValueError("top_k must be positive.")
    if mode not in ("hybrid", "semantic", "keyword"):
        raise ValueError("mode must be 'hybrid', 'semantic', or 'keyword'.")

    all_secs = []
    extra_fields = [] if include_doc_fields else None
    for rec in records:
        for s in rec.get("sections", []):
            all_secs.append(s)
            if include_doc_fields:
                extra_fields.append({"doc_id": rec["doc_id"], "filename": rec["name"]})

    all_vecs, query_vec, note = None, None, None
    prov = "none"
    used_mode = mode
    if mode != "keyword" and query.strip() and all_secs:
        try:
            all_vecs = []
            for rec in records:
                if rec.get("sections"):
                    vecs, prov, _ = store.get_embeddings(rec)
                    all_vecs.extend(vecs)
            q_text = " ".join(_query_tokens(query)) if prov == "local-ngram" else query.strip()
            if q_text:
                query_vec = embed_texts([q_text])[0][0]
        except Exception as exc:
            if mode == "semantic":
                raise
            used_mode = "keyword"
            prov = detect_embedding_provider()
            note = f"Embedding search failed ({exc}); fell back to keyword BM25."
            all_vecs = None

    results = hybrid_search(
        all_secs,
        query,
        sec_vecs=all_vecs,
        query_vec=query_vec,
        top_k=top_k,
        mode=used_mode,
        provider=prov,
        extra_fields=extra_fields,
    )
    return results, used_mode, prov, note


@mcp.tool(annotations=ToolAnnotations(title="Extract Document", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def extract_document(
    path: Annotated[str, Field(description="Local file path or file:// URI (PDF, DOCX, XLSX, XLSM, PPTX, image, CSV, JSON, TXT, MD; also supports ~/Downloads/... and extensionless files).")],
    force: Annotated[bool, Field(description="Re-extract even if already cached for the current file hash.")] = False,
    embed: Annotated[bool, Field(description="Precompute and cache section embeddings immediately for semantic search.")] = False,
) -> dict:
    """Extract a file (PDF, DOCX, XLSX, XLSM, PPTX, image, CSV, JSON, TXT, MD) once and cache it by file hash.
    Returns Level 1 metadata only: section names, pages, token counts, and keywords. Use the returned doc_id in other tools."""
    rec, cached = store.extract(path, force)
    return _finalize_extract("extract_document", rec, cached, embed)


@mcp.tool(annotations=ToolAnnotations(title="Extract Inline Attachment", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def extract_inline(
    data: Annotated[str, Field(description="Base64-encoded file bytes (or data:...;base64,... URI) when encoding='base64', or raw pasted text when encoding='text'.")],
    encoding: Annotated[str, Field(description="Input encoding: 'base64' for attached binary/document files, or 'text' for raw pasted text/Markdown/JSON/CSV.")] = "base64",
    filename: Annotated[str, Field(description="Optional original filename or extension hint (e.g. 'slides.pptx', 'spec.md').")] = "",
    mime_type: Annotated[str, Field(description="Optional MIME type (e.g. 'application/pdf', 'application/vnd.openxmlformats-officedocument.presentationml.presentation').")] = "",
    force: Annotated[bool, Field(description="Re-extract even if already cached for the content hash.")] = False,
    embed: Annotated[bool, Field(description="Precompute and cache section embeddings immediately for semantic search.")] = False,
) -> dict:
    """Decode and extract a directly attached/pasted file (base64 bytes or inline text) without needing a pre-existing path on disk."""
    rec, cached = store.extract_inline(data, encoding=encoding, filename=filename, mime_type=mime_type, force=force)
    return _finalize_extract("extract_inline", rec, cached, embed)


@mcp.tool(annotations=ToolAnnotations(title="Extract Folder", readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def extract_folder(
    folder: Annotated[str, Field(description="Local directory path or file:// URI containing documents to extract.")],
    recursive: Annotated[bool, Field(description="Recursively scan subdirectories (skips hidden/.git/node_modules/__pycache__/storage).")] = True,
    extensions: Annotated[list[str], Field(description="Optional extension filter (e.g. ['pdf', 'md']); empty extracts all supported types.")] = [],
    force: Annotated[bool, Field(description="Re-extract files even if already cached.")] = False,
    embed: Annotated[bool, Field(description="Precompute and cache section embeddings for each extracted document.")] = False,
    max_files: Annotated[int, Field(description="Maximum number of files to process per batch call.")] = 100,
) -> dict:
    """Batch-extract supported documents in a folder and cache them for multi-document search."""
    root = store.resolve_folder(folder)
    paths, total_matching = store.iter_supported_files(root, recursive=recursive, extensions=extensions, max_files=max_files)
    docs, errors, recs = [], [], []
    cached_count = 0
    for p in paths:
        try:
            rec, cached = store.extract(p, force=force)
            notes = list(rec["notes"])
            if embed:
                try:
                    store.get_embeddings(rec)
                except Exception as exc:
                    notes.append(f"embedding precomputation failed ({exc})")
            if cached:
                cached_count += 1
            recs.append(rec)
            docs.append({
                "doc_id": rec["doc_id"],
                "filename": rec["name"],
                "relative_path": str(p.relative_to(root)).replace("\\", "/"),
                "type": rec["type"],
                "cached": cached,
                "sections_count": len(rec["sections"]),
                "total_tokens": store.doc_total_tokens(rec),
                "notes": notes,
            })
        except Exception as exc:
            errors.append({"path": str(p), "error": str(exc)})

    out = {
        "folder": str(root),
        "processed_count": len(docs),
        "cached_count": cached_count,
        "error_count": len(errors),
        "total_matching": total_matching,
        "truncated": total_matching > len(paths),
        "total_tokens": sum(d["total_tokens"] for d in docs),
        "documents": docs,
        "errors": errors,
    }
    if recs:
        store.record_usage("extract_folder", recs, out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Get Document Summary", **_RO.model_dump(exclude={"title"})))
def get_document_summary(
    doc: Annotated[str, Field(description="Document ID (e.g. 'spec-1a2b3c4d'), cached filename, or local file path.")],
    section_id: Annotated[str, Field(description="Optional section ID (e.g. 's1') or title; omit for paginated summaries.")] = "",
    ai: Annotated[bool, Field(description="Use configured LLM provider for AI-written summaries (cached), falling back to extractive summaries if unconfigured.")] = False,
    limit: Annotated[int, Field(description="Max sections per call when section_id is omitted (prevents token bloat on large docs).")] = 25,
    offset: Annotated[int, Field(description="0-based section offset when paginating whole-document summaries.")] = 0,
    max_chars: Annotated[int, Field(description="Soft character budget for whole-document summary text per call.")] = 4000,
) -> dict:
    """Level 2 context: short summaries. One section if section_id is given, or paginated summaries capped by limit/max_chars."""
    rec = store.load(doc)
    if section_id:
        items, info = store.get_summaries(rec, [_sec(rec, section_id)], ai=ai)
        out = {"doc_id": rec["doc_id"], **info, "summaries": items}
        store.record_usage("get_document_summary", [rec], out)
        return out

    if limit <= 0 or max_chars <= 0:
        raise ValueError("limit and max_chars must be positive.")
    if offset < 0:
        raise ValueError("offset must be non-negative.")

    all_secs = rec["sections"]
    window = all_secs[offset:offset + limit]
    items, info = store.get_summaries(rec, window, ai=ai)
    kept, used = [], 0
    for item in items:
        slen = len(item["summary"])
        if kept and used + slen > max_chars:
            break
        kept.append(item)
        used += slen
    has_more = (offset + len(kept)) < len(all_secs)
    out = {
        "doc_id": rec["doc_id"],
        **info,
        "total_sections": len(all_secs),
        "offset": offset,
        "truncated": has_more,
        **({"next_offset": offset + len(kept)} if has_more else {}),
        "summaries": kept,
    }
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
    rec = store.load(doc)
    results, used_mode, prov, note = _search_records([rec], query, top_k, mode, include_doc_fields=False)
    out = {"doc_id": rec["doc_id"], "query": query, "mode": used_mode, "embedding_provider": prov, "results": results}
    if note:
        out["note"] = note
    store.record_usage("search_document", [rec], out)
    return out


@mcp.tool(annotations=ToolAnnotations(title="Search All Documents", **_RO.model_dump(exclude={"title"})))
def search_all_documents(
    query: Annotated[str, Field(description="Search keywords or natural-language question across cached documents.")],
    docs: Annotated[list[str], Field(description="Optional list of doc_ids, filenames, or file paths to scope search; empty searches all cached documents.")] = [],
    top_k: Annotated[int, Field(description="Maximum number of ranked sections to return across all searched documents.")] = 10,
    mode: Annotated[str, Field(description="Search strategy: 'hybrid' (BM25 + embeddings), 'semantic' (embeddings only), or 'keyword' (BM25 only).")] = "hybrid",
) -> dict:
    """Search across multiple cached documents in one call using global BM25 + embedding fusion."""
    records = store.load_all_docs(docs or None)
    results, used_mode, prov, note = _search_records(records, query, top_k, mode, include_doc_fields=True)
    out = {
        "query": query,
        "mode": used_mode,
        "embedding_provider": prov,
        "searched_docs": len(records),
        "results": results,
    }
    if note:
        out["note"] = note
    if records:
        store.record_usage("search_all_documents", records, out)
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


@mcp.tool(annotations=ToolAnnotations(title="Get Multiple Document Sections", **_RO.model_dump(exclude={"title"})))
def get_document_sections(
    doc: Annotated[str, Field(description="Document ID, cached filename, or local file path.")],
    section_ids: Annotated[list[str], Field(description="List of section IDs (e.g. ['s4', 's6']) or titles to fetch in one call.")],
    max_chars: Annotated[int, Field(description="Total character budget shared across all requested sections.")] = 6000,
) -> dict:
    """Level 3 batch context: fetch multiple sections in a single call within a shared max_chars budget."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive.")
    if not section_ids:
        raise ValueError("section_ids must not be empty.")
    rec = store.load(doc)
    remaining = max_chars
    items = []
    truncated = False
    for sid in section_ids:
        if remaining <= 0:
            truncated = True
            break
        s = _sec(rec, sid)
        text, cut = _clip(s["content"], remaining, 0)
        remaining -= len(text)
        if cut:
            truncated = True
        items.append({"id": s["id"], "title": s["title"], "pages": s["pages"], "content": text,
                      "truncated": cut, "total_chars": s["chars"]})
    out = {"doc_id": rec["doc_id"], "sections": items, "truncated": truncated,
           "returned_chars": max_chars - remaining}
    store.record_usage("get_document_sections", [rec], out)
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


@mcp.tool(structured_output=False, annotations=ToolAnnotations(title="Inspect Image or Screenshot", **_RO.model_dump(exclude={"title"})))
def inspect_image(
    target: Annotated[str, Field(description="Image file path, PDF path, file:// URI, doc_id, or cached filename.")],
    page: Annotated[int, Field(description="1-based page number when target is a PDF (ignored for single images).")] = 1,
    prompt: Annotated[str, Field(description="Optional question/focus for ai_vision analysis (e.g. 'Check card counts, red badges, and button labels').")] = "",
    crop: Annotated[str, Field(description="Optional crop region 'x,y,width,height' in pixels or normalized 0..1 fractions (e.g. '0,0.5,1,0.5').")] = "",
    max_dim: Annotated[int, Field(description="Resize longest dimension to max_dim pixels when returning image bytes (0 keeps original size).")] = 1280,
    include_image: Annotated[bool, Field(description="Include MCP ImageContent directly so your vision model can inspect the screenshot/page.")] = True,
    ai_vision: Annotated[bool, Field(description="Run configured external vision LLM analysis (OpenAI/Anthropic/Gemini/Ollama) if available.")] = False,
) -> list:
    """Inspect an image, UI screenshot, or rendered PDF page: returns dimensions, dominant colors, OCR text + line bounds, optional AI vision summary, and MCP ImageContent."""
    resolved = store.resolve_source_path(target)
    rec, _ = store.extract(resolved)
    info, b64_data, mime_type = load_image_for_inspection(
        resolved, page=page, max_dim=max_dim, crop=crop, include_image=(include_image or ai_vision),
    )
    info["doc_id"] = rec["doc_id"]
    info["filename"] = rec["name"]
    info["path"] = str(resolved)
    info["image_returned"] = bool(include_image and b64_data)

    if ai_vision and b64_data:
        try:
            res = analyze_image_with_ai(b64_data, mime_type, prompt=prompt)
            if res is None:
                info["vision_note"] = (
                    "No external vision LLM configured (set OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, or OLLAMA_HOST); "
                    "use the attached ImageContent directly."
                )
            else:
                info["vision_analysis"], info["vision_provider"], info["vision_model"] = res
        except Exception as exc:
            info["vision_note"] = f"External vision analysis failed ({exc}); use the attached ImageContent directly."

    store.record_usage("inspect_image", [rec], info)
    out = [types.TextContent(type="text", text=json.dumps(info, ensure_ascii=False, indent=2))]
    if include_image and b64_data:
        out.append(types.ImageContent(type="image", data=b64_data, mimeType=mime_type))
    return out


@mcp.resource("doc://documents", name="cached_documents", title="Cached Documents", description="List of all extracted documents in cache.", mime_type="application/json")
def documents_resource() -> str:
    docs = store.list_docs()
    return json.dumps({"count": len(docs), "documents": docs}, ensure_ascii=False, indent=2)


@mcp.resource("doc://usage", name="token_usage", title="Token Usage Metrics", description="Cumulative progressive-context token savings metrics.", mime_type="application/json")
def usage_resource() -> str:
    return json.dumps(store.get_usage(), ensure_ascii=False, indent=2)


@mcp.resource("doc://{doc_id}/outline", name="document_outline", title="Document Outline", description="Level 1 metadata, section outline, and token counts for a cached document.", mime_type="application/json")
def outline_resource(doc_id: str) -> str:
    rec = store.load(urllib.parse.unquote(doc_id))
    return json.dumps(_outline(rec), ensure_ascii=False, indent=2)


@mcp.resource("doc://{doc_id}/section/{section_id}", name="document_section", title="Document Section", description="Full text of a specific document section.", mime_type="text/markdown")
def section_resource(doc_id: str, section_id: str) -> str:
    rec = store.load(urllib.parse.unquote(doc_id))
    s = _sec(rec, urllib.parse.unquote(section_id))
    return f"# {s['title']}\n\n{s['content']}".strip()


@mcp.resource("doc://{doc_id}/page/{page}", name="document_page", title="Document Page", description="Full extracted text of a specific 1-based page, slide, or sheet.", mime_type="text/plain")
def page_resource(doc_id: str, page: str) -> str:
    rec = store.load(urllib.parse.unquote(doc_id))
    if not rec["pages"]:
        raise ValueError("This file type has no pages. Read doc://{doc_id}/section/{section_id} instead.")
    if page not in rec["pages"]:
        raise ValueError(f"Page {page} not found. Valid range: 1-{len(rec['pages'])}")
    return rec["pages"][page]


@mcp.prompt(name="analyze_document", title="Analyze Document Progressively", description="3-level progressive extraction workflow to inspect a document with minimal tokens.")
def analyze_document_prompt(path: str, focus: str = "") -> str:
    target = f" focusing specifically on: {focus}" if focus.strip() else ""
    return (
        f"Analyze the document at `{path}`{target} using progressive context extraction:\n"
        f"1. Call `extract_document(path={path!r})` first to inspect the section outline, token counts, and notes.\n"
        "2. If `notes` reports OCR is unavailable for an image or scanned PDF, call `inspect_image` on that file/page to view it directly.\n"
        + (f"3. Call `search_document` for `{focus}` (and `get_document_summary` if needed) to locate relevant sections.\n"
           if focus.strip() else
           "3. Call `get_document_summary` or `search_document` to identify the key sections worth reading.\n")
        + "4. Call `get_document_section` / `get_document_page` only for the relevant sections (paginate with `offset` if `truncated=true`).\n"
        "5. Summarize your findings concisely with section/page citations, then call `get_token_usage` to report token savings."
    )


@mcp.prompt(name="inspect_screenshot", title="Inspect Screenshot or Image", description="Inspect a UI screenshot, photo, or diagram using inspect_image (metadata, OCR bounds, colors, and MCP ImageContent).")
def inspect_screenshot_prompt(path: str, focus: str = "") -> str:
    ask = f" Focus on: {focus}." if focus.strip() else ""
    return (
        f"Inspect the screenshot/image at `{path}` using `document-context`:\n"
        f"1. Call `inspect_image(target={path!r}, prompt={focus!r})` to receive dimensions, dominant colors, OCR text + bounding boxes, and the visual image.\n"
        f"2. If you need higher detail on a specific UI card or region, call `inspect_image` again with `crop='x,y,w,h'` (or normalized fractions like `'0,0.5,1,0.5'`).{ask}"
    )


@mcp.prompt(name="compare_versions", title="Compare Document Versions", description="Compare two document versions section-by-section and summarize key differences.")
def compare_versions_prompt(doc_a: str, doc_b: str) -> str:
    return (
        f"Compare `{doc_a}` (baseline) against `{doc_b}` (updated):\n"
        f"1. Call `compare_documents(doc_a={doc_a!r}, doc_b={doc_b!r})` to list added, removed, and changed sections.\n"
        "2. For any changed section with `diff_truncated=true` or high impact, call `get_document_section` on both versions.\n"
        "3. Present a structured summary grouped by Added, Removed, and Behavioral/Content Changes."
    )


@mcp.prompt(name="search_knowledge_base", title="Search All Extracted Documents", description="Search across all cached documents (or extract a folder first) to answer a question with citations.")
def search_knowledge_base_prompt(question: str, folder: str = "") -> str:
    prep = (
        f"1. Call `extract_folder(folder={folder!r})` first to index all supported files in that directory.\n"
        if folder.strip() else
        "1. Call `list_documents()` to see which documents are already cached (extract any missing files/folders first).\n"
    )
    return (
        f"Answer `{question}` across the document collection:\n"
        + prep
        + f"2. Call `search_all_documents(query={question!r}, mode='hybrid')` to locate the highest-ranked sections across all docs.\n"
        "3. Call `get_document_section` only for the top matching `(doc_id, section_id)` hits.\n"
        "4. Answer concisely and cite each source by filename, section title/ID, and page numbers."
    )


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
